"""One explicitly approved, foreground CPU/RAM feed. No system inventory or history."""
from __future__ import annotations

import ctypes as ct
from functools import cache
import os
import re
import sys
import threading
from time import monotonic
import weakref

from jarvis.link.hosts import HostStats, STATS_TTL_MS
from .host_credentials import HostError


_U32, _U64, _PTR = ct.c_uint32, ct.c_uint64, ct.c_void_p


def _bind(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.argtypes, fn.restype = args, result
    return fn


class _Memory(ct.Structure):
    _fields_ = [("size", _U32), ("load", _U32), ("total", _U64), ("free", _U64), ("other", _U64 * 5)]


def _windows(kernel):
    logical = _bind(kernel, "GetActiveProcessorCount", _U32, ct.c_uint16)(0xffff)
    times = _bind(kernel, "GetSystemTimes", ct.c_int, _PTR, _PTR, _PTR)
    memory = _Memory(size=ct.sizeof(_Memory))
    idle, system, user = _U64(), _U64(), _U64()
    ticks = used = total = None
    # GetSystemTimes only covers one processor group on larger machines.
    if 0 < logical <= 64 and times(ct.byref(idle), ct.byref(system), ct.byref(user)):
        elapsed = system.value + user.value
        ticks = elapsed - idle.value, elapsed
    if _bind(kernel, "GlobalMemoryStatusEx", ct.c_int, _PTR)(ct.byref(memory)):
        used, total = memory.total - memory.free, memory.total
    return ticks, logical, used, total


def _mac(lib, task, page_size):
    sysctl = _bind(lib, "sysctlbyname", ct.c_int, ct.c_char_p, _PTR, _PTR, _PTR, ct.c_size_t)

    def read(key):
        value, length = _U64(), ct.c_size_t(8)
        if not sysctl(key, ct.byref(value), ct.byref(length), None, 0) and length.value in (4, 8):
            return value.value

    logical, total = read(b"hw.logicalcpu"), read(b"hw.memsize")
    cpu = _bind(lib, "host_statistics", ct.c_int, _U32, ct.c_int, _PTR, _PTR)
    memory = _bind(lib, "host_statistics64", ct.c_int, _U32, ct.c_int, _PTR, _PTR)
    release = _bind(lib, "mach_port_deallocate", ct.c_int, _U32, _U32)
    host = _bind(lib, "mach_host_self", _U32)()
    ticks = used = None
    if host:
        try:
            values, size = (_U32 * 4)(), _U32(4)
            if not cpu(host, 3, values, ct.byref(size)) and size.value == 4:
                ticks = sum(values) - values[2], sum(values)
            pages, size = (_U32 * 64)(), _U32(64)
            if total and page_size > 0 and not memory(host, 4, pages, ct.byref(size)) and size.value >= 4:
                # Inactive pages are reclaimable. Speculative pages are already in free.
                used = total - (pages[0] + pages[2]) * page_size
        finally:
            release(task, host)
    return ticks, logical, used, total


@cache
def _library(platform):
    """Load the system library once. No samples or ports are cached here."""
    if platform == "win32":
        return ct.WinDLL("kernel32", winmode=0x800)
    if platform == "darwin":
        return ct.CDLL("/usr/lib/libSystem.B.dylib")
    raise HostError("unsupported")


def _native():
    lib = _library(sys.platform)
    if sys.platform == "win32":
        return _windows(lib)
    return _mac(lib, _U32.in_dll(lib, "mach_task_self_").value, os.sysconf("SC_PAGE_SIZE"))


def _percentage(used, total):
    if used is not None and total and 0 <= used <= total:
        return (used * 100 + total // 2) // total


def _sample(previous):
    try:
        ticks, logical, used, total = _native()
        # No lifetime average on first publication, or after a counter reset.
        cpu = None
        if ticks and not 0 <= ticks[0] <= ticks[1]:
            ticks = None
        if ticks and previous:
            cpu = _percentage(ticks[0] - previous[0], ticks[1] - previous[1])
        count = logical if logical and 1 <= logical <= 16384 else None
        capacity = total >> 20 if total and 1 << 20 <= total <= 1 << 50 else None
        return HostStats(cpu, count, _percentage(used, total), capacity), ticks
    except HostError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, ct.ArgumentError, ArithmeticError):
        raise HostError("unavailable") from None


def _confirmed(data):
    if type(data) is not dict or set(data) != {"ok"} or data["ok"] is not True:
        raise HostError("protocol")


def _send_stop(request, record, grant, identifier):
    """Best effort. Only the old lease can be affected, even after a new approval."""
    try:
        request.check(record)
        body = dict(grant.ref.fields(), action="stop", id=identifier)
        _confirmed(request.exchange(record, grant, body))
    except HostError:
        pass  # The server independently expires an unreachable lease.


class Feed:
    """The GUI schedules each publication. A stopped or failed feed is spent."""

    def __init__(self, service, grant):
        self._service, self._grant = weakref.ref(service), grant
        self._guard = threading.Lock()
        self._pending = self._lease = self._ticks = None
        self._closed = False
        self._seq = 0
        self.failure = ""

    @property
    def active(self):
        service = self._service()
        return (not self._closed and service is not None and service._feed is self
                and service.stats_supported and service._last == self._grant)

    def _release(self, lease):
        service = self._service()
        if service and lease:
            record, identifier = lease
            try:
                threading.Thread(target=_send_stop, args=(service._transport(), record, self._grant, identifier),
                                 name="Jarvis host stop", daemon=True).start()
            except RuntimeError:
                pass

    def stop(self):
        with self._guard:
            if self._closed:
                return
            self._closed = True
            pending, lease = self._pending, self._lease
            self._lease = self._ticks = None
        if pending:
            pending.stop(cancel=False)
        self._release(lease)

    def _failed(self, service, code):
        with service._lock:
            if code == "changed" and self.active:
                # A server-side lease conflict alone does not change identity.
                try:
                    if service._account.read().key == self._grant.key:
                        return
                except HostError as exc:
                    code = exc.code
            if self.active and code in ("denied", "identity", "missing", "changed", "storage"):
                self.failure = code
                service._stats = False

    def _start(self, request, record):
        self._deadline = monotonic() + STATS_TTL_MS / 1000
        body = dict(self._grant.ref.fields(), action="start", confirm=True)
        result = request.exchange(record, self._grant, body)
        if (type(result) is not dict or set(result) != {"id"} or type(result["id"]) is not str
                or not re.fullmatch("[0-9a-f]{32}", result["id"])):
            raise HostError("protocol")
        lease = record, result["id"]
        with self._guard:
            if not self._closed:
                self._lease = lease
                return lease
        # The window closed while the server was granting this lease.
        self._release(lease)
        raise HostError("cancelled")

    def publish(self, cancel=None):
        service = self._service()
        with self._guard:
            if not self.active:
                raise HostError("cancelled")
            if self._pending:
                raise HostError("busy")
            request = self._pending = service._transport(cancel)
            lease, ticks = self._lease, self._ticks
        try:
            with service._lock:
                request.check()
                record = service._account.read()
                if record.key != self._grant.key or (lease and lease[0] is not record) or not self.active:
                    raise HostError("changed")
            if lease is None:
                lease = self._start(request, record)
            request.check(record)
            if not self.active or monotonic() >= self._deadline or self._seq >= 2147483647:
                raise HostError("changed")
            sample, ticks = _sample(ticks)
            request.check(record)
            now = monotonic()
            if not self.active or now >= self._deadline:
                raise HostError("changed")
            body = dict(self._grant.ref.fields(), action="sample", id=lease[1],
                        seq=self._seq + 1, sample=sample.fields())
            _confirmed(request.exchange(record, self._grant, body))
            request.check(record)
            with self._guard:
                self._deadline = now + STATS_TTL_MS / 1000
                if not self.active or monotonic() >= self._deadline:
                    raise HostError("changed")
                self._ticks = ticks
                self._seq += 1
            return sample
        except HostError as exc:
            self._failed(service, exc.code)
            self.stop()
            raise
        finally:
            with self._guard:
                self._pending = None
