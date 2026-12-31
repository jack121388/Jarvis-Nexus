"""Presentation of byte counts and recent throughput for one visible phase."""
from __future__ import annotations

from collections import deque
from math import ceil

from ...link.file_offer import MAX_SIZE


_STALL_SECONDS = 4

def _size(value):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} B" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024


class FileProgress:
    def __init__(self):
        self.done = 0
        self.total = None
        self._samples = deque(maxlen=64)
        self._held = False

    def record(self, done, total, now):
        if (type(done) is not int or type(total) is not int or not self.done <= done <= total <= MAX_SIZE
                or self.total not in (None, total)):
            return False
        self.done, self.total = done, total
        if not self._held and (not self._samples or self._samples[-1][1] != done):
            # Once a stall has been reported, the gap is not representative
            # of the new link. Rebuild the estimate from fresh progress.
            if self._samples and now - self._samples[-1][0] >= _STALL_SECONDS:
                self._samples.clear()
            self._samples.append((now, done))
            while len(self._samples) > 2 and self._samples[1][0] <= now - 5:
                self._samples.popleft()
        return True

    def text(self, now, *, held=False):
        if held != self._held:
            self._held = held
            self._samples.clear()
            if not held:
                self._samples.append((now, self.done))
        amount = f"{_size(self.done)} / {_size(self.total)}"
        if self.done == self.total or not self._samples:
            return amount
        end, done = self._samples[-1]
        if now - end >= _STALL_SECONDS:
            return amount + "  ·  等待数据…"
        start, previous = self._samples[0]
        if end - start < .5 or done <= previous:
            return amount
        rate = (done - previous) / (end - start)
        seconds = max(1, ceil((self.total - done) / rate))
        hours, remainder = divmod(seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        eta = f"{hours:02d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"
        return f"{amount}  ·  {_size(rate)}/s  ·  预计剩余 {eta}"
