"""Authenticated resource routing and CrossDesk signaling between enrolled desktops."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import select
import threading
from time import monotonic

from .. import remote
from ..resources import protocol
from ..resources.protocol import ResourceError, SIBLING


_ROSTER_TTL = 7.


@dataclass(eq=False, repr=False)
class _Peer:
    device: str
    peer: tuple
    stop: threading.Event
    identity: str
    owner: object
    channels: object = None
    lease: protocol.Lease | None = None
    enabled: bool = False
    seen: float = 0.
    announced: str = ""
    ready: bool = False
    first_report: float = 0.
    # Last explicit grant, independent of the roster socket's liveness.
    # None means this link has never finished its initial negotiation.
    grant: bool | None = None

    def status(self):
        if self.stop.is_set() or not self.channels:
            return "offline"
        if not self.identity:
            return "unsupported"
        if not self.seen or monotonic() - self.seen >= _ROSTER_TTL:
            return "offline"
        return "server" if self.enabled and self.lease and self.lease.active(self.owner) else "denied"


def _paired(left, right):
    """Both endpoints have acknowledged the current opposite registration."""
    return (left is not None and right is not None and left.ready and right.ready
            and left.status() == "server" and right.status() == "server"
            and left.announced == right.identity and right.announced == left.identity)


class Resources:
    """No external listener. Both broker streams originate on live device links."""

    def __init__(self, server, server_pin):
        self._server = server
        self._identity = protocol.binding(server_pin) if protocol.valid_binding(server_pin) else ""
        self._peers = {}
        self._withdrawals = {}
        self._host = None
        self._lock = threading.Lock()
        self._closed = False
        self._pair = None
        self._retry = 0.
        self._receiver = protocol.Receiver(16)

    def set_host(self, host):
        with self._lock:
            if self._closed or self._host is host:
                return
            self._host = host
            # An old grant must never dispatch into a replacement owner.
            for peer in self._peers.values():
                peer.stop.set()
            self._peers.clear()

    def close(self):
        with self._lock:
            self._closed = True
            self._host = None
            for peer in self._peers.values():
                peer.stop.set()
            self._peers.clear()

    def binding(self, role):
        if self._closed:
            return ""
        if role == "server":
            return self._identity
        if role in SIBLING and self._identity:
            try:
                return self._server.gate.resource_identity(role)
            except PermissionError:
                pass
        return ""

    def status(self, role):
        with self._lock:
            if self._host is None or not self._identity:
                return "unsupported"
            if not self._host.enabled:
                return "denied"
            if role == "server":
                return "server"
            peer = self._peers.get(role)
            return peer.status() if peer else "offline"

    def available(self, role):
        return self.status(role) == "server"

    def task_status(self, role, identity):
        """A waiting hint and revocation counter, never a grant to make a call."""
        with self._lock:
            host = self._host
            if self._closed or not host or not host.enabled or not self._identity:
                return "denied", None
            stamp = (host.epoch, self._withdrawals.get(role, 0))
            peer = self._peers.get(role)
            if not peer or peer.stop.is_set():
                return "offline", stamp
            if (not identity or peer.identity != identity or peer.owner is not host
                    or peer.lease and not peer.lease.active(host)):
                return "changed", stamp
            status = peer.status()
            # During desktop startup the device link can answer before the
            # resource hub is attached. The first false reply is ambiguous
            # for at most one heartbeat lifetime. A withdrawal never is.
            if (status == "denied" and peer.lease and not peer.enabled
                    and peer.grant is None and peer.first_report
                    and monotonic() - peer.first_report < _ROSTER_TTL):
                return "initializing", stamp
            return status, stamp

    def offer(self, device, address, stop, headers):
        """Negotiate once on the original authenticated HTTP upgrade."""
        identity, extra = "", {}
        host = self._host
        if (self._identity and host is not None and
                headers.get_all(protocol.HEADER, []) == [protocol.VERSION]):
            identity = protocol.binding(self._server.gate.desktop_scope(device, address))
            extra["resources"] = dict(version=1, role=device, identity=identity, server=self._identity)
        return _Peer(device, address, stop, identity, host), extra

    def publish(self, peer, channels):
        with self._lock:
            if channels is None:
                if self._peers.get(peer.device) is peer:
                    del self._peers[peer.device]
                return
            if self._closed or peer.stop.is_set():
                return
            if peer.owner is not self._host:
                peer.stop.set()
                return
            peer.channels = channels
            self._peers[peer.device] = peer
            self._retry = 0.
        if peer.identity:
            threading.Thread(target=self._roster, args=(peer,), daemon=True,
                             name="Jarvis resource grants").start()

    def _current(self, peer):
        with self._lock:
            return (not peer.stop.is_set() and self._host is not None
                    and self._peers.get(peer.device) is peer)

    def _valid(self, peer):
        # Check the current registration at every dispatch and relay, even in
        # the interval before the primary session's next authorization tick.
        return (peer.status() == "server" and self._current(peer)
                and self._server.gate.valid(peer.peer, peer.device)
                and self.binding(peer.device) == peer.identity)

    def _destination(self, role, identity=None):
        with self._lock:
            peer = self._peers.get(role)
            status = peer.status() if peer else "offline"
        if status != "server":
            raise ResourceError(status)
        if identity is not None and identity != peer.identity:
            raise ResourceError("changed")
        protocol.expect(role, peer.identity)
        if not self._valid(peer):
            raise ResourceError("denied")
        return peer

    def _forward(self, peer, source, action, params, data, allowed):
        def live():
            return allowed() and self._valid(peer)

        if not live():
            raise ResourceError("offline")
        try:
            stream = peer.channels.open("resource")
        except OSError:
            raise ResourceError("offline") from None
        return protocol.request(stream, peer.device, peer.identity, action, params, data, live,
                                source=source)

    def call(self, role, action, params, data=b""):
        if not isinstance(role, str) or role not in SIBLING:
            raise ResourceError("invalid")
        protocol.expect("server", self._identity)
        lease = protocol.Lease(self._host)
        peer = self._destination(role)
        return self._forward(peer, ("server", self._identity), action, params, data,
                             lambda: lease.active(self._host))

    def accept(self, peer, stream):
        lease = protocol.Lease(self._host)

        def allowed():
            return lease.active(self._host) and self._valid(peer)

        def route(source, target, identity, action, params, data, live):
            if target == "server":
                if identity != self._identity:
                    raise ResourceError("changed")
                return protocol.dispatch(lease.host, source, action, params, data, live)
            if target != SIBLING[peer.device]:
                raise ResourceError("denied")
            dest = self._destination(target, identity)
            if not _paired(peer, dest):
                raise ResourceError("offline")
            return self._forward(dest, source, action, params, data, live)

        self._receiver.accept(stream, (peer.device, peer.identity), allowed, route)

    def _roster(self, peer):
        """Exchange short leases even while direct ICE is unavailable or retrying."""
        other = SIBLING[peer.device]
        while self._current(peer):
            lease = protocol.Lease(peer.owner)
            if not lease.active(self._host):
                peer.stop.wait(1)
                continue
            try:
                with peer.channels.open("roster") as sock:
                    sock.settimeout(4)
                    while self._current(peer) and lease.active(self._host):
                        if self.binding(peer.device) != peer.identity:
                            peer.stop.set()
                            return
                        identity = self.binding(other)
                        with self._lock:
                            sibling = self._peers.get(other)
                            status = sibling.status() if sibling else "offline"
                            if status == "server" and identity != sibling.identity:
                                status = "offline"
                        remote.send(sock, remote.message("waiting", status=status, identity=identity))
                        reply = remote.parse(remote.receive(sock, deadline=monotonic() + 5))
                        if (set(reply) != {"type", "enabled"} or reply["type"] != "waiting"
                                or type(reply["enabled"]) is not bool):
                            raise ValueError
                        with self._lock:
                            if (self._peers.get(peer.device) is not peer or peer.stop.is_set()
                                    or not lease.active(self._host)):
                                break
                            peer.lease = lease
                            peer.seen = monotonic()
                            if not peer.first_report:
                                peer.first_report = peer.seen
                            expired = peer.grant is None and peer.seen - peer.first_report >= _ROSTER_TTL
                            if expired or peer.grant is True and not reply["enabled"]:
                                # Retain a withdrawal even when a subsequent
                                # re-grant arrives between two task checks or
                                # immediately after an expired first refusal.
                                self._withdrawals[peer.device] = self._withdrawals.get(peer.device, 0) + 1
                                peer.grant = False
                            if reply["enabled"]:
                                peer.grant = True
                            peer.enabled = reply["enabled"]
                            peer.announced = identity
                            peer.ready = status == "server"
                            relay = _paired(peer, self._peers.get(other))
                            self._match()
                        # A desktop can report availability immediately after
                        # this receipt. It must not race the server's admission.
                        remote.send(sock, remote.message("ready", relay=relay))
                        peer.stop.wait(.5 if peer.ready and peer.enabled and not relay else 1.5)
            except (OSError, EOFError, ValueError, RuntimeError):
                pass
            finally:
                with self._lock:
                    peer.seen, peer.enabled, peer.announced = 0., False, ""
                    peer.ready = False
            peer.stop.wait(2)

    def _match(self):
        # Called with the registry lock. One Windows offerer and one Mac
        # answerer. Neither side can select another address, role or purpose.
        if self._pair or monotonic() < self._retry:
            return
        win, mac = self._peers.get("windows"), self._peers.get("mac")
        if not _paired(win, mac):
            return
        self._pair = win, mac
        try:
            threading.Thread(target=self._broker, args=self._pair, daemon=True,
                             name="Jarvis peer signaling").start()
        except RuntimeError:
            self._pair = None
            self._retry = monotonic() + 10

    def _broker(self, win, mac):
        try:
            with ExitStack() as opened:
                if not self._valid(win) or not self._valid(mac):
                    return
                sockets = [opened.enter_context(p.channels.open("pair")) for p in (win, mac)]
                grants = self._server.ice.grants(win.peer[0], mac.peer[0], data_only=True, sibling=True)
                if not self._valid(win) or not self._valid(mac):
                    return
                flow = remote.SignalFlow(grants[0], viewer=True)
                for sock, direct, other in zip(sockets, grants, (mac, win)):
                    sock.settimeout(3)
                    remote.send(sock, remote.message("ready", direct=direct, identity=other.identity))
                self._signals(win, mac, sockets, flow)
        except (OSError, EOFError, ValueError, RuntimeError):
            # The S route remains available. Never log grants, SDP or payloads.
            pass
        finally:
            with self._lock:
                self._pair = None
                if self._peers.get("windows") is win and self._peers.get("mac") is mac:
                    self._retry = monotonic() + 15

    def _signals(self, win, mac, sockets, flow):
        start = monotonic()
        last = [start, start]
        check_at = 0.

        def check():
            nonlocal check_at
            now = monotonic()
            if min(last) + 12 <= now or (not flow.described and now >= start + 35):
                raise TimeoutError
            if not _paired(win, mac):
                raise PermissionError
            if now >= check_at:
                if not self._valid(win) or not self._valid(mac):
                    raise PermissionError
                check_at = now + 1

        while True:
            check()
            for sock in select.select(sockets, [], [], .25)[0]:
                i = sockets.index(sock)
                packet = remote.receive(sock, deadline=monotonic() + 4, check=check)
                check()
                last[i] = monotonic()
                if packet.startswith(b"S"):
                    flow.check(packet, incoming=bool(i))
                    remote.send(sockets[1 - i], packet)
                elif remote.parse(packet) == {"type": "ping"}:
                    remote.send(sock, remote.message("pong"))
                else:
                    return
