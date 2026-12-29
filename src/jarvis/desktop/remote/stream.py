"""One authenticated, non-replayable desktop stream. Only the owner thread emits UI signals."""
from __future__ import annotations

from collections import deque
from contextlib import suppress
import ipaddress
import json
import re
import select
import socket
import threading
from time import monotonic
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, Qt, Signal, Slot

from jarvis import remote
from jarvis.video import available
from ..services.transport import _NETWORKS, _TOKEN, normalize_base


_IDLE = 12
_CODES = frozenset((
    "ended", "declined", "cancelled", "timeout", "busy", "offline", "unsupported",
    "locked", "screen", "permission", "network", "protocol", "disabled", "missing",
    "failed", "expired", "denied", "unready", "updated", "unavailable", "superseded", "replaced",
))


def _require(ok):
    if not ok:
        raise ValueError


def _body(request):
    _require(type(request.get("control")) is bool)
    if request.get("role") == "viewer":
        _require(len(request) == 3 and request.get("target") in ("mac", "windows", "server"))
    else:
        _require(request.get("role") == "host" and len(request) == 4
                 and isinstance(request.get("scope"), str) and re.fullmatch("[a-f0-9]{64}", request["scope"])
                 and isinstance(request.get("id"), str) and re.fullmatch("[a-f0-9]{32}", request["id"]))
    return json.dumps(request, separators=(",", ":")).encode("ascii")


def _upgrade(sock, origin, token, body, *, video=False):
    # Guard against a CGNAT destination routed outside the tailnet before
    # sending any authentication material. The Gate also verifies the peer.
    local = ipaddress.ip_address(sock.getsockname()[0])
    if not any(local in net for net in _NETWORKS):
        return "denied"
    capability = f"{remote.VIDEO_HEADER}: {remote.VIDEO_CAPABILITY}\r\n" if video else ""
    headers = (
        "POST /api/desktop/stream HTTP/1.1\r\n"
        f"Host: {origin.netloc}\r\nOrigin: {origin.geturl()}\r\n"
        f"X-Jarvis-Token: {token}\r\n{capability}"
        "Connection: Upgrade\r\nUpgrade: Jarvis-Desktop/1\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    )
    sock.settimeout(10)
    sock.sendall(headers.encode("ascii") + body)

    # A buffered HTTPResponse can swallow the first binary packet sent with
    # the 101. Read only through the delimiter, with one total header budget.
    deadline = monotonic() + 10
    data = bytearray()
    while not data.endswith(b"\r\n\r\n"):
        _require(len(data) < 8192)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        sock.settimeout(remaining)
        byte = sock.recv(1)
        if not byte:
            raise EOFError
        data.extend(byte)
    first, *fields = bytes(data[:-4]).split(b"\r\n")
    status = re.fullmatch(rb"HTTP/1\.([01]) ([0-9]{3})(?: [ -~]*)?", first)
    _require(status)
    code = int(status[2])
    if code != 101:
        return {400: "unavailable", 404: "unavailable", 403: "denied", 409: "busy"}.get(code, "protocol")
    _require(status[1] == b"1")
    response = {}
    for line in fields:
        name, sep, value = line.lower().partition(b":")
        _require(sep and re.fullmatch(rb"[a-z0-9-]+", name) and name not in response)
        response[name] = value.strip(b" \t")
    _require(response.get(b"connection") == b"upgrade" and response.get(b"upgrade") == b"jarvis-desktop/1"
             and b"transfer-encoding" not in response and b"content-length" not in response)
    return ""


def _shutdown(sock):
    if sock is not None:
        with suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)


