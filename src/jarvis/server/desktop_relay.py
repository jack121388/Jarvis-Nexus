"""Match a single viewer with the owner-approved host on the private API.

Keep invitations only in memory. A username, a screen name or a green
presence indicator never authorizes sharing. Both sockets must pass Gate.
"""
from __future__ import annotations

from contextlib import suppress
import secrets
import select
import socket
import threading
import time

from .. import remote
from . import desktop_linux
from .values import require, validate_request_id


_PEERS = ("mac", "windows")
_WAIT = 45
# A visible prompt checks in every 1.7 seconds. Tolerate two missed checks.
_OFFER_LEASE = 6


class _Closed(Exception):
    def __init__(self, code):
        self.code = code


def _allowed(condition):
    if not condition:
        raise _Closed("protocol")


class _Peer:
    """Only one reader. Serialize pongs, forwards and terminal messages."""

    def __init__(self, sock, device, check, *, video=False):
        self.sock = sock
        self.device = device
        self.check = check
        self.video = video
        self.lock = threading.Lock()
        self.last_rx = self.last_ping = time.monotonic()

    def write(self, packet):
        with self.lock:
            remote.send(self.sock, packet)

    def end(self, code):
        # Never hold the matching lock during socket IO.
        with suppress(OSError, ValueError):
            self.write(remote.message("end", code=code))

    def read(self, delay):
        now = time.monotonic()
        if now - self.last_rx >= 12:
            raise _Closed("timeout")
        if now - self.last_ping >= 3:
            self.write(remote.message("ping"))
            self.last_ping = now
        if not select.select([self.sock], [], [], delay)[0]:
            return None, None
        packet = remote.receive(self.sock)
        self.last_rx = time.monotonic()
        if packet.startswith((b"F", b"V")):
            return packet, None
        event = remote.parse(packet)
        kind = event["type"]
        if kind == "end":
            code = event.get("code")
            raise _Closed(code if code in ("cancelled", "locked", "permission", "screen",
                                           "unready", "failed", "protocol") else "ended")
        if kind in ("ping", "pong"):
            _allowed(len(event) == 1)
            if kind == "ping":
                self.write(remote.message("pong"))
            return None, None
        return packet, event


class _Call:
    def __init__(self, viewer, target, control):
        self.id = None
        self.reoffer_at = 0.
        self.viewer = viewer
        self.target = target
        self.control = control
        self.host = None
        self.deadline = time.monotonic() + _WAIT
        self.ready = threading.Event()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.reason = "ended"
        self.flow = remote.FrameFlow()

    def finish(self, code):
        with self.lock:
            if not self.stop.is_set():
                self.reason = code
                self.stop.set()

    def validate(self, source, packet, event):
        """Apply consent and backpressure before forwarding any data."""
        if source is self.host:
            if event is None:
                with self.lock:
                    self.flow.frame(packet)
            elif event["type"] == "cursor":
                _allowed(len(event) == 3 and remote.coordinate(event.get("x"))
                         and remote.coordinate(event.get("y")))
            else:
                _allowed(event["type"] == "notice" and len(event) == 2
                         and event.get("code") in ("screen", "unready", "permission", "locked"))
            return

        _allowed(event is not None)
        if event["type"] in ("ack", "discard"):
            with self.lock:
                self.flow.feedback(event)
        elif event["type"] == "quality":
            _allowed(len(event) == 2 and event.get("value") in ("auto", "smooth", "sharp"))
        else:
            _allowed(self.control and self.flow.ack > 0)
            remote.validate_input(event)

    def monitor(self):
        # Recheck the actual socket peers out of band. Never block input
        # delivery on a device lookup or trust the cached presence map.
        while not self.stop.wait(20):
            try:
                for peer in (self.viewer, self.host):
                    if peer and not peer.check():
                        self.finish("denied")
                        return
            except Exception:
                self.finish("denied")
                return

    def pump(self, source, dest):
        while not self.stop.is_set():
            packet, event = source.read(0.25)
            if packet is not None and not self.stop.is_set():
                self.validate(source, packet, event)
                dest.write(packet)

    def _grant(self, video):
        # The viewer upgrades before the host joins. Select the codec here
        # and leave the original two-field ready message intact for v1 peers.
        if video:
            self.flow = remote.FrameFlow(video=True)
            return remote.message("ready", control=self.control, video="av1")
        return remote.message("ready", control=self.control)

    def view(self):
        viewer = self.viewer
        viewer.write(remote.message("waiting"))
        threading.Thread(target=self.monitor, daemon=True, name="Desktop identity").start()
        if self.target == "server":
            status = desktop_linux.status()
            if status != "ready":
                raise _Closed(status)
            video = viewer.video and desktop_linux.video_available()
            viewer.write(self._grant(video))
            self.ready.set()
            desktop_linux.serve(viewer.sock, self.control, self.stop, video=video)
            return
        while self.host is None:
            if self.stop.is_set():
                return
            remaining = self.deadline - time.monotonic()
            if remaining <= 0 or (self.id is None and remaining < _WAIT - 9):
                raise _Closed("timeout" if self.id else "offline")
            packet, _ = viewer.read(0.15)
            _allowed(packet is None)
        if self.stop.is_set():
            return
        grant = self._grant(viewer.video and self.host.video)
        viewer.write(grant)
        self.host.write(grant)
        self.ready.set()
        self.pump(viewer, self.host)

    def share(self, peer):
        while not self.ready.wait(0.2):
            if self.stop.is_set():
                return
            if time.monotonic() > self.deadline + 1:
                raise _Closed("timeout")
        self.pump(peer, self.viewer)


