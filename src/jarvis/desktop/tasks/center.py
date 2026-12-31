"""Native, server-paged cross-device task center."""
import re
from uuid import uuid4

from PySide6.QtCore import QEvent, QObject, QPoint, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QBoxLayout, QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QSizePolicy, QSplitter, QStackedWidget, QStyledItemDelegate,
    QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from .._selection import bind_selection, selected_item
from ..design import confirm_action, icon, plain_tooltip, protect_ime, tool
from ..i18n import bind, tr
from ..services.changes import version
from . import _runs
from ._center_view import (
    ACTIONS, ACTIVE, KINDS, ROLE, STATES, Caption, Detail, TaskDelegate, describe, device, line, name,
)


_LIMIT = 50
_TARGET_FIELDS = ("version", "status", "actions", "review", "turn", "chat", "project")
_ID = re.compile("[0-9a-f]{32}")
_UNKNOWN = "操作结果未确认，请先核对最新状态和执行日志。"


def _valid(task, detail=False):
    """Fail closed on malformed identifiers and on unknown approval semantics."""
    def strings(row, *keys):
        return isinstance(row, dict) and all(isinstance(row.get(k), str) for k in keys)

    if (not strings(task, "id", "chat", "project", "turn", "parent", "status", "name", "kind",
                    "role", "chatTitle", "projectName", "device", "target", "reason", "version")
            or not all(_ID.fullmatch(task[key]) for key in ("id", "chat", "project"))
            or any(task[key] and not _ID.fullmatch(task[key]) for key in ("turn", "parent"))
            or task["status"] not in STATES or task["kind"] not in KINDS or task["kind"] == "workflow"
            or "updated" not in task
            or not isinstance(task.get("staff"), list)
            or not all(strings(person, "id", "name", "role", "status", "device") for person in task["staff"])):
        return False
    if not detail:
        return True
    amount = task.get("deliveryCount", 0)
    if (type(amount) is not int or not 0 <= amount <= 16
            or amount and (task["kind"] != "turn" or task["turn"] != task["id"])):
        return False
    if "deliveryIds" in task:
        ids = task["deliveryIds"]
        if (task["kind"] != "agent" or task["status"] != "completed" or not task["turn"]
                or task["turn"] != task["parent"] or not isinstance(ids, list) or not 0 < len(ids) <= 16
                or not all(isinstance(v, str) and _ID.fullmatch(v) for v in ids) or len(set(ids)) != len(ids)):
            return False
    return (strings(task, "checkpoint", "result") and type(task.get("review")) is bool
            and isinstance(task.get("actions"), list) and all(
                isinstance(k, str) and k in ACTIONS for k in task["actions"])
            and (not task["actions"] or bool(task["version"]))
            and isinstance(task.get("logs"), list) and all(
                strings(r, "text") and isinstance(r.get("outcome", ""), str) for r in task["logs"])
            and isinstance(task.get("links"), list) and all(
                strings(r, "kind", "id", "title") and _ID.fullmatch(r["id"]) for r in task["links"]))


def _page(reply, runs=False):
    if not isinstance(reply, dict):
        return False
    rows = reply.get("items")
    return (isinstance(rows, list) and len(rows) <= _LIMIT and all(
                runs and _runs.valid_summary(r) if isinstance(r, dict) and r.get("kind") == "workflow"
                else _valid(r) for r in rows)
            and len({r["id"] for r in rows}) == len(rows)
            and all(type(reply.get(k)) is int and 0 <= reply[k] < 2**53 for k in ("total", "offset"))
            and len(rows) == min(_LIMIT, max(0, reply["total"] - reply["offset"]))
            and isinstance(reply.get("counts"), dict)
            and all(type(reply["counts"].get(k)) is int and reply["counts"][k] >= 0 for k in STATES))


def _tool(glyph, label, callback):
    button = tool(glyph, tr(label), callback)
    for field in ("toolTip", "accessibleName"):
        bind(button, field, label)
    return button


