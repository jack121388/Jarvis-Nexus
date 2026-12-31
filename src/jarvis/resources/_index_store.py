"""Private SQLite metadata and optional trigram postings for bounded substring search."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import sqlite3
import threading

from .files_paths import directory, regular, require
from .protocol import ResourceError


_SCHEMA = """
CREATE TABLE IF NOT EXISTS state(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    revision INTEGER NOT NULL, roots TEXT NOT NULL, content INTEGER NOT NULL,
    last_scan REAL NOT NULL, skipped INTEGER NOT NULL, limited INTEGER NOT NULL
);
INSERT OR IGNORE INTO state VALUES(1,0,'[]',0,0,0,0);
CREATE TABLE IF NOT EXISTS documents(
    id INTEGER PRIMARY KEY, root TEXT NOT NULL, path TEXT UNIQUE NOT NULL,
    version TEXT NOT NULL, mtime REAL NOT NULL, created REAL, kind TEXT NOT NULL, ext TEXT NOT NULL,
    name TEXT NOT NULL, body TEXT NOT NULL, original TEXT NOT NULL, description TEXT NOT NULL, tags TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS modified ON documents(mtime DESC, id DESC);
CREATE INDEX IF NOT EXISTS created ON documents(created);
CREATE INDEX IF NOT EXISTS by_kind ON documents(kind,mtime DESC,id DESC);
CREATE INDEX IF NOT EXISTS by_ext ON documents(ext,mtime DESC,id DESC);
"""
_TRIGRAM = """CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(
    name,body,description,content='documents',content_rowid='id',
    tokenize='trigram',detail='none',columnsize=0)"""


class Store:
    def __init__(self, root):
        self.root = root.absolute()
        self.path = self.root / "search.sqlite3"
        self._lifetime = threading.Lock()
        self.ready = self.fts = False

    @contextmanager
    def _database(self, folder):
        # SQLite removes the WAL and shared-memory files on last close.
        # On Windows an overlapping lstat can observe zero links or access
        # denied during deletion. Keep the safety checks and serialize only
        # connection lifetime transitions, never queries or scan work.
        with self._lifetime:
            for suffix in ("", "-wal", "-shm", "-journal"):
                info = folder.maybe(self.path.name + suffix)
                if info is not None:
                    regular(info)
            db = sqlite3.connect(str(self.path), timeout=3)
        try:
            yield db
        finally:
            with self._lifetime:
                db.close()

    @contextmanager
    def connect(self):
        # Initialization runs on a worker. Never follow a link into another
        # user's database, including SQLite's temporary companion files.
        with directory(self.root, create=True) as folder:
            if os.name == "posix":
                require(folder.info.st_uid == os.geteuid(), "denied")
                if folder.info.st_mode & 0o077:
                    os.fchmod(folder.fd, 0o700)
            with self._database(folder) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("PRAGMA secure_delete=ON")
                db.execute("PRAGMA synchronous=NORMAL")
                # Bound index size even on hosts with very large approved trees.
                db.execute("PRAGMA max_page_count=262144")
                if not self.ready:
                    with self._lifetime:
                        if not self.ready:
                            db.execute("PRAGMA journal_mode=WAL")
                            db.executescript(_SCHEMA)
                            exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='terms'").fetchone()
                            try:
                                db.execute(_TRIGRAM)
                            except sqlite3.OperationalError as exc:
                                if exists or "no such" not in str(exc).lower():
                                    raise
                                # Older system SQLite builds retain literal
                                # search and indexed type/date filters.
                            else:
                                self.fts = True
                                if not exists:
                                    db.execute("INSERT INTO terms(terms) VALUES('rebuild')")
                            # Old snippets predate the credential and slide
                            # filters. Never serve them during the first rescan.
                            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                                if self.state(db)["content"]:
                                    self._clear(db)
                                    db.execute("""UPDATE state SET revision=revision+1,
                                                  last_scan=0, skipped=0, limited=0""")
                                db.execute("PRAGMA user_version=1")
                            db.commit()
                            self.ready = True
                yield db

    @staticmethod
    def state(db):
        row = dict(db.execute("SELECT * FROM state").fetchone())
        row["roots"] = dict(json.loads(row["roots"]))
        row["content"], row["limited"] = bool(row["content"]), bool(row["limited"])
        del row["singleton"]
        return row

    @staticmethod
    def check(db, revision):
        require(db.execute("SELECT revision FROM state").fetchone()[0] == revision, "changed")

    def _clear(self, db):
        if self.fts:
            db.execute("INSERT INTO terms(terms) VALUES('delete-all')")
        db.execute("DELETE FROM documents")

    def configure(self, db, revision, roots, content, guard):
        with db:
            db.execute("BEGIN IMMEDIATE")
            self.check(db, revision)
            old = self.state(db)
            # A narrower grant must not leave any prior body or postings
            # available, including while the first replacement scan is running.
            if old["content"] != content or not old["roots"].items() <= roots.items():
                self._clear(db)
            db.execute("""UPDATE state SET revision=revision+1, roots=?, content=?,
                          last_scan=0, skipped=0, limited=0""", (json.dumps(roots), content))
            guard()

    def write(self, db, revision, changes, stale, guard):
        with db:
            db.execute("BEGIN IMMEDIATE")
            self.check(db, revision)
            for key in stale:
                if self.fts:
                    db.execute("""INSERT INTO terms(terms,rowid,name,body,description)
                                  SELECT 'delete',id,name,body,description FROM documents WHERE id=?""", (key,))
                db.execute("DELETE FROM documents WHERE id=?", (key,))
            for row in changes:
                key = db.execute("INSERT INTO documents VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?)", row).lastrowid
                if self.fts:
                    db.execute("INSERT INTO terms(rowid,name,body,description) VALUES(?,?,?,?)",
                               (key, row[7], row[8], row[10]))
            guard()

    @staticmethod
    def finish(db, revision, last_scan, skipped, limited, guard):
        with db:
            db.execute("BEGIN IMMEDIATE")
            Store.check(db, revision)
            db.execute("UPDATE state SET last_scan=?, skipped=?, limited=?", (last_scan, skipped, limited))
            guard()


def database_error(exc):
    message = str(exc).lower()
    if "locked" in message or "busy" in message or "interrupt" in message:
        return ResourceError("busy")
    return ResourceError("io")
