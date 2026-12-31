"""Pure path checks for the enrolled host, independent of the server OS."""
from __future__ import annotations

from pathlib import PurePosixPath, PureWindowsPath
import re
import unicodedata

from ...resources.files_paths import is_private_name
from ...resources.protocol import ROLES


_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])", re.I)
_ERROR = "请选择有效的绝对路径"


def native(role, value):
    return PureWindowsPath(value) if role == "windows" else PurePosixPath(value)


def _component(value, windows):
    if not value or value in (".", "..") or is_private_name(value):
        raise ValueError(_ERROR)
    if windows:
        if (re.search(r'[\\:*?"<>|]', value) or value.endswith((" ", "."))
                or _DEVICE.fullmatch(value.split(".", 1)[0].rstrip(" "))
                or len(value.encode("utf-16-le")) > 510):
            raise ValueError(_ERROR)
    elif len(value.encode()) > 255:
        raise ValueError(_ERROR)


def path(role, value):
    """Normalize separators only. Never resolve, expand or access a host path."""
    if (role not in ROLES or type(value) is not str or not 1 <= len(value) <= 2048
            or not value.isprintable()):
        raise ValueError(_ERROR)
    windows = role == "windows"
    if windows:
        value = value.replace("\\", "/")
        if not re.match(r"^[A-Za-z]:/", value):
            raise ValueError(_ERROR)
        tail = value[3:]
    else:
        if not value.startswith("/") or value.startswith("//"):
            raise ValueError(_ERROR)
        tail = value[1:]
    parts = tail.removesuffix("/").split("/")
    if len(parts) > 256:
        raise ValueError(_ERROR)
    for part in parts:
        _component(part, windows)
    return str(native(role, value))


def child(role, parent, name):
    """A name from a remote listing must name a single child on both hosts."""
    if (type(name) is not str or len(name) > 255 or "/" in name or ("\\" in name and role == "windows")
            or not name.isprintable()):
        raise ValueError(_ERROR)
    _component(name, role == "windows")
    return path(role, str(native(role, parent) / name))


def parts(role, value):
    result = native(role, value).parts
    if role == "server":
        return result
    return tuple(unicodedata.normalize("NFD", item.casefold()) for item in result)


def overlap(role, source, destination):
    # The destination root may be an ancestor, but the output tree may not
    # intersect the source tree. Directory identities catch filesystem aliases.
    left, right = parts(role, source), parts(role, destination)
    return right[:len(left)] == left or left[:len(right)] == right
