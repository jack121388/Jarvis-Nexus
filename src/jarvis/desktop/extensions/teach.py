"""Explicit local demonstrations and replay, scoped to the current desktop enrollment."""
from __future__ import annotations

from copy import deepcopy
from queue import Empty
from time import time

from PySide6.QtCore import QObject, QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (
    QBoxLayout, QDialog, QFrame, QHBoxLayout, QPlainTextEdit, QScrollArea, QSizePolicy, QTabWidget,
    QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ..chat.attachments import _Click
from ..design import confirm_action
from ..i18n import bind, tr
from ..tasks._center_view import Button
from ..workflows._editor_fields import check_line, label
from ..workflows._flow_panel import control
from . import lesson_docx
from . import lesson_model as model
from . import lesson_view as view
from . import teaching
from .lesson_editor import StepEditor, choices, field, menu
from .lesson_files_command import application
from .lesson_run import Job
from .lesson_store import Library, MAX_ITEMS, identity
from .teaching_common import CANCELLED, MAX_SECONDS, TeachingError


_READ_ERROR = "无法读取本机示范，请检查文件和目录权限。"
_WRITE_ERROR = "未能保存示范。请检查磁盘空间和权限，或刷新后核对其他窗口的更改。"
_CONFIRM = "示范最长 {} 秒。识别成功后会替换当前步骤，确认保存前 Jarvis 不会写入示范。"
_CHANGED = "工作流或连接已变化，请重新核对。"


class Page(QWidget):
    def __init__(self, window, parent=None):
        from .lesson_files import FileLessonPanel

        super().__init__(parent)
        self.closed = False
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.ElideRight)
        self.tabs.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        bind(self.tabs, "accessibleName", "教会 Jarvis")
        self.files = FileLessonPanel(window, self)
        self.apps = AppLessons(window, self)
        self.apps.open_documents = self._documents
        self.tabs.addTab(self.files, "")
        self.tabs.addTab(self.apps, "")
        box.addWidget(self.tabs)
        self.refresh_language()

    def _documents(self, recipe, *, source=""):
        panel = self.files
        if panel.job or panel.modal:
            return self.apps._feedback("请先停止进行中的任务")
        if panel.mode == "demo" and (panel.source or panel.name.text()):
            if not self.apps._dialog(confirm_action, tr("放弃未保存的更改"),
                                     panel.name.text() or tr("文件示范"), tr("放弃"),
                                     detail=tr("关闭后将无法恢复这份未保存的草稿。")):
                return
        session = self.apps._session()
        if not session or not self.apps._ready():
            return
        self.tabs.setCurrentWidget(panel)
        if session == panel._identity():
            panel.use_documents(recipe, source=source)

    def refresh_language(self):
        for index, key in enumerate(("文件示范", "应用示范")):
            self.tabs.setTabText(index, tr(key))
            self.tabs.setTabToolTip(index, tr(key))
            self.tabs.widget(index).refresh_language()

    def refresh_theme(self):
        self.files.refresh_theme()
        self.apps.refresh_theme()

    def refresh(self):
        if not self.closed:
            self.tabs.currentWidget().refresh()

    def shutdown(self):
        if not self.closed:
            self.closed = True
            self.apps.shutdown()
            self.files.shutdown()


