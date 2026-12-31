"""Placement for workflow steps and the existing server-hosted conversation engine."""
from __future__ import annotations

from dataclasses import replace
import json
import re
import sqlite3
import time

from ...resources import protocol
from ..conversations import employees
from ..values import require
from . import _dispatch_constraints as requirements
from ._dispatch_registry import CONNECTED, ROLES, Registry, binding_set, identity, route
from ._placement_rules import ENVIRONMENTS, PROFILES, Intent, classify, decide


_INVALID = "调度条件无效"
_DENIED = "请检查设备连接和共享授权"
_CHANGED = requirements.CHANGED
_UNMATCHED = "未找到符合条件的在线设备，请在设备调度中核对环境，或手动选择目标后重试。"
_BUSY = "暂时无法保存调度结果，请稍后重试。"
_ID = re.compile("[0-9a-f]{32}")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS dispatch_jobs(
 task TEXT PRIMARY KEY REFERENCES task_center(id) ON DELETE CASCADE,
 profile TEXT NOT NULL, environment TEXT NOT NULL, source TEXT NOT NULL,
 fixed TEXT NOT NULL, long_job INTEGER NOT NULL, pins TEXT NOT NULL,
 selected TEXT NOT NULL DEFAULT '', code TEXT NOT NULL DEFAULT '',
 warning TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '[]', at REAL);
