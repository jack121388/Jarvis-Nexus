"""Workflow journal and read model. The caller owns Store.lock."""

from contextlib import contextmanager
import json
import re

from ...resources import protocol
from ..values import require, uid
from ._workflow_wake import WakeRequests
from .validation import document, identifier


MISSING = "工作流或运行记录已不存在，请刷新列表"
STALE = "工作流或运行状态已变化，请刷新后重试"
INVALID = "工作流请求无效"
TERMINAL = ("completed", "failed", "cancelled")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS workflows(
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, pins TEXT NOT NULL,
    generation TEXT NOT NULL, version TEXT NOT NULL, name TEXT NOT NULL,
    definition TEXT NOT NULL, trigger TEXT NOT NULL, count INTEGER NOT NULL,
    created REAL NOT NULL, updated REAL NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
    latest TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT '{}',
    reason TEXT NOT NULL DEFAULT '', next REAL);
CREATE INDEX IF NOT EXISTS workflow_due ON workflows(enabled,next);
CREATE TABLE IF NOT EXISTS workflow_runs(
    id TEXT PRIMARY KEY, workflow TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
    owner TEXT NOT NULL, pins TEXT NOT NULL, definition TEXT NOT NULL, generation TEXT NOT NULL,
    version TEXT NOT NULL, trigger TEXT NOT NULL, name TEXT NOT NULL,
    status TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '', control TEXT NOT NULL DEFAULT '',
    retries INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, updated REAL NOT NULL,
    started REAL, ended REAL);
CREATE INDEX IF NOT EXISTS workflow_history ON workflow_runs(workflow,created DESC);
CREATE UNIQUE INDEX IF NOT EXISTS workflow_active ON workflow_runs(workflow) WHERE ended IS NULL;
CREATE TABLE IF NOT EXISTS workflow_github_revisions(
    run TEXT PRIMARY KEY REFERENCES workflow_runs(id) ON DELETE CASCADE,
    revision TEXT NOT NULL CHECK(length(revision) IN (40,64) AND revision NOT GLOB '*[^0-9a-f]*'));
CREATE TABLE IF NOT EXISTS workflow_steps(
    run TEXT NOT NULL REFERENCES workflow_runs(id) ON DELETE CASCADE, id TEXT NOT NULL,
    action TEXT NOT NULL, role TEXT NOT NULL, key TEXT NOT NULL UNIQUE, status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '', report TEXT NOT NULL DEFAULT '{}',
    attempts INTEGER NOT NULL DEFAULT 0, started REAL, ended REAL,
    checkpoint TEXT NOT NULL DEFAULT '{}', lease TEXT NOT NULL DEFAULT '',
    verify INTEGER NOT NULL DEFAULT 0, retry INTEGER NOT NULL DEFAULT 0, due REAL,
    PRIMARY KEY(run,id));
CREATE INDEX IF NOT EXISTS workflow_step_due ON workflow_steps(due) WHERE due IS NOT NULL;
CREATE INDEX IF NOT EXISTS workflow_step_leases ON workflow_steps(lease) WHERE lease<>'';
CREATE INDEX IF NOT EXISTS workflow_step_load ON workflow_steps(role)
    WHERE status IN ('queued','running','waiting_device');
CREATE INDEX IF NOT EXISTS workflow_pending_receipts ON workflow_steps(action)
    WHERE status='running' AND lease='';
CREATE TABLE IF NOT EXISTS workflow_retry_delays(
    step TEXT PRIMARY KEY REFERENCES workflow_steps(key) ON DELETE CASCADE,
    seconds INTEGER NOT NULL CHECK(seconds BETWEEN 1 AND 3600));
CREATE TABLE IF NOT EXISTS workflow_logs(
    seq INTEGER PRIMARY KEY, run TEXT NOT NULL REFERENCES workflow_runs(id) ON DELETE CASCADE,
    at REAL NOT NULL, step TEXT NOT NULL, code TEXT NOT NULL,
    event_role TEXT CHECK(event_role IN ('','server','mac','windows')));
CREATE INDEX IF NOT EXISTS workflow_logs_by_run ON workflow_logs(run,seq);
CREATE TABLE IF NOT EXISTS workflow_events(
    workflow TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
    event TEXT NOT NULL, PRIMARY KEY(workflow,event));
