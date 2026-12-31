"""Optional local WMI providers. Only the background sampler enters COM."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes as ct
import time
import uuid

from .stats_common import bind, worst_health
from .stats_windows_gpu import _method

_PTR, _LONG, _TEXT = ct.c_void_p, ct.c_int32, ct.c_wchar_p


class _Value(ct.Union):
    _fields_ = [("integer", _LONG), ("single", ct.c_float), ("double", ct.c_double),
                ("string", _TEXT), ("reserved", _PTR * 2)]


class _Variant(ct.Structure):
    _fields_ = [("vt", ct.c_uint16), ("reserved", ct.c_uint16 * 3), ("value", _Value)]


@contextmanager
def _release(obj):
    try:
        yield obj
    finally:
        if obj:
            _method(obj, 2)()


class _Reader:
    def __init__(self, ole):
        automation = ct.WinDLL("oleaut32", winmode=0x800)
        self._alloc = bind(automation, "SysAllocString", _PTR, _TEXT)
        self._free = bind(automation, "SysFreeString", None, _PTR)
        self._clear = bind(automation, "VariantClear", _LONG, _PTR)
        self._blanket = bind(ole, "CoSetProxyBlanket", _LONG, _PTR, _LONG, _LONG, _PTR,
                             _LONG, _LONG, _PTR, _LONG)
        create = bind(ole, "CoCreateInstance", _LONG, _PTR, _PTR, _LONG, _PTR, _PTR)
        clsid = uuid.UUID("4590F811-1D3A-11D0-891F-00AA004B2E24").bytes_le
        iid = uuid.UUID("DC12A687-737F-11CF-884D-00AA004B2E24").bytes_le
        self.locator = _PTR()
        if create(clsid, None, 1, iid, ct.byref(self.locator)) < 0 or not self.locator:
            raise OSError

    def _get(self, obj, key):
        variant = _Variant()
        get = _method(obj, 4, _TEXT, _LONG, _PTR, _PTR, _PTR)  # IWbemClassObject::Get
        if get(key, 0, ct.byref(variant), None, None) < 0:
            return None
        try:
            if variant.vt == 3:
                return variant.value.integer
            if variant.vt == 4:
                return variant.value.single
            if variant.vt == 5:
                return variant.value.double
            if variant.vt == 8:
                return variant.value.string
        finally:
            self._clear(ct.byref(variant))

    def read(self, namespace, query, keys):
        with ExitStack() as stack:
            def bstr(text):
                value = self._alloc(text)
                if not value:
                    raise OSError
                stack.callback(self._free, value)
                return value

            service = stack.enter_context(_release(_PTR()))
            connect = _method(self.locator, 3, _PTR, _PTR, _PTR, _PTR, _LONG, _PTR, _PTR, _PTR)
            if connect(bstr(namespace), None, None, None, 128, None, None, ct.byref(service)) < 0:
                return []
            if not service or self._blanket(service, 10, 0, None, 3, 3, None, 0) < 0:
                return []
            result = stack.enter_context(_release(_PTR()))
            # WBEM_FLAG_FORWARD_ONLY | WBEM_FLAG_RETURN_IMMEDIATELY
            execute = _method(service, 20, _PTR, _PTR, _LONG, _PTR, _PTR)
            if execute(bstr("WQL"), bstr(query), 48, None, ct.byref(result)) < 0 or not result:
                return []
            fetch = _method(result, 4, _LONG, _LONG, _PTR, _PTR)
            deadline = time.monotonic() + 2
            rows = []
            while time.monotonic() < deadline and len(rows) < 256:
                with _release(_PTR()) as row:
                    count = _LONG()
                    status = fetch(300, 1, ct.byref(row), ct.byref(count))
                    if status == 1:  # WBEM_S_FALSE: no more rows
                        return rows
                    if status < 0:
                        break
                    if row and count.value == 1:
                        rows.append(tuple(self._get(row, key) for key in keys))
            if keys == ("HealthStatus",):
                # Enumeration stopped early. Preserve known disk warnings
                # without presenting a partial result as a healthy machine.
                rows.append((None,))
            return rows


def _gpu_sensors(reader, namespace, adapter):
    """Require exactly one matching hardware record, never guess by index."""
    hardware = reader.read(
        namespace, "SELECT Identifier, Name FROM Hardware WHERE HardwareType='GpuAmd' "
        "OR HardwareType='GpuIntel' OR HardwareType='GpuNvidia'", ("Identifier", "Name"))
    matches = [key for key, name in hardware if isinstance(key, str) and key.startswith("/")
               and isinstance(name, str) and name.casefold().strip() == adapter.casefold().strip()]
    if len(matches) != 1:
        return {}
    fields = {}
    rows = reader.read(
        namespace, "SELECT Parent, SensorType, Name, Value FROM Sensor "
        "WHERE SensorType='Clock' OR SensorType='Temperature'", ("Parent", "SensorType", "Name", "Value"))
    for parent, kind, label, value in rows:
        if parent != matches[0] or type(value) not in (float, int):
            continue
        if kind == "Clock" and label in ("GPU Core", "GPU Clock") and 0 < value <= 100000:
            fields["gpu_mhz"] = value
        elif kind == "Temperature" and label in ("GPU Core", "GPU Temperature") and 0 < value < 200:
            fields["gpu_temp_c"] = value
    return fields


def _sensors(reader, adapter=None):
    disks = reader.read(r"ROOT\Microsoft\Windows\Storage",
                        "SELECT HealthStatus FROM MSFT_PhysicalDisk", ("HealthStatus",))
    status = worst_health({0: "ok", 1: "warning", 2: "critical"}.get(value)
                          if type(value) is int else None for value, in disks)
    # Do not use ACPI thermal zones as a stand-in for CPU temperature. A CPU
    # package temperature is optional when a monitor already exposes one.
    result = {}
    for namespace in (r"ROOT\LibreHardwareMonitor", r"ROOT\OpenHardwareMonitor"):
        readings = reader.read(namespace,
                               "SELECT Identifier, Value FROM Sensor WHERE SensorType='Temperature'",
                               ("Identifier", "Value"))
        cpu = [value for key, value in readings if isinstance(key, str)
               and key.lower().startswith(("/intelcpu/", "/amdcpu/", "/cpu/"))
               and type(value) in (float, int) and 0 < value < 200]
        if cpu and "cpu_temp_c" not in result:
            result["cpu_temp_c"] = max(cpu)
        if adapter and readings and "gpu_name" not in result:
            gpu = _gpu_sensors(reader, namespace, adapter)
            if gpu:
                result.update(gpu, gpu_name=adapter)
        if "cpu_temp_c" in result and (not adapter or "gpu_name" in result):
            break
    return status, result


def read_sensors(adapter=None):
    ole = ct.WinDLL("ole32", winmode=0x800)
    initialize = bind(ole, "CoInitializeEx", _LONG, _PTR, _LONG)
    finish = bind(ole, "CoUninitialize", None)
    if initialize(None, 0) < 0:
        return None, {}
    try:
        reader = _Reader(ole)
        with _release(reader.locator):
            return _sensors(reader, adapter)
    finally:
        finish()
