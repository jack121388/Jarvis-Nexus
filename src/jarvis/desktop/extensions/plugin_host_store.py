"""A private, transactional registry per desktop enrollment. No execution history."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys

from . import manifest as spec

_STORAGE = "无法访问插件设置，请检查本机配置目录。"
_MAX_ITEMS = 80


def _private(path, *, folder=False):
    info = path.lstat()
    spec.require((stat.S_ISDIR(info.st_mode) if folder else stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                 and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                 and (os.name == "nt" or info.st_uid == os.getuid() and not info.st_mode & 0o077), _STORAGE)


@dataclass(frozen=True)
class Record:
    id: str
    version: str
    fingerprint: str
    manifest: str = ""
    enabled: bool = False
    grants: tuple = ()
    revision: str = ""
    invalid: bool = False

    @classmethod
    def load(cls, row):
        uid, version, digest, raw, enabled, grants, revision = row
        spec.require(isinstance(uid, str) and re.fullmatch(r"(?:local\.)?[a-z][a-z0-9_-]{0,39}", uid)
                     and isinstance(revision, str) and re.fullmatch("[0-9a-f]{32}", revision), _STORAGE)
        try:
            spec.version(version)
            spec.require(isinstance(raw, str) and uid.startswith("local.") == bool(raw)
                         and enabled in (0, 1) and isinstance(digest, str)
                         and re.fullmatch("[0-9a-f]{64}", digest), _STORAGE)
            grants = spec.decode(grants, 2048)
            spec.require(isinstance(grants, list) and all(isinstance(grant, str) for grant in grants)
                         and len(grants) == len(set(grants)), _STORAGE)
        except spec.PluginError:
            # Only a validated identity may survive. A corrupt capability list
            # must not prevent revocation or uninstall of unrelated adapters.
            return cls(uid, "", "", revision=revision, invalid=True)
        return cls(uid, version, digest, raw, bool(enabled), tuple(grants), revision)

    def changed(self, **changes):
        return replace(self, **changes)


class Store:
    def __init__(self, root, scope):
        spec.require(isinstance(scope, str) and re.fullmatch("[a-f0-9]{64}", scope), spec.DENIED)
        if root is None:
            from ..services.connection import settings_directory

            root = settings_directory()
        folder = Path(root).absolute() / "plugins"
        if sys.platform == "darwin" and folder.parts[:2] in (("/", "var"), ("/", "tmp")):
            folder = Path("/private") / folder.relative_to("/")
        self.scope = scope
        self.path = folder / (scope + ".sqlite")
        with self.open(create=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS plugins (
                scope TEXT NOT NULL, id TEXT PRIMARY KEY, version TEXT NOT NULL,
                fingerprint TEXT NOT NULL, manifest TEXT NOT NULL, enabled INTEGER NOT NULL,
                grants TEXT NOT NULL, revision TEXT NOT NULL)""")

    @contextmanager
    def open(self, *, create=False, write=False):
        try:
            path = self.path
            folder = path.parent
            spec.require(folder.resolve() == folder, _STORAGE)
            if create:
                folder.mkdir(parents=True, mode=0o700, exist_ok=True)
            _private(folder, folder=True)
            if create:
                try:
                    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
                except FileExistsError:
                    pass
            _private(path)
            for suffix in ("-journal", "-wal", "-shm"):
                try:
                    _private(path.with_name(path.name + suffix))
                except FileNotFoundError:
                    pass
            with closing(sqlite3.connect(str(path), timeout=.15)) as db, db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA secure_delete=ON")
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        except (OSError, sqlite3.Error, TypeError, ValueError, RuntimeError):
            raise spec.PluginError(_STORAGE) from None

    def records(self, db, key=None):
        sql = """SELECT id, version, fingerprint, manifest, enabled, grants, revision
                 FROM plugins WHERE scope=?"""
        if key is None:
            rows = db.execute(sql + " ORDER BY id LIMIT ?", (self.scope, _MAX_ITEMS + 1))
        else:
            rows = db.execute(sql + " AND id=?", (self.scope, key))
        items = {row[0]: Record.load(row) for row in rows}
        spec.require(len(items) <= _MAX_ITEMS, _STORAGE)
        return items

    def get(self, db, key, revision=None):
        spec.require(isinstance(key, str) and 1 <= len(key) <= 46, spec.CHANGED)
        row = self.records(db, key).get(key)
        spec.require(revision is None or revision == (row.revision if row else ""), spec.CHANGED)
        return row

    def save(self, db, row):
        spec.require(not row.invalid, _STORAGE)
        db.execute("INSERT OR REPLACE INTO plugins VALUES (?,?,?,?,?,?,?,?)",
                   (self.scope, row.id, row.version, row.fingerprint, row.manifest,
                    int(row.enabled), spec.encode(row.grants).decode(), os.urandom(16).hex()))
        spec.require(db.execute("SELECT count(*) FROM plugins").fetchone()[0] <= _MAX_ITEMS,
                     "已达到插件数量上限，请先卸载不再使用的插件。")

    def remove(self, db, key):
        db.execute("DELETE FROM plugins WHERE scope=? AND id=?", (self.scope, key))

    def current(self, record):
        with self.open() as db:
            return self.get(db, record.id) == record
