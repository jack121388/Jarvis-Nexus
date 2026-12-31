"""Bounded proofs of files installed by one reviewed sync definition."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import time


def fingerprint(*items):
    return hashlib.sha256(json.dumps(items, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


class Receipts:
    """Losing a receipt removes replacement rights. No paths are stored here."""

    def __init__(self, scope):
        self.scope = scope
        ctx = scope.ctx
        self.owner = fingerprint(ctx.workflow, ctx.generation, ctx.step["id"],
                                 scope.role, scope.params, scope.pins)
        with self._write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS workflow_sync_files (
                owner TEXT NOT NULL, item TEXT NOT NULL, parent TEXT NOT NULL,
                version TEXT NOT NULL, digest TEXT NOT NULL, touched INTEGER NOT NULL,
                PRIMARY KEY(owner,item))""")
            db.execute("CREATE INDEX IF NOT EXISTS workflow_sync_age ON workflow_sync_files(touched)")
            db.execute("DELETE FROM workflow_sync_files WHERE touched<?", (int(time.time()) - 90 * 86400,))

    @contextmanager
    def _write(self):
        store = self.scope.ctx.store
        with store.lock:
            self.scope.check()
            db = store.db
            if db.in_transaction:
                raise RuntimeError("sync_transaction")
            with store._interactive_write(reject=False), db:
                db.execute("BEGIN IMMEDIATE")
                self.scope.check()
                yield db
                self.scope.check()

    def matches(self, target, parent, version, digest):
        store = self.scope.ctx.store
        key = (self.owner, fingerprint(target), parent, version, digest)
        with store.lock:
            self.scope.check()
            row = store.db.execute("""SELECT touched FROM workflow_sync_files
                WHERE owner=? AND item=? AND parent=? AND version=? AND digest=?""", key).fetchone()
            if not row:
                return False
            # Keep an actively verified, unchanged file eligible for future updates.
            now = int(time.time())
            if row[0] < now - 86400:
                with self._write() as db:
                    db.execute("""UPDATE workflow_sync_files SET touched=?
                        WHERE owner=? AND item=? AND parent=? AND version=? AND digest=?""",
                        (now, *key))
            return True

    def record(self, target, parent, version, digest):
        with self._write() as db:
            db.execute("INSERT OR REPLACE INTO workflow_sync_files VALUES(?,?,?,?,?,?)",
                       (self.owner, fingerprint(target), parent, version, digest, int(time.time())))
            if db.execute("SELECT COUNT(*) FROM workflow_sync_files").fetchone()[0] > 65536:
                db.execute("""DELETE FROM workflow_sync_files WHERE rowid IN (
                    SELECT rowid FROM workflow_sync_files ORDER BY touched LIMIT 1024)""")