class DesktopHub:
    """One Mac, one Windows PC and one server. A device can join one call."""

    def __init__(self):
        self.changed = threading.Condition()
        self.call = None
        self.closed = False
        self.listeners = set()
        self.seen = {}

    def close(self):
        with self.changed:
            self.closed = True
            call = self.call
            if call:
                call.finish("updated")
            self.changed.notify_all()
            if call and call.target == "server":
                # The viewer's daemon thread owns the virtual display and
                # temporary Xauthority. Wait for its cleanup before CLI exit.
                self.changed.wait_for(lambda: self.call is not call, timeout=5)

    def _pending(self, device):
        c = self.call
        return (c and c.target == device and c.host is None and not c.stop.is_set()
                and time.monotonic() < c.deadline)

    def _listen(self, device, deadline):
        # A restarted client can leave an old long poll behind. Issuing its
        # HTTP response does not mean a prompt was displayed. Wait for a
        # check or a decision before offering again to this same device.
        while not self.closed:
            now = time.monotonic()
            wait = deadline - now
            if wait <= 0:
                break
            if self._pending(device):
                call = self.call
                if now >= call.reoffer_at:
                    remaining = int(call.deadline - now)
                    if remaining < 1:
                        break
                    # Invalidate any delayed decision from the old prompt.
                    # The caller's original deadline and requested mode stand.
                    call.id = secrets.token_hex(16)
                    call.reoffer_at = now + _OFFER_LEASE
                    return {"id": call.id, "from": call.viewer.device,
                            "control": call.control, "remaining": remaining}
                wait = min(wait, call.reoffer_at - now)
            self.changed.wait(wait)
        return {}

    def request(self, device, req):
        require(device in _PEERS and isinstance(req, dict))
        if req == {"action": "status"}:
            with self.changed:
                active = [key for key, last in self.seen.items() if time.monotonic() - last < 30]
            return {"linux": desktop_linux.status(), "active": active}
        with self.changed:
            if req.get("action") in ("check", "decline"):
                require(set(req) == {"action", "id"} or
                        (req["action"] == "decline" and set(req) == {"action", "id", "reason"}
                         and req["reason"] in ("locked", "screen", "permission", "unready", "declined")))
                validate_request_id(req.get("id"))
                current = bool(self._pending(device) and self.call.id == req["id"])
                if req["action"] == "check":
                    if current:
                        self.call.reoffer_at = time.monotonic() + _OFFER_LEASE
                    return {"pending": current}
                if current:
                    self.call.finish(req.get("reason", "declined"))
                    self.changed.notify_all()
                return {}
            require(req == {"action": "listen"})
            if self.closed or device in self.listeners:
                return {}
            self.listeners.add(device)
            self.seen[device] = time.monotonic()
            try:
                return self._listen(device, self.seen[device] + 20)
            finally:
                self.listeners.discard(device)

    def _join(self, peer, req):
        with self.changed:
            if self.closed:
                raise _Closed("updated")
            _allowed(type(req.get("control")) is bool and len(req) == 3)
            if req.get("role") == "viewer":
                _allowed(req.get("target") in (*_PEERS, "server") and req["target"] != peer.device)
                if self.call:
                    raise _Closed("busy")
                self.call = _Call(peer, req["target"], req["control"])
                self.changed.notify_all()
            else:
                _allowed(req.get("role") == "host")
                validate_request_id(req.get("id"))
                if not self._pending(peer.device) or self.call.id != req["id"]:
                    raise _Closed("superseded")
                _allowed(self.call.control or not req["control"])
                self.call.control = req["control"]
                self.call.host = peer
            return self.call

    def stream(self, handler, device, req):
        require(device in _PEERS and isinstance(req, dict))
        require(handler.request_version == "HTTP/1.1"
                and handler.headers.get_all("Connection", []) == ["Upgrade"]
                and handler.headers.get_all("Upgrade", []) == ["Jarvis-Desktop/1"])
        ip = handler.client_address[0]
        # A standing grant is local to one approved device registration. Check
        # it against the current gate, including when enrollment changed while
        # an old HTTP listener was waiting. Old interactive hosts omit scope.
        scope = None
        if "scope" in req:
            require(req.get("role") == "host" and isinstance(req["scope"], str) and len(req["scope"]) == 64)
            req = req.copy()
            scope = req.pop("scope")

        def authorized():
            gate = handler.server.gate
            return (gate.authorize(ip, handler.headers, write=True) == device
                    and (scope is None or scope == gate.desktop_scope(device)))

        handler.close_connection = True
        handler._responding = True
        video = handler.headers.get_all(remote.VIDEO_HEADER, []) == [remote.VIDEO_CAPABILITY]
        peer = _Peer(handler.connection, device, authorized, video=video)
        call, code = None, "ended"
        try:
            peer.sock.settimeout(10)
            peer.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            handler.send_response(101, "Switching Protocols")
            handler.send_header("Connection", "Upgrade")
            handler.send_header("Upgrade", "Jarvis-Desktop/1")
            handler.end_headers()
            handler.wfile.flush()
            if scope is not None and not authorized():
                raise _Closed("denied")
            call = self._join(peer, req)
            if call.viewer is peer:
                call.view()
            else:
                call.share(peer)
        except _Closed as exc:
            code = exc.code
        except (EOFError, OSError):
            code = "network"
        except ValueError:
            code = "protocol"
        except Exception:
            code = "failed"
        finally:
            if call:
                call.finish(code)
                code = call.reason
                if call.viewer is peer:
                    with self.changed:
                        if self.call is call:
                            self.call = None
                        self.changed.notify_all()
            if not (call and call.target == "server" and call.ready.is_set() and code == "ended"):
                peer.end(code)