class _Session:
    """One reader and one serialized writer, sharing bounded queues and the negotiated grant."""

    def __init__(self, base, token, request, notify):
        request = dict(request) if isinstance(request, dict) else {}
        self.credentials = base, token, request
        self.viewer = request.get("role") == "viewer"
        self.requested = request.get("control") is True
        self.notify = notify
        self.cv = threading.Condition()
        self.inbox, self.outbox = deque(), deque()
        self.sock = None
        self.reason = ""
        self.first = self.waiting = self.pong = self.writing = self.goodbye = False
        self.seen = self.setup_deadline = float("inf")  # Armed after the HTTP upgrade.
        self.control = None
        self.offered_video = False
        self.flow = remote.FrameFlow()
        self.delivered = 0

    def stop(self, code, *, local=False):
        with self.cv:
            if self.reason:
                return
            self.reason = code if type(code) is str and code in _CODES else "failed"
            self.credentials = None
            self.inbox.clear()
            self.outbox.clear()
            # Never finish transmitting a pending image just to send an end
            # message. Interrupt a blocked send or handshake immediately.
            self.goodbye = local and self.first and not self.writing
            if not self.goodbye:
                _shutdown(self.sock)
            self.cv.notify()

    def detached(self):
        self.stop("cancelled")

    def _check(self, packet, incoming):
        """Check both directions before queuing. A view grant cannot acquire input later."""
        _require(isinstance(packet, bytes))
        from_host = incoming == self.viewer
        if packet.startswith((b"F", b"V")):
            _require(from_host and self.control is not None)
            self.flow.frame(packet)
            return "frame"

        event = remote.parse(packet)
        kind = event["type"]
        if kind == "end":
            _require(len(event) == 2 and type(event.get("code")) is str and event["code"] in _CODES)
            self.stop(event["code"], local=not incoming)
        elif incoming and kind in ("ping", "pong"):
            _require(len(event) == 1)
            if kind == "ping":
                self.pong = True
        elif incoming and kind == "waiting":
            _require(self.viewer and self.control is None and not self.waiting and len(event) == 1)
            self.waiting = True
        elif incoming and kind == "ready":
            _require(self.control is None and type(event.get("control")) is bool)
            video = "video" in event
            _require(len(event) == (3 if video else 2))
            _require(not video or (self.offered_video and event["video"] == "av1"))
            _require(not event["control"] or self.requested)
            self.flow = remote.FrameFlow(video=video)
            self.control = event["control"]
            # Allow time to start the desktop, but heartbeats alone cannot
            # keep an empty viewer waiting forever.
            self.setup_deadline = monotonic() + 2 * _IDLE
        elif self.control is None:
            raise ValueError
        elif from_host:
            if kind == "cursor":
                _require(len(event) == 3 and remote.coordinate(event.get("x"))
                         and remote.coordinate(event.get("y")))
            else:
                _require(kind == "notice" and len(event) == 2
                         and event.get("code") in ("screen", "unready", "permission", "locked"))
        elif kind in ("ack", "discard"):
            self.flow.feedback(event, delivered=self.delivered)
            if kind == "discard" and not self.flow.ack:
                # Allow a full JPEG to arrive even if the initial video
                # decoder failed near the end of its startup budget.
                self.setup_deadline = monotonic() + 2 * _IDLE
        elif kind == "quality":
            _require(len(event) == 2 and event.get("value") in ("auto", "sharp", "smooth"))
        else:
            _require(self.control and self.flow.ack)
            remote.validate_input(event)
        return kind

    def _deadline(self):
        deadline = self.seen + _IDLE
        if self.inbox:
            deadline = min(deadline, self.inbox[0][2])
        if self.outbox:
            deadline = min(deadline, self.outbox[0][2])
        # A minimized viewer can stop painting. Only bound the first image
        # while there is nothing left for that viewer to display.
        if not self.flow.ack and self.flow.consumed == self.flow.seq:
            deadline = min(deadline, self.setup_deadline)
        return deadline

    def queue(self, packet, *, incoming):
        with self.cv:
            if self.reason or (not incoming and self.control is None):
                return
            # The reader may resume before the writer after a long stall.
            # A late packet must not refresh an already expired session.
            now = monotonic()
            if now >= self._deadline():
                self.stop("timeout")
                return
            kind = self._check(packet, incoming)
            if not incoming or not self.first or self.pong:
                self.cv.notify()
            if incoming:
                self.first = True
                self.seen = now
            if kind in ("ping", "pong", "end"):
                return
            items = self.inbox if incoming else self.outbox
            if kind in ("cursor", "move", "quality", "ack") and items and items[-1][0] == kind:
                items[-1] = kind, packet, items[-1][2]
                return
            # A dropped key release or patch would desynchronize the session.
            if len(items) >= 128:
                self.stop("network")
                return
            items.append((kind, packet, now + _IDLE))
        if incoming:
            self.notify()

    def take(self, items):
        # Network pongs can continue while a UI is suspended. Never replay
        # stale input when the event loop resumes.
        kind, packet, deadline = items.popleft()
        if monotonic() >= deadline:
            self.stop("timeout")
            return None
        # An ACK cannot cover a frame still sitting in a local queue.
        if kind == "frame":
            self.delivered += 1
        return packet

    def _next(self):
        with self.cv:
            self.writing = False
            while not self.reason:
                now = monotonic()
                deadline = self._deadline()
                if now >= deadline:
                    raise TimeoutError
                if self.pong:
                    self.pong = False
                    packet = remote.message("pong")
                elif self.first and now >= self.ping:
                    self.ping = now + 3
                    packet = remote.message("ping")
                elif self.outbox:
                    packet = self.take(self.outbox)
                else:
                    self.cv.wait((min(deadline, self.ping) if self.first else deadline) - now)
                    continue
                self.writing = True
                return packet
            return None

    def _write(self):
        try:
            while (packet := self._next()) is not None:
                remote.send(self.sock, packet)
            if self.goodbye:
                self.sock.settimeout(.2)
                remote.send(self.sock, remote.message("end", code=self.reason))
        except (socket.timeout, TimeoutError):
            self.stop("timeout")
        except OSError:
            self.stop("network")
        finally:
            self.stop("failed")
            _shutdown(self.sock)

    def connect(self):
        with self.cv:
            if self.reason:
                return self.reason
            base, token, request = self.credentials
            self.credentials = None
        if not base or not isinstance(token, str) or not _TOKEN.fullmatch(token):
            return "denied"
        origin = urlsplit(base)
        address = ipaddress.ip_address(origin.hostname)
        if not any(address in net for net in _NETWORKS):
            return "denied"
        body = _body(request)
        self.offered_video = available()
        family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        self.sock = sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setblocking(False)
        # A cancellable numeric connect avoids a lingering OS connect timeout.
        if self.reason:
            return self.reason
        try:
            sock.connect((str(address), origin.port))
        except BlockingIOError:
            deadline = monotonic() + 10
            while not self.reason:
                if monotonic() >= deadline:
                    raise TimeoutError
                _, writable, failed = select.select([], [sock], [sock], .1)
                if failed or writable:
                    if sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                        raise OSError
                    break
        return self.reason or _upgrade(sock, origin, token, body, video=self.offered_video)

    def run(self, finished):
        writer = None
        code = "failed"
        try:
            code = self.connect()
            if code:
                return
            self.sock.settimeout(_IDLE)
            self.seen = monotonic()
            self.setup_deadline = self.seen + 50
            self.ping = self.seen + 3
            thread = threading.Thread(target=self._write, name="Jarvis desktop send", daemon=True)
            thread.start()
            writer = thread
            while not self.reason:
                self.queue(remote.receive(self.sock), incoming=True)
        except (socket.timeout, TimeoutError):
            code = "timeout"
        except (EOFError, OSError):
            code = "network"
        except (ValueError, TypeError, OverflowError):
            code = "protocol"
        except RuntimeError:
            code = "failed"
        finally:
            self.stop(code)
            if writer is not None:
                writer.join()
            if self.sock is not None:
                with suppress(OSError):
                    self.sock.close()
            try:
                finished(self.reason)
            except RuntimeError:
                pass  # The Qt owner was destroyed during shutdown.


