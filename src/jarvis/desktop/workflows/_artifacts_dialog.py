"""Review a build receipt and save a single, explicitly selected file."""
from __future__ import annotations

from html import escape
from pathlib import Path
import time

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QThreadPool, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QHBoxLayout, QListWidget, QListWidgetItem,
    QProgressBar, QSizePolicy, QSplitter, QVBoxLayout,
)
from shiboken6 import isValid

from .._selection import bind_selection, selected_row
from ..chat.attachments import _Click
from ..design import color, icon
from ..i18n import bind, tr
from ..office._delivery_download import ERRORS as FILE_ERRORS
from ..resources.browser_view import size_text
from ..tasks._center_view import Button, Caption, Reader, stamp
from . import _artifacts as data
from ._editor_summary import RECIPES, role_name
from ._flow_panel import combo, control
from ._flow_view import _block, join


def _recipe(build):
    return tr(RECIPES[build.recipe.split("-")[1]][build.recipe])


def _details(build, catalog, item, saved):
    platform = {"macos": "macOS", "windows": "Windows", "linux": "Linux"}[catalog.platform]
    report = item.kind == "report"
    size = size_text(item.size)
    if item.size >= 1024:
        size += f"  ({item.size:,} B)"
    html = [
        _block(item.name, heading=True),
        _block(join(tr(data.KINDS[item.kind]), size, tr("执行平台") + "  " + platform, catalog.arch)),
        _block("SHA-256  " + item.sha256, "sideText"),
    ]
    if saved:
        html.append(_block(tr("保存位置") + "  " + saved, "ok"))
    if not report:
        html.append(_block(tr("SHA-256 只校验文件内容。请在运行或加载前核对来源和签名。"), "permission"))
    elif build.recipe.endswith("-test"):
        html.append(_block(tr("此报告仅记录本次源码测试结果，不能证明其他构建生成的文件已通过测试。"), "permission"))
    else:
        html.append(_block(tr("此报告记录 Python 源码编译检查的结果，不包含应用程序。"), "sideText"))
    checks = ("通过的测试" if build.recipe.endswith("-test") else
              "构建目标" if build.recipe == "cmake-build" else "已核验的字节码文件")
    html.extend((
        _block(join(build.name, build.step), heading=True),
        _block(join(_recipe(build), role_name(build.role), tr(checks) + f"  {build.checks:,}")),
        _block(join(tr("生成时间") + "  " + stamp(catalog.created),
                    tr("过期时间") + "  " + stamp(catalog.expires)), "sideText"),
    ))
    if build.commit:
        html.append(_block(join(tr("已核对的 GitHub 提交"), build.commit), "sideText"))
    elif build.github:
        html.append(_block(tr("仅使用运行设备上已批准的本地源码，不核对触发提交。"), "permission"))
    html.extend((
        _block(tr("源码 SHA-256") + "  " + catalog.source, "sideText"),
        _block(tr("工具链 SHA-256") + "  " + catalog.tools, "sideText"),
        _block(tr("运行编号") + "  " + build.run, "muted"),
    ))
    return "".join(html)


