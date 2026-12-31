"""macOS counters from Mach, libproc, the routing MIB and selected IORegistry keys."""

from __future__ import annotations

import ctypes as ct
import os
import plistlib
import re
import socket
import struct
import subprocess
import time

from .stats_common import Probe, Process, bind, worst_health
from .stats_mac_io import Registry

_UINT, _PTR, _SIZE = ct.c_uint32, ct.c_void_p, ct.c_size_t


class _Usage(ct.Structure):
    _fields_ = [("uuid", ct.c_ubyte * 16)] + [
        (k, ct.c_uint64) for k in ("user", "system", "wakeups", "interrupts", "pageins",
                                  "wired", "rss", "footprint", "started", "exited")
    ]


def _network_counts(blob, names):
    # Darwin NET_RT_IFLIST2. if_msghdr2 has a 32-byte header followed by
    # if_data64. Its 64-bit ifi_ibytes and ifi_obytes begin at offset 64.
    links, physical = {}, {}
    offset = 0
    while offset + 16 <= len(blob):
        size, _, kind, _, flags, index = struct.unpack_from("=HBBiiH", blob, offset)
        if size < 16 or offset + size > len(blob):
            break
        if kind == 0x12 and size >= 112 and flags & 1 and not flags & 8:
            received, sent = struct.unpack_from("=QQ", blob, offset + 96)
            name = names.get(index, "")
            links[index, name] = sent, received
            if re.fullmatch(r"(?:en|pdp_ip)\d+", name):
                physical[index, name] = sent, received
        offset += size
    return physical or links


