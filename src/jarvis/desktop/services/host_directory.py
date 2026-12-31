"""The authenticated sponsor's view-only desktop directory."""
from dataclasses import dataclass
import re

from ...link.hosts import DeviceRef, MAX_HOSTS, PLATFORMS, valid_name
from ..i18n import tr


_STATES = {"offline": "离线", "idle": "暂不接受请求", "listening": "可申请查看",
           "pending": "等待同意", "connected": "已连接"}


def host_status(state):
    return tr(_STATES.get(state, "暂时无法确认状态"))


@dataclass(frozen=True, repr=False)
class DesktopHost:
    ref: DeviceRef
    origin: tuple
    platform: str
    name: str
    state: str

    @property
    def code(self):
        return self.ref.code

    @property
    def available(self):
        return self.state == "listening"

    @property
    def label(self):
        return f"{self.name} · {self.code}"


def _directory(data, origin):
    if (not isinstance(data, dict) or set(data) != {"directoryVersion", "devices", "invitation"}
            or type(data["directoryVersion"]) is not int or data["directoryVersion"] != 1
            or not isinstance(data["devices"], list) or len(data["devices"]) > MAX_HOSTS):
        raise ValueError
    hosts, codes = [], set()
    for item in data["devices"]:
        ref = DeviceRef.read(item)
        if (set(item) != {"deviceId", "registrationBinding", "platform", "displayName", "state"}
                or item["platform"] not in PLATFORMS or not valid_name(item["displayName"])
                or not isinstance(item["state"], str) or item["state"] not in _STATES or ref.code in codes):
            raise ValueError
        hosts.append(DesktopHost(ref, origin, item["platform"], item["displayName"], item["state"]))
        codes.add(ref.code)
    invite = data["invitation"]
    if invite is not None:
        if (not isinstance(invite, dict) or set(invite) != {"id", "platform", "displayName", "ttl"}
                or not isinstance(invite["id"], str) or not re.fullmatch("[0-9a-f]{32}", invite["id"])
                or invite["platform"] not in PLATFORMS or not valid_name(invite["displayName"])
                or type(invite["ttl"]) is not int or not 0 < invite["ttl"] <= 300):
            raise ValueError
    return tuple(hosts), invite


class HostDirectory:
    """Serialize directory reads with writes, independently of chat revisions."""

    def __init__(self, session):
        self.s = session
        self._timer = session._timer(self.refresh)
        self._cancel = self._ticket = self._owner = self._origin = None
        session.hosts_status, session.hosts, session.host_invitation = "offline", (), None
        session.changed.connect(self.sync)
        session.api.unauthorized.connect(self.sync)

    def _identity(self):
        s = self.s
        if (s._closed or s.api._closed or not s.online or s.authorization_lost or not s.api.token
                or not s._binding or s._binding != s._identity(s.data)):
            return None
        version, scope = s.data.get("desktopHosts"), s.data.get("desktopScope")
        remote = s.data.get("remoteDesktop")
        if (type(version) is int and version == 1 and type(remote) is int and remote == 1
                and s.data.get("device") in PLATFORMS
                and s.api.base.startswith("https://") and isinstance(scope, str)
                and re.fullmatch("[0-9a-f]{64}", scope)):
            return s.api, s._binding, s.api.token, scope, s.connection_epoch

    @property
    def origin(self):
        if self._owner and self._owner == self._identity():
            return self._origin

    def _publish(self, status, hosts=(), invitation=None):
        s = self.s
        if (status, hosts, invitation) != (s.hosts_status, s.hosts, s.host_invitation):
            s.hosts_status, s.hosts, s.host_invitation = status, hosts, invitation
            s.hosts_changed.emit()

    def _stop(self):
        self._timer.stop()
        self._ticket = None
        if self._cancel:
            self._cancel()
            self._cancel = None

    def sync(self):
        owner = self._identity()
        if not owner or owner != self._owner:
            self._stop()
            self._owner = owner
            if not owner:
                self._origin = None
                s = self.s
                online = s.online and not (s.authorization_lost or s._closed) and s.api.token
                self._publish("unsupported" if online else "offline")
                return
            # Never put the write token on a UI item. A fresh opaque origin
            # invalidates a press or confirmation across session restoration.
            self._origin = (object(),)
            self._publish("loading")
            self.refresh()

    def refresh(self):
        if self._identity() != self._owner:
            return self.sync()
        if not self._owner or self._ticket:
            return
        self._timer.stop()
        self._ticket = ticket = object()

        def finish(data):
            if self._ticket is not ticket:
                return
            self._ticket = self._cancel = None
            if self._identity() != self._owner:
                return self.sync()
            try:
                hosts, invitation = _directory(data, self._origin)
            except ValueError:
                self._timer.start(5000)
                self._publish("error")
                return
            self._timer.start(2500 if hosts or invitation else 60000)
            self._publish("ready", hosts, invitation)

        cancel = self.s.api.get("devices", {}, finish, lambda _: finish(None))
        if self._ticket is ticket:
            self._cancel = cancel

    def action(self, action, body, done, failed):
        s = self.s
        message = tr("设备登记已变化，请刷新后重试")
        if (action not in ("invite", "revoke") or not self._owner or self._identity() != self._owner
                or s.hosts_status != "ready" or not isinstance(body, dict)):
            return failed(message)
        hosts = s.hosts
        if action == "revoke":
            # Stop a matching local viewer before waiting for the server's
            # receipt. Even an uncertain write must never resume that call.
            hosts = tuple(h for h in hosts if body != dict(h.ref.fields(), confirm=True))
            if len(hosts) == len(s.hosts) or body.get("confirm") is not True:
                return failed(message)
        elif s.host_invitation:
            if body != {"action": "cancel", "id": s.host_invitation["id"]}:
                return failed(message)
        elif body.get("action") != "create":
            return failed(message)
        self._stop()
        self._ticket = ticket = object()
        self._publish("loading", hosts)

        def finish(reply=None):
            if self._ticket is not ticket:
                return
            self._ticket = None
            if self._identity() != self._owner:
                return self.sync()
            try:
                if isinstance(reply, dict):
                    done(reply)
                else:
                    failed(message)
            finally:
                self.refresh()

        if self._ticket is ticket and self._identity() == self._owner:
            s.api.post("devices/" + action, body, finish, lambda _: finish())
