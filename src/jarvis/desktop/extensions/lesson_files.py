"""Foreground file demonstrations and named, device-local batch replays."""
from __future__ import annotations

from html import escape
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Thread

from PySide6.QtCore import QEvent, QObject, QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (
    QBoxLayout, QDialog, QFileDialog, QHBoxLayout, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ..chat.attachments import _Click
from ..design import confirm_action, icon
from ..i18n import bind, tr
from ..tasks._center_view import Button, Caption, Reader
from ..workflows._editor_fields import check_line, label
from ..workflows._flow_panel import control
from . import lesson_docx, lesson_model, teaching
from . import _lesson_progress as recovery
from . import lesson_files_engine as files
from .lesson_editor import choices, field, menu
from .lesson_files_command import command, family, usage
from .lesson_model import name_of
from .lesson_store import Library, MAX_ITEMS, identity
from .lesson_view import review
from .teaching_common import CANCELLED, TeachingError


_STORAGE = "未能保存示范。请检查磁盘空间和权限，或刷新后核对其他窗口的更改。"
_GUIDE = "示范时导入一个文件，调整选项并导出。核对成功后可保存为方法，换一批文件再用。只保存名称和选项。"
_SAFE = "另选导出文件夹，只创建新副本。执行前核对原件的 SHA-256，导出后回读校验。停止后可重试未完成项。"
_UNDO = "将本批未改动的副本移到导出目录内的 Jarvis Undo 文件夹。原件不动，副本可取回。任一文件已变化时停止。"
_LIMIT = "本次连接仅保留最近一批的撤销记录。"
_RETRY = "只重试未完成的文件。已完成的副本会重新校验，文件顺序和参数不变。"
_DOCS = "将应用示范的最终样式用于 TXT 或 MD 纯文本。按文件名排序，每份另存为独立 DOCX。"
_APPLIED = "已撤销导出，副本保留在下方目录。"
_MULTI = "多选文件"
_KEEP = "在本机保留本批进度，最多 7 天"
_LOCAL = "仅保留校验摘要、时间和数量。恢复时需重新选择相同示范、选项、文件和导出目录。完成后自动清除。"
_RESTORE = "恢复导出"
_PENDING = "上次导出已校验 {} / {} 个文件。选好原示范、选项、文件和导出目录后，可恢复导出。"
_CLEAR = "清除本机进度"
_CLEAR_NOTE = "清除后无法跨会话恢复这批导出。不会删除或移动文件。"
_KEPT = "恢复前已完成的副本不参与本次撤销。"
_RESUMING = "已核对原件和导出结果。确认后仅导出剩余文件，再次校验失败时停止。"
_STAGES = {"inspect": "检查文件", "export": "正在导出", "verify": "正在校验", "verified": "已校验",
           "recheck": "正在复核文件", "undo": "正在撤销导出", "withdrawn": "正在撤销导出"}


class _Work:
    """Pass no UI objects to the thread, and no OS exception details back."""
    def __init__(self):
        self.cancel = Event()
        self.events = SimpleQueue()

    def start(self, operation, *args):
        def progress(row, total, stage):
            self.events.put((stage, row, total))

        def execute():
            result, error = None, ""
            try:
                result = operation(*args, self.cancel, progress)
            except TeachingError as exc:
                error = exc.key
            except FileExistsError:
                error = files._EXISTING
            except Exception:
                error = files._FAILED
            self.events.put(("end", result, error))

        Thread(target=execute, name="JarvisFileLesson", daemon=True).start()


def _row(layout, *widgets):
    line = QHBoxLayout()
    line.setSpacing(6)
    for item in widgets:
        widget, stretch = item if isinstance(item, tuple) else (item, 0)
        line.addWidget(widget, stretch)
    layout.addLayout(line)
    return line


class _Form(QWidget):
    """Include the reader's minimum height when guides wrap in a scroll area."""

    def heightForWidth(self, width):
        form = self.layout()
        return form.minimumHeightForWidth(width) if form else super().heightForWidth(width)


class _Path(Caption):
    """Keep both the drive and the file name visible on narrow displays."""

    def show_path(self, text):
        self.setAccessibleDescription(text)
        self.setVisible(bool(text))
        self._fit()

    def _fit(self):
        text = self.accessibleDescription()
        self.setText(self.fontMetrics().elidedText(text, Qt.ElideMiddle, self.contentsRect().width()))
        self.setToolTip("<qt>" + escape(text) + "</qt>" if text else "")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()


def _primary(button, glyph, active):
    if button.property("primary") == active:
        return
    button.setProperty("primary", active)
    button.setIcon(icon(glyph, 16, "bg" if active else "fg"))
    button.style().unpolish(button)
    button.style().polish(button)
    button.updateGeometry()
    button.update()


def _styles(styles):
    return "   ".join(tr(teaching._STYLES[key]) + " · " + tr("已启用" if value == "on" else "已停用")
                      for key, value in styles)


def _mapping(plan, done=0, failed=0):
    lines = []
    for i, row in enumerate(plan.rows, 1):
        state = ("! " + str(i)) if i == failed else "✓" if i <= done else str(i) + "."
        size = f"{row.size:,} B"
        if plan.values[0] in files.MOVIE and row.size != row.stamp[2]:
            size = f"{row.stamp[2]:,} B → " + size
        if row.angles:
            size += f"   ·   {row.angles[0]}° → {row.angles[1]}°"
        lines.append(f"{state}   {row.source.name}   →   {row.target.name}   ·   " + size)
        if row.styles:
            lines.append("     " + _styles(row.styles))
    return "\n".join(lines)


class FileLessonPanel(QWidget):
    """Only this form's explicit import, options and export choices become steps."""
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.w, self.s = window, window.s
        self.closed = self.modal = False
        self.store = self.checkpoint = None
        self.progress_error = ""
        self.owner = self.library = self.job = self.plan = None
        self.documents = self.attempt = self.last = self.undoing = None
        self.archive = ""
        self.items = []
        self.serial = self.done = 0
        self.mode = self.ext = self.source = self.destination = self.base = ""
        self.batch = self.verified = False
        self.message = self.stage = ""
        self.row = self.total = 0
        self.timer = QTimer(self, interval=50)
        self.timer.timeout.connect(self._poll)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 5, 2, 4)
        layout.setSpacing(7)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.body = _Form()
        self.scroll.setWidget(self.body)
        layout.addWidget(self.scroll, 1)
        form = QVBoxLayout(self.body)
        form.setContentsMargins(6, 3, 8, 6)
        form.setSpacing(8)

        self.new = Button("开始示范", "plus")
        self.saved = menu("已保存的示范")
        self.saved.currentIndexChanged.connect(self._choose)
        self.remove = control("trash", "删除示范")
        self.reload = control("refresh", "刷新")
        self.heading = label(heading=True)
        self.heading.setStyleSheet("font-size:17px; font-weight:600")
        _row(form, (self.heading, 1), self.reload)
        self.guide = label(muted=True)
        form.addWidget(self.guide)
        _row(form, self.new, (self.saved, 1), self.remove).setAlignment(self.new, Qt.AlignLeading)
        self.command = field("输入示范名称或“上次教你的方法”", 512)
        self.command.setClearButtonEnabled(True)
        self.invoke = Button("调用示范", "search")
        _row(form, (self.command, 1), self.invoke)
        self.progress_note = label(muted=True, wrap_long=True)
        self.discard = control("trash", _CLEAR)
        _row(form, (self.progress_note, 1), self.discard)
        self.source_title = label(heading=True)
        form.addSpacing(4)
        form.addWidget(self.source_title)
        self.single = Button("导入文件", "file")
        self.source_title.setBuddy(self.single)
        self.inputs = Button("选择文件夹", "folder")
        self.multiple = Button(_MULTI, "files")
        self.filetype = menu("来源文件")
        self.filetype.currentIndexChanged.connect(self._change_type)
        self.source_view = _Path()
        bind(self.source_view, "accessibleName", "来源文件")
        # Respect the native suffix width even with a trailing stretch in RTL.
        self.filetype.setMinimumContentsLength(5)
        self.filetype.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        _row(form, self.single, self.multiple, self.inputs, self.filetype).addStretch()
        form.addWidget(self.source_view)
        self.format = label(muted=True)
        bind(self.format, "text", files._FORMAT)
        form.addWidget(self.format)
        self.options = QWidget()
        self.option_line = QHBoxLayout(self.options)
        self.option_line.setContentsMargins(0, 0, 0, 0)
        self.option_line.setSpacing(8)
        self.first, self.second = menu("处理方式"), menu("处理选项")
        self.naming = menu("导出命名")
        self.menus = self.first, self.second, self.naming
        self.captions = []
        for widget, title in zip(self.menus, ("处理方式", "处理选项", "导出命名")):
            group = QVBoxLayout()
            group.setSpacing(4)
            caption = label(heading=True)
            bind(caption, "text", title)
            caption.setBuddy(widget)
            self.captions.append(caption)
            group.addWidget(caption)
            group.addWidget(widget)
            self.option_line.addLayout(group, 1)
            widget.currentIndexChanged.connect(self._edit)
        form.addWidget(self.options)
        self.scroll.viewport().installEventFilter(self)
        self.hint = label(muted=True)
        form.addWidget(self.hint)
        self.output = Button("导出文件夹", "folderOpen")
        self.target_view = _Path()
        bind(self.target_view, "accessibleName", "导出文件夹")
        form.addWidget(self.output)
        form.addWidget(self.target_view)
        self.keep_row, self.retain = check_line(_KEEP)
        self.retain.setStyleSheet(
            "QCheckBox::indicator:unchecked { width: 13px; height: 13px; border-radius: 3px;"
            " border: 1px solid palette(dark); }"
            "QCheckBox::indicator:unchecked:focus { border-color: palette(window-text); }")
        bind(self.retain, "accessibleDescription", _LOCAL)
        bind(self.keep_row, "toolTip", _LOCAL)
        self.retain.toggled.connect(self._retain_changed)
        form.addWidget(self.keep_row)
        self.resume = Button(_RESTORE, "retry")
        form.addWidget(self.resume)
        self.name = field("示范名称", 48)
        self.save = Button("保存到本机", "save")
        _row(form, (self.name, 1), self.save)
        self.result_title = label(heading=True)
        form.addSpacing(4)
        self.retry = Button("重试未完成项", "retry")
        self.undo = Button("撤销上次导出", "restore")
        self.proof = Button("查看校验记录", "check")
        _row(form, (self.result_title, 1), self.proof, self.retry, self.undo)
        self.results = Reader("运行结果")
        self.result_title.setBuddy(self.results)
        form.addWidget(self.results, 1)

        self.status = label()
        self.status.setObjectName("notice")
        self.stop = Button("取消", "stop", "error")
        self.stop.clicked.connect(self._stop)
        self.execute = Button("预览并导出", "export")
        _row(layout, (self.status, 1), self.stop, self.execute)
        for button, callback in (
            (self.new, self._new), (self.remove, self._delete), (self.reload, self.refresh),
            (self.invoke, self._invoke), (self.save, self._save), (self.execute, self._prepare),
            (self.inputs, lambda: self._pick("folder")), (self.single, lambda: self._pick("file")),
            (self.output, lambda: self._pick("output")), (self.multiple, lambda: self._pick("files")),
            (self.retry, self._retry), (self.undo, self._undo), (self.proof, self._proof),
            (self.discard, self._clear_progress), (self.resume, lambda: self._prepare(resume=True)),
        ):
            _Click(button, self._target, callback)
        self.command.returnPressed.connect(self._invoke)
        self._connection = self.s.changed.connect(self._changed)
        self.refresh()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Resize and obj is self.scroll.viewport():
            self._layout_options()
        return super().eventFilter(obj, event)

    def _layout_options(self):
        # Fit all translated values, not just the current selection. A change
        # of value must not move the other controls under the pointer.
        margins = self.body.layout().contentsMargins()
        width = self.scroll.viewport().width() - margins.left() - margins.right() - 2 * self.option_line.spacing()
        largest = 0
        for menu_widget, caption in zip(self.menus, self.captions):
            metrics = menu_widget.fontMetrics()
            text = max((metrics.horizontalAdvance(menu_widget.itemText(i))
                        for i in range(menu_widget.count())), default=0)
            largest = max(largest, text + 48, caption.fontMetrics().horizontalAdvance(caption.text()))
        self.option_line.setDirection(QBoxLayout.TopToBottom if width < 3 * largest else QBoxLayout.LeftToRight)

    def _focus(self, control):
        if self.isVisible() and control.isEnabled() and control.isVisible():
            control.setFocus(Qt.OtherFocusReason)
            if self.body.isAncestorOf(control):
                self.body.layout().activate()
                bar = self.scroll.verticalScrollBar()
                if control is self.first:
                    bar.setValue(self.source_title.y())
                elif control is self.name and self.verified:
                    bar.setValue(bar.maximum())
                elif control.parent() is self.body and control.geometry().bottom() < self.scroll.viewport().height():
                    bar.setValue(0)
                self.scroll.ensureWidgetVisible(control, 8, 20)

    def _identity(self):
        if not self.closed and self.w.s is self.s:
            scope = identity(self.w)
            if scope:
                return self.s.api, scope, self.s.connection_epoch

    def _target(self):
        if (self.isVisible() and not self.window().isMinimized() and self.owner and self.owner == self._identity()
                and not self.job and not self.modal):
            return self.owner, self.serial, self.saved.currentIndex(), self.name.text(), self.command.text()

    def _dialog(self, callback):
        target = self._target()
        if not target:
            return
        self.modal = True
        try:
            result = callback()
        finally:
            self.modal = False
        if isValid(self) and target == self._target():
            return result

    def _retain_changed(self):
        self.serial += 1

    def _reset(self):
        self.retain.setChecked(False)
        self.documents = None
        self.mode = self.ext = self.source = self.destination = self.base = ""
        self.batch = False
        # clear() alone leaves the previous enrollment's values available to Undo.
        self.name.setText("")
        self.command.setText("")
        self._options()
        self._invalidate()

    def _invalidate(self):
        self.serial += 1
        self.message = self.stage = ""
        self.row = self.total = self.done = 0
        self.verified = False
        self.plan = self.attempt = None
        self.archive = ""
        self.results.show_text("", "")

    def _cancel(self):
        self.serial += 1
        if self.job:
            self.job.cancel.set()
        if self.modal:
            for dialog in self.findChildren(QDialog):
                if isValid(dialog) and dialog.isVisible():
                    dialog.reject()

    def _forget(self):
        self._cancel()
        self.timer.stop()
        self.job = self.library = self.owner = self.last = self.undoing = None
        self.store = self.checkpoint = None
        self.progress_error = ""
        self.items = []
        self._reset()
        self._list(-1)

    def _changed(self):
        if not self.closed and self._identity() != self.owner:
            self._forget()
            self.refresh()

    def refresh(self):
        if self.closed or self.job:
            return
        if self.owner != self._identity():
            self.last = None
        self._reset()
        self.items = []
        self.owner = self._identity()
        self.library = None
        if self.owner:
            try:
                library = Library("files", self.owner[1], files.checked)
                items = library.read()
                if len({name_of(item["name"]) for item in items}) != len(items):
                    raise ValueError
                self.items = items
                self.library = library
            except (OSError, ValueError):
                self.message = "无法读取本机示范，请检查文件和目录权限。"
        self._read_progress()
        self._list(-1)
        self._render()
        if self.reload.hasFocus():
            self._focus(self.saved if self.items else self.new)

    def _read_progress(self):
        self.store = self.checkpoint = None
        self.progress_error = ""
        if self.owner:
            try:
                store = recovery.Store(self.owner[1])
                self.checkpoint = store.current()
                self.store = store
            except (OSError, ValueError, RuntimeError):
                self.progress_error = recovery._UNAVAILABLE
        if not self.store or self.checkpoint:
            self.retain.setChecked(False)

    def _clear_progress(self):
        entry = self.checkpoint
        if not self._target() or not entry or not self.store:
            return
        if not self._dialog(lambda: confirm_action(
                self, tr(_CLEAR), tr("已校验 {} / {} 个文件", len(entry["proofs"]), entry["count"]),
                tr("清除"), detail=tr(_CLEAR_NOTE))):
            return
        try:
            self.store.discard(entry)
        except TeachingError as exc:
            self.message = exc.key
        else:
            self.serial += 1
            self.message = "已清除本机进度"
            for batch in (self.last, self.attempt):
                if batch and batch.journal and batch.journal.before == entry:
                    batch.journal = None
            self.retain.setChecked(False)
        self._read_progress()
        self._render()

    def refresh_language(self):
        self._list(self.saved.currentIndex() - 1)
        self._options(tuple(widget.currentData() for widget in self.menus))
        self._render()

    def refresh_theme(self):
        self.results.viewport().update()

    def showEvent(self, event):
        super().showEvent(event)
        self._changed()
        self._render()
        if not self.mode and not self.items:
            self._focus(self.new)

    def hideEvent(self, event):
        self._cancel()
        self.command.setText("")
        super().hideEvent(event)

    def shutdown(self):
        if not self.closed:
            self.closed = True
            QObject.disconnect(self._connection)
            self._forget()

    def _list(self, index):
        with QSignalBlocker(self.saved):
            self.saved.clear()
            self.saved.addItem(tr("已保存的示范"))
            for item in self.items:
                self.saved.addItem(item["name"])
                self.saved.setItemData(self.saved.count() - 1, item["name"], Qt.ToolTipRole)
            self.saved.setCurrentIndex(index + 1)
            self.saved.setToolTip(self.saved.currentText())

    def _options(self, selected=()):
        types = {suffix: suffix for suffix in family(self.ext)} if self.ext else {}
        choices(self.filetype, types, self.ext)
        if self.documents:
            fields = (*lesson_docx._OPTIONS, ("export", files._NAMING))
        else:
            fields = files.options(self.ext) if self.ext else (("", {}),) * 3
        for i, (widget, (_, values)) in enumerate(zip(self.menus, fields)):
            choices(widget, values, selected[i] if selected else None)

    def _change_type(self):
        suffix = self.filetype.currentData()
        if (self.mode in ("saved", "documents") and self._target()
                and suffix in family(self.ext) and suffix != self.ext):
            self.ext = suffix
            if not self.batch or isinstance(self.source, tuple):
                self.source = ""
                self.batch = False
            self._edit()

    def _actions(self):
        return files.steps(self.ext, *(widget.currentData() for widget in self.menus))

    def _edit(self):
        self.retain.setChecked(False)
        self._invalidate()
        self._render()

    def _new(self):
        self._reset()
        self._list(-1)
        self.mode = "demo"
        self._render()
        self._focus(self.single)

    def _choose(self, index, settings=None):
        if self.job or self.modal or not self.owner:
            return
        self._reset()
        if 1 <= index <= len(self.items):
            item = self.items[index - 1]
            self.mode = "saved"
            self.ext, *values = settings or files.parameters(item["steps"])
            self._options(values)
            self.name.setText(item["name"])
        self._render()

    def use_documents(self, recipe, *, source=""):
        if not self._target() or source and source not in files.TEXT:
            return
        self._reset()
        self._list(-1)
        self.mode = "documents"
        self.documents = recipe
        self.ext = "." + recipe.targets[0].rsplit(".", 1)[1].lower() if recipe.targets else source or ".txt"
        self._options()
        self._render()
        self._focus(self.multiple if len(recipe.styles) > 1 else self.single)

    def _current(self):
        try:
            if self.documents:
                if not self.documents.saved:
                    return True
                current = Library("apps", self.owner[1], lesson_model.checked).read()
                if self.documents.matches(current):
                    return True
            elif self.library and self.library.read() == self.items:
                return True
        except (ValueError, OSError):
            pass
        self.message = "工作流或连接已变化，请重新核对。"
        self._render()
        return False

    def _invoke(self, *, prompt=None):
        if not self._target() or self.documents:
            return
        try:
            index, mode, settings = command(self.items, self.command.text() if prompt is None else prompt)
        except TeachingError as error:
            self.message = error.key
            self._render()
            return
        if self.mode == "demo" and (self.source or self.name.text()):
            if not self._dialog(lambda: confirm_action(
                    self, tr("放弃未保存的更改"), self.name.text() or tr("文件示范"), tr("放弃"),
                    detail=tr("关闭后将无法恢复这份未保存的草稿。"))):
                return
        if not self._current():
            return
        self._list(index)
        self._choose(index + 1, settings)
        self._focus({"file": self.single, "files": self.multiple}.get(mode, self.inputs))
        # Always obtain both bindings from fresh user selections. The normal
        # read-only plan and its confirmation remain the sole path to export.
        if mode and self._pick(mode) and self._pick("output"):
            # Leave the bridged request on the explicit progress choice. A
            # pending local receipt must never be selected by a chat command.
            if self._can_keep() and (prompt is not None or self.checkpoint):
                return
            self._prepare()

    def _select(self, kind):
        title = {"file": "导入文件", "files": _MULTI, "folder": "选择文件夹", "output": "导出文件夹"}[kind]
        dialog = QFileDialog(self, tr(title))
        dialog.setSupportedSchemes(["file"])
        dialog.setOption(QFileDialog.DontResolveSymlinks, True)
        if self.base:
            dialog.setDirectory(self.base)
        if kind in ("file", "files"):
            dialog.setFileMode(QFileDialog.ExistingFiles if kind == "files" else QFileDialog.ExistingFile)
            allowed = (self.ext,) if self.mode != "demo" else files.TYPES
            dialog.setNameFilter(tr("导入文件") + " (" + " ".join("*" + ext for ext in allowed) + ")")
        else:
            dialog.setFileMode(QFileDialog.Directory)
            dialog.setOption(QFileDialog.ShowDirsOnly, True)
        accepted = dialog.exec() == QDialog.Accepted
        if not isValid(dialog):
            return
        selected = dialog.selectedFiles() if accepted else []
        dialog.deleteLater()
        if kind == "files":
            return tuple(selected)
        if len(selected) == 1:
            return selected[0]

    def _pick(self, kind):
        selected = self._dialog(lambda: self._select(kind))
        if not selected:
            return
        self.retain.setChecked(False)
        self._invalidate()
        if kind == "output":
            self.destination = selected
        elif kind == "folder":
            self.base = selected
            self.batch = self.mode in ("saved", "documents")
            self.source = selected if self.batch else ""
        elif kind == "files":
            if (self.mode not in ("saved", "documents") or not isinstance(selected, tuple)
                    or not 1 <= len(selected) <= files.MAX_FILES):
                self.source = ""
                self.message = files._COUNT
                self._render()
                return
            self.source, self.base = selected, str(Path(selected[0]).parent)
            self.batch = True
        else:
            ext = Path(selected).suffix.lower()
            if ext not in files.TYPES or self.mode != "demo" and ext != self.ext:
                self.source = ""
                self.message = files._FORMAT
                self._render()
                return
            self.source, self.base = selected, str(Path(selected).parent)
            self.batch = False
            if ext != self.ext:
                self.ext = ext
                self._options()
        self._render()
        if kind == "output":
            if self.resume.isVisible() and self.resume.isEnabled():
                self._focus(self.resume)
            elif self.keep_row.isVisible():
                self._focus(self.retain)
            else:
                self._focus(self.execute if self.source else self.single)
        else:
            self._focus(self.first if self.source else self.single)
        return bool(self._target())

    def _can_keep(self):
        return bool(self.store and self.batch and self.source and self.destination
                    and (self.mode == "saved" or self.documents and self.documents.saved))

    def _prepare(self, *, resume=False):
        if not (self.source and self.destination and self.ext and self._target()):
            return
        if resume and not (self._can_keep() and self.checkpoint):
            return
        if not resume and self.attempt and self.attempt.done and self.attempt.retryable:
            return self._retry()
        if self.mode != "demo" and not self._current():
            return
        self._invalidate()
        if self.documents:
            operation = files.prepare_documents
            args = (self.documents, self.ext, self.second.currentData(), self.naming.currentData())
        else:
            operation, args = files.prepare, (self._actions(),)
        args += (self.source, self.destination, self.batch)
        if resume or self._can_keep() and self.retain.isChecked() and not self.checkpoint:
            if self.documents:
                method = ("apps", self.documents.app, self.documents.name, self.documents.steps)
            else:
                index = self.saved.currentIndex() - 1
                if not 0 <= index < len(self.items):
                    return
                method = ("files", self.items[index])
            self._start(recovery.prepare, self.store, self.checkpoint if resume else None, method, operation, args)
        else:
            self._start(operation, *args)

    def _start(self, operation, *args):
        self.job = _Work()
        self.stage = "inspect" if operation in (files.prepare, files.prepare_documents, recovery.prepare) else "recheck"
        self.row = 0
        self.timer.start()
        self._render()
        try:
            self.job.start(operation, *args)
        except RuntimeError:
            self._finish(None, "无法启动任务，请稍后重试")

    def _poll(self):
        if not self.job:
            return
        if self.owner != self._identity():
            self._changed()
            return
        if not self.isVisible() or self.window().isMinimized():
            self.job.cancel.set()
        try:
            while True:
                stage, row, total = self.job.events.get_nowait()
                if stage == "end":
                    self._finish(row, total)
                    return
                self.stage, self.row, self.total = stage, row, total
                if stage == "verified":
                    self.done = row
        except Empty:
            self._progress()

    def _finish(self, plan, error):
        cancelled = self.job.cancel.is_set()
        self.timer.stop()
        self.job = None
        self.stage = ""
        if self.undoing:
            batch, self.undoing = self.undoing, None
            if batch.archive:
                self.archive = str(batch.archive)
            if not batch.undoable:
                self.last = None
            self.message = error or _APPLIED
        elif self.attempt:
            self.done = self.attempt.done
            if self.attempt.undoable:
                self.last = self.attempt
            self.message = error
            self.verified = not error and self.done == len(self.plan.rows)
        elif error:
            self.message = error
        elif plan:
            if cancelled or not self._target():
                self.message = CANCELLED
            else:
                preview = plan if isinstance(plan, files.Batch) else files.Batch(plan)
                self.plan, self.done = preview.plan, preview.done
                self._render()
                if self._dialog(lambda: self._confirm(preview)):
                    if self.mode != "demo" and not self._current():
                        return
                    self.attempt = preview
                    self.retain.setChecked(False)
                    return self._start(self.attempt.run)
                if not isValid(self) or self.plan is not preview.plan:
                    return
                self.message = CANCELLED
        self._read_progress()
        self._render()
        if self.verified:
            self._focus(self.name if self.library and not self.documents else self.results)
        elif self.retry.isVisible():
            self._focus(self.retry)
        elif self.message in (files._EXISTING, files._SEPARATE):
            self._focus(self.output)
        elif self.archive:
            self._focus(self.results)

    def _retry(self):
        if not self._target() or not self.attempt or not self.attempt.retryable:
            return
        if self._dialog(self._confirm) and (self.mode == "demo" or self._current()):
            self.message = ""
            self._start(self.attempt.run)

    def _proof(self):
        batch = self.last
        if not self._target() or not batch or not batch.done:
            return
        details = [tr("已校验 {} / {} 个文件", batch.done, len(batch.plan.rows)), tr(_LIMIT)]
        ext, *options = batch.plan.values
        if ext in files.MOVIE:
            details.append("  ·  ".join(tr(choices[value]) for (_, choices), value in zip(files.options(ext), options)))
        if batch.restored:
            details.append(tr(_KEPT))
        for i, (row, receipt) in enumerate(zip(batch.plan.rows, batch.receipts), 1):
            details.extend(("", f"{i}.   {row.source}", "SHA-256   " + row.source_digest.hex(),
                            "   →   " + str(row.target), "SHA-256   " + receipt.digest.hex()))
            if row.styles:
                details.append(_styles(row.styles))
            if row.angles:
                details.append(f"{row.angles[0]}° → {row.angles[1]}°")
        self._dialog(lambda: review(self, "查看校验记录", "\n".join(details)))

    def _undo(self):
        batch = self.last
        if not self._target() or not batch or not batch.undoable:
            return
        details = [tr(_UNDO)]
        if batch.restored:
            details.append(tr(_KEPT))
        if batch.journal and batch.journal.before:
            details.append(tr(_CLEAR))
        details.extend(("", str(batch.plan.rows[0].target.parent), ""))
        details.extend(row.target.name for row in batch.plan.rows[batch.restored:batch.done])
        if batch.archive:
            details.extend(("", str(batch.archive)))
        if self._dialog(lambda: review(self, "撤销上次导出", "\n".join(details), run=True)):
            self._invalidate()
            self.undoing = batch
            self._start(batch.undo)

    def _source_text(self):
        if isinstance(self.source, tuple):
            return self.base + "   ·   " + tr("{} 个文件", len(self.source))
        return self.source or self.base

    def _confirm(self, preview=None):
        batch = preview or self.attempt
        resumed = bool(preview and preview.journal and preview.journal.before)
        if self.documents:
            method = self.documents.name or tr(teaching.APPS[self.documents.app])
        else:
            method = self.saved.currentText() if self.mode == "saved" else self.name.text() or tr("文件示范")
        details = [method + "  ·  " + self.ext, "", tr("来源文件"), self._source_text(),
                   tr("导出文件夹"), self.destination, "",
                   "  ·  ".join(widget.currentText() for widget in self.menus), self.hint.text(),
                   tr(_RESUMING if resumed else _RETRY if self.attempt else _SAFE), tr(_LIMIT)]
        if batch and batch.journal:
            details.extend((tr(_KEEP), tr(_LOCAL)))
        if batch and batch.restored:
            details.extend((tr(_KEPT), tr("已校验 {} / {} 个文件", batch.done, len(batch.plan.rows))))
        details.extend(("", _mapping(self.plan, self.done)))
        title = _RESTORE if resumed else "重试未完成项" if self.attempt else "预览并导出"
        return review(self, title, "\n".join(details), run=True)

    def _stop(self):
        if self.job:
            self.job.cancel.set()
        elif self._target():
            self._reset()
            self._list(-1)
        self._render()
        if not self.mode:
            self._focus(self.new)

    def _write(self, current):
        try:
            self.library.write(self.items, current)
        except (OSError, ValueError):
            self.message = _STORAGE
            self._render()
            return False
        self.items = current
        return True

    def _save(self):
        if not self._target() or not self.verified or self.documents or not self.library:
            return
        try:
            lesson_model.safe_labels(self.name.text())
            item = files.checked({"name": self.name.text().strip(), "steps": self._actions()})
            rest = [x for x in self.items if name_of(x["name"]) != name_of(item["name"])]
        except TeachingError as exc:
            self.message = exc.key
            return self._render()
        if len(rest) >= MAX_ITEMS:
            self.message = "最多保存 64 个示范。"
            return self._render()
        if len(rest) < len(self.items):
            if self.mode != "saved" or name_of(item["name"]) != name_of(self.saved.currentText()):
                self.message = "已有同名示范，请换个名称。"
                return self._render()
            if not self._dialog(lambda: confirm_action(self, tr("保存更改"), item["name"], tr("保存"))):
                return
        if self._write([item] + rest):
            self._list(0)
            self._choose(1)
            self.message = "已保存"
            self._render()
            self._focus(self.command)

    def _delete(self):
        i = self.saved.currentIndex() - 1
        if not 0 <= i < len(self.items):
            return
        if self._dialog(lambda: confirm_action(self, tr("删除示范"), self.items[i]["name"], tr("删除"))):
            if self._write(self.items[:i] + self.items[i + 1:]):
                self._reset()
                self._list(-1)
                self._render()
                self._focus(self.saved if self.items else self.new)

    def _progress(self):
        text = tr(self.message)
        if not self.owner:
            text = tr("等待服务器连接")
        elif self.job:
            text = tr("正在停止" if self.job.cancel.is_set() else _STAGES[self.stage])
            if self.row:
                text += f"   ·   {self.row} / {self.total}"
        elif self.plan and (self.done or self.row):
            text = "  ·  ".join(filter(None, (text, tr("已校验 {} / {} 个文件", self.done, len(self.plan.rows)))))
        elif text and self.row and not self.archive:
            text += f"   ·   {self.row} / {self.total}"
        elif not text:
            if not self.mode:
                text = tr("文件示范")
            elif not self.source:
                text = tr("来源文件" if self.mode == "saved" else "导入文件")
            elif not self.destination:
                text = tr("导出文件夹")
            else:
                text = tr("预览并导出")
        self.status.setText(text)
        if self.plan:
            failed = self.row if self.message and self.message != CANCELLED and self.attempt and not self.job else 0
            rows = _mapping(self.plan, self.done, failed)
            if self.last and self.last is self.attempt and not self.job:
                rows += "\n\n" + tr(_LIMIT)
            self.results.show_text("run", rows)
        elif self.archive:
            self.results.show_text("undo", self.archive)

    def _render(self):
        active, demo = bool(self.mode), self.mode == "demo"
        saved = self.mode == "saved"
        configured = bool(self.ext)
        docs = bool(self.documents)
        self.retry.setVisible(bool(not self.job and self.attempt and self.attempt.retryable))
        self.undo.setVisible(bool(not self.job and self.last and self.last.undoable))
        self.proof.setVisible(bool(not self.job and self.last and self.last.done))
        self.multiple.setVisible(saved or docs)
        for widget in (self.saved, self.remove, self.command, self.invoke):
            widget.setVisible(bool(self.items) and not docs)
        for widget in (self.inputs, self.single):
            widget.setVisible(active)
        for widget in (self.options, self.output):
            widget.setVisible(configured)
        for widget in (self.name, self.save):
            widget.setVisible(configured and not docs)
        self.format.setVisible(not configured)
        self.new.setVisible(not demo)
        self.body.setEnabled(bool(self.owner and not self.job))
        self.new.setEnabled(not demo)
        self.saved.setEnabled(bool(self.items))
        self.remove.setEnabled(saved)
        self.command.setEnabled(bool(self.items))
        self.invoke.setEnabled(bool(self.items))
        self.inputs.setEnabled(active)
        named = bool(docs and self.documents.targets)
        self.single.setEnabled(active and not (named and len(self.documents.targets) > 1))
        self.filetype.setEnabled(not named)
        self.keep_row.setVisible(bool(self._can_keep() and not self.checkpoint and not self.attempt))
        self.discard.setVisible(bool(self.checkpoint))
        note = tr(self.progress_error)
        if self.checkpoint:
            note = tr(_PENDING, len(self.checkpoint["proofs"]), self.checkpoint["count"])
        self.progress_note.setText(note)
        self.progress_note.setVisible(bool(note))
        self.resume.setVisible(bool(self.checkpoint and self._can_keep()
                                    and not (self.attempt and self.attempt.retryable)))
        self.filetype.setVisible(saved or docs)
        self.output.setEnabled(bool(self.ext))
        self.save.setEnabled(bool(self.verified and self.library))
        self.name.setEnabled(active)
        for widget in self.menus:
            widget.setEnabled(bool(self.ext))
        self.stop.setEnabled(bool((active or self.job) and not (self.job and self.job.cancel.is_set())))
        self.execute.setEnabled(bool(self.owner and self.source and self.destination and self.ext and not self.job))
        self.guide.setText(tr("可导入一个文件，或选择文件夹批量处理其中的 {} 文件。不含子文件夹。", self.ext)
                           if saved else tr(_GUIDE))
        self.heading.setText(tr("示范中" if demo else "已保存的示范" if self.items else "新建示范"))
        if docs:
            if named:
                self.guide.setText(tr("已为 {} 个文件指定 DOCX 样式。请选择对应的文件，文件名和扩展名须完全一致。",
                                      len(self.documents.targets)))
            else:
                self.guide.setText(tr(_DOCS) + " " + tr(lesson_docx._COUNT))
            self.heading.setText("DOCX   ·   " + (self.documents.name or tr(teaching.APPS[self.documents.app])))
        self.heading.setBuddy(self.single if demo or docs else self.saved if self.items else self.new)
        self.result_title.setText(tr("运行结果" if self.plan else "预览并导出"))
        self.results.setMinimumHeight(98 if self.plan or self.items else self.results.fontMetrics().lineSpacing() * 2)
        self.source_title.setText("  ·  ".join(filter(None, (tr("来源文件"), self.ext))))
        self.new.setAccessibleDescription(tr(_GUIDE))
        self.single.setAccessibleDescription(tr(_DOCS if docs else files._FORMAT))
        self._layout_options()
        _primary(self.new, "plus", not active)
        _primary(self.single, "file", demo and not self.source)
        _primary(self.output, "folderOpen", bool(self.source and not self.destination))
        _primary(self.execute, "export", bool(self.source and self.destination and not self.verified))
        _primary(self.save, "save", bool(self.verified and self.library))
        hint = ""
        if docs:
            hint = "每行生成一个段落，保留制表符和空行。Markdown 标记按原文保留。"
        elif self.ext in files.MOVIE:
            if self.first.currentData() == "mute":
                hint = "仅导出视频轨，不重新编码。移除所有音轨、其他轨道和部分附加信息。原件不变。部分播放器会忽略方向标记。"
            else:
                hint = "调整播放索引或显示方向，不重新编码。部分播放器会忽略方向标记。"
        elif self.ext in files.TABLE and self.first.currentData() != "json":
            hint = "导出 CSV 或 TSV 时，疑似公式的单元格会加前导单引号。"
        self.hint.setText(tr(hint))
        self.hint.setVisible(bool(hint))
        self.source_view.show_path(self._source_text())
        self.target_view.show_path(self.destination)
        help_text = usage(self.ext) if self.items else ""
        self.command.setToolTip(help_text)
        self.command.setAccessibleDescription(help_text)
        if named:
            help_text = "\n".join(name + "   →   " + _styles(row)
                                  for name, row in zip(self.documents.targets, self.documents.styles))
        elif docs:
            help_text = "\n".join(f"{i}.   " + _styles(row) for i, row in enumerate(self.documents.styles, 1))
        if not self.plan:
            self.results.show_text("", "\n\n".join(filter(None, (tr(_SAFE), help_text))))
        self._progress()
