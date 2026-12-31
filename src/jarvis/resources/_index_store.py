"""Private SQLite metadata and optional trigram postings for bounded substring search."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import sqlite3
import threading

from .files_paths import directory, regular, require
from .protocol import ResourceError


_PRESENTATIONS = ("pptx", "pptm", "ppsx", "potx")
# Generation 3 budgets active parts in slide order and deduplicates shared pictures.
_PRESENTATION_GENERATION = 3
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
CREATE TABLE IF NOT EXISTS presentation_extractions(
    id INTEGER PRIMARY KEY, generation INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS forget_presentation AFTER DELETE ON documents WHEN OLD.kind='presentation'
BEGIN
    DELETE FROM presentation_extractions WHERE id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS reset_presentation AFTER UPDATE OF version ON documents
WHEN OLD.kind='presentation' AND OLD.version<>NEW.version
BEGIN
    DELETE FROM presentation_extractions WHERE id=OLD.id;
END;
CREATE TABLE IF NOT EXISTS image_permission(revision INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS image_reads(
    id INTEGER PRIMARY KEY, name TEXT, body TEXT, original TEXT, description TEXT
);
CREATE VIEW IF NOT EXISTS searchable AS
    SELECT d.id,d.root,d.path,d.version,d.mtime,d.created,d.kind,d.ext,d.name,
           coalesce(i.body,d.body) AS body,coalesce(i.original,d.original) AS original,
           d.description,d.tags
    FROM documents d LEFT JOIN image_reads i ON i.id=d.id;
CREATE TRIGGER IF NOT EXISTS forget_image AFTER DELETE ON documents WHEN OLD.kind='image'
BEGIN
    DELETE FROM image_reads WHERE id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS revoke_images AFTER UPDATE OF revision,content,roots ON state
WHEN NOT NEW.content OR NOT EXISTS (SELECT 1 FROM image_permission WHERE revision=NEW.revision)
BEGIN
    DELETE FROM image_permission;
    DELETE FROM image_reads;
END;
"""
_TRIGRAM = """CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(
    name,body,description,content='documents',content_rowid='id',
    tokenize='trigram',detail='none',columnsize=0)"""
_IMAGE_TRIGRAM = """CREATE VIRTUAL TABLE IF NOT EXISTS image_terms USING fts5(
    name,body,description,content='image_reads',content_rowid='id',
    tokenize='trigram',detail='none',columnsize=0)"""
# FTS5's individual deletes can retain old trigrams in unmerged segments.
# Drop those segments too on the last removal, including legacy revocations.
_UNPOST_IMAGE = """CREATE TRIGGER IF NOT EXISTS unpost_image AFTER DELETE ON image_reads
BEGIN
    INSERT INTO image_terms(image_terms,rowid,name,body,description)
        VALUES('delete',OLD.id,OLD.name,OLD.body,OLD.description);
    INSERT INTO image_terms(image_terms) SELECT 'delete-all' WHERE NOT EXISTS (SELECT 1 FROM image_reads);
END"""