CREATE INDEX IF NOT EXISTS dispatch_recent ON dispatch_jobs(at DESC) WHERE at IS NOT NULL;
""" + requirements.SCHEMA


def _preview(req):
    require(type(req) is dict and req.get("action") == "placement"
            and not req.keys() - {"action", "profile", "environment", "source", "target"}, _INVALID)
    profile, env = req.get("profile", "compute"), req.get("environment", "")
    source, target = req.get("source", ""), req.get("target", "auto")
    require(profile in PROFILES and env in ENVIRONMENTS and source in ("", *ROLES)
            and target in ("auto", *ROLES), _INVALID)
    require(not env or profile in ("build", "gpu", "cuda"), _INVALID)
    if profile == "ios":
        env = "build_xcode"
    return Intent(profile, env, source), target


def _counts(db, current=""):
    totals = dict.fromkeys(ROLES, 0)
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                      "AND name IN ('task_center','workflow_steps','workflow_runs')")}
    if "task_center" in tables:
        for role, n in db.execute("""
                SELECT CASE WHEN target IN ('server','windows','mac') THEN target ELSE role END, COUNT(*)
                FROM task_center WHERE status IN ('queued','running','waiting_device')
                AND kind IN ('turn','queued') AND id!=? GROUP BY 1""", (current,)):
            if role in totals:
                totals[role] += n
    if "workflow_steps" in tables:
        query = """
                SELECT s.role,COUNT(*) FROM workflow_steps s JOIN workflow_runs r ON r.id=s.run
                WHERE s.status IN ('queued','running','waiting_device')
                AND r.ended IS NULL
                AND (s.lease<>'' OR s.status='running' OR s.due IS NOT NULL AND r.control=''
                     AND r.status IN ('queued','running','waiting_device'))
                GROUP BY s.role""" if "workflow_runs" in tables else """
                SELECT role,COUNT(*) FROM workflow_steps
                WHERE status IN ('queued','running','waiting_device') GROUP BY role"""
        for role, n in db.execute(query):
            if role in totals:
                totals[role] += n
    return totals if tables else dict.fromkeys(ROLES)


def _decode(value, kind):
    try:
        decoded = json.loads(value)
        if type(decoded) is kind:
            return decoded
    except (ValueError, TypeError, RecursionError):
        pass
    return kind()


def _pins(job):
    data = _decode(job["pins"], dict)
    return {k: v for k, v in data.items() if k in ROLES and protocol.valid_binding(v)}


def _evidence(rows, preferred=""):
    # Only fixed match codes and bounded numbers are retained with the task.
    return [dict(role=row["role"], route=row["route"], reason=row["reason"], jobs=row["jobs"],
                 probeMs=row.get("probeMs"),
                 cpu=(row["stats"] or {}).get("cpu_pct"), memory=(row["stats"] or {}).get("mem_pct"),
                 gpu=(row["stats"] or {}).get("gpu_pct"),
                 vram=(row["stats"] or {}).get("vram_pct"),
                 **({"ramIssue": row["ramIssue"]} if "ramIssue" in row else {}),
                 **({"preferred": True} if row["role"] == preferred else {})) for row in rows]


class Dispatch:
    def __init__(self, store):
        self.store, self.db = store, store.db
        self.registry = Registry(store)
        with store.lock:
            self.db.executescript(_SCHEMA)

    def start(self):
        # Probes are demand-driven.
        pass

    def close(self):
        self.registry.close()

    def _rows(self, pins, current=""):
        rows = self.registry.rows(pins)
        jobs = _counts(self.db, current)
        for row in rows:
            row["jobs"] = jobs[row["role"]]
        return rows

    def choose(self, step, pins):
        """Only health is portable. Paths, service owners and approvals cannot migrate."""
        if (self.registry.stopped.is_set() or type(step) is not dict or step.get("action") != "health"
                or step.get("role") not in ("auto", *ROLES) or not isinstance(pins, dict)):
            return ""
        approved = {r: p for r, p in pins.items() if r in ROLES and protocol.valid_binding(p)}
        if not approved or not protocol.authorized():
            return ""
        roles = ROLES if step["role"] == "auto" else (step["role"],)
        self.registry.refresh(approved, keys=("stats",), timeout=1.5, roles=roles)
        with self.store.lock:
            if self.registry.stopped.is_set() or not protocol.authorized():
                return ""
            rows = self._rows(approved)
            selection = decide(rows, Intent("health"), step["role"])
            return selection["role"] if not selection["warning"] else ""

    def _recent(self):
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_center'").fetchone():
            return []
        items = []
        for row in self.db.execute("""
                SELECT d.*, t.status, t.target FROM dispatch_jobs d JOIN task_center t ON d.task=t.id
                WHERE d.at IS NOT NULL ORDER BY d.at DESC LIMIT 10"""):
            if not _ID.fullmatch(row["task"]) or row["profile"] not in (*PROFILES, "manual"):
                continue
            role = row["target"] if row["code"] == "required" else row["selected"]
            items.append(dict(task=row["task"], profile=row["profile"], role=role,
                              code=row["code"], warning=row["warning"], status=row["status"],
                              environment=row["environment"], at=row["at"],
                              evidence=_decode(row["evidence"], list)[:3]))
        return items

    def handle(self, device, req, *, authorize=None):
        """A preview is read-only. It never starts a job or changes a user's target."""
        intent, target = _preview(req)
        require(device in ("windows", "mac"), _DENIED)
        host = getattr(self.store, "resources", None)
        epoch = getattr(host, "epoch", None)

        def allowed():
            # Resource callbacks can run inside native service locks. Never
            # acquire Store.lock or read the database from such a predicate.
            return (not self.registry.stopped.is_set() and device in pins
                    and getattr(host, "epoch", None) == epoch
                    and identity(host, "server") == pins.get("server", "")
                    and route(self.store, host, device, pins) in CONNECTED)

        def check():
            if authorize is not None:
                require(authorize() is not False, _DENIED)
            require(allowed(), _DENIED)

        with self.store.lock:
            pins = binding_set(host)
            check()
        with protocol.guarded(allowed):
            self.registry.refresh(pins)
            require(protocol.authorized(), _DENIED)
        with self.store.lock:
            check()
            rows = self._rows(pins)
            decision = decide(rows, intent, target)
            recent = self._recent()
            check()
            return dict(now=time.time(), devices=rows, decision=decision, recent=recent)

    def _job(self, tid):
        return requirements.job_for(self.db, tid)

    def pins(self, tid):
        """A copy of the original grant identities. None denotes an unpinned legacy turn."""
        with self.store.lock:
            job = self._job(tid)
            return _pins(job) if job is not None else None

    def _bind_required(self, tid):
        """Commit the required peer with the turn, including its original queue binding."""
        job = self._job(tid)
        if not job or job["profile"] in ("manual", "default"):
            return
        intent = requirements.restore(self.db, job)
        role = intent.required_role
        if ((intent.profile == "ios" and role != "mac")
                or (intent.profile == "cuda" and role == "mac")
                or (intent.requires_source and role != intent.source)):
            return
        pin = _pins(job).get(role)
        if role in ("windows", "mac") and pin:
            tasks = self.store.tasks
            tasks._change(tasks._row(tid), target=role, binding=pin)
            self.db.execute("UPDATE dispatch_jobs SET code='required',at=? WHERE task=?", (time.time(), tid))

    def _classify(self, turn, origin):
        # The approved prompt, history and attachment descriptors stay intact.
        # Jobs created before employee profiles were available have no roster.
        preferred = ""
        text = turn.get("text")
        if (type(text) is str and len(text) <= 4096 and turn.get("collaboration") != "plan"
                and self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_names'").fetchone()):
            turn, preferred = employees.placement(self.store, turn)
        return classify(turn, origin, preferred=preferred)

    def _legacy_memory(self, previous):
        # Older manual and default decisions have neither a profile snapshot
        # nor byte limits. A submitted continuation carries only _RESUME.
        ancestor, original, device = requirements.owner(self.db, previous)
        if original is None:
            return requirements.restore(self.db, ancestor)
        origin, replay = self.store._origin_devices(original, device)
        intent = self._classify(original, origin or replay)
        if intent and intent.memory_required:
            # Never introduce a later employee preference on a historical job.
            return replace(intent, preferred="")

    def admit(self, tid, device, turn, *, source="", queued=False):
        """Under Store.lock in the admitting transaction. Do not call a resource here."""
        if queued:
            # Re-evaluate the roster at activation like employees.prompt, but
            # never borrow a registration granted after the user queued the turn.
            queued_job = self._job(tid)
            if not queued_job:
                return
            require(not source and not queued_job["at"]
                    and (turn["target"] == queued_job["selected"] if queued_job["profile"] == "manual"
                         else turn["target"] == "auto"), _CHANGED)
        require(not source or type(source) is str and _ID.fullmatch(source) and source != tid, _CHANGED)
        target = turn.get("target")
        manual = target in ROLES
        previous = requirements.source_job(self.db, tid, source, target) if source else None
        self.db.execute("DELETE FROM dispatch_jobs WHERE task=?", (tid,))
        if previous and (previous["profile"] in PROFILES or previous["manual_profile"]):
            # Only the trusted placement_source identifies a continuation.
            # An unmatched successor still owns its fixed device and limits.
            intent = requirements.restore(self.db, previous)
        else:
            origin, replay = self.store._origin_devices(turn, device)
            plan = (requirements.confirmed_plan(self.db, tid, source)
                    if source and turn.get("collaboration") != "plan" else None)
            if plan:
                intent = self._classify(plan, origin or replay)
            elif previous and turn.get("collaboration") != "plan":
                intent = self._legacy_memory(previous)
            else:
                intent = None
            intent = intent or self._classify(turn, origin or replay)
        if manual:
            # Preserve the normal manual path without adding any probes. For
            # explicit byte limits check just that device, with no fallback.
            intent = (replace(intent, fixed=target, preferred="") if intent and intent.memory_required
                      else Intent("manual"))
        if intent is None:
            # Ordinary conversation still needs stable registration bounds for resource tools.
            intent = Intent("default")
        original = queued_job if queued else previous
        pins = _pins(original) if original else binding_set(getattr(self.store, "resources", None))
        if manual and previous and target in ("windows", "mac"):
            require(pins.get(target) and pins[target] == identity(self.store.resources, target), _CHANGED)
        self.db.execute("""
            INSERT INTO dispatch_jobs(task,profile,environment,source,fixed,long_job,pins,selected,code,at)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (tid, "manual" if manual else intent.profile, intent.environment, intent.source, intent.fixed, int(intent.long),
             json.dumps(pins), target if manual else "", "manual" if manual else "",
             time.time() if manual and "state" in turn else None))
        requirements.record(self.db, tid, intent, manual=manual)
        if "state" in turn:
            self._bind_required(tid)

    def _live(self, task, cid, active):
        return (not self.registry.stopped.is_set() and not self.store.tasks.closed.is_set()
                and not active.is_set() and task is not None
                and not task["submitted"] and not task["control"] and task["chat"] == cid
                and self.store.running.get(cid) is active and task["status"] == "running"
                and self.store.tasks._availability(task) == "ready")

    def prepare(self, cid, active, turn, instructions):
        """Resolve once before submission, atomically saving both target and prompt hash."""
        with self.store.lock:
            job = self._job(active.id)
            if turn.get("target") != "auto":
                if not job or not job["manual_profile"]:
                    return
                require(job["profile"] == "manual" and job["selected"] == turn["target"]
                        and turn.get("_dispatchRole", job["selected"]) == job["selected"], _CHANGED)
            else:
                require(turn.get("_dispatchRole", "") == (job["selected"] if job else ""), _CHANGED)
            if not job or job["profile"] == "default":
                return
        while not active.is_set():
            if job["code"] == "required" or job["selected"]:
                # Reuse the existing enrollment check, offline queue and opt-in wake path.
                self.store.tasks.prepare(cid, active)
                if active.is_set():
                    return
            if self._resolve(cid, active, turn, instructions, job) != "offline":
                return

    def _resolve(self, cid, active, turn, instructions, job):
        tid, tasks, pins = active.id, self.store.tasks, _pins(job)
        with self.store.lock:
            task = tasks._row(tid)
            ready = self._live(task, cid, active)
            host = getattr(self.store, "resources", None)
            epoch = getattr(host, "epoch", None)
            intent = requirements.restore(self.db, job)

        def allowed():
            return (ready and task is not None and not self.registry.stopped.is_set() and not tasks.closed.is_set()
                    and not active.is_set() and getattr(self.store, "resources", None) is host
                    and getattr(host, "epoch", None) == epoch
                    and identity(host, "server") == pins.get("server", "")
                    and (not task["sender_binding"] or tasks._binding(task["device"]) == task["sender_binding"]))

        roles = (intent.required_role,) if intent.required_role else ROLES
        if intent.profile == "cuda":
            roles = tuple(role for role in roles if role != "mac")
        fresh = ()
        if intent.memory_required:
            fresh = ("stats", "inventory")
        elif intent.fixed and (intent.environment or intent.profile in ("build", "ios", "cuda", "gpu")):
            fresh = ("inventory",)
        with protocol.guarded(allowed):
            self.registry.refresh(pins, keys=("stats", "inventory"), cancel=active, roles=roles, fresh=fresh)
            still_authorized = protocol.authorized()
        deadline = time.monotonic() + 5
        with self.store.changed:
            while True:
                task = tasks._row(tid)
                if not still_authorized or not allowed() or not self._live(task, cid, active):
                    if ((job["code"] == "required" or job["selected"]) and task and not tasks.closed.is_set()
                            and not self.registry.stopped.is_set() and not active.is_set()
                            and tasks._availability(task) == "offline"):
                        return "offline"
                    if not active.is_set():
                        shutdown = self.registry.stopped.is_set() or tasks.closed.is_set()
                        tasks.stopping(active, "restart" if shutdown else "changed")
                        active.set()
                    return
                try:
                    with tasks._write(reject=False):
                        require(job == self._job(tid) and allowed(), _CHANGED)
                        rows = self._rows(pins, tid)
                        decision = decide(rows, intent)
                        selected = decision["role"]
                        if selected:
                            require(allowed() and pins.get(selected)
                                    and route(self.store, host, selected, pins) in CONNECTED, _CHANGED)
                            if job["selected"]:
                                # A recovered or reconnected job may confirm its original
                                # assignment, never migrate it after freezing the prompt.
                                require(task["target"] == selected == job["selected"], _CHANGED)
                                if job["profile"] != "manual":
                                    return
                                decision["code"] = "manual"
                            updated = dict(turn, _dispatchRole=selected)
                            digest = self.store._prompt_hash(tid, updated, instructions)
                            if instructions:
                                updated["_promptHash"] = digest
                            changed = self.db.execute("UPDATE turns SET content=? WHERE id=? AND chat=?",
                                                      (json.dumps(updated, ensure_ascii=False), tid, cid))
                            require(changed.rowcount == 1, _CHANGED)
                            tasks._change(task, controls=True, target=selected, prompt_hash=digest,
                                          binding=pins[selected] if selected != "server" else "",
                                          updated=time.time())
                        self.db.execute("""
                            UPDATE dispatch_jobs SET selected=?,code=?,warning=?,evidence=?,at=? WHERE task=?""",
                            (selected or job["selected"], decision["code"], decision["warning"],
                             json.dumps(_evidence(rows, intent.preferred)), time.time(), tid))
                        require(allowed(), _CHANGED)
                    if selected:
                        turn.update(updated)
                    self.store.tick()
                    if not selected:
                        raise RuntimeError(_UNMATCHED)
                    return
                except sqlite3.OperationalError as error:
                    from ..conversations.store import _write_blocked
                    if not _write_blocked(error, locks_only=True) or time.monotonic() >= deadline:
                        raise RuntimeError(_BUSY) from None
                    self.store.changed.wait(timeout=.1)
