"""Work outside the writer lock with revocable, registration-bound leases."""

import json
import math
import re
import threading
import time

from ...resources import protocol
from ..values import uid
from . import _workflow_state as state, steps, triggers
from ._step_paths import overlap
from .store import TERMINAL
from .validation import document


_TRIGGER_CODES = ("trigger_offline", "trigger_unavailable", "trigger_denied", "trigger_changed",
                  "trigger_rate_limit", "trigger_expired", "trigger_invalid")

# Keep the worker's final admission test identical to the scheduler's scan.
# A failed branch blocks new effects but not checks of earlier submissions.
ELIGIBLE = """
    s.lease='' AND (r.control='' OR (r.control='pause' AND s.status='running' AND s.verify=1))
    AND r.status IN ('queued','running','waiting_device')
    AND (s.verify=1 OR NOT EXISTS (
        SELECT 1 FROM workflow_steps p WHERE p.run=s.run AND p.status IN ('waiting_user','failed')))
"""


def _access(step):
    """Return host, root and write intent. Host-side version checks are still mandatory."""
    action, role, params = step["action"], step["role"], step["params"]
    if action in ("backup", "sync"):
        return ((role, params["source"], False), (params["target"], params["destination"], True))
    if action in ("build", "test"):
        return ((role, params["root"], True),)
    if action == "verify":
        return ((role, params["path"], False),)
    return ()


class Lease:
    run = ""
    exclusive = False

    def __init__(self, scheduler, flow):
        self.scheduler = scheduler
        self.repo = scheduler.repo
        self.store, self.db = self.repo.store, self.repo.db
        self.host = self.store.resources
        self.epoch = getattr(self.host, "epoch", None)
        self.device, self.workflow = flow["owner"], flow["id"]
        self.pins = json.loads(flow["pins"])
        self.cancelled = threading.Event()
        self.thread = None

    def registered(self):
        return (self.store.resources is self.host and "server" in self.pins
                and self.device in self.pins and all(
                    protocol.valid_binding(pin) and self.host.binding(role) == pin
                    for role, pin in self.pins.items()))

    def active(self):
        # Resource callbacks may hold a native service lock. Never take the
        # shared Store lock or call another RPC in this predicate.
        if self.cancelled.is_set() or self.scheduler.stopped.is_set():
            return False
        if (not self.registered() or self.host.status(self.device) == "denied"
                or self.store.resources is not self.host or getattr(self.host, "epoch", None) != self.epoch):
            self.cancelled.set()
            return False
        return not self.cancelled.is_set() and not self.scheduler.stopped.is_set()


class Observation(Lease):
    def __init__(self, scheduler, flow):
        super().__init__(scheduler, flow)
        self.key = "poll_" + self.workflow
        self.version = flow["version"]
        self.cursor = json.loads(flow["state"])
        self.trigger = json.loads(flow["definition"])["trigger"]

    def perform(self):
        started = time.time()
        try:
            with protocol.pinned(self.pins), protocol.guarded(self.active):
                result = triggers.poll(self.store, self.trigger, self.cursor.copy(),
                                       self.pins.copy(), started, self.active)
            event = result["event"] if result["fire"] else ""
            due = result["next"]
            code = result.get("code", "")
            if (type(result["fire"]) is not bool or (result["fire"] and
                    (code or not re.fullmatch("[a-z0-9_]{1,64}", event))) or
                    due is not None and (type(due) not in (int, float) or not math.isfinite(due))
                    or code not in ("", *_TRIGGER_CODES)):
                raise ValueError
            cursor = document(result["state"], 8192)
        except Exception:
            cursor, event, due, code = document(self.cursor), "", started + 60, "trigger_unavailable"
        with self.store.lock:
            if self.scheduler.stopped.is_set():
                return
            flow = self.db.execute("""
                SELECT * FROM workflows WHERE id=? AND enabled=1 AND version=?
            """, (self.workflow, self.version)).fetchone()
            if not flow:
                return
            latest = self.repo.latest(flow)
            if latest and latest["status"] not in TERMINAL:
                return
            now = time.time()
            with self.repo.write():
                if not self.registered():
                    state.revoke(self.repo, flow, now)
                    return
                if not self.active():
                    self.db.execute("""
                        UPDATE workflows SET reason='trigger_denied',next=? WHERE id=?
                    """, (now + 30, self.workflow))
                    return
                if event:
                    inserted = self.db.execute("""
                        INSERT OR IGNORE INTO workflow_events(workflow,event) VALUES(?,?)
                    """, (self.workflow, event)).rowcount
                    if inserted:
                        self.repo.enqueue(flow, self.trigger["kind"], now)
                        self.db.execute("""
                            DELETE FROM workflow_events WHERE workflow=? AND rowid<=(
                                SELECT rowid FROM workflow_events WHERE workflow=?
                                ORDER BY rowid DESC LIMIT 1 OFFSET 4096)
                        """, (self.workflow, self.workflow))
                if due is None:
                    self.db.execute("""
                        UPDATE workflows SET state=?,enabled=0,next=NULL,reason='expired',
                            version=?,updated=? WHERE id=?
                    """, (cursor, uid(), now, self.workflow))
                else:
                    self.db.execute("""
                        UPDATE workflows SET state=?,next=?,reason=? WHERE id=?
                    """, (cursor, max(due, started + 1), code, self.workflow))
                if not self.active():
                    raise protocol.ResourceError("denied")


