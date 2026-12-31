"""Session-bound management of the sponsor's one-use desktop invitation."""

from math import ceil
from time import monotonic, time

from PySide6.QtCore import QObject, QTimer, Signal

from ..services.host_service import invitation
from ._private_clip import PrivateCopy
from .pairing import _CLIP_TAG


def _key(data):
    if data:
        return data["id"], data["platform"], data["displayName"]


class HostActions(QObject):
    """One write at a time across Settings windows. Never put secrets in a widget."""

    changed = Signal()

    def __init__(self, session):
        super().__init__(session)
        self.s = session
        self.owner = self.key = self._request = None
        self.busy = self.message = self._code = ""
        self.seconds = self.copied_until = 0
        self._discard = False
        self._clipboard = PrivateCopy(self, _CLIP_TAG)
        self._timer = QTimer(self, interval=250)
        self._timer.timeout.connect(self._tick)
        session.hosts_changed.connect(self._sync)
        session.changed.connect(self._sync)
        session.api.unauthorized.connect(self._sync)
        self._sync()

    def target(self):
        if (self.owner and self.owner == self.s.host_origin and not self.busy
                and self.s.hosts_status == "ready" and self.key == _key(self.s.host_invitation)):
            return self.owner, self.key

    def _clear_secret(self):
        self._code = ""
        self.copied_until = 0
        self._clipboard.clear()

    def _set_key(self, key=None, ttl=0, start=None):
        self._timer.stop()
        self.key, self.seconds = key, 0
        self._clear_secret()
        if key:
            now, wall = start or (monotonic(), time())
            self._until, self._wall_until = now + ttl, wall + ttl
            self._timer.start()
            self.seconds = self._remaining()

    def _sync(self):
        owner = self.s.host_origin
        if owner != self.owner:
            self.owner, self._request = owner, None
            self.busy = self.message = ""
            self._discard = False
            self._set_key()
        elif self.s.hosts_status == "error":
            # Preserve the cancellation ID across a failed reconciliation.
            self._clear_secret()
        if owner and self.s.hosts_status == "ready" and not self.busy:
            public = self.s.host_invitation
            key = _key(public)
            if self.key != key:
                # A used, replaced or expired invitation is never restored from
                # the directory. It contains public cancellation details only.
                self._discard = False
                self._set_key(key, public["ttl"] if public else 0)
            elif key:
                # A status read can shorten a deadline but never extend it.
                self._until = min(self._until, monotonic() + public["ttl"])
                self._wall_until = min(self._wall_until, time() + public["ttl"])
            if self._discard and key:
                self._discard = False
                self.cancel()
                return
        self.changed.emit()

    def _remaining(self):
        return max(0, ceil(min(self._until - monotonic(), self._wall_until - time())))

    def _tick(self):
        if self.owner != self.s.host_origin:
            return self._sync()
        if not self.key:
            return
        left = self._remaining()
        if not left:
            self._timer.stop()
            self._clear_secret()
            self.seconds = 0
            self.message = "配对码已过期"
            self.changed.emit()
            self.s.refresh_hosts()
        elif left != self.seconds:
            self.seconds = left
            self.changed.emit()

    @property
    def can_copy(self):
        return bool(self.key and self._code and self._remaining() and self.target())

    def copy(self):
        if not self.can_copy:
            return
        copied = self._clipboard.write(self._code)
        if copied is not None:
            self.copied_until = monotonic() + 1.6 if copied else 0
            self.message = "" if copied else "点击重试"
            self.changed.emit()

    def dismiss(self):
        # Retain copied codes until redemption or expiry. If the window
        # closed before the response, wait for the exact ID before cancelling.
        if self.busy == "create" or (self._code and not self._clipboard.marker):
            self._discard = True
            self._clear_secret()
            self._sync()

    def cancel(self):
        if self.key and self.target():
            self.submit("cancel", {"action": "cancel", "id": self.key[0]})

    def submit(self, action, body):
        if not self.target():
            return
        self._request = ticket = object()
        self.busy, self.message = action, ""
        if action == "cancel":
            self._clear_secret()
        self.changed.emit()
        if ticket is not self._request or self.owner != self.s.host_origin:
            return
        started = monotonic(), time()

        def finish(result=None):
            if ticket is not self._request or self.owner != self.s.host_origin:
                return
            self._request, self.busy = None, ""
            if action == "create":
                try:
                    code = invitation(self.s.api.base, result)
                    if (result["platform"], result["displayName"]) != (body["platform"], body["displayName"]):
                        raise ValueError
                except (ValueError, KeyError, TypeError):
                    self._discard = False
                    self.message = "未能确认邀请，请刷新后核对。"
                else:
                    self._set_key(_key(result), result["ttl"], started)
                    if self.seconds and not self._discard:
                        self._code = code
            elif (action == "cancel" and isinstance(result, dict)
                  and set(result) == {"cancelled"} and result["cancelled"] is True):
                self._set_key()
                self.message = "配对码已撤销"
            elif action == "revoke" and isinstance(result, dict) and set(result) == {"ok"} and result["ok"] is True:
                self.message = "已撤销授权"
            else:
                self.message = "未能确认撤销，请刷新后核对设备列表。"
            self.changed.emit()

        path = "revoke" if action == "revoke" else "invite"
        self.s.host_action(path, body, finish, lambda _: finish())
