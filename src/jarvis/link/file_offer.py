"""The only file metadata shared by two consenting desktop registrations."""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata

from ..resources.files_paths import is_private_name


MAX_SIZE = 1 << 30
CHUNK = 256 << 10
FLOW_HEADER = "X-Jarvis-File-Flow"
FLOW_VERSION = 1
_DEVICE = re.compile(r"CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9]", re.I)


@dataclass(frozen=True, repr=False)
class LinuxFileRef:
    """Ephemeral viewer/sponsor match, distinct from every desktop host reference."""

    binding: str

    def __post_init__(self):
        if type(self.binding) is not str or not re.fullmatch("[0-9a-f]{64}", self.binding):
            raise ValueError

    def fields(self):
        return {"deviceId": "linux", "registrationBinding": self.binding}

    @classmethod
    def from_status(cls, status):
        """A missing or unrecognized optional capability leaves desktop access intact."""
        data = status.get("viewerFile") if type(status) is dict else None
        if (type(data) is dict and set(data) == {"v", "binding"}
                and type(data["v"]) is int and data["v"] == 1):
            try:
                return cls(data["binding"])
            except ValueError:
                pass
        return None


def valid_name(value):
    """The same literal basename must be safe on all supported desktops."""
    if (type(value) is not str or not 0 < len(value) <= 255
            or not value.isprintable() or len(value.encode("utf-8")) > 255):
        return False
    for name in (value, unicodedata.normalize("NFKC", value)):
        if (name != name.strip() or name.startswith((".", "~", "$")) or name.endswith(".")
                or re.search(r'[<>:"/\\|?*]', name) or is_private_name(name)
                or _DEVICE.fullmatch(name.partition(".")[0].rstrip())):
            return False
    return True


@dataclass(frozen=True, repr=False)
class Offer:
    name: str
    size: int
    sha256: str

    def __post_init__(self):
        if (not valid_name(self.name) or type(self.size) is not int or not 0 <= self.size <= MAX_SIZE
                or type(self.sha256) is not str or not re.fullmatch("[0-9a-f]{64}", self.sha256)):
            raise ValueError

    @classmethod
    def read(cls, value):
        if type(value) is not dict or set(value) != {"name", "size", "sha256"}:
            raise ValueError
        return cls(value["name"], value["size"], value["sha256"])

    def fields(self):
        return {"name": self.name, "size": self.size, "sha256": self.sha256}
