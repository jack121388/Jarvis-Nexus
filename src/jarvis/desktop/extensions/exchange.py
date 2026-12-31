"""Share portable workflow structure and review a new, disabled copy."""
from __future__ import annotations

from collections import Counter
from html import escape
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QObject, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QHBoxLayout, QScrollArea, QSizePolicy, QSplitter,
    QStyledItemDelegate, QTabWidget, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ...resources.exchange_format import check_package, loads_package
from ..chat.attachments import _Click
from ..design import confirm_action
from ..i18n import bind, tr
from ..remote.access import scope_of
from ..resources.browser_data import display
from ..tasks._center_view import Button, Caption, Reader, stamp
from ..workflows._editor_fields import Choice
from ..workflows._editor_rules import requires_fetch
from ..workflows._editor_summary import trigger_name
from ..workflows._flow_panel import control
from ..workflows._flow_view import join
from ..workflows.dashboard import _safe_error
from . import transfer
from .transfer_fields import Bindings


_INVALID = "无法读取工作流数据，请刷新后重试。"
_FILE = "工作流分享文件无效或版本不受支持"
_EXPIRED = "预览已过期或内容已变化，请重新检查"
_STALE = "工作流或运行状态已变化，请刷新后重试"
_UNCERTAIN = "导入结果未确认，请先核对工作流列表。"
_MODES = {"templates": "内置模板", "workflows": "工作流版本", "file": "本机文件"}


def _import_message(package):
    if requires_fetch(package):
        return "工作流已保存并停用。启用后，由 GitHub 仓库更新触发运行。"
    return "工作流已保存。当前处于停用状态，可手动运行。"


def _combo(name, changed):
    widget = Choice(name, {}, None)
    widget.setMinimumWidth(90)
    widget.setItemDelegate(QStyledItemDelegate(widget))
    widget.setLabelDrawingMode(Choice.LabelDrawingMode.UseDelegate)
    widget.view().setMinimumWidth(240)
    widget.currentIndexChanged.connect(changed)
    return widget


def _options(widget, rows, selected):
    with QSignalBlocker(widget):
        widget.clear()
        for key, text in rows:
            widget.addItem(text, key)
            widget.setItemData(widget.count() - 1, "<qt>" + escape(text) + "</qt>", Qt.ToolTipRole)
        widget.setCurrentIndex(widget.findData(selected))
        widget.setToolTip("<qt>" + escape(widget.currentText()) + "</qt>")


