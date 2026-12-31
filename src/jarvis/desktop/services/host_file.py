"""One foreground, cancellable file offer over an independently authenticated data peer."""
from __future__ import annotations

from concurrent.futures import Future, InvalidStateError, TimeoutError as FutureTimeout
from contextlib import suppress
import json
import re
import select
import sys
import threading
from time import monotonic, time
from urllib.parse import urlsplit
import weakref

from PySide6.QtCore import QObject, Qt, Signal, Slot

from ... import crossdesk, remote
from ...link import grants, secure
from ...link.file_offer import FLOW_VERSION, LinuxFileRef, Offer
from ...link.file_storage import Destination, Source
from ._host_file_flow import FlowControl
from ._host_file_wire import Failure, Pipe, reason
from .credentials import normalize_base
from .upgrade import upgrade


_DIALS = threading.BoundedSemaphore(2)
_END = ("declined", "cancelled", "busy", "offline", "timeout", "expired", "denied",
        "changed", "updated", "network", "protocol", "failed", "unsupported")


def _dial(result, connector, base):
    # DNS can outlive both the timeout and the dialog. No file, offer or token
    # is handed to the dialer, and a late result cannot initiate an upgrade.
    sock = None
    try:
        sock = connector(base, timeout=10)
        code = ""
    except Exception as exc:
        code = reason(exc)
    finally:
        _DIALS.release()
    try:
        result.set_result((sock, code))
    except InvalidStateError:
        if sock is not None:
            sock.close()


def _require(condition):
    if not condition:
        raise Failure("protocol")


class _Exchange:
    def __init__(self, peer, source, owner):
        self.peer = peer
        self.source = source
        self.owner = weakref.ref(owner)
        self.lock = threading.Lock()
        self.code = ""
        self.offer = self.destination = self.review = None
        self.flow = None
        self._flow_supported = False
        self.next_check = 0.
        self.complete = False
        self._budget(24)

    def _budget(self, seconds):
        self.limit = monotonic(), time(), seconds

    def _expired(self):
        start, wall, limit = self.limit
        return max(monotonic() - start, abs(time() - wall)) >= limit

    def stop(self, code="cancelled"):
        with self.lock:
            if not self.code and not self.complete:
                self.code = code
                if self.flow:
                    self.flow.close()

    def _allow_flow(self):
        self._flow_supported = True

    def current(self, *, force=False):
        if self.code or self.complete:
            return False
        if self._expired():
            self.stop("expired")
        elif force or monotonic() >= self.next_check:
            try:
                valid = self.peer.current() is True
            except Exception:
                valid = False
            if not valid:
                self.stop("changed")
            self.next_check = monotonic() + .5
            if self._expired():
                self.stop("expired")
        return not self.code and not self.complete

    def check(self, *, force=False):
        if not self.current(force=force):
            raise Failure(self.code or "cancelled")

    def notify(self, event, value):
        owner = self.owner()
        if owner is not None:
            try:
                owner._event.emit(event, value)
                return
            except RuntimeError:
                pass
        self.stop()

    def accept(self, dest):
        with self.lock:
            if (self.code or self.complete or self._expired() or self.source is not None
                    or not self.review or self.destination is not None
                    or not isinstance(dest, Destination) or dest.offer != self.offer):
                return False
            self.destination = dest
            return True

    def _connect(self):
        peer = self.peer
        if type(peer.ref) is not LinuxFileRef:
            # The standalone Linux viewer has no companion-host transport.
            _require(sys.platform != "linux")
            from ...link.hosts import DeviceRef
            _require(type(peer.ref) is DeviceRef)
        _require(callable(peer.connector) and peer.base == normalize_base(peer.base)
                 and peer.base.startswith("https://"))
        fields = peer.ref.fields()
        if self.source is None:
            fields["role"] = "receive"
        else:
            _require(isinstance(self.source, Source))
            self.offer = Offer.read(self.source.offer.fields())
            fields.update(role="send", offer=self.offer.fields())
        body = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
        _require(len(body) <= 2048)
        if not crossdesk.available():
            raise Failure("unsupported")
        self.check(force=True)
        if not _DIALS.acquire(blocking=False):
            raise Failure("busy")
        result = Future()
        try:
            threading.Thread(target=_dial, args=(result, peer.connector, peer.base),
                             name="Jarvis file TLS", daemon=True).start()
        except RuntimeError:
            _DIALS.release()
            raise
        deadline = monotonic() + 10
        while True:
            try:
                tls, code = result.result(.1)
                break
            except FutureTimeout:
                if (not self.current() or monotonic() >= deadline) and result.cancel():
                    raise Failure(self.code or "timeout") from None
        if code:
            raise Failure(code)
        try:
            self.check(force=True)
            if monotonic() >= deadline:
                raise TimeoutError
            self.local_ip, self.server_ip = tls.getsockname()[0], tls.getpeername()[0]
            code = upgrade(tls, urlsplit(peer.base), peer.token, body,
                           lambda: not self.current(), file=True, on_file_flow=self._allow_flow)
            if code:
                raise Failure(code)
            self.check(force=True)
            return secure.bridge(tls)
        except BaseException:
            tls.close()
            raise

    def _negotiate(self, sock):
        waiting = confirmed = False
        self._budget(12)
        heard = monotonic()
        ping = heard + 4
        sock.settimeout(3)
        while True:
            self.check()
            now = monotonic()
            if now - heard >= 15:
                raise TimeoutError
            if now >= ping:
                remote.send(sock, remote.message("ping"))
                ping = now + 4
            if self.destination is not None and not confirmed:
                self.check(force=True)
                remote.send(sock, remote.message("ready", id=self.review, confirm=True))
                confirmed = True
            if not select.select([sock], [], [], .1)[0]:
                continue
            packet = remote.receive(sock, deadline=now + 4, check=self.check)
            self.check()
            event = remote.parse(packet)
            heard = monotonic()
            if event["type"] == "end":
                _require(len(event) == 2 and event.get("code") in _END)
                raise Failure(event["code"])
            if not waiting:
                _require(event == {"type": "waiting"})
                self._budget(90)
                waiting = True
                self.notify("status", "waiting")
            elif event == {"type": "pong"}:
                continue
            elif event["type"] == "waiting":
                _require(not self.review and set(event) == {"type", "id", "offer"}
                         and isinstance(event["id"], str) and re.fullmatch("[0-9a-f]{32}", event["id"]))
                offer = Offer.read(event["offer"])
                _require(self.source is None or offer == self.offer)
                self.check(force=True)
                self._budget(120)
                self.offer, self.review = offer, event["id"]
                self.notify("status", "pending")
                if self.source is None:
                    self.notify("offered", offer)
            else:
                keys = {"type", "id", "direct"}
                _require(event["type"] == "ready" and self.review and set(event) in (keys, keys | {"flow"})
                         and event.get("id") == self.review and (self.source is not None or confirmed))
                if "flow" in event:
                    _require(self._flow_supported and type(event["flow"]) is int and event["flow"] == FLOW_VERSION)
                direct = grants.localize(event.get("direct"), self.local_ip, self.server_ip,
                                         data_only=True, sibling=True)
                _require(not direct["relay_only"] or not direct["ice"]["allow_lan"])
                self.check(force=True)
                self._budget(3600)
                if "flow" in event:
                    self.flow = FlowControl()
                self.notify("status", "connecting")
                return direct

    def run(self):
        code = "failed"
        try:
            sock = self._connect()
            try:
                try:
                    direct = self._negotiate(sock)
                except Failure:
                    if self.code in ("cancelled", "declined"):
                        with suppress(OSError):
                            remote.send(sock, remote.message("end", code=self.code))
                    raise
                code = Pipe(self, self.review).run(sock, direct)
            finally:
                secure.finish(sock, timeout=.5)
        except Exception as exc:
            code = reason(exc)
        finally:
            with self.lock:
                self.complete = True
                if self.code and code not in ("done", "uncertain"):
                    code = self.code
            if self.flow:
                self.flow.close()
            if self.destination is not None:
                with suppress(Exception):
                    self.destination.close()
            self.peer = self.source = self.destination = None
            self.notify("finished", code)


