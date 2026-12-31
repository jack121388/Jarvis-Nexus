"""Private storage separate from conversations. Prune actual database pages."""
from __future__ import annotations

from contextlib import closing, contextmanager
import os
import sqlite3
import time

from ...resources import files_paths as fs
from ..values import uid


_SCHEMA = """
CREATE TABLE IF NOT EXISTS policy (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    days INTEGER NOT NULL, mib INTEGER NOT NULL, revision TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS records (
    id TEXT PRIMARY KEY, project TEXT NOT NULL, root_id TEXT NOT NULL,
    created REAL NOT NULL, state TEXT NOT NULL, version TEXT NOT NULL, limited INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS entries (
    task TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
    id TEXT NOT NULL, path TEXT NOT NULL, before BLOB, after BLOB,
    old_mode INTEGER NOT NULL, new_mode INTEGER NOT NULL, parent TEXT NOT NULL,
    stamp TEXT NOT NULL, reported INTEGER NOT NULL, restored INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (task,id), UNIQUE(task,path));
CREATE TABLE IF NOT EXISTS pending_restore (
    task TEXT NOT NULL, id TEXT NOT NULL, nonce TEXT NOT NULL,
    original TEXT NOT NULL, original_mtime TEXT NOT NULL, staged TEXT NOT NULL,
    staged_mtime TEXT NOT NULL DEFAULT '', backup_stamp TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(task,id), FOREIGN KEY(task,id) REFERENCES entries(task,id) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS entry_counts ON entries(task,restored);
CREATE INDEX IF NOT EXISTS recent_snapshots ON records(created DESC,id DESC);
CREATE INDEX IF NOT EXISTS project_snapshots ON records(project,created DESC,id DESC);
"""


class Database:
    def __init__(self, root):
        self.root = root / "snapshots"
        self.name = "history.sqlite3"
        self.identity = None

    @contextmanager
    def open(self):
        with fs.directory(self.root, create=True) as folder:
            if os.name != "nt":
                fs.require(folder.info.st_uid == os.geteuid(), "denied")
                if folder.info.st_mode & 0o077:
                    os.fchmod(folder.fd, 0o700)
            for suffix in ("", "-journal", "-shm", "-wal"):
                info = folder.maybe(self.name + suffix)
                if info is not None:
                    fs.regular(info)
                    if os.name != "nt":
                        fs.require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, "denied")
                elif not suffix:
                    with folder.file(self.name, "create"):
                        pass
            folder.check()
            identity = (folder.id, fs.identity(folder.stat(self.name)))
            if self.identity is not None:
                fs.require(self.identity == identity, "changed")
            with closing(sqlite3.connect(str(self.root / self.name), timeout=2)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA secure_delete=ON")
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA trusted_schema=OFF")
                if self.identity is None:
                    db.execute("PRAGMA auto_vacuum=FULL")
                    db.executescript(_SCHEMA)
                    with db:
                        db.execute("INSERT OR IGNORE INTO policy VALUES(1,14,256,?)", (uid(),))
                        # A server restart loses the postimage boundary. Never
                        # infer ownership from whatever happens to be on disk.
                        db.execute("DELETE FROM entries WHERE task IN (SELECT id FROM records WHERE state='active')")
                        db.execute("UPDATE records SET state='interrupted' WHERE state='active'")
                        db.execute("UPDATE records SET state='uncertain' WHERE state='applying' "
                                   "AND NOT EXISTS (SELECT 1 FROM pending_restore WHERE task=records.id)")
                    self.identity = identity
                yield db


class Journal:
    """Keep the file identities and the receipt in the same durable database."""

    def __init__(self, db, task):
        self.db, self.task = db, task["id"]
        self.version = task["version"]
        self.tracked = self.started = self.committed = False
        self.settled = self.compensated = False

    def stage(self, items):
        with self.db as db:
            db.executemany("INSERT INTO pending_restore(task,id,nonce,original,original_mtime,staged) "
                           "VALUES(?,?,?,?,?,?)", ((self.task, item.row["id"], item.nonce,
                           item.original, item.original_mtime, item.staged) for item in items))
        self.tracked = True

    def begin(self, items):
        with self.db as db:
            fs.require(db.execute("UPDATE records SET state='applying',version=? "
                                  "WHERE id=? AND version=? AND state='ready'",
                                  (uid(), self.task, self.version)).rowcount == 1, "changed")
            db.executemany("UPDATE pending_restore SET staged_mtime=? WHERE task=? AND id=?",
                           ((item.staged_mtime, self.task, item.row["id"]) for item in items))
        self.started = True

    def commit(self, items):
        with self.db as db:
            db.executemany("UPDATE pending_restore SET backup_stamp=? WHERE task=? AND id=?",
                           ((item.saved, self.task, item.row["id"]) for item in items))
            db.executemany("UPDATE entries SET restored=1 WHERE task=? AND id=?",
                           ((self.task, item.row["id"]) for item in items))
            fs.require(db.execute("UPDATE records SET state='ready' WHERE id=? AND state='applying'",
                                  (self.task,)).rowcount == 1, "changed")
        self.committed = True

    def finish(self, stamps, uncertain):
        settle(self.db, self.task, stamps, uncertain)
        self.settled = True
        self.compensated = self.started and not self.committed and not uncertain


def settle(db, tid, stamps, uncertain=False):
    """Clear the journal only after cleanup or a conclusively failed recovery."""
    with db:
        db.executemany("UPDATE entries SET stamp=? WHERE task=? AND id=?",
                       ((stamp, tid, key) for key, stamp in stamps.items()))
        db.execute("UPDATE records SET state=? WHERE id=? AND state='applying'",
                   ("uncertain" if uncertain else "ready", tid))
        # Preserve the exact mapping of ambiguous backups for inspection
        # until this snapshot expires. They must never be retried on startup.
        db.execute("DELETE FROM pending_restore WHERE task=? AND NOT EXISTS "
                   "(SELECT 1 FROM records WHERE id=? AND state='uncertain')", (tid, tid))


def policy(db):
    row = db.execute("SELECT days,mib,revision FROM policy WHERE singleton=1").fetchone()
    return dict(row, used=space(db))


def space(db):
    return db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]


