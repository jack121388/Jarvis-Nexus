"""Preview and save a project export to a local ZIP file."""
from __future__ import annotations

import io
import os
import stat
import threading
import zipfile
from pathlib import Path, PureWindowsPath

from PySide6.QtCore import QIODevice, QSaveFile, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QProgressBar, QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
)


from ..i18n import bind, tr
def _size(n):
    if n < 1024:
        return f"{n} B"
    return f"{n / 1024:.1f} KiB" if n < 1048576 else f"{n / 1048576:.1f} MiB"


def _safe(st):
    # On Windows reparse points include directory junctions. macOS can hide
    # files using Finder flags even when their names do not begin with a dot.
    return not (stat.S_ISLNK(st.st_mode)
                or getattr(st, "st_file_attributes", 0) & (0x400 | 2 | 4)
                or getattr(st, "st_flags", 0) & 0x8000)


def _stamp(st):
    # Windows can report creation time in lstat().st_ctime and change time
    # in fstat().st_ctime for the very same file.
    stamp = st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns
    return stamp if os.name == "nt" else stamp + (st.st_ctime_ns,)


def _destination(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not _safe(info) or not stat.S_ISREG(info.st_mode):
        raise ValueError(tr("请选择普通文件，不能保存到链接或特殊路径"))
    return _stamp(info)


def _save_zip(path, data, expected, original):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if ([(i.filename, i.file_size) for i in archive.infolist()] != expected
                or archive.testzip() is not None):
            raise ValueError(tr("导出的文件与预览不一致，请重新核对"))
    if _destination(path) != original:
        raise ValueError(tr("保存位置已变化，请重新选择"))
    output = QSaveFile(str(path))
    output.setDirectWriteFallback(False)
    if not output.open(QIODevice.OpenModeFlag.WriteOnly):
        raise ValueError(tr("无法保存，请检查目标位置和写入权限"))
    if output.write(data) != len(data) or _destination(path) != original:
        output.cancelWriting()
        raise ValueError(tr("未能安全写入，请检查目标位置和磁盘空间"))
    if not output.commit():
        raise ValueError(tr("无法保存，请确认文件未被占用"))


def _label(text="", muted=False):
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    label.setWordWrap(True)
    label.setProperty("muted", muted)
    return label


def _button(title, fn):
    button = QPushButton(title)
    button.setAutoDefault(False)
    button.clicked.connect(lambda checked=False: fn())
    return button


def _current_project(w):
    project = w.s.project()
    return {} if project.get("unscoped") is True else project


class _Export(QDialog):
    ready = Signal(object, object, str)

    def __init__(self, w):
        super().__init__(w)
        self.w = w
        self.api = w.s.api
        self.project = _current_project(w).copy()
        self.closed = False
        self.stop = threading.Event()
        self.ready.connect(self._receive, Qt.ConnectionType.QueuedConnection)
        bind(self, 'windowTitle', "导出项目")
        self.resize(610, 560)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(10)
        layout.addWidget(_label(tr("从服务器导出 · ") + self.project["name"]))
        self.filter = QLineEdit()
        bind(self.filter, 'placeholderText', "按路径筛选清单")
        self.filter.textChanged.connect(self._filter)
        layout.addWidget(self.filter)
        self.list = QTreeWidget()
        self.list.setStyleSheet("QTreeWidget { background: palette(window); }"
                                " QTreeWidget::item { min-height: 24px; }")
        self.list.setHeaderLabels([tr("文件"), tr("大小")])
        self.list.setRootIsDecorated(False)
        self.list.setUniformRowHeights(True)
        self.list.header().setStretchLastSection(False)
        self.list.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.list.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.list, 1)
        self.summary = _label()
        self.note = _label("", True)
        self.bar = QProgressBar()
        self.bar.hide()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        layout.addWidget(self.summary)
        layout.addWidget(self.note)
        layout.addWidget(self.bar)
        self.saving = False
        buttons = QHBoxLayout()
        self.reload = _button(tr("刷新清单"), self.preview)
        buttons.addWidget(self.reload)
        self.close_button = _button(tr("取消"), self.reject)
        self.go = _button(tr("另存为 ZIP"), self.proceed)
        self.go.setEnabled(False)
        self.go.setProperty("primary", True)
        buttons.addStretch()
        buttons.addWidget(self.close_button)
        buttons.addWidget(self.go)
        layout.addLayout(buttons)
        self.finished.connect(self._cleanup)

    def _cleanup(self, *_):
        self.closed = True
        self.stop.set()
        self.w._transfer = None
        self.deleteLater()

    def _filter(self, value):
        value = value.casefold()
        for index in range(self.list.topLevelItemCount()):
            item = self.list.topLevelItem(index)
            item.setHidden(value not in item.text(0).casefold())

    def populate(self, rows):
        self.filter.clear()
        self.list.clear()
        for name, size in rows:
            item = QTreeWidgetItem(self.list, [name, _size(size)])
            item.setToolTip(0, name)

    def _background(self, work, done):
        self.stop.set()
        self.stop = ticket = threading.Event()
        self._callback = done

        def run():
            result, error = None, ""
            try:
                result = work(ticket)
            except (OSError, UnicodeError):
                error = tr("本机文件不可用，请检查文件和访问权限")
            except ValueError as exc:
                error = str(exc)
            except Exception:
                error = tr("无法处理所选文件，请核对后重试")
            if not ticket.is_set():
                try:
                    self.ready.emit(ticket, result, error)
                except RuntimeError:
                    pass

        try:
            threading.Thread(target=run, daemon=True, name="Jarvis transfer").start()
        except RuntimeError:
            self._receive(ticket, None, tr("无法处理所选文件，请核对后重试"))

    @Slot(object, object, str)
    def _receive(self, ticket, value, error):
        if ticket is self.stop and not self.closed:
            self._callback(value, error)

    def reject(self):
        if not self.saving:
            super().reject()

    def _busy(self, text):
        self.bar.setRange(0, 0)
        self.bar.show()
        self.reload.setEnabled(False)
        self.go.setEnabled(False)
        self.note.setText(text)

    def _idle(self, text):
        if self.closed:
            return
        self.bar.hide()
        self.reload.setEnabled(True)
        self.note.setText(text)

    def preview(self):
        self._busy(tr("正在读取可导出的文件…"))
        self.api.post("export", {"project": self.project["id"], "action": "preview"},
                      self._previewed, self._idle)

    def _previewed(self, preview):
        if self.closed:
            return
        self.version = preview["version"]
        self.files = [(item["path"], item["size"]) for item in preview["files"]]
        self.populate(self.files)
        self.summary.setText(tr("{} 个文件 · ", len(self.files)) + _size(preview["size"])
                             + (tr(" · 已排除 {} 个疑似敏感文件", preview['omitted']) if preview["omitted"] else ""))
        self._idle(tr("ZIP 将包含清单内的全部文件。筛选只改变显示，未保存的编辑不包含在内。")
                   if self.files else tr("暂无可导出的文件。"))
        self.go.setEnabled(bool(self.files))

    def proceed(self):
        name = self.project["name"]
        target, _ = QFileDialog.getSaveFileName(
            self, tr("保存项目"), name + ".zip", tr("ZIP 压缩文件 (*.zip)"))
        if not target:
            return
        if not target.lower().endswith(".zip"):
            target += ".zip"
            if os.path.lexists(target):
                bind(self.note, 'text', "同名 ZIP 已存在，请另选文件名。")
                return
        try:
            original = _destination(target)
        except (OSError, ValueError):
            bind(self.note, 'text', "目标不可用，请选择普通文件。")
            return
        self._busy(tr("正在核对版本并下载…"))

        def downloaded(data):
            if self.closed:
                return
            self.saving = True
            self.close_button.setEnabled(False)
            bind(self.note, 'text', "正在校验并保存 ZIP…")
            # Reusing a deleted project's display name creates a new directory
            # with an ID suffix. ZIP entries use that server directory's name.
            root = PureWindowsPath(self.project.get("path") or "").name or name
            expected = [(root + "/" + rel, size) for rel, size in self.files]
            self._background(lambda _: _save_zip(target, data, expected, original), saved)

        def saved(_, error):
            self.saving = False
            self.close_button.setEnabled(True)
            if error:
                self._idle(error)
                self.go.setEnabled(True)
                return
            self.accept()
            self.w.notify(tr("项目已保存 · ") + Path(target).name)

        self.api.post("export", dict(project=self.project["id"], action="download", version=self.version),
                      downloaded, self._idle, raw=True)


def export_project(w):
    existing = getattr(w, "_transfer", None)
    if existing is not None:
        existing.raise_()
        existing.activateWindow()
        return existing
    if not w.s.online:
        w.notify(tr("连接服务器后才能导出项目"))
        return
    if not _current_project(w):
        w.notify(tr("请先选择项目"))
        return
    dialog = w._transfer = _Export(w)
    dialog.open()
    dialog.preview()
    return dialog