class Transfer(QObject):
    """Only the originating dialog can approve a destination for this single review."""

    offered = Signal(object)
    progress = Signal(int, int)
    status = Signal(str)
    finished = Signal(str)
    _event = Signal(str, object)

    def __init__(self, peer, source=None, parent=None):
        super().__init__(parent)
        self._exchange = _Exchange(peer, source, self)
        self._started = self._reviewing = False
        self._event.connect(self._deliver, Qt.ConnectionType.QueuedConnection)
        self.destroyed.connect(lambda *_, work=self._exchange: work.stop())

    def start(self):
        if self._started:
            raise ValueError
        self._started = True
        try:
            threading.Thread(target=self._exchange.run, name="Jarvis file offer", daemon=True).start()
        except RuntimeError:
            self._event.emit("finished", "failed")

    def stop(self, code="cancelled"):
        if self._exchange is not None:
            self._exchange.stop(code if self._reviewing and code in ("declined", "expired") else "cancelled")

    def accept(self, destination):
        if self._reviewing and self._exchange and self._exchange.accept(destination):
            self._reviewing = False
            return True
        return False

    def supports_pause(self):
        return bool(self._exchange and self._exchange.flow)

    def flow_state(self):
        work = self._exchange
        if work and work.flow and not work.code and not work.complete:
            return work.flow.snapshot()

    def set_paused(self, paused):
        work = self._exchange
        return bool(work and work.flow and not work.code and not work.complete
                    and work.flow.request(paused))

    @Slot(str, object)
    def _deliver(self, event, value):
        work = self._exchange
        if work is None:
            return
        if event == "finished":
            self._exchange = None
            self._reviewing = False
            self.finished.emit(value)
        elif not work.code:
            if event == "offered" and not work.complete:
                self._reviewing = True
                self.offered.emit(value)
            elif event == "progress":
                self.progress.emit(*value)
            elif event == "status":
                self.status.emit(value)
