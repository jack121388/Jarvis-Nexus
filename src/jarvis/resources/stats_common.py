"""Read-only helpers for the platform samplers. No user-supplied command or path."""

from __future__ import annotations

import ctypes as ct
import os
from pathlib import Path
import platform
import shutil
import sys
from typing import NamedTuple


class Process(NamedTuple):
    pid: int
    name: str
    started: int
    seconds: float | None
    rss: int | None


class Probe:
    volume = "/"
    health_interval = 300
    readers: tuple[str, ...] = ()

    def __init__(self):
        self.info = {
            "os": f"{platform.system()} {platform.release()}",
            "arch": platform.machine(),
            "cpu_count": os.cpu_count(),
        }

    def sample(self) -> dict:
        result = dict(self.info)
        try:
            capacity = shutil.disk_usage(self.volume)
            result.update(disk_total=capacity.total, disk_used=capacity.used)
        except OSError:
            pass
        for name in self.readers:
            try:
                getattr(self, name)(result)
            except (OSError, ValueError, LookupError, ArithmeticError, AttributeError, ct.ArgumentError):
                # A missing sensor, disappearing adapter or unsupported kernel
                # counter shouldn't take other, unrelated readings down with it.
                pass
        return result

    def processes(self):
        return ()

    def health(self) -> str | None:
        return None

    def close(self):
        pass


def worst_health(values) -> str | None:
    """Report a known fault even in a partial scan, never a partial all-clear."""
    observed = set(values)
    if "critical" in observed:
        return "critical"
    if "warning" in observed:
        return "warning"
    return "ok" if observed == {"ok"} else None


def bind(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.argtypes, fn.restype = args, result
    return fn


class _GpuMemory(ct.Structure):
    _fields_ = [(field, ct.c_uint64) for field in ("total", "free", "used")]


class Nvidia:
    """Optional driver-provided NVML. Keep one reference and release it on close."""

    def __init__(self):
        self.lib = None
        if sys.platform == "win32":
            lib = ct.WinDLL("nvml.dll", winmode=0x800)  # System32 only
        else:
            machine = platform.machine()
            # WSL's GPU bridge supplies its own driver library and has no
            # /dev/nvidiactl. Only try fixed, system-managed library locations.
            candidates = []
            if machine in ("x86_64", "aarch64") and Path("/dev/nvidiactl").exists():
                candidates.extend((f"/usr/lib/{machine}-linux-gnu", "/usr/lib64", "/usr/lib"))
            if Path("/dev/dxg").exists():
                candidates.append("/usr/lib/wsl/lib")
            for folder in candidates:
                try:
                    lib = ct.CDLL(folder + "/libnvidia-ml.so.1")
                    break
                except OSError:
                    continue
            else:
                return
        self._shutdown = bind(lib, "nvmlShutdown", ct.c_int)
        self.device = ct.c_void_p()
        get = bind(lib, "nvmlDeviceGetHandleByIndex_v2", ct.c_int, ct.c_uint, ct.c_void_p)
        if bind(lib, "nvmlInit_v2", ct.c_int)() == 0:
            self.lib = lib
            if get(0, ct.byref(self.device)) or not self.device:
                self.close()

    @classmethod
    def available(cls):
        try:
            obj = cls()
            return obj if obj.lib else None
        except (OSError, AttributeError):
            return None

    def read(self, out):
        if self.lib is None:
            return
        name = ct.create_string_buffer(128)
        stats = (ct.c_uint * 2)()
        memory = _GpuMemory()
        temp = ct.c_uint()
        clock = ct.c_uint()
        for symbol, args, emit in (
            ("nvmlDeviceGetName", [name, len(name)],
             lambda: {"gpu_name": name.value.decode("utf-8", "replace")}),
            ("nvmlDeviceGetUtilizationRates", [ct.byref(stats)],
             lambda: {"gpu_pct": stats[0]}),
            ("nvmlDeviceGetMemoryInfo", [ct.byref(memory)],
             lambda: {"vram_total": memory.total, "vram_used": memory.used}),
            ("nvmlDeviceGetTemperature", [0, ct.byref(temp)],
             lambda: {"gpu_temp_c": temp.value}),
            # NVML_CLOCK_GRAPHICS gives the current clock in MHz. Neither
            # the board's maximum nor the memory clock is an equivalent.
            ("nvmlDeviceGetClockInfo", [0, ct.byref(clock)],
             lambda: {"gpu_mhz": clock.value}),
        ):
            method = getattr(self.lib, symbol, None)
            if method and method(self.device, *args) == 0:
                out.update(emit())

    def close(self):
        if self.lib is not None:
            self._shutdown()
            self.lib = None
