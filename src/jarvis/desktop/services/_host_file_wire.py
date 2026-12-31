"""One reviewed byte stream. File bytes never enter the broker or a resource service."""
from __future__ import annotations

from contextlib import closing, suppress
import hashlib
import json
import secrets
import socket
import ssl
import threading
from time import monotonic, time

from ...link import session
from ...link.file_offer import CHUNK
from ...resources.protocol import ResourceError
from ._host_file_flow import Reader, Writer


class Failure(Exception):
    """Only a stable local code is ever passed to the UI."""


def reason(error):
    if isinstance(error, Failure):
        return error.args[0]
    if isinstance(error, ResourceError):
        codes = ("cancelled", "changed", "exists", "checksum", "uncertain", "denied", "unsupported", "io")
        return error.code if error.code in codes else "failed"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, (PermissionError, ssl.SSLCertVerificationError)):
        return "denied"
    if isinstance(error, (OSError, EOFError)):
        return "network"
    if isinstance(error, (TypeError, ValueError, StopIteration)):
        return "protocol"
    return "failed"


def _receive(sock, count, timeout=30):
    # One total budget per block, including all fragments of a partial read.
    until = monotonic() + timeout
    block = bytearray(count)
    tail = memoryview(block)
    while tail:
        left = until - monotonic()
        if left <= 0:
            raise TimeoutError
        sock.settimeout(left)
        size = sock.recv_into(tail)
        if not size:
            raise EOFError
        tail = tail[size:]
    sock.settimeout(30)
    return bytes(block)


def _expect(sock, receipt, timeout=30):
    if _receive(sock, len(receipt), timeout) != receipt:
        raise Failure("protocol")


