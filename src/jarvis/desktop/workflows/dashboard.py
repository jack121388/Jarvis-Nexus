"""Native workflow library and run controls for a single authenticated desktop."""
from copy import deepcopy
from html import escape
from uuid import uuid4

from PySide6.QtCore import QEvent, QObject, QPoint, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QSizePolicy, QSplitter, QStackedWidget, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from .._selection import bind_selection, selected_item
from ..chat.attachments import _Click
from ..design import confirm_action, icon, protect_ime
from ..i18n import bind, tr
from ..remote.access import scope_of
from ..tasks._center_view import Button, Caption
from . import _artifacts
from . import _flow_model as model
from ._editor_rules import matches, requires_fetch, requires_large, supports_fetch, supports_large
from ._editor_summary import LARGE_NOTE, trigger_summary
from ._flow_panel import Panel, arrows, combo, control
from ._flow_view import Delegate, approve, describe


_LIST = 50
_HISTORY = 25
_FILTERS = {
    "": "全部工作流", "enabled": "已启用", "disabled": "已停用", "active": "运行未结束",
    "waiting_user": "等待用户", "failed": "最近运行失败",
}
_INVALID = "无法读取工作流数据，请刷新后重试。"
_STALE = "工作流或连接已变化，请重新核对。"
_ERRORS = (
    "设备授权已失效", "请等待设备连接并授权", "工作流存储暂不可用，请稍后重试", "工作流请求无效",
    "请先登记工作流涉及的所有设备", "工作流或运行记录已不存在，请刷新列表", "工作流创建记录已达上限",
    "工作流或运行状态已变化，请刷新后重试", "请求编号已用于其他工作流操作", "最多保留 256 个工作流",
    "当前服务器不支持所选时区", "请使用有效的时间和日期", "设备未获授权或连接已更新，请重新连接",
    "当前请求较多，请稍后再试", "等待服务器响应超时", "无法连接 Jarvis，请检查网络和设备连接",
)


def _safe_error(error, fallback):
    return next((key for key in _ERRORS if error in (key, tr(key))), fallback)


def _placeholder():
    label = QLabel()
    label.setAlignment(Qt.AlignCenter)
    label.setWordWrap(True)
    label.setTextFormat(Qt.PlainText)
    label.setProperty("muted", True)
    label.setContentsMargins(12, 6, 12, 6)
    label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
    return label