def _diskutil(*args, timeout):
    try:
        result = subprocess.run(
            ["/usr/sbin/diskutil", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"},
            check=True, timeout=timeout,
        )
        info = plistlib.loads(result.stdout)
        return info if isinstance(info, dict) else {}
    except (OSError, ValueError, subprocess.SubprocessError, plistlib.InvalidFileException):
        return {}


class Mac(Probe):
    readers = ("_cpu", "_memory", "_network", "_disk", "_power", "_gpu", "_thermal")

    def __init__(self):
        super().__init__()
        self.lib = lib = ct.CDLL("/usr/lib/libSystem.B.dylib")
        self.page = os.sysconf("SC_PAGE_SIZE")
        self._byname = bind(lib, "sysctlbyname", ct.c_int, ct.c_char_p, _PTR, _PTR, _PTR, _SIZE)
        self._sysctl = bind(lib, "sysctl", ct.c_int, _PTR, _UINT, _PTR, _PTR, _PTR, _SIZE)
        self._stats = bind(lib, "host_statistics", ct.c_int, _UINT, ct.c_int, _PTR, _PTR)
        self._stats64 = bind(lib, "host_statistics64", ct.c_int, _UINT, ct.c_int, _PTR, _PTR)
        self._elapsed = bind(lib, "mach_continuous_time", ct.c_uint64)
        self._deallocate = bind(lib, "mach_port_deallocate", ct.c_int, _UINT, _UINT)
        self._task = _UINT.in_dll(lib, "mach_task_self_").value
        ratio = (_UINT * 2)()
        self.to_seconds = None
        if not bind(lib, "mach_timebase_info", ct.c_int, _PTR)(ratio) and ratio[0] and ratio[1]:
            self.to_seconds = ratio[0] / ratio[1] / 1e9
        self.info["cpu_name"] = self._string(b"machdep.cpu.brand_string")
        self.info["mem_total"] = self._integer(b"hw.memsize")
        version = self._string(b"kern.osproductversion")
        if version:
            self.info["os"] = f"macOS {version}"
        try:
            from .capabilities import metal_gpus
            devices = metal_gpus()
            if len(devices) == 1:
                self.info["gpu_name"] = devices[0]["name"]
        except (ImportError, AttributeError, OSError, ct.ArgumentError):
            pass
        try:
            self.registry = Registry()
        except (AttributeError, OSError):
            self.registry = None
        self.host = bind(lib, "mach_host_self", _UINT)()

    def _property(self, name):
        buf = ct.create_string_buffer(512)
        length = _SIZE(len(buf))
        if not self._byname(name, buf, ct.byref(length), None, 0):
            return buf.raw[:length.value]
        return b""

    def _string(self, name):
        return self._property(name).rstrip(b"\0").decode("utf-8", "replace")

    def _integer(self, name):
        buf = self._property(name)
        return int.from_bytes(buf, "little") if len(buf) in (4, 8) else None

    def _cpu(self, out):
        if self.to_seconds:
            out["uptime_s"] = self._elapsed() * self.to_seconds
        ticks = (_UINT * 4)()
        count = _UINT(len(ticks))
        if not self._stats(self.host, 3, ticks, ct.byref(count)) and count.value == 4:
            out["cpu_ticks"] = sum(ticks) - ticks[2], sum(ticks)
        # hw.cpufrequency is a nominal frequency, not a live per-core reading.
        # Keep it out of the live clock series, including on Intel Macs.
        hz = self._integer(b"hw.cpufrequency")
        if hz:
            out["cpu_base_mhz"] = hz / 1e6

    def _memory(self, out):
        pages = (_UINT * 64)()
        count = _UINT(len(pages))
        if self._stats64(self.host, 4, pages, ct.byref(count)) or count.value < 4:
            return
        if out["mem_total"]:
            # Inactive pages can be reclaimed. Speculative pages are already
            # included in free_count. Do not count them twice.
            out["mem_used"] = out["mem_total"] - (pages[0] + pages[2]) * self.page

    def _network(self, out):
        mib = (ct.c_int * 6)(4, 17, 0, 0, 6, 0)
        length = _SIZE()
        if self._sysctl(mib, 6, None, ct.byref(length), None, 0) or not 0 < length.value <= 2**22:
            return
        buf = ct.create_string_buffer(length.value)
        if not self._sysctl(mib, 6, buf, ct.byref(length), None, 0):
            out["net_counts"] = _network_counts(buf.raw[:length.value], dict(socket.if_nameindex()))

    def _disk(self, out):
        if self.registry:
            self.registry.disk(out)

    def _power(self, out):
        if self.registry:
            self.registry.power(out)

    def _gpu(self, out):
        if self.registry:
            self.registry.gpu(out)

    def _thermal(self, out):
        if self.registry:
            self.registry.thermal(out)

    def health(self):
        # diskutil reports SMART for physical drives where available. APFS
        # containers and virtual disk images must not be counted as drives.
        deadline = time.monotonic() + 4
        disks = _diskutil("list", "-plist", "physical", timeout=2).get("WholeDisks")
        if not isinstance(disks, list):
            return None
        states = []
        for disk in disks[:16]:
            if not isinstance(disk, str) or not re.fullmatch(r"disk\d{1,5}", disk):
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            info = _diskutil("info", "-plist", disk, timeout=min(1, remaining))
            states.append({"Verified": "ok", "Failing": "critical"}.get(info.get("SMARTStatus")))
        if len(states) < len(disks):
            # A timeout, invalid identifier or the per-scan cap left a gap.
            states.append(None)
        return worst_health(states)

    def processes(self):
        proc = ct.CDLL("/usr/lib/libproc.dylib")
        listing = bind(proc, "proc_listpids", ct.c_int, _UINT, _UINT, _PTR, ct.c_int)
        usage = bind(proc, "proc_pid_rusage", ct.c_int, ct.c_int, ct.c_int, _PTR)
        name = bind(proc, "proc_name", ct.c_int, ct.c_int, _PTR, _UINT)
        size = listing(1, 0, None, 0)  # PROC_ALL_PIDS, size in bytes
        if size <= 0:
            return
        pids = (ct.c_int * min(65536, size // 4 + 64))()
        filled = listing(1, 0, pids, ct.sizeof(pids))
        for pid in pids[:max(0, filled // 4)]:
            counters, label = _Usage(), ct.create_string_buffer(256)
            if pid <= 0 or usage(pid, 0, ct.byref(counters)):
                continue
            if name(pid, label, len(label)) <= 0:
                continue
            value = (counters.user + counters.system) * self.to_seconds if self.to_seconds else None
            yield Process(pid, label.value.decode("utf-8", "replace"),
                          counters.started, value, counters.rss)

    def close(self):
        if self.host:
            self._deallocate(self._task, self.host)
            self.host = 0