class Pipe:
    """The MiniRTC pump stays responsive during file I/O, verification and cancellation."""

    def __init__(self, owner, identifier):
        self.owner = owner
        self.offer = owner.offer
        self.source, self.destination = owner.source, owner.destination
        nonce = bytes.fromhex(identifier)
        metadata = json.dumps(self.offer.fields(), sort_keys=True, separators=(",", ":"),
                              ensure_ascii=False).encode()
        self.flow = owner.flow
        self.header = (b"JFO2" if self.flow else b"JFO1") + nonce + hashlib.sha256(metadata).digest()
        self.ready = b"R2" if self.flow else b"R"
        self.receipt = b"K" + nonce
        self.worker = self.sock = self.engine = None
        self.result = self.route = ""
        self.ending = threading.Event()
        self.authorizing = self.committing = self.saved = self.verifying = False
        self.next_report = self.next_route = 0.
        self.completed = self.reported = 0
        self.open_by = float("inf")
        self.approval_lock = threading.Lock()
        self.approved = threading.Event()
        self.challenge = self.proof_at = None
        self.requested = False

    def pending(self):
        """Called on the signaling thread only. Never retry a lost final proof."""
        with self.approval_lock:
            if self.challenge and not self.requested:
                self.requested = True
                return self.challenge

    def approve(self, nonce):
        with self.approval_lock:
            if not self.requested or self.approved.is_set() or type(nonce) is not str or nonce != self.challenge:
                raise ValueError
            self.approved.set()
            return True

    def _authorize(self):
        # A current RTC path is not proof that both registrations still exist.
        # Require a new server round trip for each side's publication decision.
        self._check()
        with self.approval_lock:
            if self.challenge:
                raise Failure("protocol")
            self.proof_at = monotonic(), time()
            self.challenge = secrets.token_hex(16)
        while not self.approved.wait(.05):
            if self._cancelled():
                raise Failure("cancelled")
        self._check()

    def _cancelled(self, *, force=False):
        if self.ending.is_set() or not self.owner.current(force=force):
            return True
        # The proof must remain fresh through source exhaustion / final rename,
        # even if the local filesystem stalls or the computer suspends.
        if self.proof_at and not (self.authorizing or self.saved):
            start, wall = self.proof_at
            if max(monotonic() - start, abs(time() - wall)) >= 8:
                self.owner.stop("timeout")
                return True
        return self.ending.is_set()

    def _check(self):
        if self._cancelled(force=True):
            raise Failure("cancelled")

    def _report(self, completed):
        self.completed = completed
        now = monotonic()
        if now >= self.next_report or completed == self.offer.size:
            self.reported = completed
            self.next_report = now + .12
            self.owner.notify("progress", (completed, self.offer.size))

    def _hold(self):
        self._check()
        # A hold can begin inside the ordinary progress throttle interval.
        if self.reported != self.completed:
            self.next_report = 0.
            self._report(self.completed)

    def _verify(self):
        self.verifying = True
        if self.flow:
            self.flow.close()
        if not self.offer.size:
            self._report(0)
        self.owner.notify("status", "verifying")

    def _send(self, sock):
        sock.sendall(self.header)
        _expect(sock, self.ready)
        self._check()
        writer = None
        if self.offer.size:
            self._report(0)
            if self.flow:
                writer = Writer(self.flow, sock, _receive, self._hold, self._report)
                self.flow.open()
        with closing(self.source.chunks(self._cancelled)) as blocks:
            for offset in range(0, self.offer.size, CHUNK):
                if writer:
                    writer.before_block()
                data = next(blocks)
                if not isinstance(data, bytes) or len(data) != min(CHUNK, self.offer.size - offset):
                    raise Failure("changed")
                if self._cancelled():
                    raise Failure("cancelled")
                if writer:
                    writer.send(data, offset + len(data))
                else:
                    sock.sendall(data)
                    self._report(offset + len(data))
            if writer:
                writer.finish()
            self._verify()
            # Keep the selected source pinned until the destination has independently
            # verified its private staging file. Exhaustion rechecks the original file.
            _expect(sock, b"V", 180)
            self._authorize()
            if next(blocks, None) is not None:
                raise Failure("changed")
        # A receipt queued before we approved publication cannot prove a save.
        challenge = secrets.token_bytes(16)
        self._check()
        self.authorizing = True
        sock.sendall(b"C" + challenge)
        _expect(sock, self.receipt + challenge)
        self.saved = True
        sock.sendall(b"A")
        # Don't tear down MiniRTC with the ACK still in the local socket buffer.
        sock.settimeout(2)
        sock.recv(1)

    def _receive(self, sock):
        dest = self.destination
        _expect(sock, self.header)
        self._check()
        dest.begin()
        self._check()
        sock.sendall(self.ready)
        reader = None
        if self.offer.size:
            self._report(0)
            if self.flow:
                reader = Reader(self.flow, sock, _receive, self._hold)
                self.flow.open()
        for offset in range(0, self.offer.size, CHUNK):
            size = min(CHUNK, self.offer.size - offset)
            block = reader.block(size) if reader else _receive(sock, size)
            if self._cancelled():
                raise Failure("cancelled")
            dest.append(offset, block)
            self._report(offset + len(block))
            if reader:
                # A write can outlive a foreground cancellation. Never issue
                # another block credit after the exchange has been retired.
                if self._cancelled():
                    raise Failure("cancelled")
                reader.acknowledge()
        if reader:
            reader.finish()
        self._verify()
        dest.verify(self._cancelled)
        self._check()
        sock.sendall(b"V")
        _expect(sock, b"C")
        challenge = _receive(sock, 16)
        self._authorize()
        self.committing = True
        dest.commit(lambda: self._cancelled(force=True))
        self.saved = True
        sock.sendall(self.receipt + challenge)
        _expect(sock, b"A", 8)

    def _copy(self):
        code = "failed"
        try:
            with self.sock as sock:
                self._check()
                sock.settimeout(30)
                if self.source is not None:
                    self._send(sock)
                else:
                    self._receive(sock)
        except Exception as exc:
            code = reason(exc)
        finally:
            if self.flow:
                self.flow.close()
            if self.destination is not None:
                with suppress(Exception):
                    self.destination.close()
            # A missing acknowledgement after C cannot safely be retried. A
            # completed local publication, however, survives loss of the receipt.
            self.result = "done" if self.saved else "uncertain" if self.authorizing else code

    def _accept(self, kind, sock):
        if kind != "file" or self.worker or self._cancelled():
            sock.close()
            raise Failure("protocol")
        self.sock = sock
        self.worker = threading.Thread(target=self._copy, name="Jarvis file copy", daemon=True)
        try:
            self.worker.start()
            # Only the copy worker may release its pinned file, including if
            # a slow volume outlives cancellation of the signaling connection.
            self.owner.destination = self.owner.review = None
        except RuntimeError:
            self.worker = None
            sock.close()
            raise

    def _publish(self, channels, engine):
        self.engine = engine
        if channels is None:
            self.ending.set()
            if self.sock is not None:
                with suppress(OSError):
                    self.sock.shutdown(socket.SHUT_RDWR)
            return
        self._check()
        self.open_by = monotonic() + 20
        self._route()
        if self.source is not None:
            self._accept("file", channels.open("file"))

    def _route(self):
        if self.engine and not self.verifying and monotonic() >= self.next_route:
            self.next_route = monotonic() + .5
            route = self.engine.stats.get("path")
            if route not in ("direct", "relay"):
                route = "connected"
            if self.route != route:
                self.route = route
                self.owner.notify("status", route)

    def _active(self):
        if self.result or self._cancelled():
            return False
        if not self.worker and monotonic() >= self.open_by:
            raise TimeoutError
        self._route()
        return True

    def should_notify_cancel(self):
        # Once publication may have started, only its receipt or an uncertain
        # result is meaningful. A late Cancel cannot undo an approved rename.
        return bool(self.flow and self.owner.code == "cancelled"
                    and not (self.authorizing or self.committing or self.saved))

    def run(self, sock, direct):
        code = "network"
        try:
            end = session.run(sock, direct, client=self.source is not None, accept=self._accept,
                              active=self._active, publish=self._publish, mode="file", approval=self)
            if self.flow and end in ("cancelled", "expired"):
                code = end
        except Exception as exc:
            code = reason(exc)
        finally:
            self._publish(None, None)
            if self.worker:
                self.worker.join(timeout=2)
        if self.worker and self.worker.is_alive() and (self.authorizing or self.committing):
            return "done" if self.saved else "uncertain"
        if self.result in ("done", "uncertain"):
            return self.result
        if self.result and self.result not in ("network", "cancelled"):
            return self.result
        return code
