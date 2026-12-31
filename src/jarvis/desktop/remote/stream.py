"""One authenticated, non-replayable desktop stream. Only the owner thread emits UI signals."""
from __future__ import annotations

from collections import deque
from contextlib import suppress
import json
import re
import socket
import ssl
import threading
from time import monotonic
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, Qt, Signal, Slot

from jarvis import remote
from jarvis.crossdesk import available
from jarvis.link import grants, secure
from ..services import credentials
from ..services.transport import _TOKEN
from ..services.upgrade import upgrade as _upgrade


_IDLE = 12
_DIALS = threading.BoundedSemaphore(2)
_CODES = frozenset((
    "ended", "declined", "cancelled", "timeout", "busy", "offline", "unsupported",
    "locked", "screen", "permission", "network", "protocol", "disabled", "missing",
    "failed", "expired", "denied", "unready", "updated", "unavailable", "superseded", "replaced",
))


def _require(ok):
    if not ok:
        raise ValueError


def _body(request, *, companion=False):
    _require(type(companion) is bool and isinstance(request, dict) and type(request.get("control")) is bool)
    if companion:
        # The standalone Linux viewer ships only the original transport.
        from jarvis.link import hosts
        hosts.validate_stream(request)
    elif request.get("role") == "viewer":
        if "targetBinding" in request:
            _require(len(request) == 4 and request.get("target") in ("mac", "windows")
                     and isinstance(request["targetBinding"], str)
                     and re.fullmatch("[0-9a-f]{64}", request["targetBinding"]))
        else:
            _require(len(request) == 3 and request.get("target") in ("mac", "windows", "server"))
    else:
        _require(request.get("role") == "host" and len(request) == (5 if request.get("viewer") == "linux" else 4)
                 and isinstance(request.get("scope"), str) and re.fullmatch("[a-f0-9]{64}", request["scope"])
                 and isinstance(request.get("id"), str) and re.fullmatch("[a-f0-9]{32}", request["id"]))
    return json.dumps(request, separators=(",", ":")).encode("ascii")


def _shutdown(sock):
    if sock is not None:
        with suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)


