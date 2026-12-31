"""Read just the required IORegistry properties, never a device tree dump."""

from __future__ import annotations

import ctypes as ct
import plistlib

from .stats_common import bind

_PTR, _UINT, _LONG = ct.c_void_p, ct.c_uint32, ct.c_long


def _text(value):
    if isinstance(value, bytes):
        return value.rstrip(b"\0").decode("utf-8", "replace")
    return value if isinstance(value, str) else ""


def _number(stats, *keys):
    for key in keys:
        value = stats.get(key)
        if type(value) in (int, float) and value >= 0:
            return value
    return None


class Registry:
    def __init__(self):
        base = "/System/Library/Frameworks/"
        io = ct.CDLL(base + "IOKit.framework/IOKit")
        cf = ct.CDLL(base + "CoreFoundation.framework/CoreFoundation")
        self._match = bind(io, "IOServiceMatching", _PTR, ct.c_char_p)
        self._services = bind(io, "IOServiceGetMatchingServices", ct.c_int, _UINT, _PTR, _PTR)
        self._next = bind(io, "IOIteratorNext", _UINT, _UINT)
        self._release = bind(io, "IOObjectRelease", ct.c_int, _UINT)
        self._id = bind(io, "IORegistryEntryGetRegistryEntryID", ct.c_int, _UINT, _PTR)
        self._property = bind(io, "IORegistryEntryCreateCFProperty", _PTR, _UINT, _PTR, _PTR, _UINT)
        self._string = bind(cf, "CFStringCreateWithCString", _PTR, _PTR, ct.c_char_p, _UINT)
        self._serialize = bind(cf, "CFPropertyListCreateData", _PTR, _PTR, _PTR, _LONG, _LONG, _PTR)
        self._length = bind(cf, "CFDataGetLength", _LONG, _PTR)
        self._bytes = bind(cf, "CFDataGetBytePtr", _PTR, _PTR)
        self._free = bind(cf, "CFRelease", None, _PTR)

    def _read(self, service, key):
        label = self._string(None, key.encode("ascii"), 0x08000100)
        if not label:
            return None
        try:
            value = self._property(service, label, None, 0)
        finally:
            self._free(label)
        if not value:
            return None
        try:
            data = self._serialize(None, value, 200, 0, None)  # binary plist v1
            if not data:
                return None
            try:
                size = self._length(data)
                if 0 < size <= 262144:
                    return plistlib.loads(ct.string_at(self._bytes(data), size))
            except (ValueError, plistlib.InvalidFileException):
                return None
            finally:
                self._free(data)
        finally:
            self._free(value)

    def _rows(self, driver, *keys):
        iterator = _UINT()
        match = self._match(driver)
        # IOServiceGetMatchingServices consumes the matching dictionary.
        if not match or self._services(0, match, ct.byref(iterator)):
            return
        try:
            for _ in range(128):
                service = self._next(iterator.value)
                if not service:
                    break
                try:
                    uid = ct.c_uint64()
                    if self._id(service, ct.byref(uid)) == 0:
                        yield uid.value, {key: self._read(service, key) for key in keys}
                finally:
                    self._release(service)
        finally:
            self._release(iterator.value)

    def disk(self, out):
        counts = {}
        for uid, values in self._rows(b"IOBlockStorageDriver", "Statistics"):
            stats = values["Statistics"]
            if isinstance(stats, dict):
                read = _number(stats, "Bytes (Read)")
                written = _number(stats, "Bytes (Write)")
                if read is not None and written is not None:
                    counts[uid] = read, written
        out["disk_counts"] = counts

    def power(self, out):
        keys = ("BatteryInstalled", "CurrentCapacity", "MaxCapacity", "IsCharging", "ExternalConnected")
        for _, values in self._rows(b"AppleSmartBattery", *keys):
            if values["BatteryInstalled"] is False:
                continue
            charge = _number(values, "CurrentCapacity")
            total = _number(values, "MaxCapacity")
            if charge is not None and total:
                out["battery_pct"] = charge * 100 / total
            out.update(battery_charging=values["IsCharging"], ac_power=values["ExternalConnected"])
            break

    def gpu(self, out):
        cards = []
        for _, values in self._rows(b"IOAccelerator", "model", "PerformanceStatistics"):
            stats = values["PerformanceStatistics"]
            if not isinstance(stats, dict):
                continue
            name = _text(values["model"])
            pct = _number(stats, "Device Utilization %", "GPU Core Utilization %", "GPU Activity(%)")
            temp = _number(stats, "Temperature(C)", "GPU Temperature (C)")
            # Only use current clocks with explicit units. A bare "Clock"
            # can be a power state index or a memory clock on other drivers.
            mhz = _number(stats, "GPU Core Clock(MHz)", "GPU Core Clock (MHz)",
                          "GPU Clock (MHz)", "GPU Frequency (MHz)")
            # Unified system memory is not a dedicated VRAM pool.
            total = _number(stats, "vramTotalBytes", "VRAM Total Bytes")
            used = _number(stats, "vramUsedBytes", "VRAM Used Bytes")
            reading = dict(gpu_pct=pct, gpu_temp_c=temp, gpu_mhz=mhz,
                           vram_total=total, vram_used=used)
            if name:
                reading["gpu_name"] = name
            cards.append(reading)
        if cards:
            out.update(max(cards, key=lambda r: (r["gpu_pct"] is not None, r["vram_total"] or 0)))

    def thermal(self, out):
        values = {}
        # Legacy IOHWSensor uses a signed 16.16 fixed-point Celsius value.
        for _, row in self._rows(b"IOHWSensor", "type", "location", "current-value"):
            if _text(row["type"]).lower() != "temperature":
                continue
            name, raw = _text(row["location"]).lower(), row["current-value"]
            if type(raw) is not int or not 0 < raw < 200 * 65536:
                continue
            if "cpu" in name:
                field = "cpu_temp_c"
            elif "board" in name or "system" in name:
                field = "system_temp_c"
            else:
                continue
            values[field] = max(values.get(field, 0), raw / 65536)
        out.update(values)