def prune(db, projects=None):
    options = policy(db)
    cutoff = time.time() - 86400 * options["days"]
    with db:
        if projects is not None:
            removed = [row for row in db.execute("SELECT DISTINCT project FROM records") if row[0] not in projects]
            db.executemany("DELETE FROM records WHERE project=?", removed)
        db.execute("DELETE FROM records WHERE created<?", (cutoff,))
    # FULL auto-vacuum releases pages only at commit. Retire complete tasks,
    # oldest first. An older in-flight capture must not evict the latest
    # completed result when a second image pushes the database over budget.
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    limit = (options["mib"] << 20) // page_size
    if (db.execute("PRAGMA page_count").fetchone()[0] > limit
            and db.execute("PRAGMA auto_vacuum").fetchone()[0] != 1):
        # Setting auto_vacuum on a populated legacy database only takes
        # effect after VACUUM. Without it the file never shrinks and a
        # page-count loop could otherwise delete every remaining snapshot.
        db.execute("PRAGMA auto_vacuum=FULL")
        db.execute("VACUUM")
        fs.require(db.execute("PRAGMA auto_vacuum").fetchone()[0] == 1, "io")
    while db.execute("PRAGMA page_count").fetchone()[0] > limit:
        victims = db.execute("SELECT id FROM records ORDER BY created,id LIMIT 256").fetchall()
        if not victims:
            break
        with db:
            for row in victims:
                db.execute("DELETE FROM records WHERE id=?", row)
                # Include the space occupied by long names and indexes. A
                # byte estimate can discard a whole additional snapshot.
                pages = db.execute("PRAGMA page_count").fetchone()[0]
                free = db.execute("PRAGMA freelist_count").fetchone()[0]
                if pages - free <= limit:
                    break


def start(db, tid, pid, root_id, created, state, files):
    with db:
        # An interrupted *unsubmitted* worker may legally reclaim its turn ID.
        # Never replace a completed or ambiguous restore record on such a retry.
        db.execute("DELETE FROM records WHERE id=? AND project=? AND state IN "
                   "('interrupted','empty','failed','busy')", (tid, pid))
        db.execute("INSERT INTO records VALUES (?,?,?,?,?,?,0)", (tid, pid, root_id, created, state, uid()))
        db.executemany("INSERT INTO entries VALUES(?,?,?,?,NULL,?,0,?,'',0,0)",
                       ((tid, uid(), name, body, mode, parent)
                        for name, (body, mode, parent, _) in files.items()))
    prune(db)


def finish(db, tid, state, entries=(), limited=False):
    with db:
        if not db.execute("UPDATE records SET state=?,version=?,limited=? WHERE id=? AND state='active'",
                          (state, uid(), limited, tid)).rowcount:
            return
        db.execute("DELETE FROM entries WHERE task=?", (tid,))
        db.executemany("INSERT INTO entries VALUES(?,?,?,?,?,?,?,?,?,?,0)",
                       ((tid, *entry) for entry in entries))
    prune(db)