def _placeholder():
    label = QLabel()
    label.setTextFormat(Qt.PlainText)
    label.setProperty("muted", True)
    label.setAlignment(Qt.AlignCenter)
    label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
    label.setWordWrap(True)
    label.setContentsMargins(12, 4, 12, 4)
    return label


class Page(QWidget):
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.w, self.s = window, window.s
        self.closed = self._confirming = False
        self._context = self._session()
        self._owner = self._identity()
        self._focus_results = False
        self._pending, self._later = {}, {}
        self._writing = None
        self._uncertain = {}
        self._generation = 0
        self._offset = self._total = 0
        self._counts = self._chat_options = None
        self._selected = self._anchor = ""
        self._fresh = self._loaded = self._missing = False
        self._issue = self._warning = ""
        self._poll = QTimer(self)
        self._poll.setInterval(5000)
        self._poll.timeout.connect(self._tick)
        self._typing = QTimer(self)
        self._typing.setSingleShot(True)
        self._typing.timeout.connect(self._fetch)
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)
        self.header = QBoxLayout(QBoxLayout.TopToBottom)
        self.header.setSpacing(6)
        row = QHBoxLayout()
        row.setSpacing(5)
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setMaxLength(160)
        self.search.addAction(icon("search", 16, "muted"), QLineEdit.LeadingPosition)
        self.search.setMinimumWidth(105)
        protect_ime(self.search)
        self.search.installEventFilter(self)
        self.search.textChanged.connect(lambda text: self._reset(typing=bool(text)))
        self.search.returnPressed.connect(self._search_now)
        row.addWidget(self.search, 1)
        self.reset = _tool("restore", "清除筛选", self._clear_filters)
        self.reload = _tool("refresh", "刷新任务", self.refresh)
        row.addWidget(self.reset)
        row.addWidget(self.reload)
        self.header.addLayout(row, 4)
        filters = QHBoxLayout()
        filters.setSpacing(6)
        self.status = self._combo("按状态筛选")
        self.role = self._combo("按执行设备筛选")
        self.kind = self._combo("按任务类型筛选")
        for combo in (self.status, self.role, self.kind):
            filters.addWidget(combo, 1)
        self.header.addLayout(filters, 6)
        root.addLayout(self.header)
        self.notice = Caption()
        self.notice.setObjectName("notice")
        root.addWidget(self.notice)
        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        root.addWidget(self.splitter, 1)
        pane = QWidget()
        pane.setMinimumWidth(190)
        left = self.left = QVBoxLayout(pane)
        left.setSpacing(6)
        left.setContentsMargins(0, 0, 9, 0)
        self.chat = self._combo("按对话筛选")
        self.chat.view().setTextElideMode(Qt.ElideMiddle)
        left.addWidget(self.chat)
        self.rows = QListWidget()
        self.rows.setItemDelegate(TaskDelegate(self.rows))
        self.rows.setUniformItemSizes(True)
        self.rows.setMouseTracking(True)
        self.rows.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.rows.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.rows.setSelectionMode(QAbstractItemView.SingleSelection)
        bind_selection(self.rows, self._selected_row, guard_click=True)
        self.rows.itemActivated.connect(self._focus_detail)
        bind(self.rows, "accessibleName", "任务列表")
        self.result_stack = QStackedWidget()
        self.empty = _placeholder()
        self.result_stack.addWidget(self.rows)
        self.result_stack.addWidget(self.empty)
        left.addWidget(self.result_stack, 1)
        pager = QHBoxLayout()
        self.count = Caption(muted=True)
        self.previous = _tool("left", "上一页", lambda: self._move(-1))
        self.next = _tool("right", "下一页", lambda: self._move(1))
        pager.addWidget(self.count, 1)
        pager.addWidget(self.previous)
        pager.addWidget(self.next)
        left.addLayout(pager)
        self.splitter.addWidget(pane)
        self.detail = Detail(self._target)
        self.detail.action.connect(self._action)
        self.detail.linked.connect(self.focus_task)
        self.detail_stack = QStackedWidget()
        self.detail_stack.setMinimumWidth(290)
        self.hint = _placeholder()
        self.detail_stack.addWidget(self.hint)
        self.detail_stack.addWidget(self.detail)
        self.run_detail = _runs.RunDetail(self)
        self.detail_stack.addWidget(self.run_detail)
        self.splitter.addWidget(self.detail_stack)
        self.splitter.setSizes([330, 520])
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 1)
        for sequence, action in ((QKeySequence.Find, self._find), (QKeySequence.Refresh, self.refresh)):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(action)
        self._connection = self.s.changed.connect(self._changed)
        self.refresh_language()

    def _combo(self, label):
        combo = QComboBox()
        combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        combo.setMinimumWidth(72)
        combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        combo.setItemDelegate(QStyledItemDelegate(combo))
        combo.setLabelDrawingMode(QComboBox.LabelDrawingMode.UseDelegate)
        combo.view().setProperty("wrapItemTips", True)
        combo.view().setMinimumWidth(245)
        bind(combo, "accessibleName", label)
        combo.currentIndexChanged.connect(self._reset)
        combo.currentTextChanged.connect(combo.setToolTip)
        return combo

    @staticmethod
    def _options(combo, choices):
        current = combo.currentData()
        icons = {}
        with QSignalBlocker(combo):
            combo.clear()
            for key, label, glyph in choices:
                if glyph not in icons:
                    icons[glyph] = icon(glyph, 16, "muted")
                combo.addItem(icons[glyph], label, key)
                combo.setItemData(combo.count() - 1, label, Qt.ToolTipRole)
            combo.setCurrentIndex(max(0, combo.findData(current)))
            combo.setToolTip(combo.currentText())

    def _chats(self):
        if self.chat.view().isVisible() or self._restricted():
            return
        chats = self.s.data.get("chats", ())
        # State is ordered by recent activity. Do not rebuild every chat option
        # when another device merely posts a new message.
        titles = {r["id"]: (line(r["title"]), bool(r.get("archived"))) for r in chats}
        if self._chat_options == titles:
            return
        self._chat_options = titles
        choices = [("", tr("全部对话"), "chat")]
        for cid, (title, archived) in titles.items():
            choices.append((cid, f"{title}  ·  {cid[:8]}", "archive" if archived else "chat"))
        current = self.chat.currentData()
        if current and current not in titles:
            choices.append((current, current[:8], "chat"))
        self._options(self.chat, choices)

    def _statuses(self):
        counts = self._counts
        choices = [("", tr("全部状态"), "outline"), ("active", tr("未结束"), "activity")]
        choices.extend((key, tr(label), glyph) for key, (label, glyph, _) in STATES.items())
        if counts:
            totals = {"": sum(counts[k] for k in STATES), "active": sum(counts[k] for k in ACTIVE), **counts}
            choices = [(k, f"{title}  ·  {totals[k]}", glyph) for k, title, glyph in choices]
        self._options(self.status, choices)

    def refresh_language(self):
        self._chat_options = None
        self._chats()
        self._statuses()
        self._options(self.role, [("", tr("所有设备"), "devices")] + [
            (k, device(k), k) for k in ("server", "mac", "windows")])
        self._kinds()
        rtl = self.isRightToLeft()
        self.left.setContentsMargins(9 if rtl else 0, 0, 0 if rtl else 9, 0)
        self.previous.setIcon(icon("right" if rtl else "left"))
        self.next.setIcon(icon("left" if rtl else "right"))
        for i in range(self.rows.count()):
            item = self.rows.item(i)
            self._describe(item, item.data(ROLE))
        self.detail.refresh_language()
        self.run_detail.refresh_language()
        self._render()

    def _kinds(self):
        prompt = "搜索任务、对话、项目、员工或工作流" if self._owner[-1] else "搜索任务、对话、项目或员工"
        bind(self.search, "placeholderText", prompt)
        bind(self.search, "accessibleName", prompt)
        self._options(self.kind, [("", tr("所有类型"), "outline")] + [
            (k, tr(title), glyph) for k, (title, glyph) in KINDS.items() if k != "workflow" or self._owner[-1]])

    def refresh_theme(self):
        self.rows.viewport().update()
        self.detail.refresh_theme()
        self.run_detail.refresh_theme()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        narrow = event.size().width() < 820
        self.header.setDirection(QBoxLayout.TopToBottom if narrow else QBoxLayout.LeftToRight)

    def eventFilter(self, obj, event):
        if (obj is self.search and event.type() == QEvent.KeyPress and not event.modifiers()
                and not self.search._ime_guard.composing):
            if event.key() == Qt.Key_Escape and self.search.text():
                self.search.clear()
                return True
            if event.key() == Qt.Key_Down:
                self._search_now()
                return True
        return super().eventFilter(obj, event)

    def _find(self):
        self.search.setFocus(Qt.ShortcutFocusReason)
        self.search.selectAll()

    def _search_now(self):
        if self._typing.isActive():
            self._typing.stop()
            self._fetch()
        if self.rows.count():
            self.rows.setFocus(Qt.ShortcutFocusReason)
        else:
            self._focus_results = True

    def _focus_detail(self):
        if self.run_detail.isVisible():
            self.run_detail.reader.setFocus(Qt.ShortcutFocusReason)
        elif self.detail.isVisible():
            self.detail.tabs.currentWidget().setFocus(Qt.ShortcutFocusReason)

    def _restricted(self):
        return (self.closed or self.w.s is not self.s or self.s.authorization_lost
                or getattr(self.w, "_locked", False) or getattr(self.w, "_closed", False)
                or getattr(self.s.api, "_closed", False))

    def _identity(self):
        grant = _runs.grant(self.s)
        return self.s.api, getattr(self.s, "_binding", None), grant[:2] if grant else None

    def _session(self):
        if self._restricted() or not self.s.online:
            return None
        return self.s.api, self.s.connection_epoch, getattr(self.s, "_binding", None), _runs.grant(self.s)

    def _changed(self):
        context = self._session()
        owner = self._identity()
        if context == self._context and owner == self._owner and not self._restricted():
            return
        self._context = context
        self._invalidate()
        self._pending.clear()
        if self._writing:
            self._warning = tr(_UNKNOWN)
            self._writing = None
        different = (owner[0] is not self._owner[0] or self._owner[1] and owner[1] != self._owner[1]
                     or owner[2] != self._owner[2])
        self._owner = owner
        if self._restricted() or different:
            self._clear_rows()
            self._counts = self._chat_options = None
            self._statuses()
            self._kinds()
            with QSignalBlocker(self.chat):
                self.chat.clear()
                self.chat.setToolTip("")
            with QSignalBlocker(self.search):
                self.search.clear()
            self._anchor = ""
            self._issue = self._warning = ""
            self._uncertain.clear()
        self._render()
        if context:
            self._fetch()

    def showEvent(self, event):
        super().showEvent(event)
        if not self.closed:
            self._poll.start()
            self._fetch()

    def hideEvent(self, event):
        self._poll.stop()
        self._typing.stop()
        if self.run_detail.run:
            self._fresh = False
        super().hideEvent(event)

    def shutdown(self):
        if not self.closed:
            self.closed = True
            QObject.disconnect(self._connection)
            self._poll.stop()
            self._typing.stop()
            self._invalidate()
            self._pending.clear()
            self._uncertain.clear()
            self.run_detail.clear()

    def _tick(self):
        if (not self._pending and not self._typing.isActive() and not self._confirming
                and not QApplication.mouseButtons() and not QApplication.activePopupWidget()):
            self._fetch()

    def refresh(self):
        self._typing.stop()
        self._warning = ""
        self._fetch()

    def _clear_filters(self, anchor=""):
        if not anchor and self._missing and self.reset.isEnabled():
            anchor = self._anchor
        for combo in (self.status, self.role, self.chat, self.kind):
            with QSignalBlocker(combo):
                combo.setCurrentIndex(0)
                combo.setToolTip(combo.currentText())
        with QSignalBlocker(self.search):
            self.search.clear()
        self._reset(anchor=anchor)

    def focus_task(self, tid):
        if isinstance(tid, str) and _ID.fullmatch(tid):
            self._clear_filters(tid)

    def _invalidate(self):
        self._generation += 1
        self._later.clear()
        self._fresh = self._focus_results = False

    def _clear_rows(self):
        with QSignalBlocker(self.rows):
            self.rows.clear()
        self._selected = ""
        self._total = self._offset = 0
        self.detail.clear()
        self.run_detail.clear()
        self._loaded = self._missing = self._fresh = False

    def _reset(self, *_args, typing=False, anchor="", offset=0):
        self._typing.stop()
        if self.kind.currentData() == "workflow" and self.chat.currentData():
            with QSignalBlocker(self.chat):
                self.chat.setCurrentIndex(0)
                self.chat.setToolTip(self.chat.currentText())
        self._invalidate()
        self._clear_rows()
        self._offset, self._anchor = offset, anchor
        self._issue = ""
        self._render()
        if typing:
            self._typing.start(240)
        else:
            self._fetch()

    def _move(self, delta):
        offset = self._offset + delta * _LIMIT
        if self._loaded and 0 <= offset < self._total:
            self._reset(offset=offset)

    def _render(self):
        if self.closed:
            return
        if not self._context:
            message = tr("等待服务器连接")
        elif self._writing:
            message = tr("正在确认操作结果…")
        else:
            message = self._warning or self._issue
        self.notice.setText(message)
        self.notice.setVisible(bool(message))
        self.chat.setEnabled(self.kind.currentData() != "workflow")
        self.reset.setEnabled(bool(self.search.text() or any(
            combo.currentData() for combo in (self.chat, self.role, self.kind, self.status))))
        self.reload.setEnabled(not self._writing and bool(self._context))
        self.previous.setEnabled(self._loaded and self._offset > 0)
        self.next.setEnabled(self._loaded and self._offset + _LIMIT < self._total)
        total = tr("{} 个任务", self._total)
        if self._total > _LIMIT:
            total = f"{self._offset + 1} – {self._offset + self.rows.count()} / {self._total}"
        self.count.setText(total if self._loaded else "")
        if not self._loaded:
            self.empty.setText("" if message else tr("正在加载任务…"))
        elif self.reset.isEnabled():
            self.empty.setText(tr("没有符合筛选条件的任务"))
        else:
            self.empty.setText(tr("暂无任务"))
        self.result_stack.setCurrentWidget(self.rows if self.rows.count() else self.empty)
        if self._missing:
            hint = (tr("该任务不在当前筛选结果中，清除筛选后可重新定位。") if self.reset.isEnabled()
                    else tr("找不到指定任务，可能已被移除。"))
        elif self._selected:
            hint = "" if message else tr("正在加载任务详情…")
        else:
            hint = tr("选择任务查看详情")
        self.hint.setText(hint)
        self.detail_stack.setCurrentWidget(self.run_detail if self.run_detail.run else self.detail if self.detail.task else self.hint)
        self.run_detail.render()
        ready = bool(self._target())
        for button in self.detail.buttons.values():
            button.setEnabled(ready)

    def _target(self):
        task = self.detail.task
        item = selected_item(self.rows)
        if (task and item and item.data(ROLE)["id"] == self._selected
                and not self._writing and self._fresh and self._context
                and self._context == self._session() and task["id"] == self._selected):
            return (self._context, self._generation, self._selected, task["version"],
                    tuple(task["actions"]), task["review"], task["status"], task["turn"],
                    task["chat"], task["project"], task.get("deliveryCount", 0), tuple(task.get("deliveryIds", ())))

    def _read(self, params, handle):
        """One outstanding read per kind. Rapid selection changes retain just the latest."""
        context = self._context
        if not context or self._writing or self.closed or not self.isVisible():
            return
        inspect = params["action"] == "inspect"
        slot = "detail" if inspect else params["action"]
        expected = "run:" + params["run"] if inspect else params.get("id")
        if slot in self._pending:
            self._later[slot] = params, handle
            return
        generation = self._generation
        ticket = self._pending[slot] = object()

        def finish(reply=None, error=None):
            if not isValid(self) or self.closed or self._pending.get(slot) is not ticket:
                return
            del self._pending[slot]
            if context != self._session():
                return self._changed()
            later = self._later.pop(slot, None)
            if later:
                return self._read(*later)
            if generation != self._generation or slot == "detail" and expected != self._selected:
                return
            if error is not None or not handle(reply):
                self._issue = str(error) if error and not inspect else tr("无法读取任务数据，请刷新后重试")
                self._fresh = False
            self._render()

        context[0].post("workflows" if inspect else "tasks", params, finish, lambda error: finish(error=error))

    def _fetch(self):
        if self._context != self._session():
            return self._changed()
        if not self._context or not self.isVisible() or self._writing:
            return
        self._chats()
        params = dict(action="list", query=self.search.text().strip(), status=self.status.currentData() or "",
                      role=self.role.currentData() or "", kind=self.kind.currentData() or "",
                      chat=self.chat.currentData() or "", offset=self._offset, limit=_LIMIT,
                      anchor=self._anchor or self._selected)
        if self._context[-1] and not params["chat"] and params["kind"] in ("", "workflow"):
            params["includeRuns"] = True
        self._read(params, lambda reply: self._received(reply, params["anchor"]))

    @staticmethod
    def _describe(item, task):
        info = describe(task)
        item.setText(name(task))
        item.setToolTip(plain_tooltip(info))
        item.setData(Qt.AccessibleTextRole, info.replace("\n", " · "))
        item.setData(ROLE, task)

    def _received(self, reply, anchor):
        if not _page(reply, bool(self._context and self._context[-1] and not self.chat.currentData()
                                 and self.kind.currentData() in ("", "workflow"))):
            return False
        rows = reply["items"]
        positions = {row["id"]: i for i, row in enumerate(rows)}
        if self._loaded and QApplication.mouseButtons():
            # A press can start after the poll was sent. Leave rows in place
            # until the next poll, but disarm a changed or removed target now.
            item = selected_item(self.rows)
            if item:
                current = self.detail.task or item.data(ROLE)
                index = positions.get(self._selected)
                if index is None or any(current.get(k) != rows[index].get(k) for k in _TARGET_FIELDS):
                    self._invalidate()
            return True
        wanted = self._anchor or self._selected
        if wanted and wanted != anchor and wanted not in positions:
            # The user chose a different row while a busy list crossed a page boundary.
            self._fetch()
            return True
        self._issue = ""
        initial = not self._loaded
        follow_top = not initial and not self._anchor and self._offset == reply["offset"] == 0
        self._loaded = True
        self._offset, self._total = reply["offset"], reply["total"]
        if self._counts != reply["counts"] and not self.status.view().isVisible():
            self._counts = reply["counts"]
            self._statuses()
        if not rows and self._total and self._offset:
            self._reset(offset=((self._total - 1) // _LIMIT) * _LIMIT)
            return True
        self._missing = bool(wanted and wanted not in positions)
        self._anchor = wanted if self._missing else ""
        # Default to the first result only on initial load. Polling must not
        # re-arm actions after an explicit deselection.
        index = positions.get(wanted, 0 if initial and rows and not self._missing else -1)
        with QSignalBlocker(self.rows):
            bar = self.rows.verticalScrollBar()
            pos = bar.value()
            current = selected_item(self.rows)
            viewport = self.rows.viewport().rect()
            shown = viewport.intersected(self.rows.visualItemRect(current)).height() if current else viewport.height()
            top = self.rows.itemAt(QPoint(5, 0))
            marker = top.data(ROLE)["id"] if top else ""
            edge = self.rows.visualItemRect(top).top() if top else 0
            while self.rows.count() > len(rows):
                self.rows.takeItem(self.rows.count() - 1)
            for i, row in enumerate(rows):
                item = self.rows.item(i) or QListWidgetItem(self.rows)
                if item.data(ROLE) != row:
                    self._describe(item, row)
            self.rows.setCurrentRow(index)
            if follow_top and pos == bar.minimum():
                # Follow the first page without changing the selected task.
                self.rows.scrollToTop()
            elif marker in positions:
                item = self.rows.item(positions[marker])
                self.rows.scrollToItem(item, QAbstractItemView.PositionAtTop)
                bar.setValue(bar.value() - edge)
                # Keep a moved selection in view, but respect manual scrolling away.
                if index >= 0:
                    item = self.rows.item(index)
                    if viewport.intersected(self.rows.visualItemRect(item)).height() < shown:
                        self.rows.scrollToItem(item)
            elif index >= 0:
                self.rows.scrollToItem(self.rows.item(index))
            else:
                bar.setValue(pos)
        self._selected_row()
        if rows and self._focus_results and self.search.hasFocus():
            self.rows.setFocus(Qt.ShortcutFocusReason)
        self._focus_results = False
        return True

    def _selected_row(self):
        item = selected_item(self.rows)
        row = item.data(ROLE) if item else {}
        tid = row.get("id", "")
        if tid != self._selected:
            self._selected = tid
            self.detail.clear()
            self.run_detail.clear()
            self._fresh = False
        if tid:
            self._missing = False
            self._anchor = ""
            current = self.run_detail.run or self.detail.task
            fields = ("version",) if self.run_detail.run else _TARGET_FIELDS
            if not current or any(current.get(k) != row.get(k) for k in fields):
                self._fresh = False
            if row["kind"] == "workflow":
                self._read(dict(action="inspect", run=tid[4:]), lambda reply: self._inspect(reply, row))
            else:
                self._read(dict(action="detail", id=tid), self._detail)
        else:
            self._later.pop("detail", None)
        self._render()

    def _inspect(self, reply, row):
        if row["id"] != self._selected or not self.run_detail.inspect(reply, row):
            return False
        self._issue = ""
        self._fresh = True
        return True

    def _detail(self, reply):
        task = reply.get("task") if isinstance(reply, dict) else None
        if not _valid(task, True) or task["id"] != self._selected:
            return False
        self._issue = ""
        self._fresh = True
        if "deliveryIds" in task:
            task = dict(task, deliveryCount=len(task["deliveryIds"]))
        self.detail.display(task)
        return True

    def _confirm(self, key, task):
        if key == "continue" and not task["review"]:
            return True
        if key == "cancel":
            note = (tr("将从队列中移除这条消息并删除已上传的待发附件。不影响原文件。")
                    if task["kind"] == "queued" else tr("取消后将停止后续工作。已经发生的更改不会撤销。"))
        elif key == "pause":
            note = (tr("暂停后，本对话的待发队列将暂停发送。") if task["kind"] == "queued"
                    else tr("将中断当前执行并保留检查点。已完成的操作不会撤销。"))
        elif task["review"]:
            note = tr("请先核对已有结果。继续时会检查上次执行情况，必要时新建一轮对话处理未完成的工作。")
        else:
            note = tr("将重新尝试未完成的工作，请先核对已有结果。")
        caption = tr(ACTIONS[key][0])
        subject = "\n".join((name(task)[:180], tr("所属对话") + "  " + line(task["chatTitle"])[:100],
                             tr("任务编号") + "  " + task["id"][:8]))
        self._confirming = True
        try:
            return confirm_action(self, caption, subject, caption, cancel="返回", detail=note)
        finally:
            self._confirming = False

    def _action(self, key):
        target, task = self._target(), self.detail.task
        if not target or not self.isVisible() or self._confirming:
            return
        if key in ("timeline", "snapshots"):
            tid = task["turn"] if key == "snapshots" else task["id"]
            if tid:
                self.w.open_tasks(kind=key, task=tid)
            return
        if key == "chat":
            return self._chat(task, target)
        if key == "delivery" and task.get("deliveryCount"):
            from ..office.delivery import display
            return display(self.w, task["turn"], chat=task["chat"], project=task["project"],
                           parent=self.window(), receipts=tuple(task.get("deliveryIds", ())))
        if (key not in ACTIONS or key not in task["actions"] or task["kind"] == "agent"
                or not self._confirm(key, task) or not isValid(self) or self.closed or not self.isVisible()):
            return
        if target != self._target():
            self._warning = tr("任务状态已变化，请确认最新进度")
            self._render()
            return
        self._submit(key, target, task)

    def _submit(self, key, target, task, *, workflow=False):
        # A lost reply may already have committed. Only a deliberate new click can
        # retry the exact original envelope, including its idempotency key.
        selected = "run:" + task["id"] if workflow else task["id"]
        identity = selected, task["version"], key
        if workflow:
            identity += (_runs.source_proof(task),)
        body = self._uncertain.get(identity)
        if not body:
            body = dict(action=key, version=task["version"], requestId=uuid4().hex, confirm=True)
            body["run" if workflow else "id"] = task["id"]
        self._uncertain[identity] = body
        self._invalidate()
        self._warning = ""
        ticket = self._writing = object()
        generation = self._generation
        self._render()

        def finish(reply=None, error=None):
            if not isValid(self) or self.closed or self._writing is not ticket:
                return
            if target[0] != self._session():
                return self._changed()
            self._writing = None
            result = reply.get("task") if isinstance(reply, dict) else None
            current = generation == self._generation and self._selected == selected
            valid = _runs.valid_receipt(reply, task) if workflow else _valid(result, True)
            if error is not None or not valid:
                status = getattr(error, "status", 0)
                if not getattr(error, "sent", True) or 400 <= status < 500 and status not in (408, 499):
                    self._uncertain.pop(identity, None)
                    self._warning = _runs.error_message(error) if workflow else str(error)
                else:
                    self._warning = tr(_UNKNOWN)
            else:
                self._uncertain.pop(identity, None)
                if current and workflow:
                    item = selected_item(self.rows)
                    if item:
                        self._inspect(reply, item.data(ROLE))
                elif current and result["id"] != task["id"]:
                    self.focus_task(result["id"])
                elif current:
                    self._detail(reply)
            self.s.refresh()
            self._render()
            if generation == self._generation or not current:
                self._fetch()

        self._context[0].post("workflows" if workflow else "tasks", body, finish, lambda error: finish(error=error))

    def _chat(self, task, target):
        cid, pid, turn = task["chat"], task["project"], task["turn"]

        def record():
            return next((c for c in self.s.data["chats"] if c["id"] == cid and c["project"] == pid), None)

        def reveal():
            w, s, dialog = self.w, self.s, self.window()
            if isinstance(dialog, QDialog) and not dialog.close():
                return
            # Closing the host may already have detached this page.
            if (isValid(w) and w.s is s and not getattr(w, "_locked", False) and not getattr(w, "_closed", False)
                    and s.online and not s.authorization_lost
                    and target[0] == (s.api, s.connection_epoch, getattr(s, "_binding", None), _runs.grant(s))):
                w.set_office(False)
                w.reveal_chat()
                w.s.select(cid, pid, turn)

        chat = record()
        if not chat:
            self._warning = tr("对话已变化，请刷新后重试")
            self.s.refresh()
            self._render()
            return
        if not chat.get("archived"):
            return reveal()

        # Session.select deliberately skips archived conversations. Restore only
        # the explicitly approved chat version, never a later replacement.
        stamp = version(chat, "archived")
        self._confirming = True
        try:
            approved = confirm_action(self, tr("恢复对话"), line(chat["title"])[:180], tr("恢复并打开"),
                                      detail=tr("此对话已归档。恢复后会重新显示在对话列表中。"))
        finally:
            self._confirming = False
        if not approved or not isValid(self) or self.closed or target != self._target():
            return
        if not stamp or version(record(), "archived") != stamp:
            self._warning = tr("对话状态已变化，请重新核对")
            self._render()
            return
        ticket = self._writing = object()
        self._render()

        def finish(result=None, error=None):
            if not isValid(self) or self.closed or self._writing is not ticket:
                return
            self._writing = None
            if target[0] != self._session():
                return self._changed()
            if error:
                self._warning = str(error)
            elif self.isVisible() and self._target() == target:
                if record() and version(record(), "archived") in (stamp, result.get("version")):
                    return reveal()
                self._warning = tr("对话状态已变化，请重新核对")
            self._render()
            self.s.refresh()
            self._fetch()

        self.w.submit_change(chat, "archived", False, finish, lambda error: finish(error=error))
