"""Role-bound desktop resource RPC over the authenticated server or sibling link."""
from __future__ import annotations

from dataclasses import dataclass
import threading
from time import monotonic
from typing import Callable

from ... import remote
from ...link import grants, session
from ...resources import protocol
from ...resources.protocol import ResourceError, SIBLING


@dataclass(eq=False, repr=False)
class _Pair:
    identity: str
    channels: object = None
    engine: object = None


@dataclass(eq=False, repr=False)
class _Connection:
    role: str
    identity: str
    server: str
    local_ip: str
    server_ip: str
    public_ip: str
    stopped: Callable
    allowed: Callable
    channels: object = None
    seen: float = 0.
    enabled: bool = False
    confirmed: bool = False
    relay: bool = False
    epoch: int = -1
    peer: str = ""
    status: str = "offline"
    pair: _Pair | None = None

    def fresh(self):
        return self.seen and monotonic() - self.seen < 7 and not self.stopped()


class Resources:
    """Keep an owner-scoped host separate from reconnectable channel instances."""

    def __init__(self):
        self._lock = threading.RLock()
        self._connection = self._host = None
        self._identity = self._server = ""
        self._closed = False
        self._receiver = protocol.Receiver()

    def set_host(self, host, scope=None):
        identity = protocol.binding(scope) if host is not None else ""
        if host is not None and host.role not in SIBLING:
            raise ValueError("Invalid resource host")
        with self._lock:
            if self._closed or (host is self._host and identity == self._identity):
                return
            self._host, self._identity = host, identity
            self._server = ""
            connection = self._connection
            if connection:
                connection.pair = None
                connection.enabled = connection.confirmed = connection.relay = False
                if self._matches(connection):
                    self._server = connection.server

    def close(self):
        with self._lock:
            self._closed = True
            self._connection = self._host = None
            self._identity = self._server = ""

    def _matches(self, connection):
        return (self._host is not None and self._host.role == connection.role
                and self._identity == connection.identity)

    def binding(self, role):
        with self._lock:
            if self._host is None:
                return ""
            if role == self._host.role:
                return self._identity
            if role == "server":
                # A disconnected server can still be the enrolled wake target.
                return self._server
            c = self._connection
            if (c and self._matches(c) and c.fresh() and role == SIBLING[c.role]):
                return c.peer
            return ""

    def status(self, role):
        with self._lock:
            c = self._connection
            if not c or c.stopped():
                return "offline"
            if not c.server:
                return "unsupported"
            if not self._matches(c) or not self._host.enabled:
                return "denied"
            if role == c.role:
                return "connected"
            if not c.fresh():
                return "offline"
            if not c.enabled or c.epoch != self._host.epoch:
                return "denied"
            if not c.confirmed:
                return "offline"
            if role == "server":
                return "server"
            if role != SIBLING[c.role]:
                return "unsupported"
            if c.status != "server":
                return c.status
            pair = c.pair
            if pair and pair.channels and pair.identity == c.peer:
                return pair.engine.stats.get("path", "connected")
            return "server" if c.relay else "offline"

    def available(self, role):
        return self.status(role) in ("direct", "relay", "server", "connected")

    def negotiate(self, info, role, scope, local_ip, server_ip, direct, stopped, allowed):
        identity = protocol.binding(scope)
        if info is not None and (
                not isinstance(info, dict) or set(info) != {"version", "role", "identity", "server"}
                or type(info["version"]) is not int or info["version"] != 1
                or role not in SIBLING or info["role"] != role or info["identity"] != identity
                or not protocol.valid_binding(info["server"]) or info["server"] == identity):
            raise ValueError("Invalid resource registration")
        public_ip = direct["ice"]["local_public_address"] if info else ""
        return _Connection(role, identity, info["server"] if info else "", local_ip, server_ip,
                           public_ip, stopped, allowed)

    def publish(self, connection, channels):
        with self._lock:
            if channels is None:
                if self._connection is connection:
                    self._connection = None
                return
            if self._closed or connection.stopped():
                return
            connection.channels = channels
            self._connection = connection
            self._server = connection.server if self._matches(connection) else ""

    def _current(self, c):
        return self._connection is c and not c.stopped()

    def _live(self, c, lease, *, peer=None, pair=None, check=True):
        with self._lock:
            if (not self._current(c) or not lease.active(self._host) or not self._matches(c)
                    or c.epoch != lease.epoch
                    or not c.enabled or not c.fresh() or (pair and c.pair is not pair)
                    or (peer is not None and (c.peer != peer or c.status != "server"))):
                return False
        # Access policy can be revoked independently of the underlying link.
        return not check or c.allowed()

    def call(self, role, action, params, data=b""):
        with self._lock:
            c, lease = self._connection, protocol.Lease(self._host)
            status = self.status(role)
            if status in ("offline", "unsupported", "denied"):
                raise ResourceError(status)
            if role == c.role:
                raise ResourceError("invalid")
            peer = c.peer if role != "server" else None
            identity = peer if peer is not None else c.server
            pair = c.pair if peer is not None else None
            channels = pair.channels if pair and pair.identity == peer else None
        protocol.expect(c.role, c.identity)
        protocol.expect(role, identity)

        def live():
            return self._live(c, lease, peer=peer)

        if not live():
            raise ResourceError("denied")
        if channels is not None:
            try:
                stream = channels.open("resource")
            except OSError:
                pass  # Stream allocation precedes the first request byte.
            else:
                return protocol.request(stream, role, identity, action, params, data,
                                        lambda: self._live(c, lease, peer=peer, pair=pair))
        try:
            stream = c.channels.open("resource")
        except OSError:
            raise ResourceError("offline") from None
        return protocol.request(stream, role, identity, action, params, data, live)

    def accept(self, c, kind, stream):
        if not c.server or not self._current(c):
            raise PermissionError
        if kind == "resource":
            return self._accept_rpc(c, stream)
        if kind not in ("roster", "pair"):
            raise PermissionError
        try:
            threading.Thread(target=self._worker, args=(c, kind, stream), daemon=True,
                             name="Jarvis resource " + kind).start()
        except RuntimeError:
            raise OSError("Resource capacity reached") from None

    def _accept_rpc(self, c, stream, pair=None):
        lease = protocol.Lease(self._host)
        sibling = SIBLING[c.role]
        # A sibling never supplies its own source fields. Only a channel from
        # the authenticated server may carry a forwarded (role, registration).
        fixed = (sibling, pair.identity) if pair else None

        def allowed():
            return self._live(c, lease, peer=pair.identity if pair else None, pair=pair)

        def route(source, target, identity, action, params, data, live):
            origin, registration = source
            if target != c.role or identity != c.identity or origin not in ("server", sibling):
                raise ResourceError("denied")

            def valid():
                if not live():
                    return False
                if origin == "server":
                    return registration == c.server
                return registration == c.peer and c.status == "server"

            return protocol.dispatch(lease.host, source, action, params, data, valid)

        self._receiver.accept(stream, fixed, allowed, route)

    def _worker(self, c, kind, sock):
        with sock:
            try:
                sock.settimeout(4)
                if kind == "roster":
                    self._roster(c, sock)
                else:
                    self._pair(c, sock)
            except (ValueError, OSError, EOFError, RuntimeError):
                pass

    def _roster(self, c, sock):
        try:
            while self._current(c):
                msg = remote.parse(remote.receive(sock, deadline=monotonic() + 7))
                if (set(msg) != {"type", "status", "identity"} or msg["type"] != "waiting"
                        or msg["status"] not in ("server", "offline", "unsupported", "denied")
                        or not (protocol.valid_binding(msg["identity"])
                                or (msg["identity"] == "" and msg["status"] == "offline"))
                        or msg["identity"] in (c.identity, c.server)):
                    return
                granted = c.allowed()
                with self._lock:
                    if not self._current(c):
                        return
                    enabled = granted and self._matches(c) and self._host.enabled
                    epoch = self._host.epoch if enabled else -1
                    if not enabled or epoch != c.epoch:
                        c.confirmed = False
                    if not c.confirmed or c.peer != msg["identity"] or c.status != msg["status"]:
                        c.relay = False
                    c.enabled, c.epoch = enabled, epoch
                    c.seen, c.peer, c.status = monotonic(), msg["identity"], msg["status"]
                    if c.pair and (not c.enabled or c.status != "server" or c.pair.identity != c.peer):
                        c.pair = None
                remote.send(sock, remote.message("waiting", enabled=enabled))
                ack = remote.parse(remote.receive(sock, deadline=monotonic() + 6))
                if (set(ack) != {"type", "relay"} or ack["type"] != "ready"
                        or type(ack["relay"]) is not bool):
                    return
                with self._lock:
                    c.confirmed = enabled and c.enabled and c.epoch == epoch
                    c.relay = c.confirmed and ack["relay"]
        finally:
            with self._lock:
                c.seen, c.enabled, c.peer, c.pair = 0., False, "", None
                c.confirmed = c.relay = False

    def _pair(self, c, sock):
        msg = remote.parse(remote.receive(sock, deadline=monotonic() + 6))
        lease = protocol.Lease(self._host)
        if (set(msg) != {"type", "identity", "direct"} or msg["type"] != "ready"
                or not protocol.valid_binding(msg["identity"])
                or not self._live(c, lease, peer=msg["identity"])):
            return
        direct = grants.localize(msg["direct"], c.local_ip, c.server_ip, data_only=True, sibling=True)
        if direct["ice"]["local_public_address"] != c.public_ip:
            return
        pair = _Pair(msg["identity"])
        with self._lock:
            if c.pair or not self._current(c):
                return
            c.pair = pair
        check_at = 0.

        def active():
            nonlocal check_at
            now = monotonic()
            check = now >= check_at
            if check:
                check_at = now + 1
            return self._live(c, lease, peer=pair.identity, pair=pair, check=check)

        def accept(kind, stream):
            if kind != "resource" or not active():
                raise PermissionError
            self._accept_rpc(c, stream, pair)

        def publish(channels, engine):
            with self._lock:
                if c.pair is pair:
                    pair.channels, pair.engine = channels, engine

        try:
            if active():
                session.run(sock, direct, client=c.role == "windows", accept=accept, active=active,
                            publish=publish, mode="peer")
        finally:
            with self._lock:
                if c.pair is pair:
                    c.pair = None
