"""Restartable incoming transfers. Only the endpoint chooses staging paths."""
from __future__ import annotations

from contextlib import contextmanager, suppress
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time

from . import protocol
from .files_native import snapshot
from .files_paths import (
    CHUNK, MUTATION, authorize, digest, directory, entry, identity, number,
    regular, require, token, verify, version, write_all,
)
from .protocol import ResourceError


_LOCKS = [threading.Lock() for _ in range(128)]
_TTL = 30 * 86400
_DB = "transfers.sqlite3"


def _hex(value, size):
    require(isinstance(value, str) and len(value) == size and re.fullmatch(r"[0-9a-fA-F]+", value))
    return value.lower()


def _lock(key):
    return _LOCKS[int(key[:4], 16) % len(_LOCKS)]


def _save(db, key, record):
    db.execute("INSERT OR REPLACE INTO receipts VALUES (?, ?, ?, ?)",
               (key, json.dumps(record), int(time.time()), int(bool(record.get("installed")))))


def _load(db, key):
    row = db.execute("SELECT value FROM receipts WHERE key=?", (key,)).fetchone()
    if not row:
        return None
    record = json.loads(row[0])
    require(isinstance(record, dict), "io")
    _hex(record.get("nonce"), 32)
    return record


def _names(record):
    base = ".jarvis-xfer-" + record["nonce"]
    return base + ".part", base + ".bak"


def _same(info, expected):
    if info is None or identity(info) != expected:
        raise ResourceError("changed")
    regular(info)
    return info


def _target(folder, record):
    info = folder.maybe(record["name"])
    if not record["replace"]:
        require(info is None, "exists")
    else:
        require(info is not None, "changed")
        regular(verify(info, record.get("restored", record["replace"])))
    return info


def _checked_digest(folder, name, info, expected, *, flush=False):
    stamp = version(info)
    with folder.file(name, "append" if flush else "read") as fd:
        verify(snapshot(fd), stamp)
        if flush:
            # A failed final write can leave the full length visible even
            # though fsync failed. A resumed begin would skip that write.
            os.fsync(fd)
        actual = digest(fd)
        verify(snapshot(fd), stamp)
    verify(folder.stat(name), stamp)
    require(actual == expected, "checksum")


def _old_signature(info):
    # Renaming changes ctime on Unix. Other attributes must survive intact.
    return [identity(info), info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns]


def _restore(db, key, record, folder, *, edited=False):
    """Roll back a displaced original without replacing a competing file."""
    _, backup = _names(record)
    old = folder.maybe(backup)
    if old is None:
        return
    regular(old)
    require(_old_signature(old) == record.get("original"), "changed")
    if record.get("backup"):
        verify(old, record["backup"])
    name = record["name"]
    current = folder.maybe(name)
    if current is not None:
        if not edited and identity(current) == record["object"]:
            # Publication succeeded. Only a verified receipt may retire
            # this backup, even if the original stage name was later reused.
            return
        # Leave both versions accessible if a third party took the name.
        suffix = "-" + name[:40].rstrip(" .")
        recovered = "Recovered-" + record["nonce"] + suffix
        if folder.maybe(recovered) is not None:
            recovered = "Recovered-" + secrets.token_hex(16) + suffix
        folder.move(backup, folder, recovered, version(old))
        raise ResourceError("changed")
    restored = folder.move(backup, folder, name, version(old))
    record["restored"] = version(restored)
    record.pop("backup", None)
    _save(db, key, record)


def _cleanup_backup(folder, record):
    if not record.get("backup"):
        return
    _, backup = _names(record)
    current = folder.maybe(backup)
    if current is not None:
        require(version(current) == record["backup"], "changed")
        folder.discard(backup, record["backup"])


def _finish(db, key, record, folder, info):
    _same(info, record["object"])
    require(info.st_size == record["size"], "changed")
    folder.check(record["directory"])
    verify(_same(folder.maybe(record["name"]), record["object"]), version(info))
    record["installed"] = version(info)
    _save(db, key, record)
    # Once the receipt is durable, cleanup failures must not turn a successful
    # publish into a second write. Retry cleanup when collecting old receipts.
    with suppress(OSError, ResourceError):
        _cleanup_backup(folder, record)
    return info


def _recover(db, key, record, folder):
    """Resolve a lost ack or a crash on either side of the publish rename."""
    if record.get("installed"):
        current = _same(folder.maybe(record["name"]), record["object"])
        return verify(current, record["installed"])
    if not record.get("sha256"):
        return None
    stage, _ = _names(record)
    with MUTATION:
        current = folder.maybe(record["name"])
        if current is None or identity(current) != record["object"]:
            _restore(db, key, record, folder)
            require(folder.maybe(stage) is not None, "changed")
            return None
        _same(current, record["object"])
    try:
        _checked_digest(folder, record["name"], current, record["sha256"])
    except ResourceError as exc:
        if exc.code != "checksum":
            raise
        # The stage was verified before publication. Its content changed
        # in place afterwards. Never reset this transfer over a user's edit.
        with MUTATION:
            authorize()
            _restore(db, key, record, folder, edited=True)
        raise ResourceError("changed") from None
    with MUTATION:
        authorize()
        return _finish(db, key, record, folder, current)