class AppLessons(QWidget):
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.w, self.s = window, window.s
        self.closed = self._modal = self._dirty = False
        self._context = self._store = self.job = self.indicator = None
        self._items, self._index = [], -1
        self._names = []
        self.open_documents = None
        self._revision = self._run_revision = self._offset = 0
        self._retry_from = None
        self._notice = self._latest = ""
        self._tick = QTimer(self, interval=80)
        self._tick.timeout.connect(self._progress)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 6)
        root.setSpacing(7)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        form = QWidget()
        box = QVBoxLayout(form)
        box.setContentsMargins(1, 1, 7, 8)
        box.setSpacing(8)
        self.scroll.setWidget(form)
        root.addWidget(self.scroll, 1)

        self.library_row = QBoxLayout(QBoxLayout.LeftToRight)
        library, search = QHBoxLayout(), QHBoxLayout()
        self.saved = menu("已保存的示范")
        self.saved.currentIndexChanged.connect(self._switch)
        self.reload = control("refresh", "刷新")
        self.remove = control("trash", "删除示范")
        self.copy = control("copy", "另存为")
        self.phrase = field("输入示范名称或“上次教你的方法”", 512)
        self.phrase.setClearButtonEnabled(True)
        self.phrase.returnPressed.connect(self._invoke)
        self.phrase.textChanged.connect(self._bump)
        self.find = Button("调用示范", "search")
        library.addWidget(self.saved, 4)
        library.addWidget(self.reload)
        library.addWidget(self.copy)
        library.addWidget(self.remove)
        search.addWidget(self.phrase, 1)
        search.addWidget(self.find)
        self.library_row.addLayout(library)
        self.library_row.addLayout(search)
        box.addLayout(self.library_row)

        setup = QHBoxLayout()
        self.name = field("示范名称", 48)
        self.name.textChanged.connect(self._edited)
        self.target = menu("目标应用")
        self.target.currentIndexChanged.connect(self._target_changed)
        self.record = Button("开始示范", "dot", "error")
        setup.addWidget(self.name, 5)
        setup.addWidget(self.target, 4)
        setup.addWidget(self.record)
        box.addLayout(setup)
        guide = QHBoxLayout()
        self.guide = label(muted=True)
        self.extract = Button("提取运行参数", "edit")
        guide.addWidget(self.guide, 1)
        guide.addWidget(self.extract)
        box.addLayout(guide)
        self.auto_row, self.auto_parameters = check_line("录制时把两个数字改为运行参数（推荐）")
        self.auto_parameters.setChecked(True)
        self.auto_parameters.toggled.connect(self._bump)
        box.addWidget(self.auto_row)
        copies = QHBoxLayout()
        self.docx_hint = label(muted=True)
        bind(self.docx_hint, "text", "可用同一组样式处理多个文件，也可逐行指定样式。每份 TXT 或 MD 单独导出。")
        self.docx = Button("按文件导出 DOCX", "export")
        copies.addWidget(self.docx_hint, 1)
        copies.addWidget(self.docx)
        box.addLayout(copies)
        self.editor = StepEditor()
        self.editor.changed.connect(self._edited)
        box.addWidget(self.editor, 1)
        self.batch_label = label(heading=True, wrap_long=True)
        self.batch = QPlainTextEdit()
        self.batch.setAcceptDrops(False)
        self.batch.setTabChangesFocus(True)
        self.batch.setMinimumHeight(75)
        self.batch.setMaximumHeight(120)
        self.batch.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.batch.setUndoRedoEnabled(False)
        self.batch.textChanged.connect(self._params_edited)
        self.batch_label.setBuddy(self.batch)
        bind(self.batch, "accessibleName", "运行参数")
        box.addWidget(self.batch_label)
        self.batch_help = label(muted=True, wrap_long=True)
        box.addWidget(self.batch_help)
        self.file_binding = label(muted=True, wrap_long=True)
        box.addWidget(self.file_binding)
        box.addWidget(self.batch)
        self.notice = label(muted=True)
        root.addWidget(self.notice)
        footer = QHBoxLayout()
        self.history = Button("运行历史", "history")
        self.retry = Button("重试未完成组", "retry")
        self.save = Button("保存到本机", "save")
        self.preview = Button("预览并执行", "play", "bg")
        self.preview.setProperty("primary", True)
        self.cancel = Button("取消", "stop", "error")
        self.cancel.clicked.connect(self._cancel)
        footer.addWidget(self.history)
        footer.addWidget(self.retry)
        footer.addStretch()
        footer.addWidget(self.save)
        footer.addWidget(self.preview)
        footer.addWidget(self.cancel)
        root.addLayout(footer)
        for button, handler in (
            (self.reload, self._reload), (self.remove, self._delete), (self.copy, self._copy),
            (self.find, self._invoke), (self.record, self._record), (self.history, self._history),
            (self.extract, self._extract),
            (self.retry, self._retry),
            (self.save, self._save), (self.preview, self._preview), (self.docx, self._documents),
        ):
            _Click(button, self._intent, handler)
        self._connection = self.s.changed.connect(self._sync)
        self._load(-1)
        self._sync()

    def _bump(self):
        self._revision += 1
        self._retry_from = None
        self.retry.hide()

    def _intent(self):
        return self._revision if self._ready() else None

    def _session(self):
        if self.closed or self.w.s is not self.s:
            return None
        scope = identity(self.w)
        if scope:
            return self.s.api, scope, self.s.connection_epoch

    def _live(self):
        return bool(self._context and self._context == self._session() and self.isVisible()
                    and not self.window().isMinimized())

    def _ready(self):
        return self._live() and not self.job and not self._modal

    def _sync(self):
        if self.closed:
            return
        current = self._session()
        if current == self._context:
            return
        self._abort()
        self._context = current
        self._store = None
        self._items = []
        self.phrase.setText("")
        self.auto_parameters.setChecked(True)
        self._load(-1)
        if current and self.isVisible():
            self._read()

    def _abort(self):
        self._bump()
        self._tick.stop()
        if self.job:
            self.job.cancel.set()
            self._close_indicator()
        if self._modal:
            for dialog in self.findChildren(QDialog):
                if isValid(dialog) and dialog.isVisible():
                    dialog.reject()

    def shutdown(self):
        if not self.closed:
            self.closed = True
            QObject.disconnect(self._connection)
            self._abort()
            self._context = self._store = None
            self._items = []
            self.phrase.setText("")
            self._load(-1)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.library_row.setDirection(QBoxLayout.TopToBottom if self.width() < 510 else QBoxLayout.LeftToRight)

    def hideEvent(self, event):
        self._abort()
        self.phrase.setText("")
        self.batch.clear()
        self._latest = ""
        self._notice = ""
        super().hideEvent(event)

    def refresh(self):
        self._sync()
        if self._ready() and not self._dirty:
            self._read(self._index)
        self._render()

    def refresh_theme(self):
        self.editor.list.viewport().update()
        if self.indicator and isValid(self.indicator):
            self.indicator.refresh_theme()

    def refresh_language(self):
        self._menus()
        self.editor.refresh_language()
        self._parameters()
        self._render()

    def _menus(self):
        with QSignalBlocker(self.saved):
            self.saved.clear()
            self.saved.addItem(tr("新建示范"))
            for i in range(len(self._items)):
                title = self._item_title(i)
                self.saved.addItem(title)
                self.saved.setItemData(self.saved.count() - 1, title, Qt.ToolTipRole)
            self.saved.setCurrentIndex(self._index + 1)
            self.saved.setToolTip(self.saved.currentText())
        choices(self.target, teaching.APPS, self.editor.app)
        self.guide.setText(view.guide(self.editor.app, True))

    def _item_title(self, index):
        item = self._items[index]
        return tr("已停用的示范") + f" #{index + 1}" if model.restricted(item) else item["name"]

    def _render(self):
        live = self._live()
        active = bool(self.job)
        ready = live and not active
        self.scroll.setEnabled(ready)
        self.history.setEnabled(ready and bool(self._latest or self._records()))
        self.retry.setVisible(ready and self._retry_from is not None)
        self.save.setEnabled(ready and self._store is not None and self._dirty and bool(self.editor.steps))
        self.preview.setEnabled(ready and bool(self.editor.steps))
        self.extract.setVisible(bool(self.editor.steps) and not self._names)
        self.auto_row.setVisible(self.editor.app == "calculator")
        for widget in (self.docx_hint, self.docx):
            widget.setVisible(bool(self.open_documents and self.editor.app in ("word", "libreoffice")))
        self.docx.setEnabled(ready and bool(self.editor.steps))
        self.cancel.setVisible(active)
        self.remove.setEnabled(self._index >= 0)
        self.copy.setEnabled(self._index >= 0 and bool(self.editor.steps))
        self.record.setEnabled(bool(self.editor.app))
        self.find.setEnabled(bool(self._items))
        self.phrase.setEnabled(bool(self._items))
        if not self._context:
            message = tr("等待服务器连接")
        elif self._notice:
            message = tr(self._notice)
        elif self._store is None:
            message = tr(_READ_ERROR)
        else:
            message = tr("本次编辑，未保存") if self._dirty else tr("示范保存在本机。运行参数不会保存。")
        self.notice.setText(message)

    def _feedback(self, key):
        self._notice = key
        self._render()

    def _read(self, index=-1):
        previous = self._items[index]["name"] if index >= 0 else ""
        try:
            store = Library("apps", self._context[1], model.checked)
            items = store.read()
            if len({model.name_of(item["name"]) for item in items}) != len(items):
                raise ValueError
        except (ValueError, OSError):
            self._store = None
            self._items = []
            self._load(-1)
            self._feedback(_READ_ERROR)
            return
        self._store, self._items = store, items
        self._load(next((i for i, row in enumerate(items) if row["name"] == previous), -1))

    def _write(self, items):
        try:
            # Never add or modify a restricted record. Unchanged legacy entries
            # remain available for explicit deletion without exposing their labels.
            for item in items:
                if item not in self._items:
                    model.approved(item)
            self._store.write(self._items, items)
        except (ValueError, OSError):
            self._feedback(_WRITE_ERROR)
            return False
        self._items = items
        return True

    def _load(self, index, app=None):
        self._bump()
        self._index = index
        item = self._items[index] if index >= 0 else {}
        restricted = bool(item and model.restricted(item))
        if restricted:
            item = {"app": item["app"]}
        with QSignalBlocker(self.name), QSignalBlocker(self.batch):
            self.name.setText(item.get("name", ""))
            self.batch.clear()
        self.editor.load(item.get("app", app or next(iter(teaching.APPS), None)), item.get("steps", []))
        self._dirty = False
        self._latest = ""
        self._notice = "此示范含敏感名称或参数，已停用。可删除或重新示范。" if restricted else ""
        self._menus()
        self._parameters()
        self._render()

    def _dialog(self, callback, *args, **kwargs):
        if not self._ready():
            return False
        context = self._context
        snapshot = self._snapshot()
        self._modal = True
        try:
            accepted = callback(self, *args, **kwargs)
        finally:
            self._modal = False
        if (accepted and isValid(self) and self._ready() and context == self._context
                and snapshot == self._snapshot()):
            return accepted
        return False

    def _snapshot(self):
        return (self._revision, self._index, self.name.text(), self.editor.app, deepcopy(self.editor.steps),
                self.batch.toPlainText())

    def _discard(self):
        title = self.name.text().strip()
        try:
            model.safe_labels(title)
            model.name_of(title)
        except TeachingError:
            title = view.target(self.editor.app)
        return not self._dirty or self._dialog(
            confirm_action, tr("放弃未保存的更改"), title,
            tr("放弃"), detail=tr("关闭后将无法恢复这份未保存的草稿。"))

    def _reload(self):
        if self._ready() and self._discard():
            self._read(self._index)

    def _switch(self, index):
        if self._ready() and self._discard():
            self._load(index - 1)
        else:
            self._menus()

    def _target_changed(self):
        app = self.target.currentData()
        if self._ready() and app and self._index == -1 and not self.editor.steps:
            self.editor.load(app, [])
            self.guide.setText(view.guide(app, True))
            self._bump()
            self._render()
        elif self._ready() and app and self._discard():
            self._load(-1, app)
        else:
            self._menus()

    def _copy(self):
        self._index = -1
        self.name.setText("")
        self._menus()
        self._edited()
        self.name.setFocus()
        self.scroll.ensureWidgetVisible(self.name)

    def _edited(self):
        self._bump()
        self._dirty = True
        self._latest = self._notice = ""
        self._parameters()
        self._render()

    def _params_edited(self):
        self._bump()
        self._notice = ""
        self._render()

    def _extract(self):
        if not self._ready() or self._names:
            return
        try:
            steps, sample = model.parameterize(self.editor.app, self.editor.steps)
        except TeachingError as error:
            return self._feedback(error.key)
        self.editor.load(self.editor.app, steps)
        self._edited()
        self.batch.setPlainText(sample)
        self.batch.setFocus()
        self.scroll.ensureWidgetVisible(self.batch)
        self._feedback("已用示范原值填好第一组。可逐行添加参数，保存示范时会清空这些值。")

    def _parameters(self):
        names = model.parameters(self.editor.steps)
        if self._names != names:
            self._names = names
            with QSignalBlocker(self.batch):
                self.batch.clear()
        self.batch.setVisible(bool(names))
        self.batch_label.setVisible(bool(names))
        self.batch_help.setVisible(bool(names))
        bind_files = bool(names and self.open_documents and self.editor.app in ("word", "libreoffice"))
        self.file_binding.setVisible(bind_files)
        self.file_binding.setText("")
        if names:
            self.batch_label.setText(tr("运行参数") + "  ·  " + ", ".join(names))
            hint = tr("可粘贴带参数名表头的表格，列顺序不限。同名参数只填一列。")
            if self.editor.app == "calculator":
                hint += tr("从第二组起，可用 @prev 引用上一组的非负整数结果。")
            self.batch_help.setText(hint)
            example = ("12", "3") if self.editor.app == "calculator" else ("on", "off")
            sample = ", ".join(example[i % 2] for i in range(len(names)))
            if self.editor.app != "calculator":
                sample += "\n" + ", ".join(example[(i + 1) % 2] for i in range(len(names)))
            self.batch.setPlaceholderText(tr(model.BAD_BATCH) + "\n" + sample)
            named = ", ".join(key + "=" + example[i % 2] for i, key in enumerate(names))
            if bind_files:
                values = named if len(named) <= 72 else sample.splitlines()[0]
                self.file_binding.setText(tr("按文件导出 DOCX 时，可逐行填写“文件名 | 参数”，例如“报告.txt | {}”。", values))
            self.batch.setToolTip(tr("也可每行填写一组命名参数，例如 {}。", named))
            self.phrase.setToolTip(tr("多组参数用分号分隔，例如 {}。", named + "; " + named))
        else:
            self.batch.setToolTip("")
            self.phrase.setToolTip("")

    def _save(self):
        if not self._ready() or self._store is None or not self._dirty:
            return
        item = dict(name=self.name.text().strip(), app=self.editor.app, steps=deepcopy(self.editor.steps), history=[])
        try:
            model.approved(item)
            alternate = None
            if item["app"] == "calculator":
                template = model.parameterized_steps(item["app"], item["steps"])
                if template != item["steps"]:
                    alternate = model.approved(dict(item, steps=template))
        except TeachingError as error:
            return self._feedback(error.key)
        index = self._index
        if any(i != index and model.name_of(x["name"]) == model.name_of(item["name"])
               for i, x in enumerate(self._items)):
            return self._feedback("已有同名示范，请换个名称。")
        if index < 0 and len(self._items) >= MAX_ITEMS:
            return self._feedback("最多保存 64 个示范。")
        previous = self._item_title(index) if index >= 0 else ""
        decision = self._dialog(view.review_save, view.save_text(item, previous),
                                view.save_text(alternate, previous) if alternate else "")
        if decision == "parameters" and alternate:
            item = alternate
        elif decision != "current":
            return
        if self._write([item] + [x for i, x in enumerate(self._items) if i != index]):
            self._load(0)
            self._feedback("已保存。")

    def _delete(self):
        if not self._ready() or self._index < 0:
            return
        name = self._item_title(self._index)
        if self._dialog(confirm_action, tr("删除示范"), name, tr("删除"),
                        detail=tr("示范、运行历史和未保存的更改将一起删除。")):
            if self._write([x for i, x in enumerate(self._items) if i != self._index]):
                self._load(-1)

    def _invoke(self, *, prompt=None):
        if not self._ready():
            return
        try:
            index, values, source = application(self._items, self.phrase.text() if prompt is None else prompt)
        except model.RowError as error:
            return self._feedback(tr("第 {} 组 · {}", error.row, tr(error.key)))
        except TeachingError as error:
            return self._feedback(error.key)
        if self._discard():
            self._load(index)
            self.phrase.setText("")
            if self._names and not values:
                self.batch.setFocus()
                self.scroll.ensureWidgetVisible(self.batch)
                self._feedback(model.BAD_ARGUMENTS)
                return
            self.batch.setPlainText(values)
            if source:
                return self._documents(source=source)
            self._preview()

    def _documents(self, *, source=""):
        if not self._ready() or not self.open_documents:
            return
        try:
            recipe = lesson_docx.recipe(self.editor.app, self.name.text().strip(), self.editor.steps,
                                        self.batch.toPlainText(), saved=self._index >= 0 and not self._dirty)
        except model.RowError as error:
            return self._feedback(tr("第 {} 组 · {}", error.row, tr(error.key)))
        except TeachingError as error:
            return self._feedback(error.key)
        self.open_documents(recipe, source=source)

    def _retry(self):
        if self._retry_from is not None:
            self._preview(self._retry_from)

    def _preview(self, offset=None):
        if not self._ready():
            return
        app, steps = self.editor.app, self.editor.steps
        if app in ("word", "libreoffice") and lesson_docx.has_targets(self.batch.toPlainText()):
            self.scroll.ensureWidgetVisible(self.docx)
            self.docx.setFocus()
            return self._feedback("带文件名的参数仅用于“按文件导出 DOCX”。")
        try:
            model.safe_labels(self.name.text())
            if self.name.text().strip():
                model.name_of(self.name.text().strip())
            rows, references = model.prepare_with_references(app, steps, self.batch.toPlainText())
        except model.RowError as error:
            return self._feedback(tr("第 {} 组 · {}", error.row, tr(error.key)))
        except TeachingError as error:
            return self._feedback(error.key)
        retry = offset is not None
        if retry:
            if not 0 <= offset < len(rows):
                return self._feedback(_CHANGED)
            rows = rows[offset:]
            references = references[offset:]
        text = view.preview(app, self.name.text().strip(), steps, rows, references=references)
        if retry:
            text = tr("跳过已核对的 {} 组。下方从 1 重新编号，请先确认目标状态。", offset) + "\n\n" + text
        if self._dialog(view.review, "重试未完成组" if retry else "预览并执行", text, run=True):
            if not self._dirty and self._index >= 0:
                try:
                    if self._store.read() != self._items:
                        raise ValueError
                except (ValueError, OSError):
                    return self._feedback(_CHANGED)
            job = Job(app, steps, rows)
            if retry:
                self._start(job, offset=offset)
            else:
                self._start(job)

    def _record(self):
        app = self.editor.app
        detail = tr(_CONFIRM, MAX_SECONDS)
        if app == "calculator":
            detail += "\n\n" + tr("只核对计算器的等式和结果，不记录按键。计算器可能保留历史，请勿使用密码或验证码。")
            detail += "\n" + tr("两个数字会填入本次运行参数，保存时清空。" if self.auto_parameters.isChecked()
                                else "两个数字将作为固定值，保存后会以明文留在本机。")
        else:
            detail += "\n\n" + tr("仅核对目标窗口的选区和工具栏状态。请勿使用敏感数据。")
        if app and self._dialog(confirm_action, tr("开始示范"), view.target(app) + "\n" + view.guide(app, True),
                                tr("开始示范"), detail=detail):
            self._start(Job(app))

    def _start(self, job, *, offset=0):
        if not self._ready():
            return
        self._retry_from = None
        self._offset = offset
        self._run_revision = self._revision
        self.job = job
        self.indicator = view.Indicator(self, job)
        self.indicator.destroyed.connect(job.cancel.set)
        self.indicator.show()
        if not self.indicator.isVisible() or not self._live():
            self._close_indicator()
            return self._feedback("无法启动任务，请稍后重试")
        self._tick.start()
        self._notice = ""
        self._render()
        self.notice.setText(self.indicator.refresh())
        try:
            job.start()
        except RuntimeError:
            self._close_indicator()
            self._feedback("无法启动任务，请稍后重试")

    def _cancel(self):
        if self.job:
            self.job.cancel.set()

    def _close_indicator(self):
        self._tick.stop()
        self.job = None
        indicator, self.indicator = self.indicator, None
        if isValid(indicator):
            indicator.hide()
            indicator.deleteLater()

    def _progress(self):
        if not self.job:
            return
        if not self._live() or not isValid(self.indicator):
            self._abort()
            self._sync()
            self._feedback(CANCELLED)
            return
        try:
            while True:
                event, result = self.job.events.get_nowait()
                if event == "finished":
                    return self._finish(*result)
                if event == "ready":
                    self.indicator.ready, self.indicator.row, self.indicator.step = True, result, 0
                if event == "step":
                    self.indicator.step = result
        except Empty:
            self.notice.setText(self.indicator.refresh())

    def _finish(self, steps, error, completed):
        job = self.job
        if job.cancel.is_set() and not error:
            error = CANCELLED
        self._close_indicator()
        if job.recording:
            if error:
                return self._feedback(error)
            if self._run_revision != self._revision or job.app != self.editor.app:
                return self._feedback(_CHANGED)
            sample = ""
            try:
                if job.app == "calculator" and self.auto_parameters.isChecked():
                    steps, sample = model.parameterize(job.app, steps)
                else:
                    steps = teaching.validate(job.app, steps)
            except TeachingError as exc:
                return self._feedback(exc.key)
            self.editor.load(job.app, steps)
            self._edited()
            self.batch.setPlainText(sample)
            if sample:
                self.scroll.ensureWidgetVisible(self.batch)
                self._feedback("两个数字已填入第一组，保存时将清空。下次运行请重新填写。")
            elif job.app == "calculator":
                self._feedback("两个数字是固定值，保存后会留在本机。可提取运行参数。")
            else:
                self._feedback("已识别示范步骤。请核对后保存或执行。")
            return
        total = len(job.rows)
        if error and completed < total and self._run_revision == self._revision:
            self._retry_from = self._offset + completed
        summary = tr("已核对 {} / {} 组", completed, total)
        if error:
            summary += "  ·  " + tr(error) + "  " + tr("已完成的操作不会撤销。")
        lines = [view.target(job.app), summary]
        for i, (_, expected) in enumerate(job.rows[:completed], 1):
            lines.append(f"{i}.    " + view.outcome(job.app, expected))
        self._latest = "\n".join(lines)
        self._feedback(summary)
        if self._index >= 0 and not self._dirty:
            status = "cancelled" if error == CANCELLED else "failed" if error else "done"
            items = deepcopy(self._items)
            record = [int(time()), completed, total, status]
            items[self._index]["history"] = ([record] + self._records())[:model.MAX_HISTORY]
            if not self._write(items):
                self._feedback(summary + "  ·  " + tr("未能保存运行历史。"))

    def _records(self):
        if self._index < 0 or model.restricted(self._items[self._index]):
            return []
        return self._items[self._index]["history"]

    def _history(self):
        self._dialog(view.review, "运行历史", view.history_text(self._latest, self._records()))
