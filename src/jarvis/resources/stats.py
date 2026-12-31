"""Host telemetry. Each continuous grant gets its own in-memory history."""

from __future__ import annotations

from collections import deque
import ctypes as ct
from heapq import nlargest
from pathlib import Path
import re
import sys
import threading
import time

from .protocol import ResourceError, authorized
from .stats_common import Probe

_MINUTE = 60
_HISTORY = 24 * 60
_REFRESH = 1.0
_LIMIT = 20
_NUMERIC = (
    "cpu_pct", "cpu_mhz", "cpu_temp_c", "gpu_pct", "gpu_mhz", "gpu_temp_c", "system_temp_c",
    "vram_used", "vram_total", "mem_used", "mem_total", "disk_used", "disk_total",
    "disk_read_bps", "disk_write_bps", "net_up_bps", "net_down_bps", "battery_pct",
)
_LABELS = ("os", "arch", "cpu_name", "gpu_name")
_FLAGS = ("battery_charging", "ac_power")
_UNSAFE_NAME = re.compile(
    r"[/\\=<>\r\n\t]|(?:^|\s)--?\w|(?:bearer|password|token|secret)\s*[: ]"
    r"|(?:^|[\s:])(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|eyJ[A-Za-z0-9_-]{8,}\.)", re.I
)


def _probe():
    if sys.platform == "win32":
        from .stats_windows import Windows
        return Windows()
    if sys.platform == "darwin":
        from .stats_mac import Mac
        return Mac()
    if sys.platform.startswith("linux"):
        from .stats_linux import Linux
        return Linux()
    return Probe()


def _display(value, process=False):
    if not isinstance(value, str) or (process and (not value.isprintable() or _UNSAFE_NAME.search(value))):
        return None
    clean = "".join(c for c in value if c.isprintable()).strip()
    return clean[:64 if process else 128] or None


def _number(key, value):
    if type(value) not in (int, float) or not -100 <= value < 2**64:
        return None
    if key.endswith("_temp_c"):
        return round(value, 1) if value <= 200 else None
    if value < 0 or (key.endswith("_pct") and value > 100):
        return None
    if key.endswith("_mhz") and not 0.01 <= value <= 100000:
        return None
    if not value and (key.endswith("_total") or key == "cpu_count"):
        return None
    rounded = round(value, 2) if key.endswith(("_pct", "_mhz")) else round(value)
    # A byte over a whole minute or a single process tick on a many-core
    # host can round to zero. Preserve the measured fraction for the UI.
    if value > 0 and not rounded and key.endswith(("_pct", "_bps")):
        return value
    return rounded


def _rates(previous, current, elapsed):
    """Only count increments from the same device across both samples."""
    if not previous or not current or elapsed <= 0:
        return None, None
    deltas = []
    for key in previous.keys() & current.keys():
        a, b = previous[key]
        c, d = current[key]
        if c >= a and d >= b:
            deltas.append((c - a, d - b))
    if not deltas:
        return None, None
    return tuple(sum(items) / elapsed for items in zip(*deltas))


class _Meter:
    def __init__(self):
        self.previous = {}
        self.at = None
        self.wall = None
        self.proc_at = None
        self.totals = {}

    def measure(self, raw, now, wall):
        last = self.previous
        elapsed = now - self.at if self.at is not None else 0
        if self.wall is not None and (
                elapsed <= 0 or elapsed > 2 * _MINUTE or wall < self.wall
                or abs((wall - self.wall) - elapsed) > 5):
            # Sleep and clock corrections can leave counters and elapsed
            # time covering different intervals. Start a fresh baseline.
            last = {}
            self.totals.clear()
            self.proc_at = None
            for key in ("cpu_pct", "net_up_bps", "net_down_bps", "disk_read_bps", "disk_write_bps"):
                raw.pop(key, None)
        if "cpu_ticks" in last and "cpu_ticks" in raw:
            busy, total = raw["cpu_ticks"]
            prev_busy, prev_total = last["cpu_ticks"]
            if total > prev_total and busy >= prev_busy:
                raw["cpu_pct"] = 100 * (busy - prev_busy) / (total - prev_total)
        for source, keys in (
            ("net_counts", ("net_up_bps", "net_down_bps")),
            ("disk_counts", ("disk_read_bps", "disk_write_bps")),
        ):
            if source in raw:
                raw[keys[0]], raw[keys[1]] = _rates(last.get(source), raw[source], elapsed)
        self.at, self.wall = now, wall
        self.previous = {k: raw[k] for k in ("cpu_ticks", "net_counts", "disk_counts") if k in raw}
        result = {key: _number(key, raw.get(key)) for key in
                  (*_NUMERIC, "cpu_count", "cpu_base_mhz", "uptime_s")}
        for prefix in ("vram", "mem", "disk"):
            total, used = result[prefix + "_total"], result[prefix + "_used"]
            if total is not None and used is not None and used > total:
                result[prefix + "_used"] = None
        result.update({key: _display(raw.get(key)) for key in _LABELS})
        result.update({k: raw.get(k) if type(raw.get(k)) is bool else None for k in _FLAGS})
        result["ts"] = round(wall, 3)
        return result

    def processes(self, rows, count, now):
        elapsed = now - self.proc_at if self.proc_at is not None else 0
        totals = {}
        # Keep at most the visible rows. Only CPU counters, keyed by process
        # creation time as well as PID, need to survive to the next scan.
        visible = nlargest(_LIMIT, self._process_rows(rows, count, elapsed, totals),
                           key=lambda row: (row["cpu_pct"] or 0, row["mem_bytes"] or 0))
        self.totals, self.proc_at = totals, now
        return visible

    def _process_rows(self, rows, count, elapsed, totals):
        for p in rows:
            name = _display(p.name, process=True)
            if not name or type(p.pid) is not int or not 0 < p.pid < 2**32:
                continue
            key = (p.pid, p.started)
            previous = self.totals.get(key)
            pct = None
            if type(p.seconds) in (int, float) and 0 <= p.seconds < 2**64:
                totals[key] = p.seconds
                if previous is not None and p.seconds >= previous and count and elapsed > 0:
                    pct = min(100, 100 * (p.seconds - previous) / (elapsed * count))
            memory = _number("mem_bytes", p.rss)
            if pct is not None or memory is not None:
                yield dict(pid=p.pid, name=name, cpu_pct=_number("cpu_pct", pct), mem_bytes=memory)


