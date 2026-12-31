"""The authenticated sponsor's view-only desktop directory."""
from dataclasses import dataclass
import math
import re
import threading
import time

from ...link.hosts import DeviceRef, HostStats, MAX_HOSTS, PLATFORMS, STATS_TTL_MS, valid_name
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


def _samples(data, hosts):
    # Never associate readings by display name, ordinal or platform.
    if not isinstance(data, list) or len(data) > len(hosts):
        raise ValueError
    active = {host.ref for host in hosts if host.state != "offline"}
    result = {}
    for item in data:
        ref = DeviceRef.read(item)
        remaining = item.get("remaining")
        if (set(item) != {"deviceId", "registrationBinding", "sample", "remaining"}
                or ref not in active or ref in result
                or type(remaining) is not int or not 0 < remaining <= STATS_TTL_MS):
            raise ValueError
        result[ref] = HostStats.read(item["sample"]), remaining
    return result


class HostDirectory:
    """Serialize directory reads with writes, independently of chat revisions."""

    def __init__(self, session):
        self.s = session
        self._timer = session._timer(self.refresh)
        self._expiry = session._timer(self._expire)
        self._stats = None
        self._files = False
        self._file_guards = {}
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

    @property
    def stats_supported(self):
        return self._stats is not None and self.origin is not None

    @property
    def files_supported(self):
        return self._files and self.origin is not None and self.s.hosts_status == "ready"

    def file_peer(self, host):
        """A fresh consent references this device, even if its screen state changes."""
        from .host_peer import sponsor_peer
        if not (self.files_supported and isinstance(host, DesktopHost) and host.origin == self.origin
                and any(h.ref == host.ref and h.origin == host.origin and h.platform == host.platform
                        and h.name == host.name for h in self.s.hosts)):
            raise ValueError
        previous = self._file_guards.get(host.ref)
        if previous:
            previous.set()
        self._file_guards[host.ref] = revoked = threading.Event()
        return sponsor_peer(self.s.api.base, self.s.api.token, host.ref, revoked)

    def _elapsed(self):
        # Charge the whole round trip. A delayed reply or a sleeping laptop
        # must not restore the full lifetime of an old sample.
        start, wall = self._started
        return math.ceil(1000 * max(time.monotonic() - start, abs(time.time() - wall)))

    def stats_for(self, host):
        if self._stats and isinstance(host, DesktopHost) and host.origin == self.origin:
            entry = self._stats.get(host.ref)
            if entry and entry[1] > self._elapsed():
                return entry[0]

    def _expire(self):
        if self._stats:
            self._set_stats(self._stats, self._started)

    def _set_stats(self, samples, started):
        def visible(rows):
            return None if rows is None else {ref: row[0] for ref, row in rows.items()}

        self._expiry.stop()
        self._started = started
        if samples:
            elapsed = self._elapsed()
            samples = {ref: row for ref, row in samples.items() if row[1] > elapsed}
            if samples:
                self._expiry.start(min(row[1] for row in samples.values()) - elapsed)
        previous, self._stats = self._stats, samples
        if visible(previous) != visible(samples):
            self.s.host_stats_changed.emit()

    def _publish(self, status, hosts=(), invitation=None, *, stats=None, started=None, files=False):
        s = self.s
        changed = (status, hosts, invitation, files) != (s.hosts_status, s.hosts, s.host_invitation, self._files)
        self._files = files
        live = {h.ref for h in hosts} if files and status == "ready" else set()
        for ref in tuple(self._file_guards):
            if ref not in live:
                self._file_guards.pop(ref).set()
        if changed:
            s.hosts_status, s.hosts, s.host_invitation = status, hosts, invitation
        self._set_stats(stats, started)
        if changed:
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
        started = time.monotonic(), time.time()

        def finish(data):
            if self._ticket is not ticket:
                return
            self._ticket = self._cancel = None
            if self._identity() != self._owner:
                return self.sync()
            version = samples = stats = file_version = None
            if isinstance(data, dict):
                data = data.copy()
                file_version = data.pop("fileVersion", None)
                version, samples = data.pop("statsVersion", None), data.pop("stats", None)
            files = type(file_version) is int and file_version == 1
            try:
                hosts, invitation = _directory(data, self._origin)
            except ValueError:
                self._timer.start(5000)
                self._publish("error")
                return
            if type(version) is int and version == 1:
                try:
                    stats = _samples(samples, hosts)
                except ValueError:
                    pass  # Drop a broken optional extension, preserving the validated v1 directory.
            self._timer.start(2500 if hosts or invitation else 60000)
            self._publish("ready", hosts, invitation, stats=stats, started=started, files=files)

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
