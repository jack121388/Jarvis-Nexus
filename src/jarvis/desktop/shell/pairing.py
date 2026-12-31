"""Short-lived invitations issued by an already paired desktop."""

from math import ceil
import re
from time import monotonic, time
from uuid import uuid4

from PySide6.QtCore import QEvent, QMimeData, QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication, QBoxLayout, QFrame, QHBoxLayout

from ..i18n import bind, tr
from ..remote.access import scope_of
from ..services.credentials import parse_invite
from .actions import NewChatGuard, _button


_CLIP_TAG = "application/x-jarvis-device-invitation"
_OTHER = {"windows": "mac", "mac": "windows"}
_OCCUPIED = "Windows 和 Mac 均已登记，不能替换现有设备。"


def _identity(session):
    if session._closed or session.authorization_lost or session.api._closed:
        return None
    role = _OTHER.get(session.data.get("device"))
    scope = scope_of(session.data)
    if role and scope and session.api.base.startswith("https://"):
        return session.api, session.api.base, role, scope


def _available(session):
    identity = _identity(session)
    devices = session.data.get("online")
    return (identity is not None and session.online and bool(session.api.token)
            and isinstance(devices, dict) and identity[2] not in devices)


def _validated(data, base, role):
    if not isinstance(data, dict) or data.get("role") != role:
        raise ValueError
    ttl, identifier = data.get("ttl"), data.get("id")
    if type(ttl) is not int or not 0 < ttl <= 300:
        raise ValueError
    if not isinstance(identifier, str) or not re.fullmatch("[0-9a-f]{32}", identifier):
        raise ValueError
    server, secret = data.get("server"), data.get("secret")
    if not isinstance(server, str) or not isinstance(secret, str):
        raise ValueError
    code = f"jarvis://{base.removeprefix('https://')}/join#{server}.{secret}"
    if parse_invite(code) != (base, server, secret):
        raise ValueError
    return identifier, code, ttl


def _matches(clipboard, marker, code):
    data = clipboard.mimeData()
    return (data and data.hasFormat(_CLIP_TAG)
            and bytes(data.data(_CLIP_TAG)) == marker and data.text() == code)


class _Invitation(QObject):
    """The expiry and clipboard guard outlive a settings window, never the session."""

    changed = Signal()

    def __init__(self, session):
        super().__init__(session)
        self.s = session
        self.owner = self.request = None
        self.identifier = self._code = self.message = ""
        self._tag = None
        self.copied_until = 0
        self.seconds = 0
        self._timer = QTimer(self, interval=250)
        self._timer.timeout.connect(self._check)
        session.changed.connect(self._check)
        session.destroyed.connect(self._clear_copy)
        QApplication.instance().aboutToQuit.connect(self._clear_copy)

    def _clear_copy(self):
        if self._tag:
            marker, self._tag = self._tag, None
            clipboard = QApplication.clipboard()
            if _matches(clipboard, marker, self._code):
                clipboard.clear()

    def _finish(self, message=""):
        self._timer.stop()
        self._clear_copy()
        self.owner = self.request = None
        self.identifier = self._code = ""
        self.seconds = 0
        self.message = message
        self.changed.emit()

    def _check(self):
        peers = self.s.data.get("online")
        if self.owner is None:
            if self.message == _OCCUPIED and isinstance(peers, dict) and _OTHER.keys() <= peers.keys():
                self.message = ""
            return
        if (_identity(self.s) != self.owner
                or (isinstance(peers, dict) and self.owner[2] in peers)):
            return self._finish()
        if self.identifier:
            # Include time waiting for the reply and time spent asleep.
            left = ceil(min(self._until - monotonic(), self._wall_until - time()))
            if left <= 0:
                return self._finish("配对码已过期")
            if self.seconds != left:
                self.seconds = left
                self.changed.emit()

    def create(self):
        if self.owner or not _available(self.s):
            return
        self.owner = _identity(self.s)
        api, base, role, _ = self.owner
        self._discard = False
        self.message = ""
        self.request = ticket = object()
        started, wall = monotonic(), time()
        self.changed.emit()

        def created(data):
            self._check()
            if ticket is not self.request:
                return
            try:
                self.identifier, self._code, ttl = _validated(data, base, role)
            except ValueError:
                return self._finish("无法生成配对码，请重试")
            self.request = None
            self._until, self._wall_until = started + ttl, wall + ttl
            self._timer.start()
            self._check()
            if self._discard:
                self.revoke()

        def failed(error):
            self._check()
            if ticket is not self.request:
                return
            if getattr(error, "status", None) == 409:
                self._finish(_OCCUPIED)
                self.s.refresh()
            else:
                self._finish("无法生成配对码，请重试")

        api.post("link/invite", {"action": "create"}, created, failed)

    def copy(self):
        self._check()
        if not self._code or self.request or not _available(self.s):
            return
        data = QMimeData()
        marker = uuid4().bytes
        data.setData(_CLIP_TAG, marker)
        data.setData('application/x-qt-windows-mime;value="ExcludeClipboardContentFromMonitorProcessing"', b"\1")
        data.setText(self._code)
        clipboard = QApplication.clipboard()
        clipboard.setMimeData(data)
        if _matches(clipboard, marker, self._code):
            self._tag = marker
            self.copied_until = monotonic() + 1.6
            self.message = ""
        else:
            self.message = "点击重试"
        self.changed.emit()

    def revoke(self):
        self._check()
        if not self.identifier or self.request:
            return
        self._clear_copy()
        self._code = ""
        self.message = ""
        self.request = ticket = object()
        self.changed.emit()

        def cancelled(result):
            if not isinstance(result, dict) or result.get("ok") is not True:
                return failed(None)
            if ticket is self.request:
                self._finish("配对码已撤销")

        def failed(_error):
            if self.request is ticket:
                self.request = None
                self.message = "未能确认撤销，请重试"
                self.changed.emit()

        if not _available(self.s):
            return failed(None)
        self.s.api.post("link/invite", {"action": "cancel", "id": self.identifier}, cancelled, failed)

    def dismiss(self):
        if self.owner and not self._tag:
            self._discard = True
            if self._code:
                self.revoke()