class _Session:
    """One sampler for all callers. Background work never enumerates processes."""

    def __init__(self):
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.probe = None
        self.meter = _Meter()
        self.history = deque(maxlen=_HISTORY)
        self.latest = {}
        self.top = []
        self.health = None

    def _refresh(self):
        if self.probe is None:
            try:
                self.probe = _probe()
            except (OSError, AttributeError, ValueError, ct.ArgumentError):
                self.probe = Probe()
        if self.stop.is_set():
            raise ResourceError("denied")
        now = time.monotonic()
        if self.meter.at is None or now - self.meter.at >= _REFRESH:
            raw = self.probe.sample()
            self.latest = self.meter.measure(raw, time.monotonic(), time.time())
            if self.meter.proc_at is None or now - self.meter.proc_at > 10:
                self.top = []
                self.meter.totals.clear()
                self.meter.proc_at = None

    def snapshot(self, include_processes, count):
        with self.lock:
            if self.stop.is_set():
                raise ResourceError("denied")
            self._refresh()
            now = time.monotonic()
            if self.stop.is_set() or not authorized():
                raise ResourceError("denied")
            if include_processes and (self.meter.proc_at is None or now - self.meter.proc_at >= _REFRESH):
                try:
                    self.top = self.meter.processes(self.probe.processes(), self.latest["cpu_count"], now)
                except (OSError, ValueError, LookupError, ArithmeticError, AttributeError, ct.ArgumentError):
                    self.top = []
            result = dict(self.latest, disk_health=self.health)
            result["processes"] = [row.copy() for row in self.top] if include_processes else []
            result["history"] = []
            if count:
                cutoff = time.time() - _HISTORY * _MINUTE
                result["history"] = [
                    entry.copy() for entry in list(self.history)[-count:]
                    if cutoff < entry["ts"] <= self.latest["ts"]
                ]
            return result

    def _record(self):
        with self.lock:
            if self.stop.is_set():
                return
            self._refresh()
            ts = self.latest["ts"]
            # Do not duplicate slots after wall clock corrections or fill gaps
            # caused by sleep, shutdown or a disabled permission.
            while self.history and self.history[-1]["ts"] >= ts:
                self.history.pop()
            while self.history and self.history[0]["ts"] <= ts - _HISTORY * _MINUTE:
                self.history.popleft()
            entry = {key: self.latest[key] for key in _NUMERIC if self.latest[key] is not None}
            if entry:
                self.history.append(dict(entry, ts=ts))

    def run(self):
        next_health = 0
        try:
            while not self.stop.is_set():
                start = time.monotonic()
                try:
                    self._record()
                    if not self.stop.is_set() and start >= next_health:
                        health = self.probe.health()
                        next_health = start + self.probe.health_interval
                        self.health = health if health in ("ok", "warning", "critical") else None
                except Exception:
                    # Optional native providers can fail when hardware disappears.
                    # Do not log raw system data or let a transient error kill sampling.
                    self.health = None
                self.stop.wait(max(1, _MINUTE - (time.monotonic() - start)))
        finally:
            with self.lock:
                if self.probe is not None:
                    self.probe.close()


class Service:
    def __init__(self, root: Path, role: str):
        self._lock = threading.Lock()
        self._session = None
        self._closed = False

    def start(self):
        # Grants are applied separately by Host.set_enabled.
        pass

    def set_enabled(self, enabled: bool):
        with self._lock:
            if enabled and not self._closed and self._session is None:
                self._session = _Session()
                threading.Thread(target=self._session.run, name="jarvis-stats", daemon=True).start()
            elif not enabled and self._session is not None:
                self._session.stop.set()
                self._session = None

    def dispatch(self, source, action, params, data=b""):
        if (action != "snapshot" or type(data) is not bytes or data or type(params) is not dict
                or params.keys() - {"history", "processes"}
                or type(params.get("processes", False)) is not bool):
            raise ResourceError("invalid")
        count = params.get("history", 0)
        if type(count) is not int or not 0 <= count <= _HISTORY:
            raise ResourceError("invalid")
        with self._lock:
            session = self._session
        if session is None or not authorized():
            raise ResourceError("denied")
        response = session.snapshot(params.get("processes", False), count)
        if session.stop.is_set() or not authorized():
            raise ResourceError("denied")
        return response, b""

    def close(self):
        with self._lock:
            self._closed = True
        self.set_enabled(False)
