"""Bounded, no-follow inventories of visible project text and recognized media files."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import stat
import threading
import time
import unicodedata

from ...resources import files_native as native, files_paths as fs
from ...resources.protocol import ResourceError
from ..codex import engine
from ..projects import workspace
from ..values import uid
from . import _delivery_formats as formats


FILE_LIMIT = 1 << 20
SCAN_LIMIT = 32 << 20
MAX_CHANGES = 256
_SKIPPED = ("node_modules", "__pycache__", "venv", "keychains", "keyrings", "login data",
            "local state", "web data", "sessions", "appdata", "windowsapps")
_PRIVATE = re.compile(
    r"passw(?:or)?d|secret|credential|private[_ -]?key|api[_ -]?key|access[_ -]?token|"
    r"(?:^|[._ -])(?:secrets?|passwords?|passwd|credentials?|private|(?:private|access|api|ssh)[_ -]?keys?|"
    r"service[_ -]?accounts?|tokens?|cookies?|wallets?|keychains?|keyrings?|auth|recovery[_ -]?codes?|"
    r"env|shadow|key[s]?|ssh|id_(?:rsa|dsa|ed25519|ecdsa)|confidential|personal|密钥|私钥|口令|密码|凭据|隐私)(?:[._ -]|$)|"
    r"\.(?:crt|cer|csr|asc|ovpn|kdb|p8|mobileprovision|sqlite3?|db|bak|log)$", re.I)
_CONTROLS = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MEDIA = {".png": (b"\x89PNG\r\n\x1a\n",), ".jpeg": (b"\xff\xd8\xff",), ".jpg": (b"\xff\xd8\xff",),
          ".gif": (b"GIF87a", b"GIF89a"), ".ico": (b"\0\0\x01\0",), ".ogg": (b"OggS",),
          ".woff": (b"wOFF",), ".woff2": (b"wOF2",)}
_CONTENT = re.compile(
    r"(?:pass(?:w(?:or)?d|phrase)|pwd|authorization|secret|token|cookie|credentials?|"
    r"(?:private|access|api|signing|encryption)[_ -]?key|session[_-]?id|密钥|私钥|密码|口令|令牌|验证码)"
    r"[\w.-]{0,16}[\"']?\s*[:=：]|"
    r"(?:://)[^:/@\s]+:[^/@\s]+@|"
    r"(?:gh[pousr]_|github_pat_|xox[baprs]-|AKIA|ASIA|AIza|sk_live_|rk_live_|glpat-)[\w-]{8,}|"
    r"-----BEGIN [^\r\n-]{0,60}(?:KEY|CERTIFICATE|SIGNATURE)[^-]{0,24}-----", re.I)
# Only verified public payloads are memoized, never their bytes or names.
# This makes repeated scans of a stable tree cheap without relaxing any rule.
_CHECKED = OrderedDict()
_CACHE_LOCK = threading.Lock()
_HIDDEN = 0x2 | 0x4 | 0x400 | 0x1000 | 0x40000 | 0x400000


def eligible(name):
    if not isinstance(name, str) or not workspace._allowed(name, mention=True):
        return False
    if len(name.encode()) > 1024 or _CONTENT.search(name) or engine._tool_text(name, 1024) == engine._HIDDEN:
        return False
    for part in unicodedata.normalize("NFKC", name).casefold().split("/"):
        if (part.startswith((".", "~", "$")) or part in _SKIPPED or _PRIVATE.search(part)
                or not workspace._allowed(part, mention=True)):
            return False
    return True


def binary(name, data):
    ext = Path(name).suffix.casefold()
    if ext in (".webp", ".wav"):
        return data.startswith(b"RIFF") and data[8:12] == (b"WEBP" if ext == ".webp" else b"WAVE")
    return data.startswith(_MEDIA.get(ext, ()))


def public(data, name):
    if not isinstance(data, bytes) or len(data) > FILE_LIMIT:
        return False
    media = binary(name, data)
    key = (media, hashlib.sha256(data).digest())
    with _CACHE_LOCK:
        if key in _CHECKED:
            _CHECKED.move_to_end(key)
            return True
    if workspace._KEY.search(data):
        return False
    if media:
        # A media file may still carry credentials in EXIF or textual chunks.
        value = data.replace(b"\0", b"").decode("latin-1")
    else:
        if _CONTROLS.search(data):
            return False
        try:
            value = data.decode("utf-8-sig")
        except UnicodeError:
            return False
    if _CONTENT.search(value) or engine._SENSITIVE.search(value) or engine._TOOL_PRIVATE.search(value):
        return False
    with _CACHE_LOCK:
        _CHECKED[key] = None
        if len(_CHECKED) > 8192:
            _CHECKED.popitem(last=False)
    return True


def usable(info, device):
    return (info.st_dev == device and not workspace._linked(info)
            and not getattr(info, "st_file_attributes", 0) & _HIDDEN
            and not getattr(info, "st_flags", 0) & 0x8000
            and (os.name == "nt" or info.st_uid == os.geteuid()))


def check_file(info, device, *, writable=True):
    fs.regular(info)
    fs.require(usable(info, device) and info.st_size <= FILE_LIMIT and (not writable or info.st_mode & stat.S_IWUSR)
               and not info.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX), "denied")


def read(folder, name, info, *, writable=True):
    """Read the pinned object only. Check both the handle and the name again."""
    check_file(info, folder.info.st_dev, writable=writable)
    with folder.file(name) as fd:
        live = native.snapshot(fd)
        check_file(live, folder.info.st_dev, writable=writable)
        fs.require(fs.identity(live) == fs.identity(info), "changed")
        if writable:
            # Replacing a file would discard named streams or extended
            # attributes that the snapshot cannot reproduce. Check the
            # same handle at capture, restore and cleanup.
            native.require_primary_data(fd, live)
        with open(fd, "rb", closefd=False) as stream:
            data = stream.read(info.st_size + 1)
        fs.require(len(data) == info.st_size and fs.version(live) == fs.version(native.snapshot(fd)), "changed")
    fs.verify(folder.stat(name), fs.version(info))
    return data


def _ignores(folder):
    info = folder.maybe(".gitignore")
    if info is None:
        return []
    fs.require(info.st_size <= 32768, "denied")
    lines = read(folder, ".gitignore", info, writable=False).decode("utf-8-sig").splitlines()
    fs.require(len(lines) <= 512, "denied")
    return [(folder.path, line.strip("/")) for line in lines if line and line[0] not in "#!"]


def _git_names(root):
    if not os.path.lexists(root / ".git"):
        return None
    result = workspace._names(workspace._git(root, 3))
    return {name for name, flag in result.items() if flag != b"S"}


def check_visibility(root, rows, *, recovering=False):
    """Include new ignore rules even for previously deleted or tracked files."""
    visible = _git_names(root)
    rules, missing, device = {}, [], None
    for row in rows:
        name = row["path"]
        fs.require(eligible(name), "denied")
        # During recovery an untracked file can be under its journaled backup
        # name. Still apply every ignore rule and validate all ancestors.
        if visible is not None and name not in visible:
            fs.require(row["after"] is None or recovering, "denied")
            missing.append(name.encode() + b"\0")
        directory, applicable = root, []
        for part in name.split("/"):
            if directory not in rules:
                with fs.directory(directory) as folder:
                    if directory == root:
                        device = folder.info.st_dev
                    fs.require(usable(folder.info, device), "denied")
                    if directory != root or visible is None:
                        fs.require(folder.maybe(".git") is None, "denied")
                    rules[directory] = _ignores(folder)
            applicable.extend(rules[directory])
            directory /= part
            fs.require(not workspace._ignored(directory, applicable), "denied")
    if missing:
        # ls-files omits deleted untracked paths regardless of ignore rules.
        # Check them explicitly, including .git/info/exclude and Git globs.
        ignored = workspace._git(root, 3)("check-ignore", "--no-index", "-z", "--stdin",
                                          data=b"".join(missing), missing=True)
        fs.require(not ignored, "denied")


@dataclass
class Inventory:
    # Only exclusion hashes live in memory during a task. An absent catalogue
    # entry may be an excluded, unreadable or ignored file, not a new file.
    blocked: set = field(default_factory=set)
    folders: set = field(default_factory=set)
    complete: bool = True
    limited: bool = False
    # In-memory evidence for download-only receipts. No extra file reads.
    artifacts: dict = field(default_factory=dict, repr=False)

    def missing(self, name):
        if not self.complete or hash(name.casefold()) in self.folders:
            return False
        parts = name.casefold().split("/")
        return all(hash("/".join(parts[:i])) not in self.blocked for i in range(1, len(parts)+1))


def scan(root, root_id, budget):
    deadline = time.monotonic() + 5
    index, files, count = Inventory(), {}, 0
    with fs.directory(root) as base:
        base.check(root_id)
        device = base.info.st_dev
        visible = _git_names(root)
        base.check(root_id)
    todo = [(root, [], root_id)]
    while todo:
        parent, inherited, expected = todo.pop()
        with fs.directory(parent) as folder:
            folder.check(expected)
            if parent != root and folder.maybe(".git") is not None:
                index.blocked.add(hash(parent.relative_to(root).as_posix().casefold()))
                continue
            rules = inherited + _ignores(folder)
            with folder.scan() as entries:
                for entry in entries:
                    count += 1
                    if count > 12000 or time.monotonic() >= deadline:
                        index.complete, index.limited = False, True
                        return index, files
                    path = parent / entry.name
                    name = path.relative_to(root).as_posix()
                    if not eligible(name):
                        continue
                    key = hash(name.casefold())
                    index.blocked.add(key)
                    if workspace._ignored(path, rules):
                        continue
                    try:
                        info = folder.stat(entry.name)
                        if not usable(info, device):
                            continue
                        if fs.kind(info) == "dir":
                            todo.append((path, rules, fs.identity(info)))
                            index.folders.add(key)
                            index.blocked.remove(key)
                            continue
                        if visible is not None and name not in visible:
                            continue
                        artifact = None
                        if (len(index.artifacts) < 256 and formats.extension(entry.name) in formats.TYPES
                                and fs.kind(info) == "file" and info.st_nlink == 1):
                            artifact = hashlib.sha256(name.encode()).digest()
                            index.artifacts[artifact] = (info.st_size, fs.version(info), folder.id,
                                                         fs.identity(info), "")
                        if info.st_size > min(FILE_LIMIT, budget) or len(files) >= 4000:
                            index.limited = True
                            continue
                        check_file(info, device)
                        body = read(folder, entry.name, info)
                        if artifact:
                            index.artifacts[artifact] = (*index.artifacts[artifact][:4], hashlib.sha256(body).hexdigest())
                        budget -= info.st_size
                        if public(body, name):
                            files[name] = (body, info.st_mode & 0o777, folder.id, fs.version(info))
                    except (OSError, ResourceError):
                        index.limited = True
            folder.check()
    with fs.directory(root) as base:
        base.check(root_id)
    return index, files


def redacted(turn):
    """Do not reconstruct an explicitly suppressed edit from disk changes."""
    if engine.restricted(turn) or any(turn.get(k) == engine._HIDDEN for k in ("diff", "error")):
        return True
    for tool in turn.get("tools", ()):
        if (engine.restricted(tool) or tool.get("commandHidden") or tool.get("outputHidden")
                or tool.get("label") == engine._HIDDEN):
            return True
        if tool.get("kind") == "files" and any(engine.restricted(p) for p in tool.get("paths", ())):
            return True
    return False


def _reported(turn, root):
    paths = set()
    for tool in turn.get("tools", ()):
        if tool.get("kind") != "files" or tool.get("status") != "done":
            continue
        for change in tool.get("paths", ()):
            name = change.get("path")
            if not isinstance(name, str):
                continue
            p = Path(name)
            if p.is_absolute():
                try:
                    p = p.relative_to(root)
                except ValueError:
                    continue
            paths.add(p.as_posix())
    return paths


def changes(root, turn, before, first, after, last):
    """Classify actual byte/mode changes independently of model claims."""
    reported = _reported(turn, root)
    limited, results = first.limited or last.limited, []
    for name in sorted(before.keys() | after.keys(), key=lambda p: (p not in reported, p)):
        old, new = before.get(name), after.get(name)
        if old and new and old[:2] == new[:2]:
            continue
        if ((not old and not first.missing(name)) or (not new and not last.missing(name))
                or (old and new and old[2] != new[2])):
            limited = True
            continue
        if len(results) == MAX_CHANGES:
            limited = True
            break
        if not new:
            path = root / name
            try:
                with fs.directory(path.parent) as parent:
                    parent.check(old[2])
                    fs.require(parent.maybe(path.name) is None, "changed")
            except (OSError, ResourceError):
                limited = True
                continue
        results.append((uid(), name, old[0] if old else None, new[0] if new else None,
                        old[1] if old else 0, new[1] if new else 0, (new or old)[2],
                        new[3] if new else "", int(name in reported)))
    return results, limited


def patch(row):
    old, new = row["before"], row["after"]
    fs.require(eligible(row["path"]) and all(x is None or public(x, row["path"]) for x in (old, new)), "denied")
    item = dict(path=row["path"], status="A" if old is None else "D" if new is None else "M",
                truncated=False, additions=0, deletions=0, patch="")
    if any(binary(row["path"], body or b"") for body in (old, new)):
        return dict(item, binary=True)
    workspace._patch(item, old or b"", new or b"", "100%03o" % row["old_mode"],
                     "100%03o" % row["new_mode"], 120 << 10)
    return item
