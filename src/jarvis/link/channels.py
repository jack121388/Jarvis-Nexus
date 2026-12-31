"""Bounded socket streams over one reliable, ordered MiniRTC data channel."""

from __future__ import annotations

import selectors
import socket
import struct
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Callable


_ACK, _OPEN, _DATA, _CREDIT, _FIN, _RESET, _RESOURCE, _ROSTER, _PAIR, _FILE = range(10)
_OPENINGS = (_OPEN, _RESOURCE, _ROSTER, _PAIR, _FILE)
_HEADER = struct.Struct("!BBI")  # operation, acknowledged frame count, stream ID
_AMOUNT = struct.Struct("!I")
_MAX_FRAME = 12288
_MAX_STREAMS = 24  # per initiator
_MAX_RESOURCES = 10  # leave room for up to 12 SSH and 2 broker streams
_MAX_PACKETS = 60
_MAX_BYTES = 480 * 1024
_WINDOW = 384 * 1024
_HALF_CLOSE_IDLE = 300


@dataclass
class _Stream:
    sock: socket.socket
    opened: bool = False
    operation: int = _OPEN
    inbound: bytearray = field(default_factory=bytearray)
    consumed: int = 0
    allowance: int = _WINDOW
    local_eof: bool = False
    remote_eof: bool = False
    shutdown: bool = False
    active: float = field(default_factory=time.monotonic)


