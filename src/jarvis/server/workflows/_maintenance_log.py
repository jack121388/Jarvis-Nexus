"""SQLite records used only under Store.lock by the maintenance service."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json

from ..values import require, uid
from ._systemd import UNITS, WIZARD


SCHEMA = """
    CREATE TABLE IF NOT EXISTS maintenance_profiles(
        device TEXT PRIMARY KEY, scope TEXT NOT NULL, revision TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 0, checked REAL NOT NULL DEFAULT 0,
        due REAL NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
        states TEXT NOT NULL DEFAULT '{}',
        approval TEXT NOT NULL DEFAULT '', granted REAL NOT NULL DEFAULT 0,
        instance TEXT NOT NULL DEFAULT '');
    CREATE TABLE IF NOT EXISTS maintenance_requests(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL,
        token TEXT NOT NULL, signature TEXT NOT NULL, UNIQUE(scope, token));
    CREATE TABLE IF NOT EXISTS maintenance_events(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL,
        at REAL NOT NULL, target TEXT NOT NULL, code TEXT NOT NULL, identity TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS maintenance_commands(
        key TEXT PRIMARY KEY, scope TEXT NOT NULL, host TEXT NOT NULL,
        issued REAL NOT NULL, instance TEXT NOT NULL, verified REAL NOT NULL DEFAULT 0);
"""

BLOCKED = "维护设置或设备授权已变化，请刷新后重试"
FAULTS = ("failed", "masked", "timeout", "unavailable", "unverified", "unsupported",
          "disconnected", "offline", "denied")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("ascii")).hexdigest()[:32]


class Records:
    def __init__(self, store):
        self.store, self.db = store, store.db
        with store.lock:
            self.db.executescript(SCHEMA)

    @contextmanager
    def _write(self):
        # A restart receipt cannot depend on an enclosing transaction committing later.
        require(not self.db.in_transaction, "维护服务正忙，请稍后重试")
        with self.store._interactive_write(reject=False), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def _profile(self, device, scope):
        row = self.db.execute("SELECT * FROM maintenance_profiles WHERE device=? AND scope=?",
                              (device, scope)).fetchone()
        if not row:
            return dict(device=device, scope=scope, revision=digest((scope, "new")), enabled=0,
                        checked=0., due=0., failures=0, states="{}", approval="", granted=0., instance="")
        return dict(row)

    def _save(self, row, request=None):
        if request is not None:
            self.db.execute("INSERT INTO maintenance_requests(scope,token,signature) VALUES(?,?,?)",
                            (row["scope"], request["requestId"], digest(request)))
            self.db.execute("""DELETE FROM maintenance_requests WHERE seq <= (
                SELECT seq FROM maintenance_requests ORDER BY seq DESC LIMIT 1 OFFSET 256)""")
            row["revision"] = uid()
        self.db.execute("""INSERT OR REPLACE INTO maintenance_profiles VALUES(
            :device,:scope,:revision,:enabled,:checked,:due,:failures,:states,:approval,:granted,:instance)""",
                        row)

    def _repeated(self, row, request):
        seen = self.db.execute("SELECT signature FROM maintenance_requests WHERE scope=? AND token=?",
                               (row["scope"], request["requestId"])).fetchone()
        if seen:
            require(seen["signature"] == digest(request), "请求编号已用于其他操作")
            return True
        require(request["version"] == row["revision"], BLOCKED)
        return False

    def _event(self, row, now, code, target=WIZARD, identity=""):
        self.db.execute("INSERT INTO maintenance_events(scope,at,target,code,identity) VALUES(?,?,?,?,?)",
                        (row["scope"], now, target, code, identity))
        self.db.execute("""DELETE FROM maintenance_events WHERE at<? OR seq <= (
            SELECT seq FROM maintenance_events ORDER BY seq DESC LIMIT 1 OFFSET 256)""",
                        (now - 30 * 86400,))

    def _history(self, row, identities, now):
        entries = self.db.execute("""SELECT at,target,code,identity FROM maintenance_events
            WHERE scope=? AND at>=? ORDER BY seq DESC LIMIT 256""", (row["scope"], now - 30 * 86400))
        return [dict(at=item["at"], target=item["target"], code=item["code"]) for item in entries
                if not item["identity"] or identities.get(item["target"]) == item["identity"]][:32]

    def _record(self, row, states, links, identities, now):
        previous = json.loads(row["states"])
        current = {}
        for key, code in {**states, **links}.items():
            identity = identities.get(key, "")
            old = previous.get(key, {})
            before = old.get("code") if old.get("identity") == identity else ""
            current[key] = dict(identity=identity, code=code)
            if before != code and (before or code in FAULTS):
                self._event(row, now, code, key, identity)
        # Missing optional units and an idle one-shot service are normal.
        failure = any(state in FAULTS for state in states.values())
        attempts = min(5, row["failures"] + 1) if failure else 0
        seconds = min(900, 60 * 2 ** attempts)
        row.update(checked=now, due=now + seconds, failures=attempts, states=json.dumps(current))

    @staticmethod
    def _states(row):
        stored = json.loads(row["states"])
        return {key: stored[key]["code"] for key in UNITS if key in stored}

    def _cooldown(self, host, now):
        rows = self.db.execute("""SELECT issued FROM maintenance_commands WHERE host=? AND issued>?
                                  ORDER BY issued DESC LIMIT 3""", (host, now - 3600)).fetchall()
        if rows:
            until = max(rows[0][0] + 300, rows[2][0] + 3600 if len(rows) == 3 else 0)
            if until > now:
                return until
        return None

    def _receipt(self, key):
        return self.db.execute("SELECT * FROM maintenance_commands WHERE key=?", (key,)).fetchone()

    def _reserve(self, row, host, key, instance, now):
        self.db.execute("INSERT INTO maintenance_commands(key,scope,host,issued,instance) VALUES(?,?,?,?,?)",
                        (key, row["scope"], host, now, instance))
        # A retained workflow checkpoint also forbids automatic replay after pruning.
        self.db.execute("DELETE FROM maintenance_commands WHERE issued<?", (now - 30 * 86400,))
        self._event(row, now, "requested")
        row.update(revision=uid(), approval="", granted=0., instance="")
        self._save(row)

    def _idle(self, ctx):
        # This gate only protects a restart of the current Jarvis service.
        power = getattr(self.store.resources, "services", {}).get("power")
        if power and power.busy():
            return False
        if any(getattr(self.store, field, None) for field in
               ("running", "writing", "forking", "_compaction_writes")):
            return False
        return not (
            self.db.execute("SELECT 1 FROM task_center WHERE status IN ('queued','running') LIMIT 1").fetchone()
            or self.db.execute("""SELECT 1 FROM workflow_steps WHERE status='running' AND key<>?
                                  LIMIT 1""", (ctx.key,)).fetchone()
            or self.db.execute("""SELECT 1 FROM workflow_runs WHERE status IN ('queued','running')
                                  AND id<>? LIMIT 1""", (ctx.run,)).fetchone())
