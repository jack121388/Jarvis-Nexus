"""English PDH counters work across Windows display languages. DXGI identifies one GPU."""

from __future__ import annotations

import ctypes as ct
import math
import re
import uuid

from .stats_common import bind

_PTR, _UINT, _TEXT = ct.c_void_p, ct.c_uint32, ct.c_wchar_p
_DOUBLE = 0x200 | 0x8000  # PDH_FMT_DOUBLE | PDH_FMT_NOCAP100
_MORE_DATA = 0x800007D2
_ENGINE = re.compile(r"(luid_0x[a-f0-9]+_0x[a-f0-9]+_phys_\d+)_eng_(\d+)_")


class _Value(ct.Structure):
    _fields_ = [("status", _UINT), ("data", ct.c_double)]


class _Item(ct.Structure):
    _fields_ = [("name", _TEXT), ("value", _Value)]


class _Description(ct.Structure):
    _fields_ = [
        ("name", ct.c_wchar * 128), ("vendor", _UINT), ("device", _UINT),
        ("subsystem", _UINT), ("revision", _UINT), ("dedicated", ct.c_size_t),
        ("system", ct.c_size_t), ("shared", ct.c_size_t), ("low", _UINT),
        ("high", _UINT), ("flags", _UINT),
    ]


def _method(obj, slot, *args):
    vtable = ct.cast(obj, ct.POINTER(ct.POINTER(_PTR)))[0]
    fn = ct.WINFUNCTYPE(ct.c_int32, _PTR, *args)(vtable[slot])
    return lambda *values: fn(obj, *values)


def adapters():
    """Return dedicated bytes, display name, PDH LUID and PCI vendor per device."""
    dxgi = ct.WinDLL("dxgi", winmode=0x800)
    factory = _PTR()
    create = bind(dxgi, "CreateDXGIFactory1", ct.c_int32, _PTR, _PTR)
    guid = uuid.UUID("770aae78-f26f-4dba-a829-253c83d1b387").bytes_le
    if create(guid, ct.byref(factory)) < 0 or not factory:
        return []
    choices = []
    try:
        enum = _method(factory, 12, _UINT, _PTR)  # IDXGIFactory1::EnumAdapters1
        for index in range(32):
            adapter = _PTR()
            if enum(index, ct.byref(adapter)) < 0 or not adapter:
                break
            try:
                desc = _Description()
                # IDXGIAdapter1::GetDesc1. Skip software rasterizers.
                if _method(adapter, 10, _PTR)(ct.byref(desc)) >= 0 and not desc.flags & 2:
                    luid = f"luid_0x{desc.high:08x}_0x{desc.low:08x}_phys_0"
                    choices.append((desc.dedicated, desc.name, luid, desc.vendor))
            finally:
                _method(adapter, 2)()
    finally:
        _method(factory, 2)()
    return sorted(choices, reverse=True)


def _engine_loads(items, luids):
    # Multiple processes contribute to one engine. Summing all engines would
    # instead overstate use when, for example, decode and 3D run in parallel.
    # Fold the PDH array in one pass. Do not keep its per-process names or
    # rescan the entire array for every adapter in a hybrid system.
    totals = {luid: {} for luid in luids}
    for name, usage in items:
        if not math.isfinite(usage) or usage < 0:
            continue
        match = _ENGINE.search(name.lower())
        if match and match[1] in totals:
            engines = totals[match[1]]
            engines[match[2]] = engines.get(match[2], 0) + usage
    return {key: min(100, max(engines.values())) for key, engines in totals.items() if engines}


def _busy(items, luid):
    return _engine_loads(items, (luid,)).get(luid)


class Counters:
    def __init__(self, gpu=True):
        pdh = ct.WinDLL("pdh", winmode=0x800)
        self.query = _PTR()
        self.handles = {}
        open_query = bind(pdh, "PdhOpenQueryW", _UINT, _TEXT, ct.c_size_t, _PTR)
        add = bind(pdh, "PdhAddEnglishCounterW", _UINT, _PTR, _TEXT, ct.c_size_t, _PTR)
        self._close = bind(pdh, "PdhCloseQuery", _UINT, _PTR)
        self._collect = bind(pdh, "PdhCollectQueryData", _UINT, _PTR)
        self._array = bind(pdh, "PdhGetFormattedCounterArrayW", _UINT, _PTR,
                           _UINT, _PTR, _PTR, _PTR)
        self._value = bind(pdh, "PdhGetFormattedCounterValue", _UINT, _PTR,
                           _UINT, _PTR, _PTR)
        self.adapters = []
        if gpu:
            try:
                self.adapters = adapters()
            except (OSError, AttributeError):
                pass
        if open_query(None, 0, ct.byref(self.query)):
            raise OSError
        paths = {
            "disk_read_bps": r"\PhysicalDisk(_Total)\Disk Read Bytes/sec",
            "disk_write_bps": r"\PhysicalDisk(_Total)\Disk Write Bytes/sec",
            "thermal": r"\Thermal Zone Information(*)\Temperature",
        }
        if self.adapters:
            paths.update(gpu=r"\GPU Engine(*)\Utilization Percentage",
                         memory=r"\GPU Adapter Memory(*)\Dedicated Usage")
        for key, path in paths.items():
            handle = _PTR()
            if add(self.query, path, 0, ct.byref(handle)) == 0:
                self.handles[key] = handle

    def _items(self, key):
        handle = self.handles.get(key)
        if not handle:
            return
        size, count = _UINT(), _UINT()
        get = self._array
        status = get(handle, _DOUBLE, ct.byref(size), ct.byref(count), None)
        if status != _MORE_DATA or not 0 < size.value <= 4 * 1024 * 1024:
            return
        buf = ct.create_string_buffer(size.value)
        if get(handle, _DOUBLE, ct.byref(size), ct.byref(count), buf):
            return
        if count.value > len(buf) // ct.sizeof(_Item):
            return
        for item in (_Item * count.value).from_buffer(buf):
            if item.value.status in (0, 1) and item.name and math.isfinite(item.value.data):
                yield item.name, item.value.data

    def read(self, out):
        if self.adapters:
            memory, name, luid, _ = self.adapters[0]
            out.update(gpu_name=name, vram_total=memory or None)
        if self._collect(self.query):
            return
        for key in ("disk_read_bps", "disk_write_bps"):
            handle = self.handles.get(key)
            value = _Value()
            if handle and not self._value(handle, _DOUBLE, None, ct.byref(value)):
                if value.status in (0, 1):
                    out[key] = value.data
        temps = [value - 273.15 for _, value in self._items("thermal") if 273 < value < 473]
        if temps:
            out["system_temp_c"] = max(temps)
        if self.adapters:
            memory_values = {key.lower(): v for key, v in self._items("memory")}
            engines = _engine_loads(self._items("gpu"), (a[2] for a in self.adapters))
            # Hybrid graphics can enumerate extra DXGI adapters with no
            # corresponding WDDM counters. Match all values by the same LUID.
            for memory, name, luid, _ in self.adapters:
                usage = engines.get(luid)
                if luid in memory_values or usage is not None:
                    out.update(gpu_name=name, gpu_pct=usage, vram_total=memory or None,
                               vram_used=memory_values.get(luid))
                    break

    def close(self):
        if self.query:
            self._close(self.query)
            self.query = None
