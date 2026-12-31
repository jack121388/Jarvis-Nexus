"""Opt-in JFO2 flow control for one authenticated, in-memory file exchange.

The sender prefixes each original block with D. After appending it the receiver
returns R (run) or P (hold). Up to four blocks may be in flight to avoid a
round trip per block. A pause drains that window before exchanging hold frames.
After the last reply the sender proposes verification with E. The receiver
replies F only after sealing its local control, or P if a pause won the race.
The source iterator, staging file and absolute session deadline never change.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import threading
from time import monotonic


_WINDOW = 4
# Hold frames encode who requested the pause, from the sender's perspective.
_HOLD = {(True, False): b"S", (False, True): b"H", (True, True): b"B"}


@dataclass(frozen=True)
class PauseState:
    requested: bool
    local: bool
    peer: bool


class FlowControl:
    """Only user intent crosses into the worker. Only the worker confirms holds."""

    def __init__(self):
        self._changed = threading.Condition()
        self._active = self._closed = False
        self._requested = self._local = self._peer = False

    def open(self):
        with self._changed:
            self._active = not self._closed

    def close(self):
        with self._changed:
            self._closed = True
            self._active = self._requested = False
            self._changed.notify_all()

    def seal(self):
        """Stop accepting pauses atomically with checking the last user request."""
        with self._changed:
            if self._requested:
                return False
            self._active = self._local = self._peer = False
            return True

    def snapshot(self):
        with self._changed:
            if self._active:
                return PauseState(self._requested, self._local, self._peer)

    def request(self, paused):
        with self._changed:
            if not self._active or type(paused) is not bool:
                return False
            self._requested = paused
            self._changed.notify_all()
            return True

    def requested(self):
        with self._changed:
            return self._requested

    def observe(self, local, peer):
        with self._changed:
            self._local, self._peer = local, peer

    def wait(self, requested):
        with self._changed:
            self._changed.wait_for(lambda: not self._active or self._requested != requested, .2)


class Writer:
    def __init__(self, control, sock, read, check, report):
        self.control, self.sock, self.read = control, sock, read
        self.check, self.report = check, report
        self.pending = deque()
        self.peer = False

    def _reply(self):
        value = self.read(self.sock, 1)
        if value not in (b"R", b"P"):
            raise ValueError
        self.peer = value == b"P"

    def _confirm(self):
        self._reply()
        self.report(self.pending.popleft())

    def drain(self):
        while self.pending:
            self._confirm()

    def before_block(self):
        if len(self.pending) == _WINDOW:
            self._confirm()
        if not self.peer and not self.control.requested():
            return
        # Every reply must be accounted for before switching to hold frames.
        self.drain()
        self._settle()

    def _settle(self):
        while True:
            self.check()
            local = self.control.requested()
            if not (local or self.peer):
                self.control.observe(False, False)
                return
            self.sock.sendall(_HOLD[local, self.peer])
            self._reply()
            self.control.observe(local, self.peer)
            if local or self.peer:
                self.control.wait(local)

    def send(self, data, completed):
        self.sock.sendall(b"D" + data)
        self.pending.append(completed)

    def finish(self):
        self.drain()
        while True:
            self._settle()
            if not self.control.seal():
                continue
            self.check()
            self.sock.sendall(b"E")
            reply = self.read(self.sock, 1)
            if reply == b"F":
                self.check()
                return
            if reply != b"P":
                raise ValueError
            # The receiver accepted a pause after its final block reply.
            self.peer = True
            self.control.open()


class Reader:
    def __init__(self, control, sock, read, check):
        self.control, self.sock, self.read, self.check = control, sock, read, check
        self.request_count = 0

    def acknowledge(self):
        requested = self.control.requested()
        self.sock.sendall(b"P" if requested else b"R")
        self.request_count = self.request_count + 1 if requested else 0

    def block(self, count):
        while True:
            deadline = monotonic() + 30
            marker = self.read(self.sock, 1)
            if marker == b"D":
                if self.request_count >= _WINDOW:
                    raise ValueError
                self.control.observe(False, False)
                # The marker and the payload share a single block deadline.
                return self.read(self.sock, count, deadline - monotonic())
            self._hold(marker)

    def _hold(self, marker):
        if marker not in _HOLD.values():
            raise ValueError
        local = marker in (b"H", b"B")
        if local != bool(self.request_count):
            raise ValueError
        self.control.observe(local, marker in (b"S", b"B"))
        self.control.wait(self.control.requested())
        self.check()
        self.request_count = 0
        self.acknowledge()

    def finish(self):
        while True:
            marker = self.read(self.sock, 1)
            if marker != b"E":
                self._hold(marker)
                continue
            if self.request_count:
                raise ValueError
            self.check()
            if self.control.seal():
                self.sock.sendall(b"F")
                return
            self.request_count = 1
            self.sock.sendall(b"P")