class Stream(QObject):
    incoming = Signal(bytes)
    finished = Signal(str)
    _queued = Signal()
    _done = Signal(str)

    def __init__(self, base: str, token: str, request: dict, parent=None):
        super().__init__(parent)
        try:
            base = normalize_base(base)
        except ValueError:
            base = ""
        self._used = False
        self._session = _Session(base, token, request, self._queued.emit)
        self._queued.connect(self._deliver, Qt.ConnectionType.QueuedConnection)
        self._done.connect(self._finish, Qt.ConnectionType.QueuedConnection)
        self.destroyed.connect(self._session.detached)

    def start(self):
        if self._used:
            return
        self._used = True
        try:
            threading.Thread(target=self._session.run, args=(self._done.emit,),
                             name="Jarvis desktop receive", daemon=True).start()
        except RuntimeError:
            self._session.stop("failed")
            self._done.emit("failed")

    def send(self, packet: bytes):
        try:
            self._session.queue(packet, incoming=False)
        except (TypeError, ValueError, OverflowError):
            self.close("protocol")

    def close(self, code="ended"):
        self._session.stop(code, local=True)
        if not self._used:
            self._used = True
            self._done.emit(self._session.reason)

    @property
    def awaiting_host(self):
        # A quick end can clear a queued ready packet before Qt delivers it.
        # A view-only grant (False) is still a completed handshake.
        with self._session.cv:
            return self._session.waiting and self._session.control is None

    @Slot()
    def _deliver(self):
        with self._session.cv:
            if not self._session.inbox:
                return
            packet = self._session.take(self._session.inbox)
        if packet is not None:
            self.incoming.emit(packet)

    @Slot(str)
    def _finish(self, code):
        self.finished.emit(code)
