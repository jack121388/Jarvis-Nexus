"""Windows hardware counters using read-only Win32 calls and system DLLs."""

from __future__ import annotations

import ctypes as ct
import os
from pathlib import Path
import sys
import time

from .stats_common import Nvidia, Probe, Process, bind
from .stats_windows_gpu import Counters

_DWORD, _BYTE, _QWORD, _PTR = ct.c_uint32, ct.c_uint8, ct.c_uint64, ct.c_void_p


class _Power(ct.Structure):
    _fields_ = [(k, _BYTE) for k in ("ac", "flags", "percent", "saver")] + [
        ("left", _DWORD), ("full", _DWORD)
    ]


class _ProcessorPower(ct.Structure):
    _fields_ = [(k, _DWORD) for k in ("index", "max", "current", "limit", "max_idle", "idle")]


class _Memory(ct.Structure):
    _fields_ = [("length", _DWORD), ("load", _DWORD)] + [
        (k, _QWORD) for k in ("total", "available", "page", "free_page", "vtotal", "vavail", "ex")
    ]


class _Interface(ct.Structure):
    # MIB_IF_ROW2. Keep the ABI's natural 64-bit alignment.
    _fields_ = [
        ("luid", _QWORD), ("index", _DWORD), ("guid", _BYTE * 16),
        ("alias", ct.c_wchar * 257), ("description", ct.c_wchar * 257),
        ("size", _DWORD), ("address", _BYTE * 32), ("permanent", _BYTE * 32),
        ("mtu", _DWORD), ("kind", _DWORD), ("tunnel", _DWORD), ("media", _DWORD),
        ("physical", _DWORD), ("access", _DWORD), ("direction", _DWORD),
        ("flags", _BYTE), ("status", _DWORD), ("admin", _DWORD), ("media_state", _DWORD),
        ("net_guid", _BYTE * 16), ("connection", _DWORD), ("tx", _QWORD), ("rx", _QWORD),
        ("received", _QWORD), ("in_stats", _QWORD * 8),
        ("sent", _QWORD), ("out_stats", _QWORD * 8),
    ]


class _Interfaces(ct.Structure):
    _fields_ = [("count", _DWORD), ("rows", _Interface * 1)]


class _Entry(ct.Structure):
    _fields_ = [
        ("size", _DWORD), ("usage", _DWORD), ("pid", _DWORD), ("heap", ct.c_size_t),
        ("module", _DWORD), ("threads", _DWORD), ("parent", _DWORD),
        ("priority", ct.c_int32), ("flags", _DWORD), ("name", ct.c_wchar * 260),
    ]


class _WorkingSet(ct.Structure):
    _fields_ = [("size", _DWORD), ("faults", _DWORD), ("peak", ct.c_size_t),
                ("rss", ct.c_size_t), ("other", ct.c_size_t * 6)]