class Store:
    def __init__(self, root):
        self.root = root.absolute()
        self.path = self.root / "search.sqlite3"
        self._lifetime = threading.Lock()
        self.ready = self.fts = False
        self._check_presentations = False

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
                                present = db.execute("SELECT 1 FROM sqlite_master WHERE name='image_terms'").fetchone()
                                db.execute(_IMAGE_TRIGRAM)
                                db.execute(_UNPOST_IMAGE)
                                if not present:
                                    db.execute("INSERT INTO image_terms(image_terms) VALUES('rebuild')")
                            # Claim the writer lock before checking the version. Two
                            # processes opening the same store must migrate it once.
                            if not db.in_transaction:
                                db.execute("BEGIN IMMEDIATE")
                            version = db.execute("PRAGMA user_version").fetchone()[0]
                            if version == 0:
                                # These snippets predate the credential filters.
                                if self.state(db)["content"]:
                                    self._clear(db)
                                    db.execute("""UPDATE state SET revision=revision+1,
                                                  last_scan=0, skipped=0, limited=0""")
                            elif version in (1, 2, 3) and self.state(db)["content"]:
                                # Older binaries preserve user_version but can rescan
                                # during a downgrade. Their replacement rows have no
                                # generation marker, even when SQLite reuses an id.
                                # Empty versions fail both scanner and search checks.
                                changed = db.execute("""UPDATE documents SET version=''
                                    WHERE ext IN (?,?,?,?) AND version<>'' AND
                                    (? < 3 OR NOT EXISTS (
                                        SELECT 1 FROM presentation_extractions p
                                        WHERE p.id=documents.id AND p.generation>=?
                                    ))""", (*_PRESENTATIONS, version, _PRESENTATION_GENERATION))
                                if changed.rowcount:
                                    db.execute("UPDATE state SET last_scan=0")
                            if version < 3:
                                db.execute("PRAGMA user_version=3")
                            db.commit()
                            self._check_presentations = version <= 3
                            self.ready = True
                yield db

    def current_extraction(self, db, row):
        # A still-running older binary may replace a document after our
        # startup migration. Check PowerPoint content before reuse or display.
        if row["ext"] not in _PRESENTATIONS or not self._check_presentations:
            return True
        return db.execute("""SELECT 1 FROM presentation_extractions
                             WHERE id=? AND generation>=?""",
                          (row["id"], _PRESENTATION_GENERATION)).fetchone() is not None

    @staticmethod
    def state(db):
        row = dict(db.execute("""SELECT state.*,EXISTS(
            SELECT 1 FROM image_permission WHERE revision=state.revision
        ) AS ocrEnabled FROM state""").fetchone())
        row["roots"] = dict(json.loads(row["roots"]))
        row["content"], row["limited"] = bool(row["content"]), bool(row["limited"])
        row["ocrEnabled"] = row["content"] and bool(row["ocrEnabled"])
        del row["singleton"]
        return row

    @staticmethod
    def check(db, revision):
        require(db.execute("SELECT revision FROM state").fetchone()[0] == revision, "changed")

    def _clear(self, db):
        if self.fts:
            db.execute("INSERT INTO terms(terms) VALUES('delete-all')")
        db.execute("DELETE FROM documents")

    def configure(self, db, revision, roots, content, guard, *, ocr=False):
        require(type(ocr) is bool and (not ocr or content))
        with db:
            db.execute("BEGIN IMMEDIATE")
            self.check(db, revision)
            old = self.state(db)
            # A narrower grant must not leave any prior body or postings
            # available, including while the first replacement scan is running.
            if old["content"] != content or not old["roots"].items() <= roots.items():
                self._clear(db)
            # Legacy callers never grant OCR. Even a downgraded binary updating
            # state revokes the old grant via the revision trigger above.
            db.execute("DELETE FROM image_permission")
            if ocr:
                db.execute("INSERT INTO image_permission VALUES(?)", (revision + 1,))
            db.execute("""UPDATE state SET revision=revision+1, roots=?, content=?,
                          last_scan=0, skipped=0, limited=0""", (json.dumps(roots), content))
            guard()

    def image_text(self, db, revision, row, body, original, guard):
        # Never put recognized text in the ordinary body or postings. Earlier
        # releases can still read their original metadata after a downgrade.
        key = row["id"]
        with db:
            db.execute("BEGIN IMMEDIATE")
            self.check(db, revision)
            require(db.execute("SELECT 1 FROM image_permission WHERE revision=?", (revision,)).fetchone(), "denied")
            require(db.execute("SELECT 1 FROM documents WHERE id=? AND path=? AND version=? AND kind='image'",
                               (key, row["path"], row["version"])).fetchone(), "changed")
            fields = (row["name"], body, original, row["description"]) if body else (None,) * 4
            # Another worker can finish this exact version while our reader
            # is running. Keep the winning row and its postings together.
            inserted = db.execute("INSERT OR IGNORE INTO image_reads VALUES(?,?,?,?,?)", (key, *fields))
            if self.fts and inserted.rowcount:
                db.execute("INSERT INTO image_terms(rowid,name,body,description) VALUES(?,?,?,?)",
                           (key, fields[0], fields[1], fields[3]))
            guard()

    def write(self, db, revision, changes, stale, guard):
        with db:
            db.execute("BEGIN IMMEDIATE")
            self.check(db, revision)
            guard()
            for key in stale:
                if self.fts:
                    db.execute("""INSERT INTO terms(terms,rowid,name,body,description)
                                  SELECT 'delete',id,name,body,description FROM documents WHERE id=?""", (key,))
                db.execute("DELETE FROM documents WHERE id=?", (key,))
            for row in changes:
                key = db.execute("INSERT INTO documents VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?)", row).lastrowid
                if row[6] in _PRESENTATIONS:
                    db.execute("""INSERT INTO presentation_extractions(id,generation)
                                  SELECT ?,? FROM state WHERE content""", (key, _PRESENTATION_GENERATION))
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