class Channels:
    """Open local socket pairs concurrently. Only the pump thread calls receive."""

    def __init__(self, *, client: bool, accept: Callable[[str, socket.socket], None], mode="legacy"):
        self._accept = accept
        if mode not in ("legacy", "resources", "peer", "file"):
            raise ValueError("Invalid channel mode")
        # Fixed purposes only. A sibling session must never be able to open
        # API, SSH or broker streams. Legacy handshakes keep the original wire.
        local, remote = {}, {}
        if mode == "file":
            # A single sender-initiated byte stream for the entire grant.
            # This peer has no RPC, API, broker or SSH channel in either direction.
            if client:
                local["file"] = _FILE
            else:
                remote[_FILE] = "file"
        elif mode != "peer":
            local["api" if client else "ssh"] = _OPEN
            remote[_OPEN] = "ssh" if client else "api"
        if mode in ("resources", "peer"):
            local["resource"] = _RESOURCE
            remote[_RESOURCE] = "resource"
        if mode == "resources":
            if client:
                remote.update({_ROSTER: "roster", _PAIR: "pair"})
            else:
                local.update(roster=_ROSTER, pair=_PAIR)
        self._local, self._remote = local, remote
        self._next = self._announced = 1 if client else 2
        self._expected = 2 if client else 1
        self._streams: OrderedDict[int, _Stream] = OrderedDict()
        self._control: deque[tuple[int, int]] = deque()
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._closed = False
        # Link ACKs release sender capacity on receipt. Stream credit only
        # returns after bytes reach the receiving application's socket.
        self._sent: deque[int] = deque()
        self._sent_bytes = self._received = self._received_bytes = 0
        self._pending: tuple[bytes, int] | None = None

    def _full(self, sid: int, operation: int) -> bool:
        ops = [s.operation for key, s in self._streams.items() if key % 2 == sid % 2]
        # Leave capacity for the primary API, SSH and the two broker streams.
        return (len(ops) >= _MAX_STREAMS or (operation == _RESOURCE and ops.count(operation) >= _MAX_RESOURCES)
                or (operation in (_ROSTER, _PAIR) and operation in ops))

    def _attach(self, sid: int, opened: bool, operation: int) -> socket.socket:
        app, internal = socket.socketpair()
        try:
            if app.family in (socket.AF_INET, socket.AF_INET6):  # Windows loopback
                for end in (app, internal):
                    end.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            app.setblocking(True)
            internal.setblocking(False)
            self._streams[sid] = _Stream(internal, opened, operation)
            return app
        except BaseException:
            internal.close()
            app.close()
            raise

    def open(self, kind: str) -> socket.socket:
        """Return the blocking application end. Connection errors surface as EOF."""
        with self._lock:
            if self._closed:
                raise ConnectionError("Channel closed")
            if not isinstance(kind, str) or kind not in self._local:
                raise PermissionError("Invalid channel direction")
            operation = self._local[kind]
            if ((operation == _FILE and self._next != 1)
                    or self._full(self._next, operation) or self._next > 0xFFFFFFFF
                    or len(self._control) >= 2 * _MAX_PACKETS):
                raise OSError("Channel capacity reached")
            app = self._attach(self._next, False, operation)
            self._control.append((operation, self._next))
            self._next += 2
            self._wake.set()
            return app

    def _drop(self, sid: int, *, reset: bool = False) -> None:
        stream = self._streams.pop(sid, None)
        if stream is not None:
            stream.sock.close()
        if reset:
            if len(self._control) >= 2 * _MAX_PACKETS + 2 * _MAX_STREAMS:
                raise ValueError("Too many pending channel controls")
            self._control.append((_RESET, sid))

    def _incoming(self, sid: int, operation: int) -> None:
        if sid != self._expected or operation not in self._remote or (operation == _FILE and sid != 1):
            raise ValueError("Invalid channel sequence")
        self._expected += 2
        if self._full(sid, operation):
            self._drop(sid, reset=True)
            return
        try:
            app = self._attach(sid, True, operation)
            try:
                self._accept(self._remote[operation], app)
            except BaseException:
                app.close()
                raise
        except OSError:
            self._drop(sid, reset=True)

    def receive(self, payload: bytes) -> None:
        """Consume a complete ordered message, without the transport prefix."""
        with self._lock:
            if self._closed:
                return
            try:
                self._receive(payload)
            except BaseException:
                self.close()
                raise

    def _receive(self, payload: bytes) -> None:
        size = len(payload)
        if not _HEADER.size <= size <= _MAX_FRAME:
            raise ValueError("Invalid channel frame size")
        op, ack, sid = _HEADER.unpack_from(payload)
        if ack > len(self._sent):
            raise ValueError("Invalid channel acknowledgement")
        for _ in range(ack):
            self._sent_bytes -= self._sent.popleft()
        if op == _ACK:
            if sid or not ack or size != _HEADER.size:
                raise ValueError("Invalid ACK frame")
            return
        self._received += 1
        self._received_bytes += size
        if self._received > _MAX_PACKETS or self._received_bytes > _MAX_BYTES:
            raise ValueError("Channel receive window exceeded")
        length = size - _HEADER.size
        if (not sid or op > _FILE or (op == _DATA and not length)
                or (op == _CREDIT and length != _AMOUNT.size)
                or (op not in (_DATA, _CREDIT) and length)):
            raise ValueError("Invalid channel frame")
        if op in _OPENINGS:
            self._incoming(sid, op)
            return
        limit = self._announced if sid % 2 == self._next % 2 else self._expected
        if sid >= limit:
            raise ValueError("Unknown channel")
        stream = self._streams.get(sid)
        if stream is None:
            return  # Bytes already in flight may cross a reset or final FIN.
        stream.active = time.monotonic()
        if op == _RESET:
            self._drop(sid)
        elif op == _CREDIT:
            amount = _AMOUNT.unpack_from(payload, _HEADER.size)[0]
            if not amount or stream.allowance + amount > _WINDOW:
                raise ValueError("Invalid channel credit")
            stream.allowance += amount
        elif stream.remote_eof:
            raise ValueError("Data after channel EOF")
        elif op == _FIN:
            stream.remote_eof = True
        else:
            if len(stream.inbound) + stream.consumed + length > _WINDOW:
                raise ValueError("Channel credit exceeded")
            stream.inbound.extend(payload[_HEADER.size:])

    def _deliver(self) -> bool:
        progress = False
        now = time.monotonic()
        for sid, stream in list(self._streams.items()):
            if (stream.local_eof or stream.remote_eof) and now - stream.active > _HALF_CLOSE_IDLE:
                self._drop(sid, reset=True)
                continue
            try:
                if stream.inbound:
                    n = stream.sock.send(stream.inbound)
                    if not n:
                        raise BrokenPipeError()
                    del stream.inbound[:n]
                    stream.consumed += n
                    stream.active = now
                    progress = True
                if stream.remote_eof and not stream.inbound and not stream.shutdown:
                    stream.sock.shutdown(socket.SHUT_WR)
                    stream.shutdown = True
                    progress = True
                    if stream.local_eof:
                        self._drop(sid)
            except BlockingIOError:
                continue
            except OSError:
                self._drop(sid, reset=True)
        return progress

    def _room(self) -> int:
        if len(self._sent) >= _MAX_PACKETS:
            return 0
        return min(_MAX_FRAME, _MAX_BYTES - self._sent_bytes)

    def _frame(self, ready: deque[int]) -> bytes | None:
        room = self._room()
        if room >= _HEADER.size + _AMOUNT.size:
            if self._control:
                op, sid = self._control.popleft()
                return _HEADER.pack(op, self._received, sid)
            # Keep round-robin order across pumps. Probe an idle socket only
            # once per pass, even when another stream has megabytes ready.
            while ready:
                sid = ready.popleft()
                stream = self._streams.get(sid)
                if stream is None or not stream.opened:
                    continue
                if not stream.remote_eof and stream.consumed >= _WINDOW // 4:
                    self._streams.move_to_end(sid)
                    ready.append(sid)
                    return _HEADER.pack(_CREDIT, self._received, sid) + _AMOUNT.pack(stream.consumed)
                if stream.local_eof or not stream.allowance:
                    continue
                try:
                    data = stream.sock.recv(min(room - _HEADER.size, stream.allowance))
                except BlockingIOError:
                    continue
                except OSError:
                    self._drop(sid)
                    return _HEADER.pack(_RESET, self._received, sid)
                self._streams.move_to_end(sid)
                if data:
                    ready.append(sid)
                return _HEADER.pack(_DATA if data else _FIN, self._received, sid) + data
        # Standalone ACKs never require an ACK. At most 60 are in flight on
        # top of the 60 ordinary frames. Both fit the native 128 / 512 KiB cap.
        if self._received:
            return _HEADER.pack(_ACK, self._received, 0)
        return None

    def _sent_frame(self, payload: bytes, confirmed_bytes: int) -> None:
        op, ack, sid = _HEADER.unpack_from(payload)
        self._received -= ack
        self._received_bytes -= confirmed_bytes
        if op == _ACK:
            return
        self._sent.append(len(payload))
        self._sent_bytes += len(payload)
        stream = self._streams.get(sid)
        if stream is None:
            return
        stream.active = time.monotonic()
        if op in _OPENINGS:
            self._announced += 2
            stream.opened = True
        elif op == _CREDIT:
            stream.consumed -= _AMOUNT.unpack_from(payload, _HEADER.size)[0]
        elif op == _DATA:
            stream.allowance -= len(payload) - _HEADER.size
        elif op == _FIN:
            stream.local_eof = True
            if stream.shutdown:
                self._drop(sid)

    def _transfer(self, try_send: Callable[[bytes], bool]) -> bool:
        progress = self._deliver()
        ready = deque(self._streams)
        for _ in range(_MAX_PACKETS + 1):
            if self._pending is None:
                payload = self._frame(ready)
                if payload is None:
                    break
                self._pending = payload, self._received_bytes
            payload, confirmed_bytes = self._pending
            if not try_send(payload) or self._closed:
                break
            self._pending = None
            self._sent_frame(payload, confirmed_bytes)
            progress = True
        return progress

    def _wait(self, deadline: float) -> None:
        with selectors.DefaultSelector() as selector:
            with self._lock:
                if self._closed or self._wake.is_set():
                    return
                can_send = not self._pending and self._room() >= _HEADER.size + _AMOUNT.size
                for stream in self._streams.values():
                    mask = selectors.EVENT_WRITE if stream.inbound else 0
                    if can_send and stream.opened and stream.allowance and not stream.local_eof:
                        mask |= selectors.EVENT_READ
                    if mask:
                        selector.register(stream.sock, mask)
            remaining = max(0.0, deadline - time.monotonic())
            if selector.get_map():
                try:
                    selector.select(remaining)
                except (ValueError, OSError):
                    if not self._closed:  # Concurrent close invalidates Windows handles.
                        raise
            else:
                self._wake.wait(remaining)

    def pump(self, try_send: Callable[[bytes], bool], timeout: float) -> None:
        """Advance ready streams, retrying a refused frame verbatim next time."""
        deadline = time.monotonic() + min(timeout, 0.03)
        try:
            with self._lock:
                if self._closed or self._transfer(try_send) or time.monotonic() >= deadline:
                    return
                self._wake.clear()
            self._wait(deadline)
            with self._lock:
                if not self._closed and not self._pending:
                    self._transfer(try_send)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._wake.set()
            for sid in list(self._streams):
                self._drop(sid)
            self._control.clear()
            self._sent.clear()
            self._pending = None