class Windows(Probe):
    readers = ("_cpu", "_memory", "_uptime", "_power", "_network", "_performance", "_gpu")

    def __init__(self):
        import winreg

        super().__init__()
        version = sys.getwindowsversion().platform_version
        self.info["os"] += f" ({'.'.join(map(str, version))})"
        kernel = ct.WinDLL("kernel32", winmode=0x800)
        self._ticks = bind(kernel, "GetTickCount64", _QWORD)
        self._times = bind(kernel, "GetSystemTimes", ct.c_int, _PTR, _PTR, _PTR)
        self._mem = bind(kernel, "GlobalMemoryStatusEx", ct.c_int, _PTR)
        self._power_status = bind(kernel, "GetSystemPowerStatus", ct.c_int, _PTR)
        self._snapshot = bind(kernel, "CreateToolhelp32Snapshot", _PTR, _DWORD, _DWORD)
        self._first = bind(kernel, "Process32FirstW", ct.c_int, _PTR, _PTR)
        self._next = bind(kernel, "Process32NextW", ct.c_int, _PTR, _PTR)
        self._open = bind(kernel, "OpenProcess", _PTR, _DWORD, ct.c_int, _DWORD)
        self._release = bind(kernel, "CloseHandle", ct.c_int, _PTR)
        self._proc_times = bind(kernel, "GetProcessTimes", ct.c_int, _PTR, _PTR, _PTR, _PTR, _PTR)
        self._working = bind(kernel, "K32GetProcessMemoryInfo", ct.c_int, _PTR, _PTR, _DWORD)
        folder = ct.create_unicode_buffer(1024)
        if 0 < kernel.GetSystemDirectoryW(folder, len(folder)) < len(folder):
            self.volume = Path(folder.value).anchor
        try:
            key = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as handle:
                self.info["cpu_name"] = winreg.QueryValueEx(handle, "ProcessorNameString")[0]
        except OSError:
            pass
        network = ct.WinDLL("iphlpapi", winmode=0x800)
        self._interfaces = bind(network, "GetIfTable2", _DWORD, _PTR)
        self._free_table = bind(network, "FreeMibTable", None, _PTR)
        power = ct.WinDLL("powrprof", winmode=0x800)
        self._frequency = bind(power, "CallNtPowerInformation", _DWORD, ct.c_int, _PTR,
                               _DWORD, _PTR, _DWORD)
        self.sensors = {}
        self.sensors_at = None
        self.nvidia = Nvidia.available()
        try:
            self.counters = Counters(gpu=self.nvidia is None)
        except (OSError, AttributeError):
            self.counters = None

    def _cpu(self, out):
        idle, kernel, user = _QWORD(), _QWORD(), _QWORD()
        if self._times(ct.byref(idle), ct.byref(kernel), ct.byref(user)):
            total = kernel.value + user.value
            out["cpu_ticks"] = total - idle.value, total
        cpu = (_ProcessorPower * (os.cpu_count() or 1))()
        if self._frequency(11, None, 0, cpu, ct.sizeof(cpu)) == 0:
            clocks = [p.current for p in cpu if p.current]
            if clocks:
                out["cpu_mhz"] = sum(clocks) / len(clocks)

    def _memory(self, out):
        memory = _Memory(length=ct.sizeof(_Memory))
        if self._mem(ct.byref(memory)):
            out.update(mem_total=memory.total, mem_used=memory.total - memory.available)

    def _uptime(self, out):
        out["uptime_s"] = self._ticks() / 1000

    def _power(self, out):
        power = _Power()
        if self._power_status(ct.byref(power)):
            if power.ac in (0, 1):
                out["ac_power"] = bool(power.ac)
            if power.flags == 255 or not power.flags & 128:
                # 255 marks the status flags as unknown. BatteryLifePercent
                # has a separate sentinel and may still be a valid reading.
                if power.flags != 255:
                    out["battery_charging"] = bool(power.flags & 8)
                if power.percent <= 100:
                    out["battery_pct"] = power.percent

    def _network(self, out):
        pointer = _PTR()
        if self._interfaces(ct.byref(pointer)) or not pointer:
            return
        try:
            table = _Interfaces.from_address(pointer.value)
            if table.count > 65536:
                return
            rows = (_Interface * table.count).from_address(pointer.value + _Interfaces.rows.offset)
            interfaces, hardware = {}, {}
            for row in rows:
                if row.status != 1 or row.kind in (24, 131) or row.flags & 2:
                    continue
                interfaces[row.luid] = row.sent, row.received
                if row.flags & 1:
                    hardware[row.luid] = row.sent, row.received
            out["net_counts"] = hardware or interfaces
        finally:
            self._free_table(pointer)

    def _performance(self, out):
        if self.counters:
            self.counters.read(out)

    def _gpu(self, out):
        if self.nvidia:
            self.nvidia.read(out)
        # WMI is queried only by the background thread. Reject stale readings
        # after sleep and never transfer a sensor between graphics adapters.
        sensors, at = self.sensors, self.sensors_at
        if at is None or not 0 <= time.monotonic() - at <= 65:
            return
        if "cpu_temp_c" in sensors:
            out["cpu_temp_c"] = sensors["cpu_temp_c"]
        if sensors.get("gpu_name") and sensors["gpu_name"] == out.get("gpu_name"):
            for key in ("gpu_mhz", "gpu_temp_c"):
                if key in sensors and key not in out:
                    out[key] = sensors[key]

    def processes(self):
        snapshot = self._snapshot(2, 0)  # TH32CS_SNAPPROCESS
        if not snapshot or snapshot == _PTR(-1).value:
            return
        try:
            entry = _Entry(size=ct.sizeof(_Entry))
            more = self._first(snapshot, ct.byref(entry))
            while more:
                # PROCESS_QUERY_LIMITED_INFORMATION. Never attempt a privilege
                # change or memory read on protected or inaccessible processes.
                handle = self._open(0x1000, 0, entry.pid) if entry.pid else None
                if handle:
                    try:
                        created, exited, kernel, user = _QWORD(), _QWORD(), _QWORD(), _QWORD()
                        memory = _WorkingSet(size=ct.sizeof(_WorkingSet))
                        rss = memory.rss if self._working(handle, ct.byref(memory), memory.size) else None
                        ok = self._proc_times(handle, ct.byref(created), ct.byref(exited),
                                              ct.byref(kernel), ct.byref(user))
                        seconds = (kernel.value + user.value) / 1e7 if ok else None
                        row = Process(entry.pid, entry.name, created.value, seconds, rss)
                    finally:
                        self._release(handle)
                    yield row
                more = self._next(snapshot, ct.byref(entry))
        finally:
            self._release(snapshot)

    def health(self):
        from .stats_windows_wmi import read_sensors
        # PDH can switch between adapters on hybrid laptops. A clock read by
        # a separate provider cannot be safely matched there by model alone.
        adapters = self.counters.adapters if self.counters else []
        adapter = adapters[0][1] if len(adapters) == 1 else None
        health, self.sensors = read_sensors(adapter)
        self.sensors_at = time.monotonic()
        self.health_interval = 60 if self.sensors else 300
        return health

    def close(self):
        if self.counters:
            self.counters.close()
        if self.nvidia:
            self.nvidia.close()