class Pairing(QFrame):
    """One inline row. No invite text is ever bound to a widget or its accessibility tree."""

    def __init__(self, page):
        super().__init__()
        self.s = page.s
        if not hasattr(self.s, "_device_invite"):
            self.s._device_invite = _Invitation(self.s)
        self.invite = self.s._device_invite
        self.collapsed = bool(self.invite._tag)
        line = QHBoxLayout(self)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSizeConstraint(QBoxLayout.SetNoConstraint)
        self.primary = _button("", self._activate)
        self.cancel = _button("", self.invite.revoke)
        self.fold = _button("", self._fold)
        bind(self.cancel, "text", "撤销配对码")
        bind(self.fold, "text", "隐藏")
        for button, name in ((self.primary, "pairDevice"), (self.cancel, "revokeInvite"), (self.fold, "hideInvite")):
            button.setObjectName(name)
            NewChatGuard(button, self._target)
            line.addWidget(button)
        self.row = page.row("配对另一台电脑", self, symbol="desktop")
        self.row.title.setBuddy(self.primary)
        self.row.note.show()
        self.invite.changed.connect(self.refresh_ui)
        page.dialog.finished.connect(self.invite.dismiss)

    def minimumSizeHint(self):
        # The page only scrolls vertically. Let a narrow viewport shrink this
        # group even while the buttons are still arranged horizontally.
        hint = super().minimumSizeHint()
        hint.setWidth(0)
        return hint

    def sizeHint(self):
        # Keep the parent row's stacking threshold stable in both layouts.
        hint = super().sizeHint()
        buttons = [b for b in (self.primary, self.cancel, self.fold) if not b.isHidden()]
        hint.setWidth(sum(b.sizeHint().width() for b in buttons) + self.layout().spacing() * (len(buttons) - 1))
        return hint

    def event(self, event):
        if event.type() in (QEvent.Resize, QEvent.LayoutRequest):
            line = self.layout()
            direction = QBoxLayout.TopToBottom if self.width() < self.sizeHint().width() else QBoxLayout.LeftToRight
            if line.direction() != direction:
                line.setDirection(direction)
                self.updateGeometry()
        return super().event(event)

    def _target(self):
        return _identity(self.s), self.s.connection_epoch, self.invite.identifier, self.invite.request, self.collapsed

    def _fold(self):
        self.collapsed = True
        self.refresh_ui()

    def _activate(self):
        if self.collapsed:
            self.collapsed = False
            self.refresh_ui()
        elif self.invite.identifier:
            self.invite.copy()
        else:
            self.invite.create()

    def refresh_ui(self):
        invite = self.invite
        ready = _available(self.s)
        target = "Mac" if self.s.data.get("device") == "windows" else "Windows"
        active = bool(invite.identifier)
        busy = bool(invite.request)
        if not active:
            self.collapsed = False
        self.cancel.setVisible(active and not self.collapsed)
        self.cancel.setEnabled(ready and not busy)
        self.fold.setVisible(active and bool(invite._tag) and not self.collapsed)
        self.primary.setVisible(not active or bool(invite._code))
        self.primary.setEnabled(self.collapsed or (ready and not busy))
        if active:
            label = tr("管理配对码") if self.collapsed else tr("复制配对码")
            minutes, seconds = divmod(invite.seconds, 60)
            note = tr("配对码将在 {} 后失效", f"{minutes:02}:{seconds:02}")
            if busy:
                note = tr("正在撤销…")
            elif invite.message:
                note = tr(invite.message) + "\n" + note
            elif invite._tag and monotonic() < invite.copied_until:
                note = tr("已复制") + " · " + note
            if not self.s.online:
                note = tr("等待服务器连接") + "\n" + note
            elif not self.collapsed and invite._code:
                note += "\n" + tr("仅在你自己的 {} 上粘贴。", target)
        else:
            label = tr("重新生成") if invite.message else tr("生成一次性配对码")
            if busy:
                note = tr("正在生成配对码…")
            elif self.s.authorization_lost:
                note = tr("设备授权已失效")
            elif not self.s.online or not self.s.api.token:
                note = tr("等待服务器连接")
            elif not _identity(self.s):
                note = tr("请先核对服务器版本")
            elif not isinstance(self.s.data.get("online"), dict):
                note = tr("暂时无法确认状态")
            elif not ready or invite.message == _OCCUPIED:
                note = tr(_OCCUPIED)
            else:
                note = tr("仅用于配对你尚未登记的 {}，有效期 5 分钟。", target)
                if invite.message:
                    note = tr(invite.message) + "\n" + note
        self.primary.setText(label)
        self.primary.setAccessibleDescription(note)
        self.cancel.setAccessibleDescription(note)
        self.row.note.setText(note)