class Step(Lease):
    def __init__(self, scheduler, run, row):
        super().__init__(scheduler, {"owner": run["owner"], "id": run["workflow"],
                                     "pins": run["pins"]})
        self.run, self.generation = run["id"], run["generation"]
        self.key, self.lease = row["key"], uid()
        self.step = next(s for s in json.loads(run["definition"])["steps"] if s["id"] == row["id"])
        self.exclusive = (self.step["action"] == "service"
                          and self.step["params"]["operation"] == "restart")
        self.paths = _access(self.step)
        self.checkpoint = json.loads(row["checkpoint"])
        self.retry, self.attempt = bool(row["retry"]), row["attempts"]
        self.verifying = bool(row["verify"])
        self.admitted = False

    def conflicts(self, other):
        if self.exclusive or other.exclusive:
            return True
        return any(role == peer and (write or changed) and overlap(role, path, target)
                   for role, path, write in self.paths
                   for peer, target, changed in other.paths)

    def save(self, checkpoint):
        value = document(checkpoint, 8192)
        with self.store.lock:
            if not self.admitted or not self.active():
                raise protocol.ResourceError("denied")
            with self.repo.write():
                updated = self.db.execute("""
                    UPDATE workflow_steps SET checkpoint=? WHERE key=? AND lease=?
                """, (value, self.key, self.lease)).rowcount
                if updated != 1 or not self.active():
                    raise protocol.ResourceError("denied")
            self.checkpoint = json.loads(value)

    def _claimable(self):
        return self.db.execute("""
            SELECT s.* FROM workflow_steps s JOIN workflow_runs r ON s.run=r.id
            WHERE s.key=? AND s.due IS NOT NULL AND
        """ + ELIGIBLE, (self.key,)).fetchone()

    def _admit(self):
        with self.store.lock:
            if not self.active() or not self._claimable():
                return False
            now = time.time()
            self.attempt += int(not self.verifying)
            with self.repo.write():
                # Any crash from here through the final commit leaves a lease
                # that is converted into verification on the next scheduler tick.
                self.db.execute("""
                    UPDATE workflow_steps SET lease=?,status='running',role=?,attempts=?,due=NULL,
                        started=coalesce(started,?),verify=1,reason=?,retry=?
                    WHERE key=?
                """, (self.lease, self.step["role"], self.attempt, now,
                      "checking" if self.verifying else "", self.retry and self.verifying, self.key))
                self.db.execute("""
                    UPDATE workflow_runs SET started=coalesce(started,?) WHERE id=?
                """, (now, self.run))
                state.reconcile(self.repo, self.run, now)
                self.repo.log(self.run, now, "checking" if self.verifying else "running",
                              self.step["id"])
            self.admitted = True
            return True

    def _execute(self):
        if not self.active():
            return dict(status="waiting_device", code="denied", delay=15)
        if self.step["role"] == "auto":
            with protocol.guarded(self.active):
                chosen = self.scheduler.dispatch.choose(self.step.copy(), self.pins.copy())
            if not chosen or chosen not in self.pins:
                return dict(status="waiting_device", code="unavailable", delay=10)
            self.step["role"] = chosen
        required = {self.step["role"], *steps.roles(self.step)}
        if any(not self.store.resources.available(role) for role in required):
            return dict(status="waiting_device", code="offline", delay=5)
        if not self._admit() or not self.active():
            return dict(status="waiting_device", code="denied", delay=15)
        return steps.verify(self) if self.verifying else steps.execute(self)

    def perform(self):
        try:
            with protocol.pinned(self.pins):
                result = self._execute()
        except Exception:
            # Unknown errors after admission cannot prove an operation was rejected.
            result = dict(status="waiting_user", code="uncertain")
        with self.store.lock:
            if self.scheduler.stopped.is_set():
                return
            if self.admitted:
                row = self.db.execute("SELECT * FROM workflow_steps WHERE key=? AND lease=?",
                                      (self.key, self.lease)).fetchone()
            else:
                row = self._claimable()
            if not row:
                return
            now = time.time()
            with self.repo.write():
                if not self.registered():
                    state.revoke(self.repo, self.repo.flow(self.workflow), now)
                    if not self.admitted:
                        return
                if self.admitted and (not self.active() or type(result) is dict
                                      and result.get("code") == "denied"):
                    result = dict(status="waiting_user", code="uncertain")
                state.record(self.repo, row, result, now,
                             verifying=self.verifying, admitted=self.admitted)
