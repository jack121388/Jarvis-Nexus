"""Consent-bound file batch progress. No file names, paths, options or actions on disk."""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json
import os
import re
import secrets
import time

from . import lesson_files_engine as files
from .lesson_store import Library, _private
from .teaching_common import TeachingError


_UNAVAILABLE = "无法读写本机进度。请检查磁盘空间、权限或其他窗口中的操作。"
_CHANGED = "本机进度已变化或过期，请刷新后重新核对。"
_MISMATCH = "示范、选项、文件或导出目录与原批次不一致。未继续导出。"
_UNCERTAIN = "未完成项已有同名文件。无法确认上次结果，请先检查导出目录。"
_AGE = 7 * 24 * 60 * 60


def _digest(*parts):
    payload = json.dumps(parts, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)
    return sha256(payload.encode()).hexdigest()


def _check(item):
    if (set(item) != {"id", "created", "plan", "count", "proofs"}
            or type(item["created"]) is not int or not 0 < item["created"] < 2**63
            or type(item["count"]) is not int or not 1 <= item["count"] <= files.MAX_FILES
            or type(item["proofs"]) is not list or len(item["proofs"]) >= item["count"]
            or not all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v)
                       for v in (item["id"], item["plan"], *item["proofs"]))):
        raise ValueError
    return item


class Store(Library):
    """One small, expiring record per enrollment, using the library's atomic compare-and-swap."""

    def __init__(self, identity):
        super().__init__("files", identity, _check)
        self.scope = _digest("file-progress/1", self.scope)
        # Resolve the application's settings directory on the UI thread only.
        self.path = super()._path().with_suffix(".progress")

    def _path(self, create=False):
        folder = self.path.parent
        if not folder.is_absolute() or folder.resolve() != folder:
            raise ValueError
        if create:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        if folder.exists():
            _private(folder, directory=True)
        return self.path

    @contextmanager
    def lease(self):
        """Do not let a second window replace a receipt while an export is in flight."""
        try:
            lock = self._path(create=True).with_suffix(".run")
            flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            try:
                _private(lock)
            except FileNotFoundError:
                flags |= os.O_CREAT | os.O_EXCL
            guard = os.fdopen(os.open(lock, flags, 0o600), "r+b")
        except (OSError, ValueError, RuntimeError):
            raise TeachingError(_UNAVAILABLE) from None
        with guard:
            try:
                if not os.path.samestat(_private(lock), os.fstat(guard.fileno())):
                    raise ValueError
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (OSError, ValueError):
                raise TeachingError(_UNAVAILABLE) from None
            yield

    def _checked(self, items):
        if type(items) is not list or len(items) > 1:
            raise ValueError
        return super()._checked(items)

    def replace(self, before, after):
        try:
            self.write([before] if before else [], [after] if after else [])
        except (OSError, ValueError, RuntimeError):
            raise TeachingError(_UNAVAILABLE) from None

    def _snapshot(self):
        try:
            rows = self.read()
        except (OSError, ValueError, RuntimeError):
            raise TeachingError(_UNAVAILABLE) from None
        return rows[0] if rows else None

    def current(self):
        item = self._snapshot()
        if item:
            if 0 <= int(time.time()) - item["created"] < _AGE:
                return item
            # No background process. Remove an expired proof on first access.
            self.discard(item)
        return None

    def discard(self, item):
        if item:
            with self.lease():
                self.replace(item, None)


def _signature(store, nonce, method, plan):
    rows = [(str(row.source), str(row.target), row.stamp, row.size, row.source_digest.hex(),
             row.digest.hex(), row.styles) for row in plan.rows]
    return _digest(store.scope, nonce, method, plan.values, plan.folder, rows)


def _proof(item, index, receipt):
    return _digest(item["plan"], index, receipt.stamp, receipt.digest.hex())


class _Journal:
    def __init__(self, store, before, entry):
        self.store = store
        self.before = before
        self.entry = entry

    @contextmanager
    def writer(self, batch):
        with self.store.lease():
            if (self.store._snapshot() != self.before or len(self.entry["proofs"]) != batch.done
                    or not 0 <= int(time.time()) - self.entry["created"] < _AGE):
                raise TeachingError(_CHANGED)
            if self.before is None:
                self.store.replace(None, self.entry)
                self.before = self.entry
            yield

    def commit(self, batch):
        # Always persist the verified prefix before allowing another export.
        # A crash in between leaves an unclaimed target; recovery refuses it.
        next_item = None
        if batch.retryable:
            mark = _proof(self.entry, batch.done, batch.receipts[-1])
            next_item = dict(self.entry, proofs=[*self.entry["proofs"], mark])
        self.store.replace(self.entry, next_item)
        self.before = self.entry = next_item

    def discard(self):
        self.store.discard(self.before)
        self.before = self.entry = None


def prepare(store, previous, method, operation, args, cancel, progress):
    """Read-only preview. Never treat a previous run as input or as permission to export."""
    if store.current() != previous:
        raise TeachingError(_CHANGED)
    completed = len(previous["proofs"]) if previous else 0
    try:
        plan = operation(*args, cancel, progress, completed=completed)
    except TeachingError as exc:
        if previous and exc.key == files._EXISTING:
            raise TeachingError(_UNCERTAIN) from None
        raise
    nonce = previous["id"] if previous else secrets.token_hex(32)
    signature = _signature(store, nonce, method, plan)
    if previous:
        if signature != previous["plan"] or previous["count"] != len(plan.rows):
            raise TeachingError(_MISMATCH)
        entry = previous
    else:
        entry = dict(id=nonce, created=int(time.time()), plan=signature, count=len(plan.rows), proofs=[])
    batch = files.Batch(plan, _Journal(store, previous, entry))
    for index, proof in enumerate(entry["proofs"], 1):
        files._abort(cancel)
        progress(index, completed, "recheck")
        receipt = files.recovered_receipt(plan.rows[index - 1], plan, cancel)
        if proof != _proof(entry, index, receipt):
            raise TeachingError(files._OUTPUT_CHANGED)
        batch.receipts.append(receipt)
    batch.restored = completed
    files._abort(cancel)
    if store.current() != previous:
        raise TeachingError(_CHANGED)
    return batch
