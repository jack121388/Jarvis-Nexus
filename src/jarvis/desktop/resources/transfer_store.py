"""Private journal for one desktop's resumable transfers. One writer at a time."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .browser_data import path_module

ACTIVE = {"queued", "running", "retrying", "pausing", "cancelling"}
WAITING = {"confirm", "conflict"}
FINISHED = {"done", "cancelled"}
_RETRY_COPY = {"busy", "offline", "timeout", "unavailable", "no_space", "io", "checksum"}


def batch_action(job):
    """One permitted selection action for a checked queue snapshot."""
    if job["status"] in ("queued", "running", "retrying"):
        return "pause"
    # A decision, an outstanding mutation or a potentially destructive
    # recovery needs its own review. Never broaden a batch into consent.
    if job["intent"] or job["prompt"] or job.get("unconfirmed") or job["error"] in ("uncertain", "storage"):
        return ""
    if job["status"] == "paused" and not (job["move"] and job["error"]):
        return "resume"
    if job["status"] == "failed" and not job["move"] and job["error"] in _RETRY_COPY:
        return "retry"
    return ""


@dataclass
class Job:
    id: str
    source: str
    paths: list
    target: str
    directory: str
    move: bool
    policy: str
    name: str
    versions: dict
    pins: dict
    status: str = "queued"
    phase: str = "scan"
    current: str = ""
    output: str = ""
    error: str = ""
    parent_id: str = ""
    prompt: dict = field(default_factory=dict)
    choice: str = ""
    policies: dict = field(default_factory=dict)
    intent: str = ""
    transfer: str = ""
    count: int = 0
    position: int = 0
    size: int = 0
    copied: int = 0
    offset: int = 0
    skipped: int = 0
    skipped_size: int = 0
    attempts: int = 0
    verified: int = 0
    moved: int = 0
    results: list = field(default_factory=list)

    def snapshot(self):
        # The Qt thread only receives immutable values or detached display data.
        data = vars(self).copy()
        for key in ("pins", "versions", "transfer", "policies", "results"):
            data.pop(key)
        data["paths"] = tuple(self.paths)
        data["prompt"] = self.prompt.copy()
        data["target_id"] = self.pins.get(self.target, "")
        data["source_id"] = self.pins.get(self.source, "")
        data["cleanup"] = self.status == "cancelled" and bool(self.transfer)
        return data


@dataclass
class Entry:
    number: int
    parent: int
    path: str
    kind: str
    version: str
    size: int
    mtime: float
    identity: str = ""
    destination: str = ""
    state: str = ""
    replace: str = ""
    installed: str = ""
    digest: str = ""
    keep: bool = False
    children: int = 0


def key(role, path):
    value = path_module(path).normpath(path)
    if role in ("windows", "mac"):
        return unicodedata.normalize("NFC", value).casefold()
    return value


def _alias(path):
    # Match both upper- and lower-case filesystem conventions. A match is
    # only a candidate: the engine checks the live object at the old path.
    return unicodedata.normalize("NFC", path_module(path).normpath(path).upper().casefold())


def _claims(job, entries):
    for entry in entries:
        if job.source == job.target:
            stamp = entry.identity if entry.kind == "dir" else entry.version
            yield job.id, entry.path, _alias(entry.path), stamp
        if entry.number < job.position and entry.destination:
            yield job.id, entry.destination, _alias(entry.destination), entry.installed


def _private(path, *, folder=False):
    info = path.lstat()
    if ((stat.S_ISDIR(info.st_mode) if folder else stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and (not hasattr(os, "getuid") or (info.st_uid == os.getuid() and not info.st_mode & 0o077))):
        return
    raise OSError("unsafe transfer store")


def _json(record):
    return json.dumps(vars(record), ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class Store:
    """Keep the potentially large tree on disk, with atomic job/entry checkpoints."""

    def __init__(self, root, *, shared=False):
        folder = Path(root) / "transfers"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private(folder, folder=True)
        path = folder / "queue.sqlite"
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        except FileExistsError:
            pass
        _private(path)
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                _private(Path(str(path) + suffix))
            except FileNotFoundError:
                pass
        # In shared mode Worker holds its lock through every SQLite call,
        # including transaction boundaries, cursor iteration and shutdown.
        if shared and not sqlite3.threadsafety:
            raise OSError("SQLite does not support threaded access")
        self.db = sqlite3.connect(path, timeout=1, check_same_thread=not shared)
        self._indexed = set()
        try:
            # An exclusive connection prevents a second window from executing
            # the same intent. WAL still makes recovery cheap after a crash.
            self.db.executescript("""
                PRAGMA trusted_schema=OFF;
                PRAGMA locking_mode=EXCLUSIVE;
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=FULL;
                PRAGMA secure_delete=ON;
                CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS entries (
                    job TEXT NOT NULL, n INTEGER NOT NULL, src TEXT NOT NULL, dst TEXT, data TEXT NOT NULL,
                    PRIMARY KEY (job,n), UNIQUE (job,src), UNIQUE (job,dst)
                );
                CREATE TABLE IF NOT EXISTS observed (
                    job TEXT NOT NULL, src TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (job,src)
                );
                CREATE TEMP TABLE claimed (
                    job TEXT NOT NULL, path TEXT NOT NULL, alias TEXT NOT NULL,
                    stamp TEXT NOT NULL, PRIMARY KEY (job,path)
                ) WITHOUT ROWID;
                CREATE INDEX temp.claimed_stamp ON claimed(job,stamp);
                CREATE INDEX temp.claimed_alias ON claimed(job,alias);
            """)
        except BaseException:
            self.db.close()
            raise

    def load(self):
        return [Job(**json.loads(row[0])) for row in self.db.execute("SELECT data FROM jobs ORDER BY rowid")]

    def save(self, job, *entries):
        with self.db:
            for entry in entries:
                self.db.execute(
                    "UPDATE entries SET dst=?, data=? WHERE job=? AND n=?",
                    (key(job.target, entry.destination) if entry.destination else None,
                     _json(entry), job.id, entry.number))
            if job.status in FINISHED:
                self._release(job)
                self.db.execute("DELETE FROM entries WHERE job=?", (job.id,))
                self.db.execute("DELETE FROM observed WHERE job=?", (job.id,))
            elif entries and job.id in self._indexed and job.phase == "copy":
                self.db.executemany("INSERT OR IGNORE INTO claimed VALUES (?,?,?,?)", _claims(job, entries))
            self.db.execute(
                "INSERT INTO jobs VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (job.id, _json(job)))

    def restart_scan(self, job):
        # Keep the first version seen for each path through any number of
        # interrupted directory scans. Listing order may differ after reconnect.
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO observed SELECT job,src,data FROM entries WHERE job=?",
                            (job.id,))
            self.db.execute("DELETE FROM entries WHERE job=?", (job.id,))

    def observations(self, job):
        rows = self.db.execute("""
            SELECT prev.data, cur.data FROM observed prev
            LEFT JOIN entries cur ON prev.job=cur.job AND prev.src=cur.src
            WHERE prev.job=?
        """, (job.id,))
        for old, new in rows:
            yield Entry(**json.loads(old)), Entry(**json.loads(new)) if new else None

    def finish_scan(self, job):
        # The complete replacement tree is already durable.
        with self.db:
            self.db.execute("DELETE FROM observed WHERE job=?", (job.id,))

    def append(self, job, entries):
        with self.db:
            self.db.executemany(
                "INSERT INTO entries (job,n,src,data) VALUES (?,?,?,?)",
                ((job.id, e.number, key(job.source, e.path), _json(e)) for e in entries))

    def get(self, job, index):
        row = self.db.execute("SELECT data FROM entries WHERE job=? AND n=?", (job.id, index)).fetchone()
        if not row:
            raise ValueError("missing transfer entry")
        return Entry(**json.loads(row[0]))

    def source(self, job, path):
        row = self.db.execute("SELECT data FROM entries WHERE job=? AND src=?",
                              (job.id, key(job.source, path))).fetchone()
        return Entry(**json.loads(row[0])) if row else None

    def destination(self, job, path):
        row = self.db.execute("SELECT data FROM entries WHERE job=? AND dst=?",
                              (job.id, key(job.target, path))).fetchone()
        return Entry(**json.loads(row[0])) if row else None

    def reserved(self, job, path):
        path = key(job.target, path)
        if self.db.execute("SELECT 1 FROM entries WHERE job=? AND dst=?", (job.id, path)).fetchone():
            return True
        return job.source == job.target and self.db.execute(
            "SELECT 1 FROM entries WHERE job=? AND src=?", (job.id, path)).fetchone() is not None

    def claimed(self, job, stamp, checkpoint):
        # A server may mount both case-sensitive and case-insensitive volumes.
        # Detect an alias by the actual object, without folding distinct names
        # on a case-sensitive disk. Build the index only for jobs with collisions.
        if job.id not in self._indexed:
            limit = job.count if job.source == job.target else job.position
            for start in range(0, limit, 256):
                checkpoint(job)
                rows = self.db.execute(
                    "SELECT data FROM entries WHERE job=? AND n>=? AND n<?",
                    (job.id, start, min(start + 256, limit))).fetchall()
                entries = (Entry(**json.loads(row[0])) for row in rows)
                with self.db:
                    self.db.executemany("INSERT OR IGNORE INTO claimed VALUES (?,?,?,?)", _claims(job, entries))
            self._indexed.add(job.id)
        return self.db.execute("SELECT 1 FROM claimed WHERE job=? AND stamp=?",
                               (job.id, stamp)).fetchone() is not None

    def aliases(self, job, path):
        # Materialize before any RPC releases the shared journal lock.
        return self.db.execute("SELECT path FROM claimed WHERE job=? AND alias=?",
                               (job.id, _alias(path))).fetchall()

    def _release(self, job):
        self._indexed.discard(job.id)
        self.db.execute("DELETE FROM claimed WHERE job=?", (job.id,))

    def forget(self, job):
        with self.db:
            self._release(job)
            self.db.execute("DELETE FROM observed WHERE job=?", (job.id,))
            self.db.execute("DELETE FROM entries WHERE job=?", (job.id,))
            self.db.execute("DELETE FROM jobs WHERE id=?", (job.id,))

    def close(self):
        self.db.close()
