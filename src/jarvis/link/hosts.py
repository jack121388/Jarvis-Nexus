"""Public references to sponsored, view-only desktop hosts."""
from __future__ import annotations

from dataclasses import dataclass
import re


PLATFORMS = ("windows", "mac")
MAX_HOSTS = 256
STATS_TTL_MS = 8000


def is_host(value):
    return isinstance(value, str) and bool(re.fullmatch("host-[0-9a-f]{32}", value))


def valid_name(value):
    return (isinstance(value, str) and 1 <= len(value) <= 40 and value.strip() == value
            and value.isprintable() and "<" not in value and ">" not in value)


@dataclass(frozen=True, repr=False)
class DeviceRef:
    """A specific registration and its sponsor. Neither field confers access."""

    device_id: str
    binding: str

    def __post_init__(self):
        if not (is_host(self.device_id) and isinstance(self.binding, str)
                and re.fullmatch("[0-9a-f]{64}", self.binding)):
            raise ValueError

    @property
    def code(self):
        return self.device_id[5:13]

    def fields(self):
        return {"deviceId": self.device_id, "registrationBinding": self.binding}

    @classmethod
    def read(cls, data):
        if not isinstance(data, dict):
            raise ValueError
        return cls(data.get("deviceId"), data.get("registrationBinding"))


def validate_stream(request):
    """Only an exact view request or acceptance of a single local prompt."""
    ref = DeviceRef.read(request)
    if request.get("control") is not False:
        raise ValueError
    if request.get("role") == "viewer" and len(request) == 4:
        return ref
    if (request.get("role") == "host" and len(request) == 5
            and isinstance(request.get("id"), str) and re.fullmatch("[0-9a-f]{32}", request["id"])):
        return ref
    raise ValueError


@dataclass(frozen=True, repr=False)
class HostStats:
    """The complete optional disclosure. No names, processes or identifiers."""

    cpu_pct: int | None
    logical_cpus: int | None
    memory_pct: int | None
    memory_mib: int | None

    def __post_init__(self):
        if self.cpu_pct is None and self.memory_pct is None:
            raise ValueError
        for value, low, high in ((self.cpu_pct, 0, 100), (self.logical_cpus, 1, 16384),
                                 (self.memory_pct, 0, 100), (self.memory_mib, 1, 1 << 30)):
            if value is not None and (type(value) is not int or not low <= value <= high):
                raise ValueError

    def fields(self):
        return {"cpuPct": self.cpu_pct, "logicalCpus": self.logical_cpus,
                "memoryPct": self.memory_pct, "memoryMiB": self.memory_mib}

    @classmethod
    def read(cls, data):
        if not isinstance(data, dict) or set(data) != {"cpuPct", "logicalCpus", "memoryPct", "memoryMiB"}:
            raise ValueError
        return cls(data["cpuPct"], data["logicalCpus"], data["memoryPct"], data["memoryMiB"])
