"""Role-bound desktop resource RPC over the authenticated server or sibling link."""
from __future__ import annotations

from contextlib import suppress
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
    roster: object = None
    generation: int = 0
    peer_generation: int = 0

    def fresh(self):
        return self.seen and monotonic() - self.seen < 7 and not self.stopped()

    def reset_roster(self, stream):
        self.roster = stream
        self.generation += 1
        self.seen, self.epoch = 0., -1
        self.enabled = self.confirmed = self.relay = False
        self.peer, self.status, self.pair = "", "offline", None


class _Lease(protocol.Lease):
    """A renewed roster or sibling grant cannot revive an earlier request."""

    def __init__(self, host, connection):
        super().__init__(host)
        self.generation = connection.generation
        self.peer_generation = connection.peer_generation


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
                connection.reset_roster(connection.roster)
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

    def _valid(self, c, lease, *, peer=None, pair=None, channels=None, relay=False):
        # Called under the registry lock. A sibling changing registration
        # must not invalidate independent operations addressed to the server.
        if (self._connection is not c or not c.fresh() or not c.enabled
                or not lease.active(self._host) or not self._matches(c)
                or c.epoch != lease.epoch or c.generation != lease.generation):
            return False
        if relay and not (c.confirmed and c.relay):
            return False
        if pair is not None and (c.pair is not pair or channels is not None and pair.channels is not channels):
            return False
        return peer is None or (c.peer_generation == lease.peer_generation
                                and c.peer == peer and c.status == "server")

    def _live(self, c, lease, *, check=True, **route):
        with self._lock:
            if not self._valid(c, lease, **route):
                return False
        if not check:
            return True
        # The policy lookup can block while the roster or route is replaced.
        if not c.allowed():
            return False
        with self._lock:
            return self._valid(c, lease, **route)

    def call(self, role, action, params, data=b""):
        with self._lock:
            status = self.status(role)
            if status in ("offline", "unsupported", "denied"):
                raise ResourceError(status)
            c = self._connection
            if role == c.role:
                raise ResourceError("invalid")
            lease = _Lease(self._host, c)
            peer = c.peer if role != "server" else None
            identity = peer if peer is not None else c.server
        protocol.expect(c.role, c.identity)
        protocol.expect(role, identity)

        granted = c.allowed()
        with self._lock:
            # An interrupted route is retryable before dispatch. A changed
            # registration or revoked grant must stop the caller instead.
            if not self._current(c):
                raise ResourceError("offline")
            if peer is not None and c.peer and c.peer != peer:
                raise ResourceError("changed")
            if not granted or not lease.active(self._host):
                raise ResourceError("denied")
            if not self._valid(c, lease, peer=peer):
                raise ResourceError("denied" if self.status(role) == "denied" else "offline")
            pair = c.pair if peer is not None else None
            channels = pair.channels if pair and pair.identity == peer else None
        if channels is not None:
            try:
                stream = channels.open("resource")
            except OSError:
                pass
            else:
                def direct(*, check=True):
                    return self._live(c, lease, peer=peer, pair=pair, channels=channels, check=check)

                # Opening a local socket can race a path withdrawal. Only an
                # unused stream may be replaced. Never retry protocol.request.
                if direct(check=False):
                    return protocol.request(stream, role, identity, action, params, data, direct)
                with suppress(OSError):
                    stream.close()

        def live(*, check=True):
            return self._live(c, lease, peer=peer, relay=peer is not None, check=check)

        if not live(check=False):
            raise ResourceError("offline")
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
        # Assign ownership in OPEN order. Workers may start or finish out of
        # order after the previous control stream was reset.
        with self._lock:
            if not self._current(c) or kind not in ("roster", "pair"):
                raise PermissionError
            pair = None
            if kind == "roster":
                c.reset_roster(stream)
            else:
                c.pair = pair = _Pair(c.peer)
        try:
            threading.Thread(target=self._worker, args=(c, stream, pair), daemon=True,
                             name="Jarvis resource " + kind).start()
        except RuntimeError:
            self._retire(c, stream, pair)
            raise OSError("Resource capacity reached") from None

    def _accept_rpc(self, c, stream, pair=None):
        with self._lock:
            lease = _Lease(self._host, c)
            channels = pair.channels if pair else None
            if pair and (c.pair is not pair or channels is None):
                raise PermissionError
        sibling = SIBLING[c.role]
        # A sibling never supplies its own source fields. Only a channel from
        # the authenticated server may carry a forwarded (role, registration).
        peer = pair.identity if pair else None
        fixed = (sibling, peer) if pair else None

        def allowed():
            return self._live(c, lease, peer=peer, pair=pair, channels=channels)

        def route(source, target, identity, action, params, data, live):
            nonlocal peer
            origin, registration = source
            if target != c.role or identity != c.identity or origin not in ("server", sibling):
                raise ResourceError("denied")
            if origin == "server":
                if registration != c.server:
                    raise ResourceError("denied")
            else:
                # A forwarded stream's origin becomes known only after read.
                # Bind the live check for both dispatch and the response write.
                with self._lock:
                    if not self._valid(c, lease, peer=registration, pair=pair, channels=channels):
                        raise ResourceError("denied")
                peer = registration
            return protocol.dispatch(lease.host, source, action, params, data, live)

        self._receiver.accept(stream, fixed, allowed, route)

    def _retire(self, c, sock, pair):
        with self._lock:
            if pair is None:
                if c.roster is sock:
                    c.reset_roster(None)
            elif c.pair is pair:
                c.pair = None

    def _worker(self, c, sock, pair):
        with sock:
            try:
                sock.settimeout(4)
                if pair is None:
                    self._roster(c, sock)
                else:
                    self._pair(c, sock, pair)
            except (ValueError, OSError, EOFError, RuntimeError):
                pass
            finally:
                self._retire(c, sock, pair)

    def _roster(self, c, sock):
        while self._current(c) and c.roster is sock:
            msg = remote.parse(remote.receive(sock, deadline=monotonic() + 7))
            if (set(msg) != {"type", "status", "identity"} or msg["type"] != "waiting"
                    or msg["status"] not in ("server", "offline", "unsupported", "denied")
                    or not (protocol.valid_binding(msg["identity"])
                            or (msg["identity"] == "" and msg["status"] == "offline"))
                    or msg["identity"] in (c.identity, c.server)):
                return
            granted = c.allowed()
            with self._lock:
                if not self._current(c) or c.roster is not sock:
                    return
                enabled = granted and self._matches(c) and self._host.enabled
                epoch = self._host.epoch if enabled else -1
                if epoch != c.epoch or enabled != c.enabled or not c.fresh():
                    c.generation += 1
                    c.confirmed = c.relay = False
                    c.pair = None
                if c.peer != msg["identity"] or c.status != msg["status"]:
                    c.peer_generation += 1
                    c.relay = False
                    c.pair = None
                c.enabled, c.epoch = enabled, epoch
                c.seen, c.peer, c.status = monotonic(), msg["identity"], msg["status"]
            remote.send(sock, remote.message("waiting", enabled=enabled))
            ack = remote.parse(remote.receive(sock, deadline=monotonic() + 6))
            if (set(ack) != {"type", "relay"} or ack["type"] != "ready"
                    or type(ack["relay"]) is not bool):
                return
            with self._lock:
                if not self._current(c) or c.roster is not sock:
                    return
                c.confirmed = enabled and c.enabled and c.epoch == epoch
                c.relay = c.confirmed and ack["relay"]

    def _pair(self, c, sock, pair):
        msg = remote.parse(remote.receive(sock, deadline=monotonic() + 6))
        with self._lock:
            lease = _Lease(self._host, c)
        if (set(msg) != {"type", "identity", "direct"} or msg["type"] != "ready"
                or not protocol.valid_binding(msg["identity"]) or msg["identity"] != pair.identity
                or not self._live(c, lease, peer=pair.identity, pair=pair)):
            return
        direct = grants.localize(msg["direct"], c.local_ip, c.server_ip, data_only=True, sibling=True)
        if direct["ice"]["local_public_address"] != c.public_ip:
            return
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
            if channels is None:
                self._retire(c, sock, pair)
                return
            with self._lock:
                if self._valid(c, lease, peer=pair.identity, pair=pair):
                    pair.channels, pair.engine = channels, engine

        if active():
            session.run(sock, direct, client=c.role == "windows", accept=accept, active=active,
                        publish=publish, mode="peer")
