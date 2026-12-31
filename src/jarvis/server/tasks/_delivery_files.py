"""File nominations in a completed answer. Never resolve URLs or scan the project."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import io
import os
from pathlib import Path
import re
import stat
import unicodedata
from urllib.parse import unquote
import zipfile
import zlib

from ...resources import files_native as native, files_paths as fs
from ...resources.protocol import ResourceError
from ..codex import engine
from ..projects import workspace
from ..values import require
from . import _delivery_formats as formats, _snapshot_files as safety


LIMIT = 24 << 20
MAX_FILES = 16
UNAVAILABLE = "交付文件已更改或无法访问"
_BAD_ENCODING = re.compile(r"%(?![a-f0-9]{2})|%(?:2f|5c|2e|25)", re.I)
_DRIVE = re.compile(r"[A-Za-z]:[/\\]")
_LINK = re.compile(r"(?<![\\\x60])\[[^\[\]\r\n]{0,512}\]\("
                   r"(<[^<>]{1,2048}>|(?:[^()\r\n]|\([^()\r\n]{0,255}\)){1,2048})\)"
                   r"|(?<![\\\x60])\x60([^\x60]{1,2048})\x60(?!\x60)")
_UNSAFE = re.compile(r'[<>:"\\|?*#%]|(?:^|/)(?:~|\$)|[. ](?:/|$)')
_ACTIVE = re.compile(r"\.(?:exe|dll|com|scr|lnk|url|desktop|webloc|command|app|msi|dmg|deb|pkg|rpm|hta|bat|cmd|ps1|"
                     r"reg|vbs|jse|wsf|scf|pif|cpl|jar|docm|xlsm|pptm|xlam|bin)$", re.I)
_OFFICE = {".docx", ".xlsx", ".pptx", ".dotx", ".xltx", ".ppsx", ".odt", ".ods", ".odp"}
_FILE_ERRORS = (OSError, ResourceError, ValueError, workspace._Unavailable, zipfile.BadZipFile,
                NotImplementedError, EOFError, zlib.error, RuntimeError)
# Fast byte probes for the expensive workspace/engine patterns below. Binary
# media otherwise spends seconds in Unicode regular expressions per file.
_PROBES = tuple(word.encode() for word in (
    "passw passph pwd authoriz secret token cookie credential key session 密钥 私钥 密码 口令 令牌 验证码 "
    ":// ghp_ gho_ ghu_ ghs_ ghr_ github_pat_ xoxb xoxa xoxp xoxr xoxs akia asia aiza sk_live_ rk_live_ "
    "glpat- -----begin sk- bearer eyj jarvis 本规则 你自己 只负责 即使只有 如果你是 你都需要 正常汇报"
).split())


def eligible(path, *, installer=False):
    if (not isinstance(path, str) or not path or not path.isprintable() or len(path) > 1024
            or _UNSAFE.search(path) or not Path(path).suffix
            or (_ACTIVE.search(path) and not (installer and formats.extension(path) in formats.INSTALLERS))
            or not safety.eligible(path)):
        return False
    parts = path.split("/")
    return all(p == p.strip() and len(p.encode()) <= 255 and not fs.is_private_name(p)
               and not fs._DEVICES.fullmatch(p.split(".")[0].rstrip())
               and "/" not in unicodedata.normalize("NFKC", p) for p in parts)


def _relative(cwd, raw, *, download=False):
    """Strip only an explicit project root. Never resolve paths from a message."""
    path = raw.removeprefix("sandbox:")
    if _BAD_ENCODING.search(path):
        return ""
    try:
        path = unquote(path, errors="strict")
    except UnicodeError:
        return ""
    root = os.fspath(cwd)
    windows = bool(_DRIVE.match(root))
    if windows:
        root = root.replace("\\", "/")
        path = path.replace("\\", "/")
        if raw.startswith("sandbox:/") and _DRIVE.match(path[1:]):
            path = path[1:]
    if path.startswith("/") or _DRIVE.match(path):
        # Keep the directory spelling exact even on case-sensitive Windows
        # volumes. Do not collapse dot segments, UNC prefixes or repeated '/'.
        if windows:
            if not _DRIVE.match(path):
                return ""
            root = root[0].upper() + root[1:]
            path = path[0].upper() + path[1:]
        elif not root.startswith("/"):
            return ""
        prefix = root.removesuffix("/") + "/"
        directory = prefix[3:-1] if windows else prefix[1:-1]
        if (not path.startswith(prefix) or any(p in ("", ".", "..") for p in directory.split("/"))
                or not path.isprintable()):
            return ""
        path = path[len(prefix):]
    elif download and raw.startswith("sandbox:"):
        return ""
    else:
        path = path.removeprefix("./")
    return path if eligible(path, installer=download) else ""


def nominated(cwd, answer, *, downloads=False, worker=False):
    """Only explicit file links, inline paths and standalone output paths."""
    seen, fence, comment = set(), "", False
    for line in answer[:200000].splitlines():
        text = line.strip()
        if fence:
            if len(text) >= len(fence) and not text.strip(fence[0]):
                fence = ""
            continue
        marker = re.match(r"(\x60{3,}|~{3,})", text)
        if marker:
            fence = marker[1]
            continue
        if line.startswith(("    ", "\t")) or text.startswith(">"):
            continue
        if downloads or worker:
            # A worker report or binary requires a labelled Markdown link in prose.
            # Never infer one from examples, image references or commands.
            if comment or "<!--" in text:
                comment = "-->" not in text.split("<!--")[-1]
                continue
            if "\x60\x60" in text or text.count("\x60") % 2:
                continue
            tokens = [m[1] for m in _LINK.finditer(text) if m[1]
                      and (not m.start() or text[m.start()-1] != "!")
                      and m[0][1:].partition("]")[0].strip()]
        else:
            tokens = [m[1] or m[2] for m in _LINK.finditer(text)]
        if not tokens and not (downloads or worker):
            # A standalone path is also common in a compact answer. Never
            # search the body of ordinary prose, quoted text or commands.
            bare = text.removeprefix("- ").removeprefix("* ")
            if "." in bare and not re.search(r"[\s\[\]()\x60]", bare):
                tokens.append(bare)
        for token in tokens:
            if token.startswith("<") and token.endswith(">"):
                token = token[1:-1]
            path = _relative(cwd, token, download=downloads)
            if downloads and formats.extension(path) not in formats.TYPES:
                continue
            if path and path not in seen:
                seen.add(path)
                yield path
                if len(seen) >= 48:
                    return


def _private(data):
    # Include binary metadata, cleartext keys and UTF-16 markers. Use bounded
    # overlapping windows to avoid large temporary Unicode copies.
    for start in range(0, len(data), 8192):
        block = data[start:start + 9216].replace(b"\0", b"")
        lower = block.lower()
        if not any(word in lower for word in _PROBES):
            continue
        text = block.decode("utf-8", "replace")
        if (workspace._KEY.search(block) or safety._CONTENT.search(text)
                or engine._SENSITIVE.search(text) or engine._TOOL_PRIVATE.search(text)):
            return True
    return False


def _package(data, office):
    # No extraction. Refuse encrypted, nested, linked or unbounded packages.
    require(data.startswith(b"PK\x03\x04") and data.count(b"PK\x01\x02") <= 2048)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        require(0 < len(entries) <= 2048 and len({i.filename for i in entries}) == len(entries)
                and sum(i.file_size for i in entries) <= 32 << 20 and not _private(archive.comment))
        for item in entries:
            name = item.filename.rstrip("/")
            require(name and item.filename == item.orig_filename and item.flag_bits & 1 == 0
                    and item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    and not stat.S_ISLNK(item.external_attr >> 16) and not _ACTIVE.search(name)
                    and not _private(item.comment) and not _private(item.extra)
                    and (safety.eligible(name) or office and name == "_rels/.rels"))
            payload = archive.read(item)
            require(not payload.startswith(b"PK\x03\x04") and not _private(payload))


def _public(data, path):
    suffix = Path(path).suffix.casefold()
    if suffix in _OFFICE or suffix == ".zip":
        _package(data, suffix in _OFFICE)
        return
    # Do not accept arbitrary opaque binaries disguised as text.
    if not safety.binary(path, data) and not (
            suffix == ".pdf" and data.startswith(b"%PDF-")
            or suffix in (".mp4", ".m4a", ".mov") and data[4:8] == b"ftyp"
            or suffix in (".webm", ".mkv") and data.startswith(b"\x1aE\xdf\xa3")
            or suffix == ".mp3" and data.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"))
            or suffix == ".flac" and data.startswith(b"fLaC")):
        require(not safety._CONTROLS.search(data))
        data.decode("utf-8-sig")
    require(not _private(data))


@contextmanager
def pinned(cwd, path, *, expected=None, budget, installer=False):
    """Pin the directory and file across validation and all reads."""
    try:
        require(eligible(path, installer=installer))
        leaf, entry, root = workspace.visible_artifact(cwd, path)
        require(entry.st_size <= budget)
        with fs.directory(root) as base, fs.directory(leaf.parent) as parent:
            with parent.file(leaf.name) as fd:
                live = native.snapshot(fd)
                require(os.path.samestat(entry, live) and live.st_size == entry.st_size
                        and safety.usable(parent.info, base.info.st_dev)
                        and safety.usable(live, base.info.st_dev))
                attrs = dict(path=path, size=live.st_size, version=fs.version(live),
                             root=base.id, parent=parent.id)
                if expected is not None:
                    require(all(expected.get(k) == v for k, v in attrs.items()))
                with open(fd, "rb", closefd=False) as stream:
                    yield stream, attrs, live
                fs.verify(native.snapshot(fd), attrs["version"])
            fs.verify(parent.stat(leaf.name), attrs["version"])
            parent.check()
            base.check()
    except _FILE_ERRORS:
        raise ValueError(UNAVAILABLE) from None


def read(cwd, path, *, expected=None, budget=LIMIT, reported=None, started=None, root=None):
    try:
        with pinned(cwd, path, expected=expected, budget=min(budget, LIMIT)) as (stream, attrs, live):
            # Snapshot finalization can take seconds after the last answer.
            # A newly replaced file must not inherit that answer's receipt.
            if reported is not None:
                require(max(live.st_mtime_ns, live.st_ctime_ns) <= reported)
            if started is not None:
                require(live.st_mtime_ns >= started)
            if root is not None:
                require(attrs["root"] == root)
            data = stream.read(live.st_size + 1)
            require(len(data) == live.st_size)
        attrs["sha256"] = hashlib.sha256(data).hexdigest()
        if expected is not None:
            require(expected.get("sha256") == attrs["sha256"])
        else:
            _public(data, path)
        return attrs, data
    except _FILE_ERRORS:
        raise ValueError(UNAVAILABLE) from None
