"""Native, session-bound actions for objects on the office floor."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt
from PySide6.QtWidgets import QApplication

from ..design import ComposerMenu, icon
from ..i18n import tr
from ..services.channels import status_kind, status_text
from ..shell.devices import device_status
from .assignment import Assignments, address, identity, worker
from .hardware import PHONES

__all__ = ("address", "connect")


def _phone_target(s, key):
    # The phone may have taken over a desktop conversation. Neither the
    # most recent channel origin nor a title proves which thread is current.
    if status_kind(s, key) == "online":
        rows = [(chat["id"], chat["project"]) for chat in s.data["chats"]
                if chat.get("channel") == key and chat.get("channelCurrent") is True
                and not chat.get("archived")]
        if len(rows) == 1 and not s.deleting_project(rows[0][1]):
            return rows[0]
    return None


def _phone_anchor(view, key, size):
    """Prefer the space above both phones, then their sides or the floor."""
    origin = view.mapToGlobal(QPoint())
    viewport = view.contentsRect().translated(origin)
    screen = view.screen().availableGeometry().adjusted(5, 5, -5, -5)
    phones = QRect()
    for rect in view.phone_rects.values():
        phones = phones.united(rect.toAlignedRect().translated(origin))
    if phones.isEmpty():
        phones = QRect(viewport.center(), viewport.center())
    phones.adjust(-4, -4, 4, 4)
    width, height = size.width(), size.height()
    target = view.phone_rects.get(key)
    x = origin.x() + round(target.left()) if target else phones.left()
    x = min(x, viewport.right() - width + 1)
    y = phones.center().y() - height // 2
    candidates = []
    for left, top in ((x, phones.top() - height), (phones.left() - width, y),
                      (phones.right() + 1, y), (x, phones.bottom() + 1)):
        left = max(screen.left(), min(left, screen.right() - width + 1))
        bottom = min(screen.bottom(), viewport.bottom())
        top = max(screen.top(), min(top, bottom - height + 1))
        point = QPoint(left, top)
        overlap = phones.intersected(QRect(point, size))
        if overlap.isEmpty():
            return point
        candidates.append((overlap.width() * overlap.height(), point))
    return min(candidates, key=lambda option: option[0])[1]


def connect(window):
    return _Actions(window)


class _Actions(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.w = window
        self._menu = self._pending = None
        self._closed = False
        self.assignments = Assignments(window)
        view = window.office
        view.set_drop_validator(self.assignments.snapshot)
        view.installEventFilter(self)
        self._links = [
            view.remoteRequested.connect(self.remote),
            view.hostRequested.connect(self.host),
            view.taskRequested.connect(self.task),
            view.deliveryRequested.connect(self.delivery),
            view.conversationRequested.connect(self.conversation),
            view.agentRequested.connect(self.agent),
            view.phoneRequested.connect(self.phone),
            view.channelRequested.connect(self.channel),
            view.dropRequested.connect(self.assignments.drop),
            window.s.changed.connect(self._refresh),
        ]

    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        self._pending = None
        self._dismiss()
        self.assignments.shutdown()
        self.w.office.removeEventFilter(self)
        self.w.office.set_drop_validator(None)
        for link in self._links:
            self.disconnect(link)
        self._links.clear()

    def eventFilter(self, obj, event):
        if obj is self.w.office and event.type() == QEvent.Hide:
            self._pending = None
            self._dismiss()
        return False

    def _ready(self):
        w = self.w
        return (not self._closed and w._office and identity(w) and not w.s.loading
                and not w.s.switching_editor and w.office.isEnabled())

    def remote(self, key):
        w = self.w
        if not self._ready() or key not in ("server", "windows", "mac"):
            return
        if key == w.s.data.get("device"):
            return w.notify(tr("这是本机，无需远程连接"))
        online, message = device_status(w.s, key)
        if not online:
            return w.notify(message)
        # DesktopSharing owns consent, transport identity and stream lifecycle.
        w.office.device_popup.dismiss()
        w.remote.open(key)

    def host(self, host):
        w = self.w
        if (self._ready() and w.s.hosts_status == "ready" and host in w.s.hosts
                and host.origin == w.s.host_origin and host.available and w.office.isVisible()):
            w.office.device_popup.dismiss()
            w.remote.open_host(host)

    def task(self, turn):
        if not self._ready():
            return
        if turn and turn != self.w.s.chat().get("latestTurn"):
            return self.w.notify(tr("对话状态已改变，请查看最新内容"))
        self.w.open_tasks("center", turn)

    def delivery(self, turn):
        if not self._ready():
            return
        from . import delivery
        if turn and turn not in (self.w.s.chat().get("latestTurn"), delivery.latest(self.w.s)):
            return self.w.notify(tr("对话状态已改变，请查看最新内容"))
        delivery.display(self.w, turn)

    def agent(self, chat, key):
        if not self._ready():
            return
        if chat != self.w.s.cid or not worker(self.w, key):
            return self.w.notify(tr("员工信息已变化，请重新选择"))
        self.w.show_panel("agents", chat, key)

    def conversation(self):
        if self._ready():
            self.w.reveal_chat()
            self.w._focus_reader()
            self.w.conversation._jump_to_latest()

    def channel(self, key):
        if self._ready() and key in PHONES:
            self.w.run("channel", key)

    def _phone_context(self, key):
        s = self.w.s
        return (identity(self.w), s.navigation, s.pid, s.cid, status_kind(s, key),
                status_text(s, key), _phone_target(s, key))

    def _dismiss(self):
        menu, self._menu = self._menu, None
        if menu:
            interrupted = QApplication.activePopupWidget() is menu
            menu.close()
            if interrupted and not QApplication.activePopupWidget():
                self.w.office.setFocus(Qt.OtherFocusReason)

    def _refresh(self):
        if self._menu and (not self._ready() or self._phone_context(self._key) != self._context):
            self._dismiss()
        if self._pending:
            auth, navigation, key, target = self._pending
            s = self.w.s
            if (auth != identity(self.w) or s.navigation != navigation or not self.w._office
                    or target != _phone_target(s, key)):
                self._pending = None
            elif not s.loading and not s.switching_editor:
                self._pending = None
                if s.opened_chat_navigation == navigation and (s.cid, s.pid) == target:
                    self.conversation()

    def _open_phone(self, key, target):
        s = self.w.s
        cid, pid = target
        if (s.cid, s.pid) == target:
            self.w.conversation.opened()
            return self.conversation()
        # Do not display the previous conversation while awaiting a new one.
        self._pending = identity(self.w), s.navigation + 1, key, target
        self.w.sidebar.open_chat({"id": cid, "project": pid})

    def phone(self, key):
        if not self._ready() or key not in PHONES:
            return
        self._dismiss()
        view = self.w.office
        self._key, self._context = key, self._phone_context(key)
        target = self._context[-1]
        menu = self._menu = ComposerMenu(view)
        menu.setObjectName("officePhone")
        menu.setAccessibleName(PHONES[key])
        menu.setToolTipsVisible(True)
        room = min(420, self.w.width(), view.screen().availableGeometry().width()) - 100

        def item(glyph, text, enabled=True):
            label = menu.fontMetrics().elidedText(text, Qt.ElideRight, max(80, room))
            action = menu.addAction(icon(glyph, 16), label.replace("&", "&&"))
            action.setEnabled(enabled)
            action.setToolTip(text)
            return action

        item(key, PHONES[key] + " · " + status_text(self.w.s, key), False)
        menu.addSeparator()
        chat = item("chat", tr("打开当前私聊") if target else tr("暂无当前私聊"), bool(target))
        manage = item("gear", tr("连接设置"))
        notices = item("settings", tr("通知设置")) if self.w.s.data.get("taskCenter") == 1 else None

        def choose(action):
            if self._menu is not menu or not self._ready() or self._phone_context(key) != self._context:
                return
            self._dismiss()
            if action is chat and target:
                self._open_phone(key, target)
            elif action is manage:
                self.channel(key)
            elif action is notices:
                self.w.open_tasks("notifications")

        def release():
            if self._menu is menu:
                self._menu = None

        menu.triggered.connect(choose)
        menu.aboutToHide.connect(menu.deleteLater)
        menu.destroyed.connect(release)
        menu.popup(_phone_anchor(view, key, menu.sizeHint()))
        menu.setActiveAction(chat if target else manage)