CREATE TABLE IF NOT EXISTS workflow_requests(
    owner TEXT NOT NULL, request TEXT NOT NULL, digest BLOB NOT NULL, kind TEXT NOT NULL,
    resource TEXT NOT NULL, creation INTEGER NOT NULL, PRIMARY KEY(owner,request));
CREATE INDEX IF NOT EXISTS workflow_receipt_kind ON workflow_requests(creation);
"""

_FIELDS = ("id", "workflow", "version", "name", "trigger", "status", "reason", "done", "total",
           "created", "updated", "started", "ended")
_SUMMARY = ("id", "version", "owner", "created", "updated", "name", "trigger", "count", "next", "reason")


def bindings(store):
    return {role: store.resources.binding(role) for role in protocol.ROLES}


def matches(pins, current):
    return all(protocol.valid_binding(identity) and current.get(role) == identity
               for role, identity in pins.items())


def journal_object(raw):
    """An unreadable cursor or checkpoint must never be interpreted as empty history."""
    try:
        result = json.loads(raw)
        document(result, 8192)
        return result
    except (ValueError, TypeError, RecursionError):
        return None


def _rights(flow, viewer):
    device, current = viewer
    pins = json.loads(flow["pins"])
    return (device == flow["owner"] and current[device] == pins.get(device),
            flow["reason"] != "changed" and matches(pins, current))


def _fetches_source(row):
    return any(step.get("params", {}).get("fetch") == "github"
               for step in json.loads(row["definition"])["steps"])


def github_revision(run):
    """Manual runs and pre-upgrade history never acquire a branch head retroactively."""
    if run["trigger"] == "github" and "github_revision" in run.keys():
        value = run["github_revision"]
        if type(value) is str and re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", value):
            return value
    return ""


def flow_actions(flow, latest, viewer):
    owned, valid = _rights(flow, viewer)
    if not owned:
        return []
    active = latest and latest["status"] not in TERMINAL
    actions = [] if active else ["save", "delete"]
    if flow["enabled"]:
        actions.append("disable")
    elif valid and flow["trigger"] != "manual" and flow["reason"] != "expired":
        actions.append("enable")
    if valid and not active and not _fetches_source(flow):
        actions.append("run")
    return actions


def run_actions(flow, run, viewer):
    owned, valid = _rights(flow, viewer)
    status = run["status"]
    if not owned or flow["latest"] != run["id"]:
        return []
    if run["control"]:
        return ["cancel"] if run["control"] == "pause" else []
    if not valid or flow["generation"] != run["generation"]:
        return ["cancel"] if status not in TERMINAL else []
    if status in ("queued", "running", "waiting_device"):
        return ["pause", "cancel"]
    if not github_revision(run) and _fetches_source(run):
        return ["cancel"] if status not in TERMINAL else []
    if status == "paused":
        return ["resume", "cancel"]
    if status == "waiting_user":
        return ["review", "cancel"]
    if status == "failed" and run["retries"] < 32:
        return ["retry"]
    return []


def _page(items, req, now):
    size, start, anchor = req.get("limit", 50), req.get("offset", 0), req.get("anchor", "")
    require(type(size) is int and 1 <= size <= 100 and type(start) is int and 0 <= start < 2**53,
            INVALID)
    if anchor != "":
        identifier(anchor)
        position = next((i for i, row in enumerate(items) if row["id"] == anchor), 0)
        start = position // size * size
    elif start >= len(items):
        start = max(0, len(items) - 1) // size * size
    return dict(items=items[start:start + size], total=len(items), offset=start, now=now)


def _run_summary(flow, run, viewer):
    result = {field: run[field] for field in _FIELDS}
    result["actions"] = run_actions(flow, run, viewer)
    revision = github_revision(run)
    if revision:
        result["github_revision"] = revision
    return result


class Repository:
    def __init__(self, store):
        self.store, self.db = store, store.db
        self.wakes = WakeRequests(store)
        with store.lock:
            self.db.executescript(_SCHEMA)
            # Older releases insert named columns. Their rows stay NULL even
            # after a rollback. No backfill from a step's mutable assignment.
            if not any(col[1] == "event_role" for col in self.db.execute("PRAGMA table_info(workflow_logs)")):
                self.db.execute("""
                    ALTER TABLE workflow_logs ADD COLUMN event_role TEXT
                    CHECK(event_role IN ('','server','mac','windows'))
                """)

    @contextmanager
    def write(self):
        with self.store._interactive_write(reject=False):
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                yield
            # A power-service guard must never acquire Store.lock. Publish
            # withdrawals here, after a successful commit and before unlocking.
            self.wakes.refresh()

    def flow(self, fid):
        row = self.db.execute("SELECT * FROM workflows WHERE id=?", (identifier(fid),)).fetchone()
        require(row is not None, MISSING)
        return row

    def run(self, rid):
        row = self.db.execute("""
            SELECT r.*,g.revision AS github_revision FROM workflow_runs r
            LEFT JOIN workflow_github_revisions g ON g.run=r.id WHERE r.id=?
        """, (identifier(rid),)).fetchone()
        require(row is not None, MISSING)
        return row

    def latest(self, flow):
        return self.run(flow["latest"]) if flow["latest"] else None

    def _summary(self, flow, viewer):
        result = {field: flow[field] for field in _SUMMARY}
        latest = self.latest(flow)
        if not _rights(flow, viewer)[1]:
            result["reason"] = "changed"
        result.update(enabled=bool(flow["enabled"]), actions=flow_actions(flow, latest, viewer),
                      latest=_run_summary(flow, latest, viewer) if latest else None)
        return result

    def read(self, action, req, viewer, now):
        if action == "list":
            require(req.keys() <= {"action", "query", "state", "offset", "limit", "anchor"}, INVALID)
            query, state = req.get("query", ""), req.get("state", "")
            require(type(query) is str and len(query) <= 160 and "\0" not in query and
                    state in ("", "active", "enabled", "disabled", "waiting_user", "failed"), INVALID)
            query = query.strip().casefold()
            rows = self.db.execute("""
                SELECT w.id,w.name,w.enabled,r.status FROM workflows w
                LEFT JOIN workflow_runs r ON r.id=w.latest ORDER BY w.updated DESC,w.id
            """)
            items = []
            for row in rows:
                if query and query not in row["id"] and query not in row["name"].casefold():
                    continue
                if state == "active" and (not row["status"] or row["status"] in TERMINAL):
                    continue
                if state in ("enabled", "disabled") and bool(row["enabled"]) != (state == "enabled"):
                    continue
                if state in ("waiting_user", "failed") and row["status"] != state:
                    continue
                items.append(row)
            page = _page(items, req, now)
            page["items"] = [self._summary(self.flow(row["id"]), viewer) for row in page["items"]]
            return page
        if action == "history":
            require(req.keys() <= {"action", "id", "offset", "limit", "anchor"}, INVALID)
            flow = self.flow(req.get("id"))
            rows = self.db.execute("""
                SELECT id FROM workflow_runs WHERE workflow=? ORDER BY rowid DESC
            """, (flow["id"],)).fetchall()
            page = _page(rows, req, now)
            page["items"] = [_run_summary(flow, self.run(row["id"]), viewer) for row in page["items"]]
            return page
        if action == "inspect":
            require(req.keys() == {"action", "run"}, INVALID)
            return self.response("run", req["run"], viewer, now)
        require(action == "detail" and req.keys() == {"action", "id"}, INVALID)
        return self.response("workflow", req["id"], viewer, now)

    def response(self, kind, resource, viewer, now):
        if kind == "deleted":
            return dict(deleted=resource, now=now)
        if kind == "workflow":
            flow = self.flow(resource)
            value = self._summary(flow, viewer)
            value["definition"] = json.loads(flow["definition"])
            return dict(workflow=value, now=now)
        run = self.run(resource)
        value = _run_summary(self.flow(run["workflow"]), run, viewer)
        value["definition"] = json.loads(run["definition"])
        rows = {row["id"]: row for row in self.steps(resource)}
        value["steps"] = []
        for spec in value["definition"]["steps"]:
            row = rows[spec["id"]]
            item = {name: row[name] for name in ("id", "action", "role", "status", "reason",
                                                 "attempts", "started", "ended")}
            item.update(name=spec["name"], needs=spec["needs"], report=json.loads(row["report"]))
            value["steps"].append(item)
        value["logs"] = [dict(row) for row in self.db.execute("""
            SELECT at,step,code FROM workflow_logs WHERE run=? ORDER BY seq
        """, (resource,))]
        return dict(run=value, now=now)

    def steps(self, rid):
        return self.db.execute("SELECT * FROM workflow_steps WHERE run=?", (rid,)).fetchall()

    def log(self, rid, now, code, step="", *, role=None):
        # An empty string records an unresolved assignment. NULL is reserved
        # for run-level events and rows from writers without device history.
        event_role = None
        if step:
            if role is None:
                # Recovery of an interrupted lease uses its committed target.
                target = self.db.execute("SELECT role FROM workflow_steps WHERE run=? AND id=?",
                                         (rid, step)).fetchone()
                role = target[0] if target else ""
            event_role = role if role in protocol.ROLES else ""
        self.db.execute("INSERT INTO workflow_logs(run,at,step,code,event_role) VALUES(?,?,?,?,?)",
                        (rid, now, step, code, event_role))
        self.db.execute("""
            DELETE FROM workflow_logs WHERE run=? AND seq<=(
                SELECT seq FROM workflow_logs WHERE run=? ORDER BY seq DESC LIMIT 1 OFFSET 128)
        """, (rid, rid))

    def receipt(self, identity, request, digest, result, creation):
        # Every non-create request consumes a one-use version. An evicted receipt
        # therefore cannot repeat an effect. Keep create receipts independently.
        self.db.execute("INSERT INTO workflow_requests VALUES(?,?,?,?,?,?)",
                        (identity, request, digest, *result, int(creation)))
        if creation:
            require(self.db.execute("SELECT count(*) FROM workflow_requests WHERE creation=1")
                    .fetchone()[0] <= 65536, "工作流创建记录已达上限")
        else:
            self.db.execute("""
                DELETE FROM workflow_requests WHERE creation=0 AND rowid<=(
                    SELECT rowid FROM workflow_requests WHERE creation=0
                    ORDER BY rowid DESC LIMIT 1 OFFSET 8192)
            """)

    def enqueue(self, flow, trigger, now, *, github_revision=""):
        fid, rid = flow["id"], uid()
        if github_revision:
            require(trigger == flow["trigger"] == "github" and type(github_revision) is str
                    and re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", github_revision), INVALID)
        else:
            require(not _fetches_source(flow), INVALID)
        require(self.db.execute("SELECT 1 FROM workflow_runs WHERE workflow=? AND ended IS NULL",
                                (fid,)).fetchone() is None, STALE)
        self.db.execute("""
            INSERT INTO workflow_runs(id,workflow,owner,pins,definition,generation,version,trigger,
                                      name,status,total,created,updated)
            VALUES(?,?,?,?,?,?,?,?,?,'queued',?,?,?)
        """, (rid, fid, flow["owner"], flow["pins"], flow["definition"], flow["generation"],
              uid(), trigger, flow["name"], flow["count"], now, now))
        if github_revision:
            self.db.execute("INSERT INTO workflow_github_revisions(run,revision) VALUES(?,?)",
                            (rid, github_revision))
        self.db.executemany("""
            INSERT INTO workflow_steps(run,id,action,role,key,status,due)
            VALUES(?,?,?,?,?,'queued',?)
        """, ((rid, step["id"], step["action"], step["role"], uid(), None if step["needs"] else now)
              for step in json.loads(flow["definition"])["steps"]))
        self.db.execute("UPDATE workflows SET latest=?,updated=?,version=? WHERE id=?",
                        (rid, now, uid(), fid))
        self.log(rid, now, "queued")
        # Keep the newest run for every workflow, even if seldom used.
        self.db.execute("""
            DELETE FROM workflow_runs WHERE workflow=? AND ended IS NOT NULL AND rowid<=(
                SELECT rowid FROM workflow_runs WHERE workflow=?
                ORDER BY rowid DESC LIMIT 1 OFFSET 100)
        """, (fid, fid))
        self.db.execute("""
            DELETE FROM workflow_runs WHERE rowid IN (
                SELECT r.rowid FROM workflow_runs r JOIN workflows w ON r.workflow=w.id
                WHERE r.ended IS NOT NULL AND r.id<>w.latest
                ORDER BY r.rowid DESC LIMIT -1 OFFSET 2048)
        """)
        return rid
