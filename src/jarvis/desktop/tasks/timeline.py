"""Filter and inspect the server's operation timeline without exposing transcripts."""

from PySide6.QtCore import QDateTime, QLocale, QObject, QRegularExpression, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QKeySequence, QRegularExpressionValidator, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QBoxLayout, QComboBox, QDateTimeEdit, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QSizePolicy, QSplitter, QStackedWidget, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from .. import i18n
from .._selection import bind_selection, selected_row
from ..design import color, icon, tool
from ..i18n import bind, tr
from ._center_view import ROLE, Button, Caption, Reader, device
from ._runs import grant
from ._timeline_view import EventDelegate, ID, _LIMIT, describe, details, event_key, rows


def _tool(glyph, label, callback):
    button = tool(glyph, tr(label), callback)
    for key in ("accessibleName", "toolTip"):
        bind(button, key, label)
    return button


def _options(combo, choices):
    current = combo.currentData()
    with QSignalBlocker(combo):
        combo.clear()
        for key, label in choices:
            combo.addItem(label, key)
            combo.setItemData(combo.count() - 1, label, Qt.ToolTipRole)
        combo.setCurrentIndex(max(0, combo.findData(current)))
        combo.setToolTip(combo.currentText())


class Page(QWidget):
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.w, self.s = window, window.s
        self._closed = self._more = False
        self._ticket = self._chat_ids = None
        self._scope = self._session()
        self._items, self._cursors = [], [0]
        self._next = None
        self._message = ""
        self._delay = QTimer(self, singleShot=True)
        self._delay.timeout.connect(self.refresh)
        self._poll = QTimer(self, interval=5000)
        self._poll.timeout.connect(self._tick)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        bar = QHBoxLayout()
        bar.setSpacing(5)
        self.period = self._combo("按时间筛选")
        self.device = self._combo("按设备筛选")
        self.device.currentTextChanged.connect(self._device_hint)
        self.kind = self._combo("按操作类型筛选")
        self.chat = self._combo("按对话筛选")
        self.task = QLineEdit()
        self.task.setMinimumWidth(80)
        self.task.setMaxLength(32)
        self.task.setClearButtonEnabled(True)
        self.task.setValidator(QRegularExpressionValidator(QRegularExpression("[a-fA-F0-9]{0,32}"), self.task))
        bind(self.task, "accessibleName", "按任务编号筛选")
        bind(self.task, "placeholderText", "任务编号")
        bind(self.task, "toolTip", "输入任务编号前 4 位或更多字符，也会显示其子任务")
        self.task.textChanged.connect(lambda: self._reset(250))
        self.task.returnPressed.connect(self.refresh)
        for control, weight in ((self.period, 3), (self.device, 3), (self.kind, 3), (self.chat, 4), (self.task, 4)):
            bar.addWidget(control, weight)
        self.reset = _tool("restore", "清除筛选", self._clear)
        self.reload = _tool("refresh", "刷新时间线", self.refresh)
        bar.addWidget(self.reset)
        bar.addWidget(self.reload)
        layout.addLayout(bar)
        self.custom = QWidget()
        self.dates = QBoxLayout(QBoxLayout.LeftToRight, self.custom)
        self.dates.setContentsMargins(0, 0, 0, 0)
        now = QDateTime.currentDateTime()
        self.start = self._date("开始时间", now.addDays(-1))
        self.end = self._date("结束时间", now)
        self.custom.hide()
        layout.addWidget(self.custom)

        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)
        self.empty = QLabel()
        self.empty.setTextFormat(Qt.PlainText)
        self.empty.setProperty("muted", True)
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.empty.setWordWrap(True)
        self.stack.addWidget(self.empty)
        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        self.stack.addWidget(splitter)
        self.events = QListWidget()
        self.events.setMinimumWidth(230)
        self.events.setItemDelegate(EventDelegate(self.events))
        self.events.setUniformItemSizes(True)
        self.events.setMouseTracking(True)
        self.events.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.events.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        bind_selection(self.events, self._selection)
        self.events.itemActivated.connect(lambda: self._current() and self.detail.setFocus())
        bind(self.events, "accessibleName", "操作时间线")
        splitter.addWidget(self.events)
        pane = QWidget()
        pane.setMinimumWidth(180)
        right = QVBoxLayout(pane)
        right.setContentsMargins(10, 0, 0, 0)
        self.detail = Reader("操作详情")
        right.addWidget(self.detail, 1)
        actions = QHBoxLayout()
        self.focus_chat = Button("仅此对话", "chat")
        self.focus_chat.clicked.connect(self._only_chat)
        self.focus_one = Button("仅此任务", "activity")
        self.focus_one.clicked.connect(self._only_task)
        self.open_task = Button("查看任务", "newTab")
        self.open_task.clicked.connect(self._open)
        self.open_task.setProperty("primary", True)
        self.open_flow = Button("在工作流中查看", "branch")
        self.open_flow.clicked.connect(self._open_flow)
        self.open_flow.setProperty("primary", True)
        for button in (self.focus_chat, self.focus_one, self.open_task, self.open_flow):
            actions.addWidget(button)
        right.addLayout(actions)
        splitter.addWidget(pane)
        splitter.setSizes([530, 350])

        footer = QHBoxLayout()
        self.count = Caption(muted=True)
        self.previous = _tool("left", "上一页", lambda: self._move(-1))
        self.next = _tool("right", "下一页", lambda: self._move(1))
        footer.addWidget(self.count, 1)
        footer.addWidget(self.previous)
        footer.addWidget(self.next)
        layout.addLayout(footer)
        for key, action in ((QKeySequence.Refresh, self.refresh), (QKeySequence.Find, self._find)):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(action)
        self._connections = [self.s.changed.connect(self._changed)]
        if hasattr(self.s, "projects_removed"):
            self._connections.append(self.s.projects_removed.connect(self._removed))
        self.refresh_language()

    def _combo(self, label):
        combo = QComboBox()
        combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        combo.setMinimumWidth(64)
        combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        bind(combo, "accessibleName", label)
        combo.currentTextChanged.connect(combo.setToolTip)
        combo.currentIndexChanged.connect(lambda: self._reset())
        return combo

    def _date(self, label, when):
        layout = QHBoxLayout()
        self.dates.addLayout(layout)
        title = Caption(muted=True)
        bind(title, "text", label)
        field = QDateTimeEdit(when)
        # A native calendar popup's minimum width can exceed the actual
        # timestamp by more than 100 px. It opens outside this row.
        field.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        field.setMinimumWidth(166)
        field.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        field.setCalendarPopup(True)
        field.setMinimumDateTime(QDateTime.fromSecsSinceEpoch(0))
        field.setKeyboardTracking(False)
        field.dateTimeChanged.connect(lambda: self._reset(250))
        bind(field, "accessibleName", label)
        title.setBuddy(field)
        layout.addWidget(title, 1)
        layout.addWidget(field, 3)
        return field

    def _arrange_dates(self):
        width = max(field.fontMetrics().horizontalAdvance(field.text()) for field in (self.start, self.end))
        side_by_side = (self.width() - 48) * 3 // 8 >= width + 44
        self.dates.setDirection(QBoxLayout.LeftToRight if side_by_side else QBoxLayout.TopToBottom)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange_dates()

    def _chats(self):
        # Titles may be generated from the first instruction. Match only local
        # IDs, even for the chat currently shown in the main window.
        if not self._scope[-1]:
            self._chat_ids = None
            _options(self.chat, [("", tr("全部对话"))])
            return
        current = self.s.cid
        ids = [c["id"] for c in self.s.data.get("chats", ()) if ID.fullmatch(c["id"])]
        if current in ids:
            ids.remove(current)
            ids.insert(0, current)
        selected = self.chat.currentData()
        if selected and selected not in ids:
            ids.append(selected)
        key = current, ids
        if self._chat_ids != key and not self.chat.view().isVisible():
            self._chat_ids = key
            choices = [("", tr("全部对话"))]
            choices.extend((cid, (tr("当前对话") + " · " if cid == current else "") + cid[:8]) for cid in ids)
            _options(self.chat, choices)

    def refresh_language(self):
        _options(self.period, [("", tr("全部时间")), ("hour", tr("最近 1 小时")),
                               ("day", tr("最近 24 小时")), ("week", tr("最近 7 天")),
                               ("custom", tr("自定义时间"))])
        _options(self.device, [("", tr("所有设备"))] + [(role, device(role)) for role in
                                                      ("server", "windows", "mac", "unknown")])
        _options(self.kind, [("", tr("全部类型")), ("task", tr("任务")), ("workflow", tr("工作流")),
                             ("status", tr("任务状态")), ("tool", tr("调用工具")), ("agent", tr("员工任务")),
                             ("checkpoint", tr("检查点")), ("plan", tr("计划"))])
        self.start.setLocale(QLocale(i18n._active))
        self.end.setLocale(QLocale(i18n._active))
        self._arrange_dates()
        self._chat_ids = None
        self._chats()
        self.previous.setIcon(icon("right" if self.isRightToLeft() else "left"))
        self.next.setIcon(icon("left" if self.isRightToLeft() else "right"))
        for i, item in enumerate(self._items):
            self._describe(self.events.item(i), item)
        self.refresh_theme()
        self._status()

    def refresh_theme(self):
        self.custom.setStyleSheet(
            "QDateTimeEdit { border: 1px solid " + color("border") + "; border-radius: 7px; padding: 5px; }"
            "QDateTimeEdit:focus { border-color: " + color("focus") + "; }"
        )
        self.events.viewport().update()
        self._selection()

    def _find(self):
        self.task.setFocus()
        self.task.selectAll()

    def _session(self):
        s = self.s
        api = s.api
        binding = getattr(s, "_binding", None)
        ready = (self.w.s is s and s.online and not getattr(s, "authorization_lost", False)
                 and not getattr(self.w, "_locked", False) and not getattr(self.w, "_closed", False)
                 and api is not None and not getattr(api, "_closed", False)
                 and not getattr(s, "_closed", False) and (not binding or binding == s._identity(s.data)))
        origin = api, getattr(api, "base", ""), binding, s.data.get("device"), s.data.get("initialProject")
        version = s.data.get("workflowTimeline")
        reader = grant(s) if ready and type(version) is int and version == 1 else None
        roles = s.data.get("workflowTimelineRoles")
        history = bool(reader and type(roles) is int and roles == 1)
        return origin, getattr(s, "connection_epoch", 0), reader, history, ready

    def _changed(self):
        if self._closed:
            return
        old, self._scope = self._scope, self._session()
        if old != self._scope:
            if (old[0] != self._scope[0] or old[2:4] != self._scope[2:4] or getattr(self.s, "authorization_lost", False)
                    or self.w.s is not self.s or getattr(self.w, "_locked", False)):
                self._clear()
                self._chats()
            else:
                self._reset()

    def _removed(self, projects, chats):
        if not self._closed:
            if self.chat.currentData() in chats:
                with QSignalBlocker(self.chat):
                    self.chat.setCurrentIndex(0)
            self._chat_ids = None
            self._reset()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._closed:
            self._poll.start()
            self._changed()
            self.refresh()

    def hideEvent(self, event):
        self._poll.stop()
        self._delay.stop()
        self._ticket = None
        super().hideEvent(event)

    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        for connection in self._connections:
            QObject.disconnect(connection)
        self._ticket = None
        self._poll.stop()
        self._delay.stop()
        self._replace([], False)

    def _clear(self):
        self.focus_task("")

    def focus_task(self, tid):
        if self._closed or not isinstance(tid, str) or tid and not ID.fullmatch(tid):
            return
        for combo in (self.period, self.device, self.kind, self.chat):
            with QSignalBlocker(combo):
                combo.setCurrentIndex(0)
                combo.setToolTip(combo.currentText())
        with QSignalBlocker(self.task):
            self.task.setText(tid)
            self.task.setCursorPosition(0)
        self._reset()

    def _only_chat(self):
        if (item := self._current()) and item["chat"]:
            index = self.chat.findData(item["chat"])
            if index < 0:
                self.chat.addItem(item["chat"][:8], item["chat"])
                index = self.chat.count() - 1
            self.chat.setCurrentIndex(index)

    def _only_task(self):
        if (item := self._current()) and item["task"]:
            with QSignalBlocker(self.task):
                self.task.setText(item["task"])
                self.task.setCursorPosition(0)
            self._reset()

    def _open(self):
        item = self._current()
        if (item and item["kind"] != "workflow" and self._scope == self._session()
                and self._scope[-1] and not self._closed):
            self.w.open_tasks(kind="center", task=item["task"])

    def _open_flow(self):
        from ..workflows.shell import open_workflows

        item = self._current()
        if (item and item["kind"] == "workflow" and self._scope[2]
                and self._scope == self._session() and not self._closed):
            open_workflows(self.w, workflow=item["workflow"], run=item["run"])

    def _move(self, direction):
        if direction > 0 and self._items and self._more:
            self._cursors.append(self._next)
        elif direction < 0 and len(self._cursors) > 1:
            self._cursors.pop()
        else:
            return
        self._reset(paging=True)
        self.events.setFocus()

    def _reset(self, delay=0, *, paging=False):
        if self._closed:
            return
        if not paging:
            self._cursors = [0]
        self._ticket = None
        self.custom.setVisible(self.period.currentData() == "custom")
        self._message = "正在读取操作记录…" if self._scope[-1] else "连接服务器后可查看操作时间线"
        self._replace([], False)
        if self.isVisible():
            self._delay.start(delay)

    def _params(self):
        task = self.task.text().lower()
        if task and len(task) < 4:
            raise ValueError("请至少输入任务编号的前 4 位")
        query = dict(action="list", limit=_LIMIT, task=task,
                     device=self.device.currentData(), chat=self.chat.currentData())
        if self._scope[2]:
            query.update(includeRuns=True, kind=self.kind.currentData())
            if self._scope[3]:
                query["eventRoles"] = True
            if self._cursors[-1]:
                query["cursor"] = self._cursors[-1]
        else:
            query["before"] = self._cursors[-1]
        period = self.period.currentData()
        if period == "custom":
            start = self.start.dateTime().toSecsSinceEpoch()
            end = self.end.dateTime().toSecsSinceEpoch()
            if start > end:
                raise ValueError("结束时间不能早于开始时间")
            query.update(start=start, end=end + 1)
        elif period:
            seconds = {"hour": 3600, "day": 86400, "week": 604800}[period]
            query["start"] = QDateTime.currentSecsSinceEpoch() - seconds
        return query

    def _tick(self):
        if not self._delay.isActive() and not QApplication.mouseButtons() and not QApplication.activePopupWidget():
            self.refresh()

    def refresh(self):
        if self._closed or not self.isVisible():
            return
        self._changed()
        self._delay.stop()
        if not self._scope[-1] or self._ticket is not None:
            self._status()
            return
        self._chats()
        try:
            params = self._params()
        except ValueError as exc:
            self._message = str(exc)
            self._replace([], False)
            return
        ticket = self._ticket = object()
        if not self._items:
            self._message = "正在读取操作记录…"
            self._status()

        def finish(data):
            if not isValid(self) or self._ticket is not ticket or self._closed:
                return
            self._ticket = None
            if self._scope != self._session():
                self._changed()
                return
            try:
                items, more = rows(data, self._cursors[-1], query=params)
            except (KeyError, ValueError, TypeError, OverflowError):
                self._message = "暂时无法读取时间线，请刷新重试"
                self._replace([], False)
            else:
                self._next = (data["cursor"] if "includeRuns" in params else items[-1]["seq"]) if more else None
                self._message = "" if items else ("没有符合条件的操作记录"
                                                 if self.reset.isEnabled() or self._cursors[-1] else "暂无操作记录")
                self._replace(items, more)

        self.s.api.post("timeline", params, finish, lambda error: finish(None))

    @staticmethod
    def _describe(entry, item):
        summary = describe(item)
        entry.setText(summary)
        entry.setToolTip(summary)
        entry.setData(Qt.AccessibleTextRole, summary)

    def _replace(self, items, more):
        self._more = more
        if items != self._items:
            current = self._current()
            bar = self.events.verticalScrollBar()
            top = bar.value()
            with QSignalBlocker(self.events):
                self.events.clear()
                selected = -1 if self._items and not current else 0
                self._items = items
                for i, item in enumerate(items):
                    entry = QListWidgetItem()
                    self._describe(entry, item)
                    entry.setData(ROLE, item)
                    self.events.addItem(entry)
                    if current and event_key(item) == event_key(current):
                        selected = i
                if items:
                    self.events.setCurrentRow(selected)
                    bar.setValue(top if current else 0)
            self._selection()
        self._status()

    def _current(self):
        index = selected_row(self.events)
        return self._items[index] if 0 <= index < len(self._items) else None

    def _selection(self):
        item = self._current()
        for button in (self.focus_chat, self.focus_one, self.open_task, self.open_flow):
            button.setDown(False)
        flow = bool(item and item["kind"] == "workflow")
        self.focus_chat.setEnabled(bool(item and item["chat"] and item["chat"] != self.chat.currentData()))
        self.focus_one.setEnabled(bool(item and item["task"] and item["task"] != self.task.text().lower()))
        self.open_task.setVisible(not flow)
        self.open_task.setEnabled(bool(item and not flow))
        self.open_flow.setVisible(flow)
        self.open_flow.setEnabled(flow)
        if item:
            self.detail.show_text(event_key(item), details(item, self.isRightToLeft()), formatted=True)
        else:
            self.detail.show_text("", "")

    def _device_hint(self):
        mixed = self._scope[2] and self.kind.currentData() in ("", "workflow")
        note = tr("工作流步骤按当前登记设备筛选。") if mixed else ""
        if mixed and self._scope[3]:
            note = tr("工作流步骤按当时分派的设备筛选，旧记录按当前登记设备筛选。")
        self.device.setToolTip("\n".join(filter(None, (self.device.currentText(), note))))
        self.device.setAccessibleDescription(note)

    def _status(self):
        online = self._scope[-1]
        self.kind.setVisible(bool(self._scope[2]))
        self._device_hint()
        self.stack.setCurrentIndex(int(bool(self._items)))
        self.empty.setText(tr(self._message) if online else tr("连接服务器后可查看操作时间线"))
        self.count.setText(tr("第 {} 页 · {} 条记录 · 本地时间", len(self._cursors), len(self._items)) if self._items
                           else tr("仅显示已记录的操作，时间为本地时间"))
        self.previous.setEnabled(online and len(self._cursors) > 1)
        self.next.setEnabled(online and self._more)
        self.reset.setEnabled(bool(self.period.currentData() or self.device.currentData() or self.kind.currentData()
                                   or self.chat.currentData() or self.task.text()))
        self.reload.setEnabled(online and self._ticket is None)
