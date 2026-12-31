"""Device-bound model settings, separate from conversations and project snapshots."""
from contextlib import closing, contextmanager
import json
import os
import sqlite3
import time

from ...resources import files_paths as fs
from ..conversations.store import ChangeConflict
from ..values import require, validate_request_id
from . import _profile


_NAME = "credentials.models.sqlite3"
_STORAGE = "无法访问模型私有配置，请检查服务器存储权限"
_DUPLICATE = "已接收或取消过这次提问，请检查结果后再决定是否重新发送"
_CONFLICT = "模型配置已更新，请刷新后重试"


@contextmanager
def database(root):
    # Keep both the DB and SQLite sidecars under a private, link-free directory
    # excluded by workspace, resource and archive access policies.
    try:
        with fs.directory(root / ".secrets", create=True) as folder:
            if os.name != "nt":
                fs.require(folder.info.st_uid == os.geteuid()
                           and not folder.info.st_mode & 0o077, "denied")
            for suffix in ("", "-journal", "-shm", "-wal"):
                entry = folder.maybe(_NAME + suffix)
                if entry is not None:
                    fs.regular(entry)
                elif not suffix:
                    with folder.file(_NAME, "create"):
                        pass
                    entry = folder.stat(_NAME)
                if os.name != "nt" and entry is not None:
                    fs.require(entry.st_uid == os.geteuid() and not entry.st_mode & 0o077, "denied")
            folder.check()
            with closing(sqlite3.connect(str(folder.path / _NAME), timeout=1)) as db, db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA secure_delete=ON")
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE IF NOT EXISTS models(
                    device TEXT PRIMARY KEY, owner TEXT NOT NULL, revision INTEGER NOT NULL,
                    profiles TEXT NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS receipts(
                    owner TEXT NOT NULL, request_id TEXT NOT NULL, created REAL NOT NULL,
                    PRIMARY KEY(owner, request_id))""")
                yield db
                folder.check()
    except (fs.ResourceError, sqlite3.Error):
        raise ValueError(_STORAGE) from None


def load(db, device, owner):
    # If a role has been re-enrolled, retire its old configuration rather
    # than allowing the new certificate to inherit keys or opt-ins.
    db.execute("DELETE FROM models WHERE device=? AND owner<>?", (device, owner))
    stored = db.execute("SELECT revision,profiles FROM models WHERE device=? AND owner=?",
                        (device, owner)).fetchone()
    if stored is None:
        return 0, {}
    try:
        require(type(stored[0]) is int and 0 < stored[0] < 2**53 and len(stored[1]) <= 192 << 10)
        return stored[0], _profile.restore(json.loads(stored[1]))
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError(_STORAGE) from None


def check_revision(req, revision):
    require(type(req.get("revision")) is int and 0 <= req["revision"] < 2**53)
    if req["revision"] != revision:
        raise ChangeConflict(_CONFLICT)


def reply(revision, rows):
    return dict(revision=revision, models=_profile.catalog(rows))


def save(db, device, owner, req, revision, rows):
    key = _profile.update(req, rows)
    revision += 1
    db.execute("INSERT OR REPLACE INTO models VALUES(?,?,?,?)",
               (device, owner, revision, json.dumps(list(rows.values()), ensure_ascii=False)))
    result = reply(revision, rows)
    if req["action"] == "save":
        result["id"] = key
    return result


def reserve(db, owner, request_id, *, cancel=False):
    """A committed receipt precedes every POST. Never store a prompt or response."""
    validate_request_id(request_id)
    now = time.time()
    db.execute("DELETE FROM receipts WHERE created<?", (now - 86400,))
    inserted = db.execute("INSERT OR IGNORE INTO receipts VALUES(?,?,?)",
                          (owner, request_id, now)).rowcount
    if not inserted and not cancel:
        raise ChangeConflict(_DUPLICATE)
    if inserted:
        count, = db.execute("SELECT count(*) FROM receipts WHERE owner=?", (owner,)).fetchone()
        require(count <= 8192, "模型请求较多，请稍后再试")
    return bool(inserted)