class Page(QWidget):
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.w, self.s = window, window.s
        self.closed = self._modal = False
        self._source = self._outputs = None
        self._owner, self._context = self._identity(), self._session()
        self._generation = 0
        self._pending, self._later = {}, {}
        self._writing = self._uncertain = self._draft = None
        self._status = self._error = ""
        self._loaded = self._fresh = self._missing = False
        self._focus_results = False
        self._selected = self._run_id = self._anchor = ""
        self._offset = self._total = self._run_offset = 0
        self._typing = QTimer(self, singleShot=True, interval=230)
        self._typing.timeout.connect(self._fetch)
        self._poll = QTimer(self, interval=5000)
        self._poll.timeout.connect(self._tick)

        box = QVBoxLayout(self)
        box.setContentsMargins(10, 8, 10, 8)
        box.setSpacing(8)
        header = QHBoxLayout()
        header.setSpacing(6)
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setMaxLength(160)
        self.search.setMinimumWidth(85)
        self.search.addAction(icon("search", 16, "muted"), QLineEdit.LeadingPosition)
        protect_ime(self.search)
        self.search.installEventFilter(self)
        for field in ("placeholderText", "accessibleName"):
            bind(self.search, field, "搜索工作流")
        self.search.textChanged.connect(lambda t: self._reset(typing=bool(t)))
        self.search.returnPressed.connect(self._find_results)
        header.addWidget(self.search, 4)
        self.state = combo("筛选工作流")
        self.state.currentIndexChanged.connect(lambda: self._reset())
        header.addWidget(self.state, 2)
        self.reset = control("restore", "清除筛选", self._clear_filters)
        self.reload = control("refresh", "刷新工作流", self.refresh)
        self.create = Button("新建工作流", "plus", "bg")
        self.create.setProperty("primary", True)
        _Click(self.create, self._can_create, self._edit)
        for button in (self.reset, self.reload, self.create):
            header.addWidget(button)
        box.addLayout(header)

        banner = QHBoxLayout()
        banner.setSpacing(4)
        self.notice = Caption()
        self.notice.setObjectName("notice")
        banner.addWidget(self.notice, 1)
        self.retry = Button("重新提交", "retry")
        self.reopen = Button("重新编辑", "edit")
        self.dismiss = control("x", "关闭提示")
        for button, invoke in ((self.retry, self._resend), (self.reopen, self._recover),
                               (self.dismiss, self._dismiss)):
            _Click(button, self._notice_target, invoke)
            banner.addWidget(button)
        box.addLayout(banner)

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.list_pane = QWidget()
        self.list_pane.setMinimumWidth(156)
        self.left = QVBoxLayout(self.list_pane)
        self.left.setSpacing(6)
        self.rows = QListWidget()
        self.rows.setUniformItemSizes(True)
        self.rows.setMouseTracking(True)
        self.rows.setItemDelegate(Delegate(self.rows))
        self.rows.setSelectionMode(QAbstractItemView.SingleSelection)
        self.rows.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.rows.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        bind_selection(self.rows, lambda: self._choose(selected_item(self.rows)))
        self.rows.itemActivated.connect(self._activate)
        bind(self.rows, "accessibleName", "工作流列表")
        self.results = QStackedWidget()
        self.empty = _placeholder()
        self.results.addWidget(self.rows)
        self.results.addWidget(self.empty)
        self.left.addWidget(self.results, 1)
        pager = QHBoxLayout()
        pager.setSpacing(4)
        self.count = Caption(muted=True)
        self.previous = control("left", "上一页", lambda: self._move(-1))
        self.next = control("right", "下一页", lambda: self._move(1))
        pager.addWidget(self.count, 1)
        pager.addWidget(self.previous)
        pager.addWidget(self.next)
        self.left.addLayout(pager)
        self.splitter.addWidget(self.list_pane)

        self.detail = Panel(self._target)
        self.detail.action.connect(self._action)
        self.detail.artifacts.connect(self._open_outputs)
        self.detail.source.connect(self._open_source)
        self.detail.link.connect(self._link)
        self.detail.tabs.currentChanged.connect(self._tab)
        self.detail.selected.connect(self._select_run)
        self.detail.page.connect(self._move_runs)
        self.explanation = _placeholder()
        self.right = QStackedWidget()
        self.right.addWidget(self.explanation)
        self.right.addWidget(self.detail)
        self.right.setMinimumWidth(235)
        self.splitter.addWidget(self.right)
        self.splitter.setSizes([325, 570])
        box.addWidget(self.splitter, 1)
        for sequence, action in ((QKeySequence.Find, self._find), (QKeySequence.Refresh, self.refresh)):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(action)
        self._connection = self.s.changed.connect(self._changed)
        self.refresh_language()

    def refresh_language(self):
        rtl = self.isRightToLeft()
        self.left.setContentsMargins(8 if rtl else 0, 0, 0 if rtl else 8, 0)
        arrows(self.previous, self.next, rtl)
        with QSignalBlocker(self.state):
            current = self.state.currentData()
            self.state.clear()
            for key, label in _FILTERS.items():
                self.state.addItem(tr(label), key)
                self.state.setItemData(self.state.count() - 1, tr(label), Qt.ToolTipRole)
            self.state.setCurrentIndex(max(0, self.state.findData(current)))
            self.state.setToolTip(self.state.currentText())
        for i in range(self.rows.count()):
            item = self.rows.item(i)
            self._describe(item, item.data(Qt.UserRole))
        self.detail.refresh_language()
        if self._outputs:
            self._outputs.refresh_language()
        if self._source:
            self._source.refresh_language()
        self._render()

    def refresh_theme(self):
        self.rows.viewport().update()
        self.detail.refresh_theme()
        if self._outputs:
            self._outputs.refresh_theme()
        if self._source:
            self._source.refresh_theme()

    def showEvent(self, event):
        super().showEvent(event)
        if not self.closed:
            self._poll.start()
            self._fetch()

    def hideEvent(self, event):
        self._poll.stop()
        self._typing.stop()
        self._focus_results = False
        self._invalidate()
        super().hideEvent(event)

    def eventFilter(self, obj, event):
        if (obj is self.search and event.type() == QEvent.KeyPress and not event.modifiers()
                and not self.search._ime_guard.composing):
            if event.key() == Qt.Key_Escape and self.search.text():
                self.search.clear()
                return True
            if event.key() == Qt.Key_Down:
                self._find_results()
                return True
        return super().eventFilter(obj, event)

    def _find(self):
        self.search.setFocus(Qt.ShortcutFocusReason)
        self.search.selectAll()

    def _find_results(self):
        if self._typing.isActive():
            self.refresh()
        if self.rows.count():
            self.rows.setFocus(Qt.ShortcutFocusReason)
        elif "list" in self._pending:
            self._focus_results = True

    def _activate(self):
        if self.detail.isVisible():
            reader = self.detail.record if self._history() else self.detail.info
            reader.setFocus(Qt.ShortcutFocusReason)

    def _identity(self):
        s = self.s
        return (s.api, s.api.base, s.data.get("device"), scope_of(s.data),
                s.data.get("initialProject"), getattr(s, "_binding", None))

    def _restricted(self):
        return (self.closed or self.w.s is not self.s or self.s.authorization_lost
                or getattr(self.s, "_closed", False) or getattr(self.s.api, "_closed", False)
                or getattr(self.w, "_locked", False) or getattr(self.w, "_closed", False))

    def _session(self):
        owner = self._identity()
        if (not self._restricted() and self.s.online and self.s.api.token
                and all(owner[:5]) and owner[2] in ("windows", "mac")):
            return (owner, self.s.connection_epoch, supports_fetch(self.s.data), supports_large(self.s.data),
                    _artifacts.grant(self.s))

    def _invalidate(self):
        self._generation += 1
        if self._outputs:
            self._outputs.shutdown()
        if self._source:
            self._source.shutdown()
        self._later.clear()
        self._fresh = False

    def _clear(self):
        with QSignalBlocker(self.rows):
            self.rows.clear()
        self._selected = self._run_id = self._anchor = ""
        self._offset = self._run_offset = self._total = 0
        self._loaded = self._missing = self._focus_results = False
        self.detail.clear()

    def _forget(self):
        self._invalidate()
        self._pending.clear()
        self._writing = self._uncertain = self._draft = None
        self._status = self._error = ""
        self._typing.stop()
        self._clear()
        with QSignalBlocker(self.search), QSignalBlocker(self.state):
            self.search.clear()
            self.state.setCurrentIndex(0)
        if self._modal:
            for dialog in self.findChildren(QDialog):
                if isValid(dialog) and dialog.isVisible():
                    if hasattr(dialog, "shutdown"):
                        dialog.shutdown()
                    else:
                        dialog.reject()

    def shutdown(self):
        if not self.closed:
            self.closed = True
            self._poll.stop()
            QObject.disconnect(self._connection)
            self._forget()

    def _changed(self):
        if self.closed:
            return
        owner, context = self._identity(), self._session()
        if owner != self._owner or self._restricted():
            self._forget()
        elif context == self._context:
            if self.detail._source_device != self._source_device():
                self._render()
            elif self._source:
                self._source.check()
            return
        else:
            if self._outputs and not self._draft:
                self._status = _STALE
            self._invalidate()
            self._pending.clear()
            if self._writing:
                self._uncertain, self._writing = self._writing, None
        self._owner, self._context = owner, context
        self._render()
        if context:
            self._fetch()

    def _tick(self):
        if (not self._pending and not self._typing.isActive() and not self._modal
                and not QApplication.mouseButtons() and not QApplication.activePopupWidget()):
            self._fetch()

    def refresh(self):
        self._typing.stop()
        self._status = ""
        self._fetch()

    def _clear_filters(self, anchor="", *, run=""):
        with QSignalBlocker(self.state), QSignalBlocker(self.search):
            self.search.clear()
            self.state.setCurrentIndex(0)
            self.state.setToolTip(self.state.currentText())
        self._reset(anchor=anchor, run=run)

    def focus_workflow(self, workflow, *, run=""):
        if not self.closed and isinstance(workflow, str) and model.ID.fullmatch(workflow):
            if run and (not isinstance(run, str) or not model.ID.fullmatch(run)):
                return
            if run and (self._writing or self._modal or self._draft or self._uncertain):
                self.w.notify(tr("请先处理工作流窗口中的编辑或待确认操作。"))
                return
            self._clear_filters(workflow, run=run)

    def _reset(self, typing=False, anchor="", offset=0, run=""):
        self._typing.stop()
        self._invalidate()
        self._clear()
        self._offset, self._anchor = offset, anchor
        self._run_id = run
        self._error = self._status = ""
        self._render()
        if typing:
            self._typing.start()
        else:
            self._fetch()

    def _move(self, delta):
        offset = self._offset + delta * _LIST
        if self._loaded and 0 <= offset < self._total:
            self._reset(offset=offset)

    def _ready(self):
        return bool(self._context and self._context == self._session() and not self._writing and self.isVisible())

    def _can_create(self):
        if self._ready() and not self._uncertain and not self._draft:
            return self._context

    def _notice_target(self):
        if self._ready():
            return self._context, id(self._uncertain), id(self._draft), self._status

    def _history(self):
        return self.detail.tabs.currentIndex() == 1

    def _target(self):
        flow = self.detail.flow
        if (not self._ready() or self._uncertain or not self._fresh or not flow
                or flow["id"] != self._selected or flow["owner"] != self._owner[2] or self._error):
            return None
        row = self.detail.run if self._history() else flow
        if not row or self._history() and (row["id"] != self._run_id or row["workflow"] != self._selected):
            return None
        data = self.s.data
        return (self._context, self._generation, self._selected, self._history(), row["id"], row["version"],
                model.source_binding(row), model.actions(row, supports_fetch(data), supports_large(data)))

    def _render(self):
        if self.closed:
            return
        ready = self._ready()
        data = self.s.data
        subject = self.detail.run if self._history() else self.detail.flow
        pinned = self._uncertain and self._uncertain[3]
        blocked = pinned and model.source_upgrade(pinned[0], data)
        flow = self.detail.flow
        locked = (self._draft and flow and self._draft.get("id") == flow["id"]
                  and self._draft["version"] == flow["version"] and "save" in flow["actions"]
                  and requires_large(flow["definition"]) and model.source_upgrade(flow["definition"], data))
        if not self._context:
            message = tr("等待服务器连接")
        elif self._writing:
            message = tr("正在确认操作结果…")
        elif blocked:
            message = tr("原操作可能已经生效。请核对最新记录，避免重复操作。") + " " + tr(blocked)
        elif self._uncertain:
            message = tr("操作结果未确认。请核对最新记录，重新提交将沿用原请求编号。")
        elif self._draft:
            message = tr(self._error or locked or model.source_upgrade(self._draft["definition"], data)
                         or self._status or "工作流尚未保存，可重新编辑。")
        elif subject and not self._error and not self._status:
            message = tr(model.source_upgrade(subject["definition"], data))
        else:
            message = tr(self._error or self._status)
        self.notice.setText(message)
        self.notice.setToolTip("<qt>" + escape(message) + "</qt>")
        self.notice.setVisible(bool(message))
        for button, visible in ((self.retry, self._uncertain), (self.reopen, self._draft and not self._uncertain),
                                (self.dismiss, self._draft or self._uncertain or self._status)):
            button.setVisible(bool(visible and not self._writing))
            button.setEnabled(ready)
        if blocked:
            self.retry.setEnabled(False)
        if locked:
            self.reopen.setEnabled(False)
        self.create.setEnabled(bool(self._can_create()))
        self.reload.setEnabled(ready)
        filtered = bool(self.state.currentData() or self.search.text())
        self.reset.setEnabled(filtered and not self._writing)
        self.previous.setEnabled(ready and self._loaded and self._offset > 0)
        self.next.setEnabled(ready and self._loaded and self._offset + _LIST < self._total)
        self.rows.setEnabled(not self._writing)
        self.search.setEnabled(not self._writing)
        self.state.setEnabled(not self._writing)
        count = tr("{} 个工作流", self._total)
        if self._total > _LIST:
            count = f"{self._offset + 1}–{self._offset + self.rows.count()} / {self._total}"
        self.count.setText(count if self._loaded else "")
        if not self._loaded:
            self.empty.setText("" if message else tr("正在读取工作流…"))
        else:
            self.empty.setText(tr("未找到匹配的工作流") if filtered else tr("暂无工作流"))
        self.results.setCurrentWidget(self.rows if self.rows.count() else self.empty)
        if self._missing:
            hint = tr("找不到此工作流，请检查筛选条件或刷新列表。")
        elif self._selected:
            hint = "" if message else tr("正在读取工作流详情…")
        elif self._loaded and not self._total and not filtered:
            hint = tr("选择“新建工作流”，用一句话描述需求或手动编排步骤。保存后可先运行一次，再决定是否启用。")
        else:
            hint = tr("选择工作流查看配置和运行历史")
        self.explanation.setText(hint)
        self.right.setCurrentWidget(self.detail if self.detail.flow else self.explanation)
        builds = self._builds()
        self.detail.render(ready, bool(self._target()), bool(self._error), supports_fetch(data), builds,
                           self._source_device(), large_supported=supports_large(data))
        if self._outputs:
            self._outputs.check()
        if self._source:
            self._source.check()
        if self._draft:
            self.detail.buttons["save"].setEnabled(False)

    def _builds(self):
        if (self._history() and self._target() and self._context[-1]
                and self.detail.flow["reason"] not in ("changed", "denied")
                and self.detail.run["reason"] != "changed"
                and self.detail.run["definition"] == self.detail.flow["definition"]):
            return _artifacts.builds(self.detail.run, self.s.data)
        return ()

    def _source_device(self):
        data = self.s.data
        if (self._history() and self._ready() and self._fresh and not self._error and not self._uncertain
                and not self._draft and supports_fetch(data)
                and all(type(data.get(k)) is int and data[k] == 1 for k in ("workflows", "workflowGithubReview"))):
            flow, run = self.detail.flow, self.detail.run
            if (flow and run and flow["id"] == self._selected == run["workflow"] and run["id"] == self._run_id
                    and flow.get("latest") and flow["latest"]["id"] == run["id"]
                    and flow["definition"] == run["definition"] and flow["reason"] not in ("changed", "denied")
                    and run["reason"] not in ("changed", "denied") and run["status"] == "waiting_user"
                    and run["trigger"] == "github" and not model.source_upgrade(run["definition"], data)):
                # A local source grant belongs to the execution device. It
                # never enables another device to mutate the owner's run.
                return data["device"]
        return ""

    def _open_source(self, link):
        if self._modal or not self._source_device():
            return
        from ._source_review import Review, target

        choice = target(self, link)
        if not choice:
            self._status = "请等待设备连接并授权"
            self._render()
            return
        dialog = self._source = Review(self, link, choice)
        self._modal = True

        def finished():
            self._source = None
            self._modal = False

        dialog.finished.connect(finished)
        dialog.open()
        dialog.load()

    def _open_outputs(self, link):
        from ._artifacts_dialog import Artifacts

        builds = self._builds()
        if self._modal or not builds or link and not any(b.link == link for b in builds):
            return
        dialog = self._outputs = Artifacts(self, builds, link)
        self._modal = True

        def finished():
            self._outputs = None
            self._modal = False

        dialog.finished.connect(finished)
        dialog.open()
        dialog.load()

    def _read(self, body, apply):
        """Only one outstanding read per endpoint. Coalesce quick selections."""
        if not self._ready():
            return
        slot = body["action"]
        if slot in self._pending:
            self._later[slot] = body, apply
            return
        context, generation = self._context, self._generation
        token = self._pending[slot] = object()

        def finish(reply=None, error=None):
            if not isValid(self) or self.closed or self._pending.get(slot) is not token:
                return
            del self._pending[slot]
            if context != self._session():
                return self._changed()
            latest = self._later.pop(slot, None)
            if latest:
                return self._read(*latest)
            if generation != self._generation or not self._ready():
                return
            if error is not None or not apply(reply):
                self._fresh = False
                self._error = _safe_error(error, _INVALID)
            self._render()

        self.s.api.post("workflows", body, finish, lambda e: finish(error=e))

    def _fetch(self):
        if self.closed:
            return
        if self._context != self._session() or self._owner != self._identity():
            return self._changed()
        self._render()
        params = dict(action="list", query=self.search.text().strip(), state=self.state.currentData() or "",
                      offset=self._offset, limit=_LIST)
        if self._anchor or self._selected:
            params["anchor"] = self._anchor or self._selected
        self._read(params, self._listed)

    @staticmethod
    def _describe(item, row):
        text = describe(row)
        item.setText(row["name"])
        item.setData(Qt.UserRole, row)
        item.setToolTip("<qt>" + escape(text).replace("\n", "<br>") + "</qt>")
        item.setData(Qt.AccessibleTextRole, text.replace("\n", " · "))

    def _listed(self, reply):
        if not model.page(reply, _LIST):
            return False
        items = reply["items"]
        positions = {row["id"]: i for i, row in enumerate(items)}
        wanted = self._anchor or self._selected
        self._offset, self._total = reply["offset"], reply["total"]
        self._loaded = True
        self._error = ""
        self._missing = bool(wanted and wanted not in positions)
        self._anchor = wanted
        index = positions.get(wanted, -1 if self._missing or not items else 0)
        with QSignalBlocker(self.rows):
            bar = self.rows.verticalScrollBar()
            first = self.rows.itemAt(QPoint(5, 1))
            marker = first.data(Qt.UserRole)["id"] if first else ""
            edge = self.rows.visualItemRect(first).top() if first else 0
            while self.rows.count() > len(items):
                self.rows.takeItem(self.rows.count() - 1)
            for i, row in enumerate(items):
                item = self.rows.item(i) or QListWidgetItem(self.rows)
                if item.data(Qt.UserRole) != row:
                    self._describe(item, row)
            self.rows.setCurrentRow(index)
            if marker in positions:
                self.rows.scrollToItem(self.rows.item(positions[marker]), QAbstractItemView.PositionAtTop)
                bar.setValue(bar.value() - edge)
            elif index >= 0:
                self.rows.scrollToItem(self.rows.item(index))
        self._choose(selected_item(self.rows))
        if items and self._focus_results and self.search.hasFocus():
            self.rows.setFocus(Qt.ShortcutFocusReason)
        self._focus_results = False
        return True

    def _choose(self, item):
        row = item.data(Qt.UserRole) if item else {}
        wid = row.get("id", "")
        if self._selected != wid:
            if self._selected and not self._draft:
                self._status = ""
            self._invalidate()
            self._selected = wid
            # A task-center link pins a specific historical run. Never substitute
            # the newest run when that record is on another page or has expired.
            self._run_offset, self._run_id = 0, self._run_id if wid and wid == self._anchor else ""
            self.detail.clear()
            if self._run_id:
                with QSignalBlocker(self.detail.tabs):
                    self.detail.tabs.setCurrentIndex(1)
        if wid:
            self._missing, self._anchor = False, ""
            if not self.detail.flow or self.detail.flow["version"] != row["version"]:
                self._fresh = False
            self._read(dict(action="detail", id=wid), self._detail)
        self._render()

    def _detail(self, reply):
        row = reply.get("workflow") if isinstance(reply, dict) else None
        if not model.workflow(row, detail=True) or row["id"] != self._selected:
            return False
        self._error = ""
        self.detail.device = self.s.data["device"]
        self.detail.display(row)
        if self._history():
            self._fetch_runs()
        else:
            self._fresh = True
        return True

    def _tab(self):
        self._invalidate()
        if self._history():
            self._fetch_runs()
        else:
            self._read(dict(action="detail", id=self._selected), self._detail)
        self._render()

    def _fetch_runs(self):
        if not self._selected or not self._history():
            return
        params = dict(action="history", id=self._selected, offset=self._run_offset, limit=_HISTORY)
        if self._run_id:
            params["anchor"] = self._run_id
        self._read(params, self._runs)

    def _move_runs(self, delta):
        offset = self._run_offset + delta * _HISTORY
        if offset >= 0:
            self._open_run("", offset)

    def _open_run(self, rid, offset=0):
        self._invalidate()
        self._run_id, self._run_offset = rid, offset
        with QSignalBlocker(self.detail.tabs):
            self.detail.tabs.setCurrentIndex(1)
        self.detail.clear_history()
        self._fetch_runs()
        self._render()

    def _runs(self, reply):
        if not model.page(reply, _HISTORY, self._selected):
            return False
        items = reply["items"]
        self._run_offset = reply["offset"]
        self._error = ""
        rid = self._run_id or (items[0]["id"] if items else "")
        selected = next((row for row in items if row["id"] == rid), None)
        self.detail.history(reply, rid)
        if selected:
            if not self.detail.run or self.detail.run["version"] != selected["version"]:
                self._fresh = False
            self._select_run(rid)
        else:
            self.detail.clear_run()
            self._fresh = False
        return True

    def _select_run(self, rid):
        if rid and self._history():
            if rid != self._run_id:
                self._invalidate()
                self._run_id = rid
                self.detail.clear_run()
            self._read(dict(action="inspect", run=rid), self._inspect)
            self._render()

    def _inspect(self, reply):
        row = reply.get("run") if isinstance(reply, dict) else None
        if not model.run(row, self._selected, detail=True) or row["id"] != self._run_id:
            return False
        self._error, self._fresh = "", True
        self.detail.inspect(row)
        return True

    def _link(self, key):
        flow = self.detail.flow
        if not self._ready() or not flow or self._selected != flow["id"]:
            return
        if key == "latest" and flow.get("latest"):
            self._open_run(flow["latest"]["id"])
        elif key == "task":
            trigger = flow["definition"]["trigger"]
            task = trigger.get("task")
            if trigger["kind"] == "task" and isinstance(task, str) and model.ID.fullmatch(task):
                self.w.open_tasks(kind="center", task=task)
        elif key == "notifications":
            self.w.open_tasks(kind="notifications", task="")
        elif key in ("placement", "maintenance", "recipes"):
            self.w.open_workflows(kind=key)

    def _ask(self, title, subject, proceed, note):
        if self._modal or not self._ready():
            return False
        target = self._notice_target()
        self._modal = True
        try:
            confirmed = confirm_action(self, tr(title), subject, tr(proceed), cancel="返回", detail=tr(note))
        finally:
            self._modal = False
        return confirmed and isValid(self) and target == self._notice_target()

    def _dismiss(self):
        if self._uncertain:
            if not self._ask("关闭未确认的请求", self._uncertain[2], "已核对",
                             "原操作可能已经生效。请核对最新记录，避免重复操作。"):
                return
            self._uncertain = None
        elif self._draft:
            if not self._ask("放弃未保存的更改", self._draft["definition"]["name"], "放弃",
                             "关闭后将无法恢复这份未保存的草稿。"):
                return
            self._draft = None
        self._status = ""
        self._render()

    def _resend(self):
        ticket = self._uncertain
        if not ticket:
            return
        pinned = ticket[3]
        if pinned and model.source_upgrade(pinned[0], self.s.data):
            return
        key = ticket[0]["action"]
        title = tr("保存工作流") if key == "save" else tr((model.FLOW.get(key) or model.RUN[key])[0])
        subject = title + "\n" + ticket[2]
        if pinned and requires_large(pinned[0]):
            subject += "\n" + trigger_summary(pinned[0]["trigger"])
            if pinned[1]:
                subject += "\n" + tr("触发提交") + " " + pinned[1]
            subject += "\n" + tr(LARGE_NOTE)
        if self._ask("重新提交", subject, "重新提交",
                     "沿用原请求编号。若服务器尚未收到请求，将按原确认内容执行。"):
            self._send(*ticket)

    def _recover(self):
        if not self._draft or self._uncertain or not self._ready():
            return
        draft, flow = self._draft, self.detail.flow
        wid = draft.get("id")
        definition = draft["definition"]
        missing = self._loaded and self._missing and self._anchor == wid
        if wid and not missing and (not flow or self._history() or wid != flow["id"]):
            self.focus_workflow(wid)
            return
        if wid and (missing or not self._target() or draft["version"] != flow["version"]
                    or "save" not in flow["actions"]):
            note = ("保留原配置。新工作流默认关闭大型 GitHub ZIP 下载，如有需要请重新勾选。"
                    if requires_large(definition) else "保留服务器上的现有配置，将草稿作为新的工作流打开。")
            if not self._ask("原工作流已变化", definition["name"], "另存为新工作流", note):
                return
            # Consent belongs to one workflow. A cancelled clone leaves the old draft intact.
            definition = deepcopy(definition)
            definition["trigger"].pop("large_archive", None)
            wid = None
        self._edit(bool(wid), definition)

    def chat_draft_blocked(self):
        # Do not replace an editor, a recoverable save or an unconfirmed write.
        if self._modal or self._draft or self._writing or self._uncertain:
            self.w.notify(tr("请先处理工作流窗口中的编辑或待确认操作。聊天输入已保留。"))
            return True
        return False

    def create_from_chat(self, prompt):
        if self.chat_draft_blocked():
            return
        if not self._can_create():
            self.w.notify(tr("请等待设备授权和连接恢复"))
            return
        self._edit(prompt=prompt)

    def _edit(self, existing=False, draft=None, *, prompt=None):
        from .editor import Editor

        if self._modal or not self._ready() or self._uncertain or self._draft and not draft:
            return
        target = self._target() if existing else self._context
        flow = self.detail.flow
        if existing and (not target or self._history() or "save" not in target[-1]):
            return
        value = draft or (flow["definition"] if existing else {})
        context, owner = self._context, self._owner
        self._modal = True
        try:
            dialog = Editor(self.w, deepcopy(value), self, prompt=prompt)
            accepted = dialog.exec() == QDialog.Accepted
            if not isValid(dialog):
                return
            result = deepcopy(dialog.value()) if accepted else None
            dialog.deleteLater()
        finally:
            self._modal = False
        if (not accepted or not isValid(self) or self._restricted() or owner != self._identity()):
            return
        if not model.definition(result):
            self._status = _INVALID
            self._render()
            return
        body = dict(action="save", definition=result)
        wid = ""
        if existing:
            wid = flow["id"]
            body.update(id=wid, version=flow["version"])
        if (not self._ready() or context != self._session() or existing and target != self._target()
                or model.source_upgrade(result, self.s.data)):
            self._draft, self._status = body, _STALE
            self._render()
            return
        self._draft = None
        self._submit(body, wid, result["name"])

    def _action(self, key):
        target = self._target()
        if not target or self._modal or key not in target[-1]:
            return
        if key == "save":
            return self._edit(True)
        flow, run = self.detail.flow, self.detail.run
        row = run if key in model.RUN else flow
        self._modal = True
        try:
            accepted = approve(self, key, flow, run)
        finally:
            self._modal = False
        if not accepted or not isValid(self) or self.closed:
            return
        if target != self._target():
            self._status = _STALE
            self._render()
            return
        body = dict(action=key, version=row["version"])
        body["run" if key in model.RUN else "id"] = row["id"]
        self._submit(body, flow["id"], row["name"])

    def _submit(self, body, wid, name):
        pinned = None
        if body["action"] == "save":
            pinned = model.source_binding(body)
        elif body["action"] in ("enable", "resume", "review", "retry"):
            row = self.detail.run if body["action"] in model.RUN else self.detail.flow
            pinned = model.source_binding(row)
        self._send(dict(body, confirm=True, requestId=uuid4().hex), wid, name, pinned)

    def _send(self, body, wid, name, pinned=None):
        """On a lost reply, retain the original payload. Never replay in the background."""
        if not self._ready() or (pinned and model.source_upgrade(pinned[0], self.s.data)):
            return
        self._invalidate()
        self._status = self._error = ""
        context = self._context
        replay = self._uncertain is not None
        self._uncertain = None
        ticket = self._writing = (body, wid, name, pinned)
        self._render()

        def finish(reply=None, error=None):
            if not isValid(self) or self.closed or self._writing is not ticket:
                return
            if context != self._session():
                return self._changed()
            self._writing = None
            if error is None and self._result(body, wid, reply, pinned):
                self._render()
                return
            status = getattr(error, "status", 0)
            if not replay and (not getattr(error, "sent", True) or 400 <= status < 500 and status not in (408, 499)):
                self._status = _safe_error(error, "未能提交操作，请刷新后重试。")
                if body["action"] == "save":
                    self._draft = body
            else:
                self._uncertain = ticket
            self._fetch()

        self.s.api.post("workflows", deepcopy(body), finish, lambda e: finish(error=e))

    def _result(self, body, wid, reply, pinned=None):
        if not isinstance(reply, dict):
            return False
        key = body["action"]
        if key == "delete":
            if reply.get("deleted") != wid:
                return False
            self._reset(offset=self._offset)
            self._status = "已删除工作流"
        elif key in model.RUN or key == "run":
            row = reply.get("run")
            if not model.run(row, wid, detail=True) or key in model.RUN and row["id"] != body["run"]:
                return False
            if (key in ("run", "resume", "review", "retry")
                    and (pinned and not pinned[1] or pinned != model.source_binding(row))):
                return False
            if self._selected == wid:
                selected = self.state.currentData()
                if (selected == "enabled" and key == "cancel"
                        or selected == "active" and row["status"] in ("failed", "completed", "cancelled")
                        or selected in ("failed", "waiting_user") and row["status"] != selected):
                    with QSignalBlocker(self.state):
                        self.state.setCurrentIndex(0)
                        self.state.setToolTip(self.state.currentText())
                self._run_id, self._run_offset = row["id"], 0
                with QSignalBlocker(self.detail.tabs):
                    self.detail.tabs.setCurrentIndex(1)
                self.detail.clear_history()
                self.detail.inspect(row)
            self._fetch()
        else:
            flow = reply.get("workflow")
            if (not model.workflow(flow, detail=True) or wid and flow["id"] != wid
                    or key == "enable" and pinned != model.source_binding(flow)):
                return False
            if key == "save":
                if not matches(body["definition"], flow["definition"]):
                    return False
                self.focus_workflow(flow["id"])
                if flow["enabled"]:
                    self._status = "已保存"
                elif requires_fetch(flow["definition"]):
                    self._status = "工作流已保存。请启用工作流，等待 GitHub 更新。"
                else:
                    self._status = "工作流已保存。当前处于停用状态，可手动运行。"
            else:
                if self._selected == wid:
                    self.detail.display(flow)
                if self.state.currentData() in ("enabled", "disabled"):
                    self.focus_workflow(wid)
                else:
                    self._fetch()
        return True