class Page(QWidget):
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.w, self.s = window, window.s
        self.closed = self._dirty = self._modal = self._uncertain = False
        self._session = self._current()
        self._generation = 0
        self._pending = self._catalog = self._package = self._review = self.form = None
        self._bindings, self._versions = {}, []
        self._guard = ""
        self._reviewed_package = None
        self._mode, self._item, self._version = "templates", "", ""
        self._message = self._imported = ""
        self._expiry = QTimer(self, singleShot=True, interval=590000)
        self._expiry.setTimerType(Qt.PreciseTimer)
        self._expiry.timeout.connect(self._expire)

        box = QVBoxLayout(self)
        box.setContentsMargins(6, 6, 6, 4)
        box.setSpacing(8)
        toolbar = QHBoxLayout()
        self.source = _combo("工作流来源", lambda: self._select("source"))
        self.entries = _combo("选择工作流或模板", lambda: self._select("entry"))
        self.entries.setMinimumWidth(125)
        self.versions = _combo("工作流版本", lambda: self._select("version"))
        self.browse = Button("打开分享文件", "folderOpen")
        self.browse.setMaximumWidth(180)
        self.paste = control("clip", "粘贴分享文件", self._paste)
        self.reload = control("refresh", "刷新工作流", self.refresh)
        self.browse.clicked.connect(self._open)
        for widget, weight in ((self.source, 2), (self.entries, 4), (self.versions, 3),
                               (self.browse, 0), (self.paste, 0), (self.reload, 0)):
            toolbar.addWidget(widget, weight)
        box.addLayout(toolbar)

        panes = QSplitter(Qt.Horizontal)
        panes.setChildrenCollapsible(False)
        left = QWidget()
        left.setMinimumWidth(180)
        fields = QVBoxLayout(left)
        fields.setContentsMargins(2, 4, 4, 0)
        title = Caption()
        title.setProperty("heading", True)
        bind(title, "text", "导入参数")
        fields.addWidget(title)
        self.scroll = QScrollArea()
        bind(self.scroll, "accessibleName", "导入参数")
        self.scroll.setWidgetResizable(True)
        fields.addWidget(self.scroll, 1)
        panes.addWidget(left)
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.setElideMode(Qt.ElideRight)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.tabs.setMinimumWidth(200)
        self.reader = Reader("核对工作流")
        self.tabs.addTab(self.reader, "")
        share = QWidget()
        content = QVBoxLayout(share)
        content.setContentsMargins(4, 6, 4, 0)
        note = Caption(muted=True)
        bind(note, "text", "分享文件只保留原模板结构。导入参数仅用于新副本，不会写入分享文件。")
        content.addWidget(note)
        self.raw = Reader("分享文件")
        self.raw.setLayoutDirection(Qt.LeftToRight)
        content.addWidget(self.raw, 1)
        self.tabs.addTab(share, "")
        panes.addWidget(self.tabs)
        panes.setSizes([350, 610])
        box.addWidget(panes, 1)

        self.notice = Caption()
        self.notice.setObjectName("notice")
        box.addWidget(self.notice)
        actions = QHBoxLayout()
        self.save = Button("导出分享文件", "download")
        self.copy = control("copy", "复制分享文件")
        self.open_flow = control("branch", "工作流", self._open_workflow)
        self.acknowledge = Button("已核对", "check")
        self.acknowledge.clicked.connect(self._acknowledge)
        self.again = Button("重新编辑", "edit")
        self.again.clicked.connect(self._reuse)
        self.check = Button("检查依赖", "shield")
        self.create = Button("导入为停用副本", "plus", "bg")
        self.create.setProperty("primary", True)
        _Click(self.save, self._target, self._save)
        _Click(self.copy, self._target, self._copy)
        _Click(self.check, self._target, self._check)
        _Click(self.create, self._verified, self._import)
        actions.addWidget(self.save)
        actions.addWidget(self.copy)
        actions.addStretch()
        for control_ in (self.open_flow, self.acknowledge, self.again, self.check, self.create):
            actions.addWidget(control_)
        box.addLayout(actions)
        shortcut = QShortcut(QKeySequence(QKeySequence.Refresh), self)
        shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        shortcut.activated.connect(self.refresh)
        self._connection = self.s.changed.connect(self._changed)
        self.refresh_language()

    def _current(self):
        s = self.s
        if (self.closed or self.w.s is not s or getattr(self.w, "_locked", False)
                or getattr(self.w, "_closed", False) or getattr(s, "_closed", False)
                or getattr(s.api, "_closed", False) or s.authorization_lost or not s.online
                or not s.api.token or s.data.get("extensions") != 1):
            return None
        identity = (s.api, s.api.base, scope_of(s.data), s.data.get("device"), s.data.get("initialProject"))
        if all(identity) and identity[3] in ("mac", "windows"):
            return identity, getattr(s, "_binding", None), s.connection_epoch

    def ready(self):
        return bool(self._session and self._session == self._current() and self.isVisible() and not self._pending)

    def _target(self):
        if self.ready() and self._package and not self._modal:
            return self._session, self._generation

    def _verified(self):
        if (self._review and self._review["ready"] and self._expiry.isActive()
                and not self._imported and not self._uncertain):
            return self._target()

    def _invalidate(self):
        self._expiry.stop()
        self._generation += 1
        self._review, self._bindings = None, {}
        self._reviewed_package = None

    def _clear(self):
        self._invalidate()
        self._package, self._dirty = None, False
        self._message = self._imported = ""
        self._remove_inputs()
        self.reader.show_text("", "")
        self.raw.show_text("", "")
        self.tabs.setCurrentIndex(0)

    def _remove_inputs(self):
        if self.form:
            form, self.form = self.scroll.takeWidget(), None
            form.hide()
            form.deleteLater()

    def _changed(self):
        current = self._current()
        if self.closed or current == self._session:
            return
        if self._pending and self._pending[0] == "import":
            self._uncertain = True
        self._session = current
        self._reset()
        self._render()
        if self.ready():
            self._load()

    def _reset(self):
        self._pending = self._catalog = None
        self._mode, self._item, self._version = "templates", "", ""
        self._versions = []
        self._guard = ""
        for dialog in self.findChildren(QDialog):
            if isValid(dialog) and dialog.isVisible():
                dialog.reject()
        self._clear()
        self._selectors()

    def shutdown(self):
        if not self.closed:
            self.closed = True
            QObject.disconnect(self._connection)
            self._session = None
            self._reset()
            self.notice.clear()

    def showEvent(self, event):
        super().showEvent(event)
        if self.closed:
            return
        if self._session != self._current():
            self._changed()
        elif self.ready() and not self._catalog:
            self._load()
        else:
            self._render()

    def refresh_theme(self):
        self._render()

    def refresh_language(self):
        for i, title in enumerate(("步骤与依赖", "分享文件")):
            self.tabs.setTabText(i, tr(title))
            self.tabs.setTabToolTip(i, tr(title))
        self._selectors()
        if self.form:
            self.form.refresh_language()
        self._render()

    def _selectors(self):
        mode = self._mode
        _options(self.source, [(k, tr(v)) for k, v in _MODES.items() if k != "file" or mode == "file"], mode)
        items = []
        if mode == "file":
            items.append((self._item, self._item))
        elif self._catalog:
            names = Counter(row["name"] for row in self._catalog[mode])
            for row in self._catalog[mode]:
                name = tr(row["name"]) if mode == "templates" else row["name"]
                if mode == "workflows" and names[name] > 1:
                    name = join(name, row["id"][:8])
                items.append((row["id"], join(name, trigger_name(row["trigger"]), tr("{} 个步骤", row["count"]))))
        _options(self.entries, items, self._item)
        versions = [(v["version"], join(tr("当前版本") if v["current"] else "", stamp(v["updated"]),
                                         v["version"][:8], trigger_name(v["trigger"]),
                                         tr("{} 个步骤", v["count"]))) for v in self._versions]
        _options(self.versions, versions, self._version)
        self.versions.setVisible(mode == "workflows" and bool(versions))

    def _render(self):
        if self.closed:
            return
        ready = self.ready() and not self._modal
        self.source.setEnabled(bool(ready and self._catalog))
        self.entries.setEnabled(ready and self._mode != "file" and bool(self.entries.count()))
        self.versions.setEnabled(ready)
        self.reload.setEnabled(ready)
        self.browse.setEnabled(ready)
        self.paste.setEnabled(ready)
        self.open_flow.setEnabled(ready)
        self.acknowledge.setVisible(self._uncertain)
        self.acknowledge.setEnabled(ready)
        self.again.setVisible(bool(self._imported))
        self.again.setEnabled(ready)
        self.scroll.setEnabled(ready and not self._imported)
        self.copy.setEnabled(bool(self._target()))
        self.save.setEnabled(bool(self._target()))
        self.check.setVisible(not self._imported)
        self.create.setVisible(not self._imported)
        self.check.setEnabled(bool(self._target() and not self._imported and not self._uncertain))
        self.create.setEnabled(bool(self._verified()))
        if not self._session:
            message = "等待服务器连接"
        elif self._uncertain:
            message = _UNCERTAIN
        elif self._pending:
            message = "正在确认操作结果…" if self._pending[0] == "import" else "正在载入…"
        elif self._message:
            message = self._message
        elif self._verified():
            message = "请核对步骤和设备。导入后保持停用。"
        elif self._package:
            message = "带 * 的项目必填。检查依赖时，参数会提交到当前 Jarvis 服务器。"
        else:
            message = "暂无工作流"
        self.notice.setText(tr(message))
        self.notice.setToolTip("<qt>" + escape(tr(message)) + "</qt>")
        if self._package:
            self.raw.show_text("file", transfer.encoded(self._package))
            if self._imported:
                self.reader.show_text("imported", tr(_import_message(self._package)))
            else:
                devices = self.form.devices() if self.form else {}
                plan = self.form.draft() if self.form else self._package
                html = transfer.overview(plan, self._review, self._bindings.get("name", ""), devices)
                self.reader.show_text("review" if self._review else "draft", html, formatted=True)
        elif message == "暂无工作流":
            self.reader.show_text("empty", tr("选择“新建工作流”，用一句话描述需求或手动编排步骤。保存后可先运行一次，再决定是否启用。"))

    def _confirm(self, title, text, proceed, detail):
        if self._modal or not self.ready():
            return False
        context = self._session
        self._modal = True
        try:
            confirmed = confirm_action(self, tr(title), text, tr(proceed), cancel="返回", detail=tr(detail))
        finally:
            self._modal = False
            if isValid(self):
                self._render()
        return confirmed and isValid(self) and self.ready() and context == self._session

    def _replace(self):
        return not self._dirty or self._confirm("放弃未保存的更改", tr("导入参数"), "放弃",
                                                "切换后将清空本次填写的参数。")

    def _post(self, body, apply):
        if self.closed or not self._session or self._pending:
            return
        if self._session != self._current():
            return self._changed()
        ticket = self._pending = (body["action"], object())
        self._render()

        def finish(reply=None, error=None):
            if not isValid(self) or self.closed or ticket is not self._pending:
                return
            if self._session != self._current():
                return self._changed()
            self._pending = None
            try:
                valid = error is None and apply(reply)
            except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
                valid = False
            if not valid:
                status = getattr(error, "status", 0)
                if ticket[0] == "import" and getattr(error, "sent", True) and not (
                        400 <= status < 500 and status not in (408, 499)):
                    self._uncertain = True
                else:
                    self._message = _safe_error(error, _EXPIRED if ticket[0] == "import" else _INVALID)
                    if ticket[0] in ("history", "export") and self._message == _STALE:
                        self._stale()
            if isValid(self):
                self._render()

        self.s.api.post("exchange", body, finish, lambda error: finish(error=error))

    def refresh(self):
        if self.ready() and not self._modal and self._replace():
            self._clear()
            self._load()

    def _load(self, workflows=False):
        def loaded(data):
            data = transfer.private_catalog(data)
            if not transfer.catalog(data):
                return False
            self._catalog = data
            mode = "workflows" if workflows else self._mode
            if mode == "file":
                mode = "templates"
            self._choose(mode, self._item)
            return True

        self._post(dict(action="list"), loaded)

    def _select(self, kind):
        if not self.ready() or not self._replace():
            if isValid(self):
                self._selectors()
            return
        mode = self.source.currentData()
        item = "" if kind == "source" else self.entries.currentData()
        version = self.versions.currentData() if kind == "version" else ""
        self._clear()
        if kind == "source" and mode == "workflows":
            return self._load(workflows=True)
        self._choose(mode, item, version)

    def _choose(self, mode, item, version=""):
        items = self._catalog[mode]
        self._mode, self._version = mode, version
        self._item = item if any(row["id"] == item for row in items) else items[0]["id"] if items else ""
        if not version:
            self._versions = []
            self._guard = ""
        self._selectors()
        if not self._item:
            self._render()
        elif mode == "templates":
            self._post(dict(action="template", id=self._item), self._received)
        elif version:
            body = dict(action="export", id=self._item, version=version)
            if self._guard:
                body["current"] = self._guard
            self._post(body, self._received)
        else:
            self._post(dict(action="history", id=self._item), self._history)

    def _stale(self):
        self._versions = []
        self._guard = self._version = ""
        self._message = _STALE
        self._selectors()

    def _history(self, data, package=None):
        if not transfer.history(data):
            return False
        current = next(v for v in data["versions"] if v["current"])
        selected = next((v for v in self._catalog["workflows"] if v["id"] == self._item), None)
        if (not selected or any(current[k] != selected[k] for k in ("version", "trigger", "count"))
                or package and not any(v["version"] == self._version for v in data["versions"])):
            self._stale()
            return True
        self._versions = data["versions"]
        if package is None:
            guard = data.get("versionGuard")
            self._guard = current["version"] if type(guard) is int and guard == 1 else ""
            self._choose("workflows", self._item, current["version"])
        else:
            self._package = package
            self._preview({})
        return True

    def _received(self, data):
        if not isinstance(data, dict):
            return False
        package = check_package(data["package"])
        versions = self._mode == "workflows"
        rows = self._versions if versions else self._catalog["templates"]
        key, value = ("version", self._version) if versions else ("id", self._item)
        target = next((v for v in rows if v[key] == value), None)
        if not target or package["trigger"]["kind"] != target["trigger"] or len(package["steps"]) != target["count"]:
            return False
        if versions and not self._guard:
            # Older servers cannot compare the selected head during export.
            self._post(dict(action="history", id=self._item), lambda info: self._history(info, package))
            return True
        self._package = package
        self._preview({})
        return True

    def edited(self, *, plan_changed=False):
        if self.closed or not self.form or self._imported:
            return
        if self._dirty and not self._review and not self._message and not plan_changed:
            return
        self._dirty, self._message = True, ""
        self._invalidate()
        self._render()

    def _expire(self):
        self._invalidate()
        self._message = _EXPIRED
        self._render()

    def _check(self):
        if not self._target() or self._imported or self._uncertain:
            return
        self._invalidate()
        try:
            values = self.form.values() if self.form else {}
        except ValueError as exc:
            self._message = str(exc)
            self._render()
            return
        self._preview(values)

    def _preview(self, values):
        package = self.form.draft() if self.form else self._package

        def previewed(data):
            if not transfer.preview(data, package, values, self.s.data["device"]):
                return False
            if values and (not self.form or self.form.values() != values or self.form.draft() != package):
                return False
            if not self.form:
                self.form = Bindings(self, self._package, data["variables"])
                self.scroll.setWidget(self.form)
            self._generation += 1
            self._review = data
            if data["ready"]:
                self._bindings = values
                self._reviewed_package = package
                self._expiry.start()
                self._message = ""
            else:
                self._message = next((issue for issue in data["issues"] if issue != "请填写必填参数"), "")
            return True

        self.tabs.setCurrentIndex(0)
        self._post(dict(action="preview", package=package, bindings=values), previewed)

    def _import(self):
        target = self._verified()
        if not target:
            return
        if not self._confirm("导入为停用副本", self._bindings["name"], "导入为停用副本",
                             "将新建工作流并保持停用。原工作流不会改变。"):
            return
        if self._verified() != target:
            return
        try:
            if self.form.values() != self._bindings or self.form.draft() != self._reviewed_package:
                return self._expire()
        except ValueError:
            return self._expire()
        body = dict(action="import", package=self._reviewed_package, bindings=self._bindings,
                    token=self._review["token"], requestId=uuid4().hex, confirm=True)
        expected = self._bindings["name"].strip()
        self._invalidate()

        def imported(data):
            if (not isinstance(data, dict) or not transfer.identifier(data.get("id"))
                    or data.get("name") != expected or data.get("enabled") is not False):
                return False
            self._dirty, self._imported, self._message = False, data["id"], _import_message(self._package)
            self._remove_inputs()
            if self.ready():
                self._open_workflow()
            return True

        self._post(body, imported)

    def _open_workflow(self):
        if self.ready():
            selected = self._item if self._mode == "workflows" and not self._uncertain else ""
            self.w.open_workflows(workflow=self._imported or selected)

    def _reuse(self):
        if self._target() and self._imported:
            self._message = self._imported = ""
            self._preview({})

    def _acknowledge(self):
        if self._uncertain and self._confirm("关闭未确认的请求", tr(_UNCERTAIN), "已核对",
                                             "原操作可能已经生效。请核对最新记录，避免重复操作。"):
            self._uncertain, self._message = False, ""
            self._render()

    def _file_dialog(self, saving):
        context = self._session, id(self._package)
        if self._modal or not self.ready() or saving and not self._package:
            return ""
        title = tr("导出分享文件" if saving else "打开分享文件")
        dialog = QFileDialog(self, title)
        dialog.setOption(QFileDialog.DontResolveSymlinks)
        dialog.setSupportedSchemes(["file"])
        dialog.setNameFilter("JSON (*.json)")
        dialog.setDefaultSuffix("json")
        if saving:
            dialog.setAcceptMode(QFileDialog.AcceptSave)
            dialog.selectFile("workflow.jarvis.json")
        else:
            dialog.setFileMode(QFileDialog.ExistingFile)
        self._modal = True
        try:
            accepted = dialog.exec()
        finally:
            self._modal = False
            if isValid(self):
                self._render()
        if not isValid(dialog):
            return ""
        files = dialog.selectedFiles() if accepted else []
        dialog.deleteLater()
        if isValid(self) and self.ready() and context == (self._session, id(self._package)) and files:
            return files[0]
        return ""

    def _open(self):
        filename = self._file_dialog(False)
        if not filename:
            return
        self._read_file(display(Path(filename).name), lambda: transfer.read_package(filename))

    def _paste(self):
        if self.ready() and not self._modal:
            self._read_file("JSON", lambda: loads_package(QApplication.clipboard().text()))

    def _read_file(self, title, load):
        context = self._session
        try:
            package = load()
        except (OSError, ValueError, OverflowError):
            self._invalidate()
            self._message = _FILE
            self._render()
            return
        if self.ready() and self._session == context and self._replace():
            self._clear()
            self._mode, self._item, self._version = "file", title, ""
            self._versions = []
            self._selectors()
            self._package = package
            self._preview({})

    def _save(self):
        filename = self._file_dialog(True)
        if filename:
            try:
                transfer.write_package(filename, self._package)
                self._message = "文件已保存"
            except (OSError, ValueError, OverflowError):
                self._message = "无法保存，请检查文件路径、类型和写入权限"
            self._render()

    def _copy(self):
        if self._target():
            QApplication.clipboard().setText(transfer.encoded(self._package))
            self._message = "已复制"
            self._render()
