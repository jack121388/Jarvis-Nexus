"""The current conversation's queue, just above the composer."""

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea,
    QSizePolicy, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ..i18n import bind, tr
from ..design import confirm_action, icon, tool
from . import pending


_HEIGHT = 30


def _flat(text=""):
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.setProperty("flat", True)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFixedHeight(28)
    return button


def _layout(kind, parent):
    layout = kind(parent)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    return layout


class _Row(QWidget):
    def __init__(self, strip):
        super().__init__()
        self.strip = strip
        self._pressed = {}
        self._text = self._meta = self._compact = self._brief = ""
        self._elide = Qt.TextElideMode.ElideRight
        self.setFixedHeight(_HEIGHT)
        line = _layout(QHBoxLayout, self)
        self.edit = _flat()
        self.edit.setObjectName("queueText")
        self.edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.edit.setIconSize(QSize(15, 15))
        self.meta = QLabel()
        self.meta.setProperty("muted", True)
        self.meta.setTextFormat(Qt.TextFormat.PlainText)
        self.meta.setStyleSheet("font-size: 12px; padding: 0 5px;")
        self.up = tool("up", tr("上移"), None)
        self.down = tool("sendDown", tr("下移"), None)
        self.send = _flat()
        self.remove = tool("x", tr("移除"), None)
        for button in (self.up, self.down, self.remove):
            button.setFixedSize(26, 26)
            button.setIconSize(QSize(15, 15))
        line.addWidget(self.edit, 1)
        for widget in (self.meta, self.up, self.down, self.send, self.remove):
            line.addWidget(widget)
        for button, action in ((self.edit, "edit"), (self.up, "up"), (self.down, "down"),
                               (self.send, "send"), (self.remove, "cancel")):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            button.installEventFilter(self)
            button.clicked.connect(lambda checked=False, name=action: self.strip.act(self, name))

    def eventFilter(self, button, event):
        kind = event.type()
        if kind == QEvent.Type.FocusIn:
            self.strip.scroll.ensureWidgetVisible(self, 0, 0)
        if kind == QEvent.Type.MouseButtonDblClick:
            return True
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
            if event.button() != Qt.MouseButton.LeftButton:
                return False
        elif kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            if event.key() != Qt.Key.Key_Space or event.isAutoRepeat():
                return False
        else:
            return False
        origin = self.strip.generation, self.strip.scroll_epoch
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.KeyPress):
            # Wheel scrolling can leave keyboard focus on a hidden row.
            # The first press only brings that target back into view.
            if kind == QEvent.Type.KeyPress and not button.visibleRegion().contains(button.rect().center()):
                self.strip.scroll.ensureWidgetVisible(self, 0, 0)
                self._pressed.pop(button, None)
                return True
            self._pressed[button] = origin
        elif self._pressed.pop(button, None) != origin:
            button.setDown(False)
            return True
        return False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._measure()

    def _measure(self):
        budget = self.width() - 3 * 26 - (0 if self.send.isHidden() else self.send.sizeHint().width()) - 38
        full_width = self.meta.fontMetrics().horizontalAdvance(self._meta) + 10
        preview_width = self.edit.fontMetrics().horizontalAdvance(tr("待发消息…"))
        text = self._meta if self.width() >= 435 and budget >= full_width + preview_width else self._compact
        if self.meta.fontMetrics().horizontalAdvance(text) + 10 + preview_width > budget:
            text = self._brief
        self.meta.setText(text)
        self.meta.setVisible(bool(text))
        if not self.meta.isHidden():
            budget -= self.meta.sizeHint().width()
        preview = self.edit.fontMetrics().elidedText(self._text, self._elide, max(1, budget))
        self.edit.setText(preview.replace("&", "&&"))

    def bind(self, rows, index, chat, locked, paused):
        self.index = index
        row = rows[index]
        unavailable = bool(row.get("unavailable"))
        files = row.get("files") or []
        text = pending.queue_preview(pending.queue_text(row), 240)
        self._elide = Qt.TextElideMode.ElideRight if text else Qt.TextElideMode.ElideMiddle
        self._text = text or (pending.queue_preview(files[0]["name"], 240) if files else "") or tr("未命名消息")
        target, devices, hint = pending.queue_devices(row)
        count = pending.attachment_count(files)
        self._brief = tr("{} · {} 件", target, len(files)) if files else target
        self._compact = " · ".join(filter(None, (target, pending.attachment_count(files, compact=True))))
        self._meta = " · ".join(filter(None, (devices, count)))
        self.meta.setToolTip(hint)
        self.meta.setAccessibleDescription(hint)
        symbol = "image" if files and all(f.get("image") for f in files) else "attach" if files else "edit"
        self.edit.setIcon(icon("alert", 15, "error") if unavailable else icon(symbol, 15, "muted"))
        queued = row["status"] == "queued"
        edit_hint = "" if unavailable else tr("点击查看或编辑") if queued else tr("点击查看补充指令")
        self.edit.setToolTip("\n".join(filter(None, (self._text, count, hint, edit_hint))))
        self.edit.setAccessibleDescription(self.edit.toolTip())
        self.edit.setEnabled(not self.strip.s.loading and not unavailable)
        running = chat.get("status") == "running"
        label = (tr("正在引导") if not queued else tr("核对") if paused else
                 tr("立即引导") if running else tr("发送"))
        self.send.setText(label)
        action_hint = (tr("正在等待 Codex 确认补充指令") if not queued else
                       tr("核对这条消息是否已执行") if paused else
                       tr("把这条消息补充给当前任务") if running else tr("发送此条，开始新一轮"))
        self.send.setToolTip(action_hint + "\n" + hint)
        self.send.setAccessibleDescription(self.send.toolTip())
        writable = pending.movable(row) and not locked
        self.send.setVisible(not unavailable)
        self.send.setEnabled(writable and (paused or (not self.strip.s.data.get("question")
                             and (not running or bool(chat.get("latestTurn"))))))
        self.remove.setEnabled(queued and not locked and bool(row.get("version")))
        self.up.setEnabled(writable and index > 0 and pending.movable(rows[index - 1]))
        self.down.setEnabled(writable and index + 1 < len(rows) and pending.movable(rows[index + 1]))
        for button, action in ((self.edit, tr("编辑")), (self.up, tr("上移")), (self.down, tr("下移")),
                               (self.send, label), (self.remove, tr("移除"))):
            if button in (self.up, self.down, self.remove):
                button.setAccessibleDescription(hint)
            if unavailable and button is self.edit:
                button.setAccessibleName(self._text)
                continue
            button.setAccessibleName(tr("{}第 {} 条待发消息", action, index + 1) if queued else
                                     tr("第 {} 条正在引导", index + 1) if button is self.send else
                                     tr("{}第 {} 条补充指令", (tr('查看') if button is self.edit else action), index + 1))
        self._measure()