class _Session:
    """One reader and one serialized writer, sharing bounded queues and the negotiated grant."""

    def __init__(self, base, token, request, notify, *, connector=None, companion=False):
        request = dict(request) if isinstance(request, dict) else {}
        self.credentials = base, token, request
        self.viewer = request.get("role") == "viewer"
        self.companion = companion
        self.connector = connector if self.viewer or companion else None
        self.linux = self.viewer and request.get("target") == "server"
        self.linux_caller = request.get("role") == "host" and request.get("viewer") == "linux"
        self.requested = not companion and request.get("control") is True
        self.notify = notify
        self.cv = threading.Condition()
        self.inbox, self.outbox = deque(), deque()
        self.sock = None
        self.local_ip = self.server_ip = None
        self.pending = None
        self.reason = ""
        self.first = self.waiting = self.pong = self.writing = self.goodbye = False
        self.seen = self.setup_deadline = float("inf")  # Armed after the HTTP upgrade.
        self.control = None
        self.flow = None

    def stop(self, code, *, local=False):
        with self.cv:
            if self.reason:
                return
            self.reason = code if type(code) is str and code in _CODES else "failed"
            self.credentials = None
            self.inbox.clear()
            self.outbox.clear()
            # Only the socketpair belongs to us. A pending TLS handshake
            # closes its own socket, even when it finishes after cancellation.
            self.goodbye = local and self.first and not self.writing
            if not self.goodbye:
                _shutdown(self.sock)
            self.cv.notify()

    def detached(self):
        self.stop("cancelled")

    def _check(self, packet, incoming):
        """Only authenticated signaling can cross this socket after ready."""
        _require(isinstance(packet, bytes))
        if packet.startswith(b"S"):
            _require(self.flow is not None)
            self.flow.check(packet, incoming=incoming)
            return "signal", packet

        _require(incoming)
        event = remote.parse(packet)
        kind = event["type"]
        if kind == "end":
            _require(len(event) == 2 and type(event.get("code")) is str and event["code"] in _CODES)
            self.stop(event["code"])
        elif kind in ("ping", "pong"):
            _require(len(event) == 1)
            if kind == "ping":
                self.pong = True
        elif kind == "waiting":
            _require(self.viewer and self.control is None and not self.waiting and len(event) == 1)
            self.waiting = True
        elif kind == "ready":
            _require(self.control is None and self.waiting == self.viewer and len(event) == 3)
            _require(type(event.get("control")) is bool and (not event["control"] or self.requested))
            direct = grants.localize(event.get("direct"), self.local_ip, self.server_ip, data_only=False)
            # A registered Linux viewer can share the public IP of the broker.
            # The host accepted this specific viewer role and offer. A regular
            # desktop offer must never be mistaken for the managed server.
            via_server_address = direct["remote_address"] == self.server_ip
            if self.companion:
                # Both endpoints are desktops even behind the broker's NAT.
                # localize() already requires equal public IPs for LAN ICE.
                _require(not direct["relay_only"] or not direct["ice"]["allow_lan"])
            elif self.linux_caller and via_server_address:
                _require(not direct["ice"]["allow_lan"])
            else:
                _require(via_server_address == self.linux)
            self.flow = remote.SignalFlow(direct, viewer=self.viewer)
            self.control = event["control"]
            packet = remote.message("ready", direct=direct, control=self.control)
            self.setup_deadline = monotonic() + 30
        else:
            raise ValueError
        return kind, packet

    def _deadline(self):
        deadline = min(self.seen + _IDLE, self.setup_deadline)
        if self.inbox:
            deadline = min(deadline, self.inbox[0][1])
        if self.outbox:
            deadline = min(deadline, self.outbox[0][1])
        return deadline

    def active(self):
        with self.cv:
            if not self.reason and monotonic() >= self._deadline():
                self.stop("timeout")
            return not self.reason

    def connected(self):
        # Only the local engine can complete setup. Receiving a heartbeat
        # or a remote claim of success must never extend this deadline.
        with self.cv:
            if not self.active():
                return False
            if self.flow is None or not self.flow.described:
                self.stop("protocol")
                return False
            self.setup_deadline = float("inf")
            self.cv.notify()
            return True

    def queue(self, packet, *, incoming):
        with self.cv:
            if self.reason:
                return
            # The reader may resume before the writer after a long stall.
            # A late packet must not refresh an already expired session.
            now = monotonic()
            if now >= self._deadline():
                self.stop("timeout")
                return
            kind, packet = self._check(packet, incoming)
            if not incoming or not self.first or self.pong:
                self.cv.notify()
            if incoming:
                self.first = True
                self.seen = now
            if kind in ("ping", "pong", "end"):
                return
            items = self.inbox if incoming else self.outbox
            # SignalFlow already caps each ICE generation at 1 MiB. Keep
            # room for the two initial server messages on the inbound path.
            if len(items) >= 258:
                self.stop("network")
                return
            items.append((packet, now + _IDLE))
        if incoming:
            self.notify()

    def take(self, items):
        packet, deadline = items.popleft()
        if monotonic() >= deadline:
            self.stop("timeout")
            return None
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

    def _dial(self, base):
        # DNS may outlive a socket timeout. Bound abandoned attempts and never
        # give this worker the token or a request it could send after cancel.
        sock, code = None, "failed"
        try:
            dial = self.connector if self.connector is not None else credentials.connect
            sock = dial(base, timeout=10)
            code = ""
        except (FileNotFoundError, PermissionError, ssl.SSLCertVerificationError, ValueError):
            code = "denied"
        except (socket.timeout, TimeoutError):
            code = "timeout"
        except OSError:
            code = "network"
        finally:
            _DIALS.release()
            with self.cv:
                if not self.reason:
                    self.pending = sock, code
                    self.cv.notify()
                elif sock is not None:
                    sock.close()

    def connect(self):
        with self.cv:
            if self.reason:
                return self.reason
            base, token, request = self.credentials
            self.credentials = None
        if not base or not isinstance(token, str) or not _TOKEN.fullmatch(token):
            return "denied"
        origin = urlsplit(base)
        if origin.scheme != "https":
            return "denied"
        try:
            body = _body(request, companion=self.companion)
        except ImportError:
            return "updated"
        # Only a primary client may view. Never fall back to its credential
        # store if a companion host has lost its dedicated connector.
        if self.companion:
            if self.viewer and self.connector is not None:
                return "denied"
            if not self.viewer and (not callable(self.connector) or self.connector is credentials.connect):
                return "denied"
        if not available():
            return "unsupported"
        if not _DIALS.acquire(blocking=False):
            return "busy"
        try:
            threading.Thread(target=self._dial, args=(base,), name="Jarvis desktop TLS", daemon=True).start()
        except RuntimeError:
            _DIALS.release()
            raise
        with self.cv:
            if not self.cv.wait_for(lambda: self.pending or self.reason, timeout=10):
                self.stop("timeout")
            if self.pending is None:
                return self.reason
            sock, code = self.pending
            self.pending = None
        if code:
            return code
        try:
            self.local_ip, self.server_ip = sock.getsockname()[0], sock.getpeername()[0]
            code = _upgrade(sock, origin, token, body, lambda: self.reason, companion=self.companion)
            with self.cv:
                if self.reason or code:
                    return self.reason or code
                self.sock = secure.bridge(sock)
                sock = None
            return ""
        finally:
            if sock is not None:
                sock.close()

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
                    secure.finish(self.sock, timeout=1.0)
            try:
                finished(self.reason)
            except RuntimeError:
                pass  # The Qt owner was destroyed during shutdown.


class Stream(QObject):
    incoming = Signal(bytes)
    finished = Signal(str)
    _queued = Signal()
    _done = Signal(str)

    def __init__(self, base: str, token: str, request: dict, parent=None, *, connector=None, companion=False):
        super().__init__(parent)
        try:
            base = credentials.normalize_base(base)
        except ValueError:
            base = ""
        self._used = False
        self._session = _Session(base, token, request, self._queued.emit,
                                 connector=connector, companion=companion)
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
    def active(self):
        return self._session.active()

    def connected(self):
        return self._session.connected()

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
