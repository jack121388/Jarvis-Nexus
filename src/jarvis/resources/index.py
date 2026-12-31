"""Opt-in, host-local file search. Queries can never add a crawl root."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import threading
import time

from . import protocol
from ._index_query import Query, classify, normalize
from ._index_store import Store, database_error
from .files_native import snapshot, win_path
from .files_paths import (
    Access, authorize, contains, directory, entry, identity, kind, number, regular, require, verify,
)
from .protocol import ResourceError


_MAX_FILES = 100_000
_MAX_ENTRIES = 160_000
_MAX_DIRS = 12_000
_MAX_DEPTH = 32
_MAX_PATH = 4096
_MAX_SECONDS = 30 * 60
_REFRESH = 15 * 60
_CPU_TIME = getattr(time, "thread_time", time.monotonic)
_NETWORK_FS = {b"nfs", b"nfs4", b"smbfs", b"smb3", b"cifs", b"ceph", b"afs",
               b"autofs", b"fuse.sshfs", b"fuse.rclone", b"fuse.davfs", b"fuse.glusterfs"}
_EXCLUDED = frozenset((
    "appdata", "library", "windowsapps", "system volume information", "node_modules", "__pycache__",
    "venv", "keychains", "keyrings", "credentials", "passwords", "secrets", "private keys",
    "cookies", "login data", "local state", "web data", "wallet.dat", "sessions",
))
_SENSITIVE = re.compile(
    r"(?:^|[_ .-])(?:passw(?:or)?ds?|secrets?|credentials?|tokens?|private[_ -]?key|api[_ -]?key|"
    r"recovery[_ -]?codes?|keychain|密钥|私钥|密码|口令)(?:[_ .-]|$)", re.I)
# Skip hidden/system, reparse points, offline data and placeholders that might
# cause cloud software to download a file as a side effect of indexing.
_NO_SCAN = 0x2 | 0x4 | 0x400 | 0x1000 | 0x40000 | 0x400000


def _usable(info):
    require(not getattr(info, "st_file_attributes", 0) & _NO_SCAN, "denied")
    require(not getattr(info, "st_flags", 0) & 0x8000, "denied")  # UF_HIDDEN


def _visible(folder, root):
    _usable(folder.info)
    if folder.path == root or (os.name != "nt" and sys.platform != "darwin"):
        return
    # Hiding an ancestor does not change its descendants' versions. Recheck
    # the branch while the selected directory is pinned, even between scans.
    for parent in folder.path.parents:
        if parent == root:
            break
        if os.name == "nt":
            _usable(os.lstat(win_path(parent)))
        else:
            with directory(parent) as ancestor:
                _usable(ancestor.info)


def _safe_name(name):
    require(not name.startswith((".", "~$", "$")) and name.casefold() not in _EXCLUDED
            and not _SENSITIVE.search(name) and not any(ord(c) < 32 for c in name), "denied")


def _remote_mounts():
    if sys.platform != "linux":
        return set()
    mounts = set()
    try:
        with open("/proc/self/mountinfo", "rb") as stream:
            for line in stream.read(1 << 20).splitlines():
                fields, _, device = line.partition(b" - ")
                if device.partition(b" ")[0] in _NETWORK_FS:
                    raw = fields.split()[4]
                    name = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), raw)
                    mounts.add(Path(os.fsdecode(name)))
    except (IndexError, OSError, ValueError):
        pass
    return mounts


def _local(path, remote):
    if os.name == "nt":
        import ctypes
        require(ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) in (2, 3, 6), "denied")
        require(path.parts[1].casefold() not in ("windows", "program files", "program files (x86)", "programdata"),
                "denied")
    elif os.name == "posix":
        require(path.parts[1] not in ("bin", "boot", "dev", "etc", "proc", "run", "sbin", "sys", "usr", "System"),
                "denied")
        require(path not in remote and remote.isdisjoint(path.parents), "denied")


def _root(access, raw, remote):
    path = access.path(raw)
    require(path.name and len(str(path)) <= _MAX_PATH, "denied")
    for name in path.parts[1:]:
        _safe_name(name)
    _local(path, remote)
    return path


@contextmanager
def _approved(path, expected, root):
    with directory(path) as folder:
        _visible(folder, root)
        require(folder.id == expected, "changed")
        if hasattr(os, "ST_LOCAL"):
            require(os.fstatvfs(folder.fd).f_flag & os.ST_LOCAL, "denied")
        yield folder


class _Scan:
    """One low-priority pass. Only new or version-changed files are read."""
    def __init__(self, session, db, config):
        self.session, self.db, self.config = session, db, config
        self.revision = config["revision"]
        self.remote = _remote_mounts()
        self.skipped = self.visited = self.directories = self.files = 0
        self.limited = False
        self.changes, self.replaced = [], []
        self.data_version = db.execute("PRAGMA data_version").fetchone()[0]
        self.stale = {row[0] for row in db.execute("SELECT id FROM documents")}
        self.started = time.monotonic()
        self.slice = self.started
        self.cpu = _CPU_TIME()
        self.next_disk_check = 0

    def _guard(self):
        self.session.check()
        require(not self.session.changed.is_set(), "changed")

    def _write_guard(self):
        # A concurrent writer can replace a row and reuse its integer ID
        # without changing the permission revision. Check while holding the
        # writer lock. Commits on our own connection leave this value alone.
        self._guard()
        require(self.db.execute("PRAGMA data_version").fetchone()[0] == self.data_version, "changed")

    def _flush(self):
        self._guard()
        if self.changes or self.replaced:
            self.session.store.write(self.db, self.revision, self.changes, self.replaced, self._write_guard)
            self.changes.clear()
            self.replaced.clear()

    def _yield_worker(self):
        # Aim for at most a quarter of one CPU when extracting text or
        # merging postings. Count time already spent waiting on storage.
        delay = 4 * (_CPU_TIME() - self.cpu) - (time.monotonic() - self.slice)
        self.session.stop.wait(min(.2, max(.005, delay)))
        self._guard()
        self.slice, self.cpu = time.monotonic(), _CPU_TIME()

    def _pace(self):
        self._guard()
        now = time.monotonic()
        if len(self.changes) >= 32 or now - self.slice > .04:
            self._flush()
        if self.visited % 128 == 0 or now - self.slice > .04:
            self._yield_worker()
        if now >= self.next_disk_check:
            self.next_disk_check = now + 5
            try:
                free = shutil.disk_usage(self.session.store.root).free
            except OSError:
                raise ResourceError("io") from None
            if free < 256 << 20:
                raise ResourceError("io")
        if (self.visited >= _MAX_ENTRIES or self.files >= _MAX_FILES or
                now - self.started > _MAX_SECONDS):
            self.limited = True
            return False
        return True

    def _file(self, root, folder, path, info):
        regular(info)
        self.files += 1
        file = entry(path, info)
        old = self.db.execute("SELECT id,version,ext FROM documents WHERE path=?", (str(path),)).fetchone()
        if (old and old["version"] == file["version"]
                and (not self.config["content"] or self.session.store.current_extraction(self.db, old))):
            self.stale.discard(old["id"])
            return
        category, ext = classify(path)
        text, description, tags = "", "", ()
        if self.config["content"] and info.st_size and not getattr(info, "st_file_attributes", 0) & 0x2000:
            from ._index_extract import extract, supported
            if supported(category, ext):
                self._guard()
                with folder.file(path.name) as fd:
                    verify(snapshot(fd), file["version"])
                    text, description, tags = extract(fd, info.st_size, category, ext, self.session.desktop)
                    verify(snapshot(fd), file["version"])
                    verify(folder.stat(path.name), file["version"])
                    folder.check()
        body = normalize(text)
        if old:
            self.stale.discard(old["id"])
            self.replaced.append(old["id"])
        self.changes.append((str(root), str(path), file["version"], file["mtime"], file["created"],
                             category, ext, normalize(path.name), body, text if text != body else "",
                             normalize(description), " " + " ".join(sorted(tags)) + " "))

    def _defer(self, folders):
        # Running out of time or directory entries is not evidence that
        # everything beyond this point disappeared. Keep only rows in the
        # unvisited branches, within the same hard file cap. Every result
        # still passes _pinned, including during a partial refresh.
        if not folders or not self.stale or self.files >= _MAX_FILES:
            return
        count = self.db.execute("SELECT count(*) FROM documents").fetchone()[0]
        room = _MAX_FILES - (count - len(self.stale))
        for key, raw in self.db.execute("SELECT id,path FROM documents"):
            if room <= 0:
                break
            if time.monotonic() - self.slice > .04:
                self._yield_worker()
            if key in self.stale and not folders.isdisjoint(Path(raw).parents):
                self.stale.remove(key)
                room -= 1

    def _walk(self, pending):
        while pending:
            self._guard()
            root, path, ident, depth = pending.popleft()
            try:
                # A queued subdirectory can outlive the root's original
                # handle. Recheck that grant before opening the branch.
                base = _approved(root, self.config["roots"][str(root)], root) if depth else nullcontext()
                with base, _approved(path, ident, root) as folder, folder.scan() as scan:
                    for child in scan:
                        if not self._pace():
                            return {path, *(item[1] for item in pending)}
                        self.visited += 1
                        try:
                            _safe_name(child.name)
                            target = self.session.access.child(path, child.name)
                            require(len(str(target)) <= _MAX_PATH and target not in self.remote)
                            info = folder.stat(child.name)
                            _usable(info)
                            require(folder.info.st_dev == info.st_dev, "denied")
                            if kind(info) == "dir":
                                if depth >= _MAX_DEPTH or self.directories >= _MAX_DIRS:
                                    self.limited = True
                                    self.skipped += 1
                                    continue
                                self.directories += 1
                                pending.append((root, target, identity(info), depth + 1))
                            else:
                                self._file(root, folder, target, info)
                        except (OSError, ValueError, ResourceError):
                            self._guard()
                            self.skipped += 1
            except (OSError, ValueError, ResourceError) as exc:
                if isinstance(exc, ResourceError) and exc.code == "io":
                    raise
                self._guard()
                self.skipped += 1

    def run(self):
        # Visit every selected top-level folder before descending into the
        # first deep tree. A newly added root needn't wait for all its peers.
        pending = deque()
        for raw, expected in self.config["roots"].items():
            self._guard()
            try:
                path = _root(self.session.access, raw, self.remote)
            except (OSError, ValueError, ResourceError):
                self.skipped += 1
                continue
            pending.append((path, path, expected, 0))
        deferred = self._walk(pending)
        self._flush()
        self._defer(deferred)
        while self.stale:
            self.replaced = [self.stale.pop() for _ in range(min(len(self.stale), 64))]
            self._flush()
            if time.monotonic() - self.slice > .04:
                self._yield_worker()
        if self.config["content"] and self.config["ocrEnabled"]:
            from ._index_read import read_images
            read_images(self)
        self.session.store.finish(self.db, self.revision, time.time(), self.skipped, self.limited, self._write_guard)


class _Session:
    def __init__(self, store, role):
        self.store = store
        self.desktop = role != "server"
        self.access = Access(store.root.parent)
        self.stop = threading.Event()
        self.changed = threading.Event()
        self.changed.set()
        self.lock = threading.Lock()
        self.rescan = False
        self.ocr_cursor = (None, 0)
        self.running, self.error = False, ""
        self.searches = threading.BoundedSemaphore(2)

    def check(self):
        require(not self.stop.is_set(), "denied")

    def guard(self):
        self.check()
        authorize()

    def scan(self, force=False):
        with self.lock:
            if force or not self.running:
                self.rescan = False
                self.changed.set()
            else:
                # Coalesce manual requests without interrupting a long scan.
                # Files already visited may have changed in the meantime.
                self.rescan = True

    def run(self):
        while not self.stop.is_set():
            with self.lock:
                self.changed.clear()
                self.running, self.error = True, ""
            try:
                with self.store.connect() as db:
                    config = self.store.state(db)
                    if config["roots"]:
                        _Scan(self, db, config).run()
            except ResourceError as exc:
                self.error = exc.code
            except Exception:
                # Keep private file names and bad document data out of logs.
                self.error = "io"
            finally:
                with self.lock:
                    if self.rescan:
                        self.changed.set()
                        self.rescan = False
                    self.running = False
            if not self.stop.is_set():
                self.changed.wait(_REFRESH)

    def status(self, db, can_configure):
        from ._index_read import available

        # Sample worker activity before reading the committed state. A scan
        # finishing between these reads may cost one extra poll, never a
        # false idle result paired with an earlier timestamp or count.
        with self.lock:
            running, error = self.running or self.changed.is_set(), self.error
        state = self.store.state(db)
        state.update(roots=list(state["roots"]), count=db.execute("SELECT count(*) FROM documents").fetchone()[0],
                     running=running, can_configure=can_configure, error=error,
                     ocrAvailable=available())
        return state

    def configure(self, db, data):
        require(data.keys() - {"ocrEnabled"} == {"revision", "roots", "content"} and type(data["roots"]) is list
                and len(data["roots"]) <= 16 and type(data["content"]) is bool)
        ocr = data.get("ocrEnabled", False)
        require(type(ocr) is bool and (not ocr or data["content"]))
        revision = number(data["revision"])
        roots, remote = {}, _remote_mounts()
        for raw in data["roots"]:
            path = _root(self.access, raw, remote)
            for other in roots:
                require(not contains(path, Path(other)) and not contains(Path(other), path))
            with directory(path) as folder:
                _usable(folder.info)
                if hasattr(os, "ST_LOCAL"):
                    require(os.fstatvfs(folder.fd).f_flag & os.ST_LOCAL, "denied")
                require(folder.id not in roots.values())
                roots[str(path)] = folder.id
        if ocr:
            from ._index_read import available
            if not available():
                old = self.store.state(db)
                require(old["ocrEnabled"] and roots.items() <= old["roots"].items(), "unsupported")
        self.store.configure(db, revision, roots, data["content"], self.guard, ocr=ocr)
        self.scan(force=True)

    @contextmanager
    def _pinned(self, row, roots, remote, *, recheck=False):
        expected = roots.get(row["root"])
        require(expected, "denied")
        root = _root(self.access, row["root"], remote)
        path = self.access.path(row["path"])
        require(contains(root, path) and remote.isdisjoint(path.parents), "denied")
        for name in path.parts[len(root.parts):]:
            _safe_name(name)
        # Never return even a snippet after an ACL, location or version change.
        with _approved(root, expected, root) as base, directory(path.parent) as folder:
            _visible(folder, root)
            info = verify(folder.stat(path.name), row["version"])
            _usable(info)
            regular(info)
            require(info.st_dev == base.info.st_dev, "denied")
            with folder.file(path.name) as fd:
                verify(snapshot(fd), row["version"])
                yield fd, path, info
                if recheck:
                    verify(snapshot(fd), row["version"])
                    verify(folder.stat(path.name), row["version"])
                    _visible(folder, root)
                folder.check()
                base.check()

    def _current(self, row, roots, remote):
        with self._pinned(row, roots, remote) as (_, path, info):
            return entry(path, info)

    def search(self, db, values):
        query = Query(values)
        config = self.store.state(db)
        revision, roots, remote = config["revision"], config["roots"], _remote_mounts()
        before = None
        if query.cursor:
            try:
                previous, stamp, key = json.loads(query.cursor)
                require(type(stamp) in (float, int) and -1e15 < stamp < 1e15)
                before = stamp, number(key, 1)
                require(number(previous) == revision, "changed")
            except (ValueError, TypeError):
                raise ResourceError("invalid") from None
        items, more, budget = [], False, protocol.MAX_JSON - 4096
        deadline = time.monotonic() + 8
        db.set_progress_handler(lambda: self.stop.is_set() or time.monotonic() > deadline, 5000)
        for _ in range(8):
            self.guard()
            statement, args = query.select(self.store.fts, before, ocr=config["ocrEnabled"])
            rows = db.execute(statement, args).fetchall()
            for row in rows:
                if len(items) == query.limit or time.monotonic() >= deadline:
                    more = True
                    break
                self.guard()
                try:
                    if config["content"]:
                        require(self.store.current_extraction(db, row), "changed")
                    item = self._current(row, roots, remote)
                except (OSError, ValueError, ResourceError):
                    before = row["mtime"], row["id"]
                    continue
                item.update(query.describe(row))
                size = len(json.dumps(item)) + 2
                if size > budget:
                    more = True
                    break
                budget -= size
                items.append(item)
                before = row["mtime"], row["id"]
            if more or len(rows) < args[-1]:
                break
        else:
            more = True
        db.set_progress_handler(None, 0)
        self.store.check(db, revision)
        return dict(items=items, next=json.dumps([revision, *before]) if more and before else "")


class Service:
    """The host owns the permission lifecycle. Only the owner sets scope."""
    def __init__(self, root: Path, role: str):
        self.role, self.store = role, Store(root)
        self._lock = threading.Lock()
        self._session = None
        self._closed = False

    def set_enabled(self, enabled):
        with self._lock:
            if enabled and not self._closed and self._session is None:
                self._session = _Session(self.store, self.role)
                threading.Thread(target=self._session.run, daemon=True, name="jarvis-index").start()
            elif not enabled and self._session is not None:
                self._session.stop.set()
                self._session.changed.set()
                self._session = None

    def close(self):
        with self._lock:
            self._closed = True
        self.set_enabled(False)

    def dispatch(self, source, action, params, data=b""):
        require(source in protocol.ROLES, "denied")
        require(type(params) is dict and type(data) is bytes and not data)
        require(action in ("status", "configure", "scan", "search"), "unsupported")
        require(not params or action in ("configure", "search"))
        with self._lock:
            session = self._session
        require(session is not None, "denied")
        owner = source == self.role or self.role == "server"
        require(owner or action in ("status", "search"), "denied")
        session.guard()
        try:
            with self.store.connect() as db:
                if action == "search":
                    require(session.searches.acquire(False), "busy")
                    try:
                        result = session.search(db, params)
                    finally:
                        session.searches.release()
                else:
                    if action == "configure":
                        session.configure(db, params)
                    elif action == "scan":
                        session.scan()
                    result = session.status(db, owner)
                session.guard()
                return result, b""
        except sqlite3.Error as exc:
            raise database_error(exc) from None
        except FileNotFoundError:
            raise ResourceError("not_found") from None
        except (NotADirectoryError, PermissionError):
            raise ResourceError("denied") from None
        except OSError:
            raise ResourceError("io") from None
        except (ValueError, OverflowError):
            raise ResourceError("invalid") from None