class QueueStrip(QWidget):
    def __init__(self, w):
        super().__init__()
        self.host, self.s = w, w.s
        self.rows = {}
        self.generation = 0
        self._state = None
        self._expanded = True
        self.setStyleSheet("QPushButton { padding: 2px 5px; } QPushButton#queueText { text-align: left; }")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        layout = _layout(QVBoxLayout, self)
        head = QHBoxLayout()
        self.toggle = _flat()
        self.toggle.setIconSize(QSize(15, 15))
        self.toggle.clicked.connect(self._toggle)
        self.manage = _flat(tr("管理"))
        bind(self.manage, 'accessibleName', "管理待发消息")
        self.manage.clicked.connect(lambda: pending.show_queue(self.host))
        for button in (self.toggle, self.manage):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            button.setProperty("muted", True)
        head.addWidget(self.toggle)
        head.addStretch()
        head.addWidget(self.manage)
        layout.addLayout(head)
        self.scroll = QScrollArea()
        self.scroll_epoch = 0
        self.scroll.verticalScrollBar().valueChanged.connect(self._scrolled)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.scroll.verticalScrollBar().setSingleStep(_HEIGHT)
        bind(self.scroll, 'accessibleName', "待发消息列表")
        body = QWidget()
        self.stack = _layout(QVBoxLayout, body)
        self.scroll.setWidget(body)
        layout.addWidget(self.scroll)
        self._expand()
        self.hide()

    def _scrolled(self):
        self.scroll_epoch += 1

    def _toggle(self):
        self._expanded = not self._expanded
        self._expand()

    def _expand(self):
        self.scroll.setVisible(self._expanded)
        self.toggle.setIcon(icon("down" if self._expanded else "right", 15, "muted"))
        self.toggle.setAccessibleName(tr("收起待发消息") if self._expanded else tr("展开待发消息"))

    def set_edge(self, px):
        self.layout().setContentsMargins(px, 0, px, 0)
        self._size()

    def _size(self):
        height = self.window().height()
        count = 1 if height < 540 else 2 if height < 675 else 3
        self.scroll.setFixedHeight(min(len(self.rows), count) * _HEIGHT)

    def refresh_theme(self):
        # The shared icon engine resolves theme colors when painting.
        for row in self.rows.values():
            row._measure()

    def _snapshot(self):
        return pending.queue_context(self.s)

    def refresh(self):
        state = self._snapshot()
        if state == self._state:
            return
        switched = not self._state or self._state[:2] != state[:2]
        self._state = state
        self.generation += 1
        s, chat = self.s, self.s.chat()
        items = s.data.get("queue", []) if s.cid else []
        ids = tuple(r["id"] for r in items)
        reordered = switched or ids != tuple(self.rows)
        for key, row in list(self.rows.items()):
            if switched or key not in ids:
                self.stack.removeWidget(row)
                row.hide()
                row.deleteLater()
                del self.rows[key]
        if not items:
            self.hide()
            return
        locked = pending.queue_locked(s)
        paused = pending.queue_paused(items)
        for i, item in enumerate(items):
            key = item["id"]
            if key not in self.rows:
                self.rows[key] = _Row(self)
            row = self.rows[key]
            if self.stack.indexOf(row) != i:
                self.stack.insertWidget(i, row)
            row.bind(items, i, chat, locked, paused)
        if reordered:
            self.rows = {key: self.rows[key] for key in ids}
            previous = self.manage
            for row in self.rows.values():
                for button in (row.edit, row.up, row.down, row.send, row.remove):
                    QWidget.setTabOrder(previous, button)
                    previous = button
        if switched:
            self.scroll.verticalScrollBar().setValue(0)
        heading = pending.queue_heading(items)
        if pending.queue_updating(s):
            heading = tr("正在更新队列…")
        self.toggle.setText(heading)
        self.toggle.setToolTip(pending.queue_hint(items, chat.get("status") == "running"))
        self.toggle.setAccessibleDescription(heading)
        self.manage.setEnabled(not s.loading)
        self.scroll.widget().setFixedHeight(len(items) * _HEIGHT)
        self._size()
        self.show()

    def act(self, source, action):
        if not self._active() or self._snapshot() != self._state:
            return
        s, chat = self.s, self.s.chat()
        rows = s.data.get("queue", [])
        index = source.index
        if index >= len(rows) or self.rows.get(rows[index]["id"]) is not source:
            return
        button = source.remove if action == "cancel" else getattr(source, action)
        if not button.isEnabled():
            return
        row = rows[index]
        if action == "edit" or (action == "send" and pending.queue_paused(rows)):
            pending.show_queue(self.host, selected=row)
            return
        if action == "cancel":
            generation = self.generation
            prompt = tr("从队列中移除第 {} 条消息及其附件？", index + 1)
            if row.get("unavailable"):
                prompt = pending.unavailable_hint() + "\n" + prompt
            confirmed = confirm_action(self.host, tr("移除待发消息"), prompt, tr("移除消息"))
            if not confirmed or not self._active():
                return
            if self.generation != generation or self._snapshot() != self._state:
                self.host.notify(tr("队列已变化，请核对后再移除。"))
                return
        if action == "send":
            action = "steer" if chat.get("status") == "running" else "run"
        neighbor = None
        if action in ("up", "down"):
            dest = index + (-1 if action == "up" else 1)
            if not 0 <= dest < len(rows):
                return
            neighbor = rows[dest]
            keyboard = button.hasFocus()
            if keyboard:
                # The write lock temporarily disables all reorder buttons.
                source.edit.setFocus(Qt.FocusReason.OtherFocusReason)
            offset = self.scroll.verticalScrollBar().value()
            focused = self.window().focusWidget()
        payload = pending.queue_payload(s, row, action, neighbor=neighbor)
        scope = pending.queue_scope(s)

        def completed(result):
            if (neighbor is None or not self._active() or pending.queue_scope(s) != scope
                    or self.rows.get(row["id"]) is not source):
                return
            self.refresh()
            # Follow the moved item only while the user is still at its origin.
            if (self.rows.get(row["id"]) is source and source.index == dest and self._expanded
                    and self.scroll.verticalScrollBar().value() == offset
                    and self.window().focusWidget() is focused):
                self.stack.activate()
                self.scroll.ensureWidgetVisible(source, 0, 0)
                if keyboard and source.edit.hasFocus() and button.isEnabled():
                    button.setFocus(Qt.FocusReason.OtherFocusReason)

        def failed(message):
            if message is not None and self._active():
                self.host.notify(pending.queue_error(message, other=s.cid != payload["chat"]))

        pending.queue_post(s, payload, completed, failed)

    def _active(self):
        return (isValid(self) and pending.queue_alive(self.host, self.s)
                and not getattr(self.host, "_locked", False) and not getattr(self.s, "authorization_lost", False))