class Incoming:
    def __init__(self, root, access):
        self.root = root.absolute()
        self.access = access
        self.next_collection = 0
        self.enabled = True
        self.epoch = 0

    def set_enabled(self, enabled):
        self.epoch += 1
        self.enabled = bool(enabled)
        if self.enabled:
            threading.Thread(target=self._repair, args=(self.epoch,),
                             name="Jarvis file recovery", daemon=True).start()

    def close(self):
        self.set_enabled(False)

    def _repair(self, epoch):
        """Restore an interrupted displacement. Never publish on startup."""
        try:
            if not (self.root / _DB).exists():
                return
            with self._database() as db:
                cursor = ""
                while self.epoch == epoch:
                    rows = db.execute("SELECT key FROM receipts WHERE complete=0 AND key>? "
                                      "ORDER BY key LIMIT 64", (cursor,)).fetchall()
                    if not rows:
                        return
                    for (cursor,) in rows:
                        if self.epoch != epoch:
                            return
                        with _lock(cursor):
                            try:
                                rec = _load(db, cursor)
                                if not rec or rec.get("installed") or not rec.get("original"):
                                    continue
                                parent = self.access.path(rec["parent"])
                                self.access.child(parent, rec["name"])
                                with MUTATION, directory(parent) as folder:
                                    folder.check(rec["directory"])
                                    if self.epoch == epoch:
                                        _restore(db, cursor, rec, folder)
                            except (ResourceError, OSError, KeyError, ValueError):
                                # An unplugged disk can be recovered on resume.
                                continue
        except (OSError, ResourceError, ValueError, sqlite3.Error):
            return

    @contextmanager
    def _database(self):
        # The registry is private to this device. Never derive a disk path
        # from a transfer id, source name, credential or other wire value.
        with directory(self.root, create=True) as private:
            if os.name != "nt":
                require(private.info.st_uid == os.geteuid() and not private.info.st_mode & 0o022, "denied")
            if private.maybe(_DB) is None:
                with suppress(FileExistsError):
                    with private.file(_DB, "create"):
                        pass
                    private.sync()
            for suffix in ("", "-journal", "-wal", "-shm"):
                info = private.maybe(_DB + suffix)
                if info is not None:
                    regular(info)
            db = sqlite3.connect(str(self.root / _DB), timeout=10, isolation_level=None)
            try:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("CREATE TABLE IF NOT EXISTS receipts ("
                           "key TEXT PRIMARY KEY, value TEXT, touched INTEGER, complete INTEGER)")
                db.execute("CREATE INDEX IF NOT EXISTS recent ON receipts (touched)")
                db.execute("CREATE INDEX IF NOT EXISTS pending ON receipts (complete,key)")
                yield db
            finally:
                db.close()

    def dispatch(self, source, action, params, data):
        transfer = _hex(params.get("transfer"), 32)
        key = hashlib.sha256(
            f"{source}\0{protocol.registration(source)}\0{transfer}".encode()).hexdigest()
        try:
            with _lock(key), self._database() as db:
                require(self.enabled, "offline")
                authorize()
                if action == "begin" and time.monotonic() >= self.next_collection:
                    self.next_collection = time.monotonic() + 3600
                    self._collect(db)
                record = _load(db, key)
                if action == "begin":
                    return self._begin(db, key, record, params)
                if action == "abort" and record is None:
                    return {"ok": True}
                require(record is not None, "not_found")
                parent = self.access.path(record["parent"])
                path = self.access.child(parent, record["name"])
                with directory(parent) as folder:
                    folder.check(record["directory"])
                    if action == "write":
                        return self._write(db, key, record, folder, params, data)
                    if action == "abort":
                        self._abort(db, key, record, folder)
                        return {"ok": True}
                    sha = _hex(params.get("sha256"), 64)
                    info = self._commit(db, key, record, folder, sha)
                    return entry(path, info)
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorcode", None)
            # Python 3.9 and 3.10 expose neither the result code nor SQLITE_FULL.
            full = (str(exc) == "database or disk is full" if code is None
                    else (code & 0xff) == sqlite3.SQLITE_FULL)
            raise ResourceError("no_space" if full else "io") from None
        except (KeyError, json.JSONDecodeError):
            raise ResourceError("io") from None

    def _begin(self, db, key, previous, params):
        parent = self.access.path(params.get("parent"))
        name = self.access.child(parent, params.get("name")).name
        size = number(params.get("size"))
        replace = params.get("replace", "")
        if replace != "":
            token(replace)
        with directory(parent) as folder:
            folder.check(params.get("parentIdentity"))
            spec = dict(parent=str(parent), name=name, size=size, replace=replace, directory=folder.id)
            if previous is not None:
                require(all(previous.get(k) == v for k, v in spec.items()), "changed")
                if _recover(db, key, previous, folder) is not None:
                    return {"offset": size}
                _target(folder, previous)
                current = _same(folder.maybe(_names(previous)[0]), previous["object"])
                require(current.st_size <= size, "changed")
                _save(db, key, previous)
                return {"offset": current.st_size}
            with MUTATION:
                _target(folder, spec)
                spec["nonce"] = secrets.token_hex(16)
                stage, _ = _names(spec)
                authorize()
                try:
                    with folder.file(stage, "create") as fd:
                        spec["object"] = identity(snapshot(fd))
                        os.fsync(fd)
                    folder.sync()
                    db.execute("INSERT INTO receipts VALUES (?, ?, ?, 0)",
                               (key, json.dumps(spec), int(time.time())))
                except BaseException:
                    if "object" in spec:
                        with suppress(OSError, ResourceError):
                            info = _same(folder.maybe(stage), spec["object"])
                            folder.discard(stage, version(info))
                    raise
                return {"offset": 0}

    @staticmethod
    def _write(db, key, record, folder, params, data):
        require(0 < len(data) <= CHUNK and not record.get("sha256"))
        offset = number(params.get("offset"), 0, record["size"])
        end = offset + len(data)
        require(end <= record["size"])
        stage, _ = _names(record)
        with folder.file(stage, "append") as fd:
            current = _same(snapshot(fd), record["object"])
            # A lost write reply may cause an identical chunk to be repeated.
            # Never insert, skip or rewrite bytes at a caller-provided offset.
            if current.st_size == end:
                os.lseek(fd, offset, os.SEEK_SET)
                require(os.read(fd, len(data)) == data, "changed")
                os.fsync(fd)
            else:
                require(current.st_size == offset, "changed")
                authorize()
                os.lseek(fd, 0, os.SEEK_END)
                write_all(fd, data)
            require(os.fstat(fd).st_size == end, "changed")
        now = int(time.time())
        db.execute("UPDATE receipts SET touched=? WHERE key=? AND touched<?", (now, key, now - 60))
        return {"offset": end}

    def _commit(self, db, key, record, folder, sha):
        require(record.get("sha256", sha) == sha, "checksum")
        done = _recover(db, key, record, folder)
        if done is not None:
            return done
        stage, backup = _names(record)
        part = _same(folder.maybe(stage), record["object"])
        require(part.st_size == record["size"], "changed")
        _checked_digest(folder, stage, part, sha, flush=True)
        with MUTATION:
            require(self.enabled, "offline")
            authorize()
            folder.check(record["directory"])
            old = _target(folder, record)
            record["sha256"] = sha
            if old is not None:
                # Older receipts may still reference a previous rollback.
                record.pop("backup", None)
                record["original"] = _old_signature(old)
            # Persist the intended digest and identity before changing names.
            _save(db, key, record)
            try:
                if old is not None:
                    authorize()
                    displaced = folder.move(record["name"], folder, backup, version(old))
                    require(_old_signature(displaced) == record["original"], "changed")
                    record["backup"] = version(displaced)
                    _save(db, key, record)
                authorize()
                installed = folder.move(stage, folder, record["name"], version(part))
                return _finish(db, key, record, folder, installed)
            except BaseException:
                if old is not None:
                    _restore(db, key, record, folder)
                raise

    @staticmethod
    def _abort(db, key, record, folder):
        authorize()
        if record.get("installed") or _recover(db, key, record, folder) is not None:
            return
        with MUTATION:
            authorize()
            stage, _ = _names(record)
            part = folder.maybe(stage)
            if part is not None:
                _same(part, record["object"])
                folder.discard(stage, version(part))
            db.execute("DELETE FROM receipts WHERE key=?", (key,))

    def _collect(self, db):
        # Bound maintenance work per request. An unavailable destination
        # (for example, an unplugged volume) is retried on a later pass.
        cutoff = int(time.time()) - _TTL
        rows = db.execute("SELECT key FROM receipts WHERE touched<? ORDER BY touched LIMIT 64",
                          (cutoff,)).fetchall()
        for (key,) in rows:
            lock = _lock(key)
            if not lock.acquire(blocking=False):
                continue
            try:
                if not db.execute("SELECT 1 FROM receipts WHERE key=? AND touched<?",
                                  (key, cutoff)).fetchone():
                    continue
                rec = _load(db, key)
                if rec.get("installed") and not rec.get("backup"):
                    db.execute("DELETE FROM receipts WHERE key=?", (key,))
                    continue
                parent = self.access.path(rec["parent"])
                self.access.child(parent, rec["name"])
                with directory(parent) as folder:
                    folder.check(rec["directory"])
                    if rec.get("installed"):
                        _cleanup_backup(folder, rec)
                        db.execute("DELETE FROM receipts WHERE key=?", (key,))
                    else:
                        self._abort(db, key, rec, folder)
            except (OSError, ResourceError, KeyError, ValueError):
                continue
            finally:
                lock.release()
