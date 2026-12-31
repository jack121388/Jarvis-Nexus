"""Turn-scoped evidence and bounded, receipt-only binary downloads."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import time

from ...resources import files_paths as fs
from ..values import require
from . import _delivery_files as files, _delivery_formats as formats


CHUNK = 4 << 20
LIMIT = 1 << 30
_HASH = re.compile("[a-f0-9]{64}")
_MASKED = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|txt|zip|png|jpe?g|gif|html?|mp4|mov)$", re.I)


@dataclass
class Evidence:
    capture: object
    task: object
    revision: int | None
    started: int
    ended: int = 0

    def finish(self):
        self.ended = time.time_ns()


@dataclass
class Budget:
    deadline: float
    remaining: int = LIMIT


def begin(store, cid, tid, cwd):
    """Borrow the existing pre-submission snapshot. Never walk a second tree."""
    with store.lock:
        capture = store.snapshots._active.get(tid) if store.snapshots else None
        task = store.running.get(cid)
        if (not capture or not capture.index or not capture.identity or capture.overlap
                or capture.hidden or Path(cwd) != capture.root or not task or task.id != tid):
            return None
        return Evidence(capture, task, store.file_versions.get(capture.project), time.time_ns())


def consistent(store, evidence, cid, tid, pid, turn):
    """Called under the Store lock. A hidden or concurrent writer invalidates provenance."""
    if not evidence or not 0 < evidence.started <= evidence.ended:
        return False
    capture = evidence.capture
    return (capture.project == pid and not capture.hidden and not capture.overlap
            and evidence.task is store.running.get(cid) and evidence.task.id == tid
            and not evidence.task.hidden_workers and pid not in store.writing
            and store.file_versions.get(pid) == evidence.revision
            and turn.get("collaboration", "default") == "default")


def active(store, evidence, cid, tid, pid, turn):
    return (consistent(store, evidence, cid, tid, pid, turn)
            and any(t.get("status") == "done" and t.get("kind") in ("command", "files", "mcp", "tool", "agent")
                    and not t.get("action") for t in turn.get("tools", ())))


def additions(turn, root):
    """Only completed, structured file-change events can attest a missing birth stamp."""
    added = set()
    for tool in turn.get("tools", ()):
        if tool.get("kind") != "files" or tool.get("status") != "done":
            continue
        for change in tool.get("paths", ()):
            if change.get("op") == "add" and isinstance(change.get("path"), str):
                path = Path(change["path"])
                if path.is_absolute():
                    try:
                        path = path.relative_to(root)
                    except ValueError:
                        continue
                added.add(path.as_posix())
    return added


def _kind(path, size):
    ext = formats.extension(path)
    if ext not in formats.TYPES or not 0 < size <= LIMIT:
        return ""
    installer = ext in formats.INSTALLERS
    stem = Path(path).stem
    if (not files.eligible(path, installer=installer) or any(fs.is_private_name(p) for p in path.split("/"))
            or files._ACTIVE.search(stem)
            or installer and _MASKED.search(stem)):
        return ""
    return "installer" if installer else ("media" if size > files.LIMIT else "")


def valid(item):
    """The private manifest must contain exactly one digest per fixed-size block."""
    size = item["size"]
    blocks = item.get("blocks")
    return (item.get("downloadOnly") is True and item.get("kind") in ("installer", "media")
            and item["kind"] == _kind(item["path"], size)
            and isinstance(blocks, list) and len(blocks) == (size + CHUNK - 1) // CHUNK
            and all(_HASH.fullmatch(block) for block in blocks))


def _birth(info):
    if hasattr(info, "st_birthtime_ns"):
        return info.st_birthtime_ns
    if hasattr(info, "st_birthtime"):
        return round(info.st_birthtime * 1_000_000_000)
    if os.name == "nt":
        return info.st_ctime_ns  # Python <3.12


def _origin(evidence, attrs, info, known, added):
    """Require actual creation, a size change, or a different digest for this exact prior version."""
    capture, started, ended = evidence.capture, evidence.started, evidence.ended
    require(attrs["root"] == capture.identity and started <= info.st_mtime_ns <= ended)
    require(not info.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX))
    if os.name != "nt":
        require(started <= info.st_ctime_ns <= ended)
    birth = _birth(info)
    fresh = birth is not None and started <= birth <= ended
    path = attrs["path"]
    before = capture.index.artifacts.get(hashlib.sha256(path.encode()).digest())
    if not before:
        # Do not infer that an ignored, unreadable, omitted or renamed file was created.
        require(capture.index.missing(path))
        if not fresh:
            require(birth is None and path in added and len(capture.index.artifacts) < 256)
            identity = fs.identity(info)
            require(all(old[3] != identity for old in capture.index.artifacts.values()))
        return ""
    size, version, parent, identity, digest = before
    require(version != attrs["version"] and parent == attrs["parent"])
    require(fresh or identity == fs.identity(info))
    if size != attrs["size"]:
        return ""
    prior = digest or known.get((path, version, parent, attrs["root"]))
    require(prior or fresh)
    return prior


def _metadata(data, carry, offset, size):
    """Scan cleartext metadata, including UTF-16 and fields straddling a block boundary.

    Always inspect the first/last 256 KiB and bounded samples of each 4 MiB.
    Encrypted or compressed content is never unpacked.
    """
    edge = 256 << 10
    middle = len(data) // 2
    samples = [carry + data[:8192], data[max(0, middle - 4096):middle + 4096], data[-8192:]]
    if not offset:
        samples.append(data[:edge])
    if size - offset - len(data) < edge:
        samples.append(data[max(0, size - offset - edge):])
    require(not any(files._private(sample) for sample in samples))


def capture(cwd, path, evidence, known, added, budget, *, reported=None):
    """Compute a bounded manifest exactly once before the final turn is committed."""
    with files.pinned(cwd, path, budget=budget.remaining, installer=True) as (stream, attrs, info):
        size = attrs["size"]
        kind = _kind(path, size)
        require(kind)
        if reported is not None:
            require(max(info.st_mtime_ns, info.st_ctime_ns) <= reported)
        prior = _origin(evidence, attrs, info, known, added)
        budget.remaining -= size
        head = stream.read(min(65536, size))
        stream.seek(max(0, size - 512))
        tail = stream.read(512)
        require(formats.matches(formats.extension(path), head, tail, size, stream))
        stream.seek(0)
        whole, blocks, carry = hashlib.sha256(), [], b""
        for offset in range(0, size, CHUNK):
            require(time.monotonic() < budget.deadline)
            length = min(CHUNK, size - offset)
            data = stream.read(length)
            require(len(data) == length)
            _metadata(data, carry, offset, size)
            carry = data[-1024:]
            whole.update(data)
            blocks.append(hashlib.sha256(data).hexdigest())
        digest = whole.hexdigest()
        require(digest != prior and not stream.read(1) and time.monotonic() < budget.deadline)
        return dict(attrs, downloadOnly=True, kind=kind, sha256=digest, blocks=blocks)


def chunk(cwd, item, offset):
    require(item.get("downloadOnly") is True and type(offset) is int
            and 0 <= offset < item["size"] and offset % CHUNK == 0, files.UNAVAILABLE)
    with files.pinned(cwd, item["path"], expected=item, budget=LIMIT, installer=True) as (stream, _, _info):
        length = min(CHUNK, item["size"] - offset)
        stream.seek(offset)
        data = stream.read(length)
        require(len(data) == length and hashlib.sha256(data).hexdigest() == item["blocks"][offset // CHUNK])
        return data