class Artifacts(QDialog):
    written = Signal(object, str)

    def __init__(self, owner, builds, link):
        super().__init__(owner)
        self.owner, self.builds, self.target = owner, builds, owner._target()
        self.closed = False
        self.catalog = self.download = self.picker = self._pending = None
        self.message = self.saved = ""
        self.tone = "sideText"
        self.setObjectName("workflowArtifacts")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowFlag(Qt.WindowMaximizeButtonHint)
        bind(self, "windowTitle", "产物与报告")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 14)
        layout.setSpacing(9)
        header = QHBoxLayout()
        self.steps = combo("选择构建或测试步骤")
        for build in builds:
            self.steps.addItem("", build.link)
        self.steps.setCurrentIndex(next((i for i, b in enumerate(builds) if b.link == link), 0))
        self.steps.currentTextChanged.connect(
            lambda label: self.steps.setToolTip("<qt>" + escape(label) + "</qt>"))
        self.steps.currentIndexChanged.connect(self.load)
        header.addWidget(self.steps, 1)
        self.reload = control("refresh", "刷新产物清单", self.load)
        header.addWidget(self.reload)
        layout.addLayout(header)

        self.split = QSplitter(Qt.Vertical)
        self.split.setChildrenCollapsible(False)
        self.files = QListWidget()
        self.files.setUniformItemSizes(True)
        self.files.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.files.setTextElideMode(Qt.ElideMiddle)
        self.files.setSelectionMode(QAbstractItemView.SingleSelection)
        self.files.setMinimumHeight(45)
        self.files.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        bind(self.files, "accessibleName", "产物与报告")
        bind_selection(self.files, self._selected)
        self.details = Reader("产物详情与校验值")
        self.details.setMinimumHeight(85)
        self.split.addWidget(self.files)
        self.split.addWidget(self.details)
        self.split.setSizes([120, 330])
        layout.addWidget(self.split, 1)
        self.volume = Caption()
        self.volume.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.volume)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(8)
        bind(self.progress, "accessibleName", "下载进度")
        layout.addWidget(self.progress)

        actions = QHBoxLayout()
        actions.addStretch()
        self.close_button = Button("关闭", "x")
        self.close_button.clicked.connect(self.reject)
        self.cancel = Button("取消下载", "stop")
        _Click(self.cancel, lambda: self.download, self._cancel)
        self.save = Button("下载到本机", "download", "bg")
        self.save.setProperty("primary", True)
        _Click(self.save, self._selection, self._choose)
        for button in (self.close_button, self.cancel, self.save):
            actions.addWidget(button)
        layout.addLayout(actions)
        self.written.connect(self._written, Qt.QueuedConnection)
        self.finished.connect(self._close)
        self.clock = QTimer(self, interval=1000)
        self.clock.timeout.connect(self.check)
        self.clock.start()
        self.refresh_language()
        available = self.screen().availableGeometry().size() - QSize(36, 64)
        self.resize(QSize(620, 600).boundedTo(available))

    @property
    def build(self):
        return self.builds[self.steps.currentIndex()]

    def _selection(self):
        row = selected_row(self.files)
        if self.catalog and 0 <= row < len(self.catalog.items):
            return self.catalog.items[row]

    def refresh_language(self):
        with QSignalBlocker(self.steps):
            for index, build in enumerate(self.builds):
                label = join(build.name, _recipe(build), role_name(build.role), build.step)
                self.steps.setItemText(index, label)
                self.steps.setItemData(index, "<qt>" + escape(label) + "</qt>", Qt.ToolTipRole)
            self.steps.setToolTip("<qt>" + escape(self.steps.currentText()) + "</qt>")
        if self.catalog:
            for index, item in enumerate(self.catalog.items):
                row = self.files.item(index)
                label = join(item.name, tr(data.KINDS[item.kind]), size_text(item.size))
                row.setText(label)
                row.setData(Qt.AccessibleTextRole, label)
                row.setToolTip("<qt>" + escape(label) + "</qt>")
        self.refresh_theme()

    def refresh_theme(self):
        self.progress.setStyleSheet(
            "QProgressBar {border:none; border-radius:4px; background:" + color("soft") + "}"
            "QProgressBar::chunk {border-radius:4px; background:" + color("accent") + "}")
        self._render()

    def _render(self):
        item = self._selection()
        busy = bool(self.download or self.picker or self._pending)
        self.steps.setEnabled(not busy)
        self.reload.setEnabled(not busy)
        self.files.setVisible(bool(self.catalog and len(self.catalog.items) > 1))
        self.files.setEnabled(not busy)
        self.save.setEnabled(bool(item and not busy))
        self.save.setVisible(not self.download)
        self.close_button.setVisible(not self.download)
        self.cancel.setVisible(bool(self.download))
        self.volume.setVisible(bool(self.download))
        self.progress.setVisible(bool(self.download))
        message = tr(self.message)
        text = _block(message, self.tone, heading=True)
        if item:
            text += _details(self.build, self.catalog, item, self.saved)
        else:
            text += _block(join(self.build.name, self.build.step), heading=True)
            text += _block(join(_recipe(self.build), role_name(self.build.role)), "sideText")
            text += _block(tr("运行编号") + "  " + self.build.run, "muted")
        key = (item.id if item else self.build.link, self.message)
        self.details.show_text(key, text, formatted=True)
        self.details.setAccessibleDescription(message)
        if self.download:
            size = self.download.item.size
            done = self.download.offset
            self.progress.setRange(0, size)
            self.progress.setValue(done)
            volume = f"{100 * done // size}%  ·  {size_text(done)} / {size_text(size)}"
            self.progress.setAccessibleDescription(volume)
            self.volume.setText(volume)

    def _say(self, text, tone="sideText"):
        self.message, self.tone = text, tone
        self._render()

    def _selected(self):
        if self.download or self.picker:
            return self._cancel()
        self.saved = ""
        self._say("")

    def _clear(self):
        self.catalog, self.saved = None, ""
        with QSignalBlocker(self.files):
            self.files.clear()

    def _stop(self):
        self._pending = None
        if self.picker:
            picker, self.picker = self.picker, None
            picker.reject()
        if self.download:
            self.download.cancel()
            self.download = None

    def _close(self):
        self.closed = True
        self.clock.stop()
        self._stop()

    def shutdown(self):
        if not self.closed:
            self.reject()

    def check(self):
        if not isValid(self) or self.closed:
            return False
        if (not isValid(self.owner) or self.owner._outputs is not self
                or self.target != self.owner._target() or self.builds != self.owner._builds()):
            self.shutdown()
            return False
        if self.catalog:
            now = time.time()
            if now >= self.catalog.expires or self.catalog.created > now + 300:
                self._fail("expired" if now >= self.catalog.expires else "changed")
                return False
        return True

    def _fail(self, code, *, local=False):
        self._stop()
        if not local:
            self._clear()
        self._say(data.ERRORS[code], "error")
        (self.save if local else self.reload).setFocus()

    def _cancel(self):
        self._stop()
        self._say("已取消")
        self.save.setFocus()

    def _request(self, body, apply):
        if not self.check():
            return
        ticket = self._pending = object()

        def finish(reply=None, error=None):
            if not isValid(self) or self._pending is not ticket or not self.check():
                return
            self._pending = None
            if error is not None:
                return self._fail("denied" if getattr(error, "status", 0) == 403 else "connection")
            code = data.failure(reply)
            if code:
                return self._fail(code)
            apply(reply)

        self._render()
        self.owner.s.api.post("workflows", body, finish, lambda e: finish(error=e))

    def load(self):
        if not self.check():
            return
        self._stop()
        self._clear()
        self.steps.setToolTip("<qt>" + escape(self.steps.currentText()) + "</qt>")
        self._say("正在核对产物清单…")
        self._request(self.build.request(), self._loaded)

    def _loaded(self, reply):
        try:
            self.catalog = data.manifest(self.build, reply)
        except ValueError:
            return self._fail("invalid")
        if not self.check():
            return
        with QSignalBlocker(self.files):
            for item in self.catalog.items:
                glyph = "file" if item.kind == "report" else "code"
                self.files.addItem(QListWidgetItem(icon(glyph, 16, "sideText"), ""))
            self.files.setCurrentRow(0)
        self.message = ""
        self.refresh_language()
        (self.files if self.files.isVisible() else self.details).setFocus()

    def _choose(self):
        item = self._selection()
        if not self.check() or not item or self.picker or self.download or self._pending:
            return
        picker = self.picker = QFileDialog(self, tr("下载到本机"))
        picker.setAcceptMode(QFileDialog.AcceptSave)
        picker.setFileMode(QFileDialog.AnyFile)
        picker.setOption(QFileDialog.DontConfirmOverwrite)
        picker.setOption(QFileDialog.DontResolveSymlinks)
        picker.setDefaultSuffix(Path(item.name).suffix[1:])
        picker.selectFile(item.name)
        picker.setAttribute(Qt.WA_DeleteOnClose)

        def chosen(code):
            if not isValid(self) or self.picker is not picker or not self.check():
                return
            self.picker = None
            paths = picker.selectedFiles()
            if code == QDialog.Accepted and len(paths) == 1 and item is self._selection():
                self._start(item, paths[0])
            else:
                self._render()

        picker.finished.connect(chosen)
        self._render()
        picker.open()

    def _start(self, item, path):
        if not self.check() or self.download or item is not self._selection():
            return
        self.saved = ""
        try:
            self.download = data.Download(item, path, self.catalog.expires)
        except FileExistsError:
            return self._fail("exists", local=True)
        except FILE_ERRORS as exc:
            return self._fail("extension" if str(exc) == "extension" else "save", local=True)
        self.destroyed.connect(self.download.cancel)
        self._say("正在下载并校验…")
        self.cancel.setFocus()
        self._next()

    def _next(self):
        transfer = self.download
        offset = transfer.offset

        def received(reply):
            def write():
                try:
                    code = transfer.append(offset, reply)
                except FILE_ERRORS:
                    code = "save"
                if not transfer.stop.is_set() and isValid(self):
                    try:
                        self.written.emit(transfer, code)
                    except RuntimeError:
                        pass

            QThreadPool.globalInstance().start(write)

        self._request(self.build.request("artifact_read", id=transfer.item.id, offset=offset, confirm=True), received)

    def _written(self, transfer, code):
        if transfer is not self.download or not self.check():
            return
        if code:
            return self._fail(code, local=code == "save")
        if transfer.offset < transfer.item.size:
            return self._next()
        self._say("正在复核清单和授权…")
        self._request(self.build.request(), self._publish)

    def _publish(self, reply):
        try:
            if data.manifest(self.build, reply) != self.catalog:
                return self._fail("changed")
        except ValueError:
            return self._fail("invalid")
        if not self.check() or not self.download or self.download.item is not self._selection():
            return
        try:
            self.download.commit()
        except FileExistsError:
            return self._fail("exists", local=True)
        except FILE_ERRORS as exc:
            code = "uncertain" if getattr(exc, "code", "") == "uncertain" else "save"
            return self._fail(code, local=True)
        self.saved = str(self.download.path)
        self.download = None
        self._say("已保存，文件大小和 SHA-256 校验通过。", "ok")
        self.close_button.setFocus()
