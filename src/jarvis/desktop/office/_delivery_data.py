"""Validate delivery receipts and keep previews and saves tied to one device visit."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat

from PySide6.QtCore import QIODevice, QSaveFile

from ...resources.files_paths import is_private_name
from ..remote.access import scope_of
from ..resources import preview_data
from ..resources.preview import _save_name


_ID = re.compile("[a-f0-9]{32}")
_HASH = re.compile("[a-f0-9]{64}")
_SHORTCUT = re.compile(r"\.(?:desktop|url|lnk|webloc|scf|command|exe|cmd|bat|ps1|scr|hta)$", re.I)
_INSTALLER = {".exe", ".msi", ".pkg", ".dmg", ".deb", ".rpm"}
_MEDIA = {".mov", ".mp4", ".m4v", ".m4a", ".mkv", ".webm", ".avi", ".wav", ".mp3", ".flac", ".ogg"}
_EXTRA = {"downloadOnly", "kind", "chunkSize"}
CHUNK = 4 << 20


def identifier(key):
    return isinstance(key, str) and bool(_ID.fullmatch(key))


def connected(s):
    api = getattr(s, "api", None)
    token = getattr(api, "token", None)
    return (bool(scope_of(s.data)) and s.data.get("device") in ("windows", "mac")
            and isinstance(token, str) and token and bool(getattr(s, "_binding", None))
            and getattr(s, "online", False) and not getattr(s, "authorization_lost", True)
            and not getattr(s, "loading", True) and not getattr(s, "switching_editor", True)
            and not getattr(s, "_closed", True) and not getattr(api, "_closed", True)
            and callable(getattr(s, "_identity", None)) and s._binding == s._identity(s.data))


def context(window, cid, pid):
    s = window.s
    if (not window._locked and not window._closed and connected(s) and identifier(cid) and identifier(pid)
            and not s.deleting_project(pid)
            and any(p["id"] == pid for p in s.data["projects"])
            and any(c["id"] == cid and c["project"] == pid for c in s.data["chats"])):
        grant = hashlib.sha256(s.api.token.encode()).digest()
        return (s, s.api, s._binding, scope_of(s.data), grant, s.navigation, s.connection_epoch, s.cid, s.pid)


@dataclass(frozen=True)
class File:
    id: str
    turn: str
    name: str
    at: float
    size: int
    sha256: str
    downloadOnly: bool = False
    kind: str = ""
    chunkSize: int = 0

    def _format(self):
        suffix = Path(self.name).suffix.lower()
        if self.downloadOnly is False:
            return (not self.kind and not self.chunkSize and self.size <= 24 << 20 and suffix
                    and suffix not in _INSTALLER and not _SHORTCUT.search(self.name))
        return (self.downloadOnly is True and type(self.chunkSize) is int and self.chunkSize == CHUNK
                and Path(self.name).suffix.isascii()
                and 0 < self.size <= 1 << 30
                and (self.kind == "installer" and suffix in _INSTALLER
                     or self.kind == "media" and suffix in _MEDIA and self.size > 24 << 20))

    def valid(self, turn):
        return (identifier(self.id) and identifier(self.turn) and (not turn or self.turn == turn)
                and isinstance(self.name, str) and 0 < len(self.name) <= 255
                and self.name.isprintable() and not self.name.startswith((".", "$", "~"))
                and not is_private_name(self.name) and _save_name(self.name) == self.name
                and type(self.at) in (float, int) and 0 < self.at < 253402300800
                and type(self.size) is int and self.size >= 0 and self._format()
                and isinstance(self.sha256, str) and bool(_HASH.fullmatch(self.sha256)))

    def verified(self, data):
        return (not self.downloadOnly and isinstance(data, bytes) and len(data) == self.size
                and hashlib.sha256(data).hexdigest() == self.sha256)


def page(reply, cid, pid, turn, trail):
    if (not isinstance(reply, dict) or reply.get("chat") != cid or reply.get("project") != pid
            or not isinstance(reply.get("items"), list) or len(reply["items"]) > (16 if turn else 192)):
        raise ValueError
    before = reply.get("before")
    if before != "" and (turn or not identifier(before) or before in trail):
        raise ValueError
    items = []
    for item in reply["items"]:
        if not isinstance(item, dict) or (_EXTRA.intersection(item) and item.get("downloadOnly") is not True):
            raise ValueError
        items.append(File(**item))
    if (not all(item.valid(turn) for item in items)
            or len({(item.turn, item.id) for item in items}) != len(items)):
        raise ValueError
    return items, before


def sources(reply, items):
    """Optional public metadata, scoped to exact receipt pairs from a validated page."""
    rows = reply.get("sources")
    if not isinstance(rows, list) or len(rows) > len(items):
        return {}
    expected = {(it.turn, it.id) for it in items}
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not identifier(row.get("turn")) or not identifier(row.get("id")):
            return {}
        key = row["turn"], row["id"]
        if key not in expected or key in result:
            return {}
        if row.get("kind") == "turn" and row.keys() == {"turn", "id", "kind"}:
            result[key] = ("", 0)
            continue
        name, number = row.get("name"), row.get("number", 0)
        if (row.get("kind") != "agent" or row.keys() - {"turn", "id", "kind", "name", "number"}
                or not isinstance(name, str) or not 0 < len(name) <= 128 or not name.isprintable()
                or name.strip() != name or name == "含敏感信息，已隐藏"
                or re.search(r"jarvis[-_]staff[-_]|【Jarvis 员工岗位指令", name, re.I)
                or type(number) is not int or not 0 <= number <= len(items)):
            return {}
        result[key] = (name, number)
    return result


def preview(item, data, stop):
    if not item.verified(data) or stop.is_set():
        return None
    return preview_data.from_bytes(item.name, data, stop)


def destination(path):
    """Never follow a link or replace a file changed since the confirmation."""
    target = Path(path)
    if (not target.is_absolute() or not target.name or target.name != _save_name(target.name)
            or os.name == "nt" and not re.fullmatch(r"[A-Za-z]:", target.drive)):
        raise ValueError
    parent = target.parent
    if parent.resolve(strict=True) != parent:
        raise ValueError
    folder = parent.lstat()
    directory = folder.st_dev, folder.st_ino
    try:
        entry = target.lstat()
    except FileNotFoundError:
        return directory, None
    if (not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1
            or getattr(entry, "st_file_attributes", 0) & 0x400):
        raise ValueError
    return directory, (entry.st_dev, entry.st_ino, entry.st_size, entry.st_mtime_ns, entry.st_ctime_ns)


def save(path, expected, data):
    if destination(path) != expected:
        return False
    output = QSaveFile(path)
    output.setDirectWriteFallback(False)
    if (output.open(QIODevice.WriteOnly) and output.write(data) == len(data)
            and destination(path) == expected):
        return output.commit()
    return False
