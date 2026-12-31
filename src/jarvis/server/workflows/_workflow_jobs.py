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
from .store import TERMINAL, github_revision, journal_object
from .validation import document


_TRIGGER_CODES = ("trigger_offline", "trigger_unavailable", "trigger_denied", "trigger_changed",
                  "trigger_rate_limit", "trigger_expired", "trigger_invalid")

# The server owns the data directory for its lifetime. A second connection in
# that process must not mistake a slow worker for a lease left by a crash.
_LIVE = set()
_LIVE_LOCK = threading.Lock()


def live_lease(lease):
    with _LIVE_LOCK:
        return lease in _LIVE


# Keep the worker's final admission test identical to the scheduler's scan.
# A failed branch blocks new effects but not checks of earlier submissions.
ELIGIBLE = """
    s.lease='' AND s.status IN ('queued','running','waiting_device') AND r.ended IS NULL
    AND (r.control='' OR (r.control='cancel' AND s.verify=1
         AND s.status IN ('running','waiting_device') AND s.action IN ('build','test'))
         OR (r.control='pause' AND s.verify=1
         AND (s.status='running' OR s.status='waiting_device' AND s.action IN ('build','test'))))
    AND (r.status IN ('queued','running','waiting_device') OR
         (r.status='waiting_user' AND s.status='waiting_device' AND s.verify=1))
    AND (s.verify=1 OR NOT EXISTS (
        SELECT 1 FROM workflow_steps p WHERE p.run=s.run AND p.status IN ('waiting_user','failed')))
"""


def reservations(scheduler):
    """Include live operations and durable reservations whose receipt is still unknown."""
    rows = scheduler.db.execute("""
        SELECT * FROM workflow_steps
        WHERE run IN (SELECT id FROM workflow_runs WHERE ended IS NULL)
        AND (lease<>'' OR (status='running' AND action IN ('build','test','service'))
             OR (verify=1 AND action IN ('build','test')
                 AND status IN ('queued','waiting_device','waiting_user')))
    """)
    for row in rows:
        if row["lease"] or row["status"] == "running" or state.submitted(row):
            yield Step(scheduler, scheduler.repo.run(row["run"]), row, reservation=True)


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
        self.state, self.due = flow["state"], flow["next"]
        self.cursor = journal_object(flow["state"])
        self.trigger = json.loads(flow["definition"])["trigger"]

    def perform(self):
        started = time.time()
        revision = ""
        try:
            if self.cursor is None:
                raise ValueError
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
            if event and self.trigger["kind"] == "task":
                source = event.removeprefix("task_")
                if (not event.startswith("task_") or not re.fullmatch("[0-9a-f]{32}", source)
                        or self.trigger["task"] not in ("", source)):
                    raise ValueError
            if event and self.trigger["kind"] == "github":
                revision = result["state"]["value"]
                if triggers.github_event(revision) != event:
                    raise ValueError
        except Exception:
            event, due = "", started + 60
            if self.cursor is None:
                cursor, code = self.state, "trigger_invalid"
            else:
                cursor, code = document(triggers.interrupted(self.cursor)), "trigger_unavailable"
        with self.store.lock:
            if self.scheduler.stopped.is_set():
                return
            now = time.time()
            if now < started - 1:
                # Re-observe after a clock correction instead of persisting
                # the old clock's future deadline or an early calendar event.
                return
            with self.repo.write():
                # Non-firing polls advance the cursor without changing the edit
                # version. A slow previous poll must not rewind that cursor.
                flow = self.db.execute("""
                    SELECT * FROM workflows WHERE id=? AND enabled=1 AND version=?
                        AND state=? AND next IS ?
                """, (self.workflow, self.version, self.state, self.due)).fetchone()
                if not flow:
                    return
                latest = self.repo.latest(flow)
                if latest and latest["status"] not in TERMINAL:
                    return
                if not self.registered():
                    state.revoke(self.repo, flow, now)
                    return
                if not self.active():
                    original = self.state if self.cursor is None else document(triggers.interrupted(self.cursor))
                    self.db.execute("""
                        UPDATE workflows SET reason='trigger_denied',next=?,state=? WHERE id=?
                    """, (now + 30, original, self.workflow))
                    return
                if event and self.trigger["kind"] == "task" and not triggers.selected_complete(self.db, source):
                    # The task can disappear between observation and admission.
                    # A wildcard must still progress past this event to the next.
                    if self.trigger["task"]:
                        self.db.execute("""
                            UPDATE workflows SET next=?,reason='trigger_expired' WHERE id=?
                        """, (now + 60, self.workflow))
                        return
                    event, code = "", "trigger_expired"
                if event:
                    inserted = self.db.execute("""
                        INSERT OR IGNORE INTO workflow_events(workflow,event) VALUES(?,?)
                    """, (self.workflow, event)).rowcount
                    if inserted:
                        self.repo.enqueue(flow, self.trigger["kind"], now, github_revision=revision)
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
    _SNAPSHOT = ("status", "due", "attempts", "verify", "retry", "checkpoint")

    def __init__(self, scheduler, run, row, *, reservation=False):
        super().__init__(scheduler, {"owner": run["owner"], "id": run["workflow"],
                                     "pins": run["pins"]})
        self.run, self.generation = run["id"], run["generation"]
        self.key, self.lease = row["key"], uid()
        self.snapshot = tuple(row[name] for name in self._SNAPSHOT)
        self.leased = bool(row["lease"])
        definition = json.loads(run["definition"])
        self.trigger = definition["trigger"]
        self.github_revision = github_revision(run)
        self.step = next(s for s in definition["steps"] if s["id"] == row["id"])
        self.exclusive = (self.step["action"] == "service"
                          and self.step["params"]["operation"] == "restart")
        self.paths = _access(self.step)
        self.checkpoint = journal_object(row["checkpoint"])
        self.draining = run["control"] == "cancel"
        self.retry, self.attempt = bool(row["retry"]) and not self.draining, row["attempts"]
        self.verifying = bool(row["verify"])
        self.recipe_role = self.step["role"] if self.step["action"] in ("build", "test") else ""
        self.running = row["status"] == "running"
        self.receipt_reservation = reservation and not self.leased and bool(self.recipe_role)
        self.recipe_slot = self.recipe_role if self.running or not self.receipt_reservation else ""
        self.admitted = False

    def waiting_on(self, offline):
        """Only fixed dependencies may keep a known offline step parked."""
        role = self.step["role"]
        if role == "auto":
            return False
        return (role in offline or not offline.isdisjoint(steps.roles(self.step))
                or self.step["action"] == "service" and self.device in offline)

    def conflicts(self, other):
        # Retry can restore a failed recipe's old receipt while a different
        # run is waiting for a build or restart result. Reconcile both without
        # crossing a live lease. Any new execution needs a fresh admission.
        if (self.verifying and other.receipt_reservation
                and (self.recipe_role or self.exclusive and self.running)):
            return False
        if self.exclusive or other.exclusive:
            return True
        # A host shares one executor between build and test. Count a launch
        # in this scan and a remote run still awaiting its reply. An unresolved
        # offline receipt keeps only its original workspace reserved.
        if not self.verifying and self.recipe_role and self.recipe_role == other.recipe_slot:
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

    def _claimable(self, now):
        row = self.db.execute("""
            SELECT s.*,r.control AS run_control FROM workflow_steps s JOIN workflow_runs r ON s.run=r.id
            WHERE s.key=? AND s.due<=? AND
        """ + ELIGIBLE, (self.key, now)).fetchone()
        if not row or self.snapshot != tuple(row[name] for name in self._SNAPSHOT):
            return None
        if ((row["run_control"] == "cancel") != self.draining
                or self.draining and not state.submitted(row)):
            return None
        if self.step["needs"]:
            completed = {s[0] for s in self.db.execute("""
                SELECT id FROM workflow_steps WHERE run=? AND status='completed'
            """, (self.run,))}
            if not completed.issuperset(self.step["needs"]):
                # Park a stale frontier entry until its final predecessor commits.
                if row["status"] == "queued":
                    self.db.execute("UPDATE workflow_steps SET due=NULL WHERE key=?", (self.key,))
                return None
        return row

    def _available(self):
        occupied = 0
        for other in reservations(self.scheduler):
            if other.key != self.key:
                occupied += other.leased
                if occupied >= 4 or self.conflicts(other):
                    return False
        return True

    def _event_role(self):
        # Never let a missing or unregistered choice reuse a previous target.
        role = self.step["role"]
        return role if role in protocol.ROLES and protocol.valid_binding(self.pins.get(role)) else ""

    def _admit(self):
        with self.store.lock:
            if not self.active():
                return False
            with self.repo.write():
                # The selection, dependency and conflicting-scope checks all
                # belong inside the same BEGIN IMMEDIATE as the lease write.
                now = time.time()
                if not self._claimable(now) or not self._available() or not self.active():
                    return False
                self.attempt += int(not self.verifying)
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
                              self.step["id"], role=self._event_role())
            self.admitted = True
            return True

    def _execute(self):
        if self.draining and (not self.verifying or self.step["action"] not in ("build", "test")):
            return None
        if not self.active():
            return dict(status="waiting_device", code="denied", delay=15)
        if self.checkpoint is None:
            return dict(status="waiting_user", code="uncertain")
        if self.step["role"] == "auto":
            with protocol.guarded(self.active):
                chosen = self.scheduler.dispatch.choose(self.step.copy(), self.pins.copy())
            if not chosen or chosen not in self.pins:
                return dict(status="waiting_device", code="unavailable", delay=10)
            self.step["role"] = chosen
        required = {self.step["role"], *steps.roles(self.step)}
        if any(not self.store.resources.available(role) for role in required):
            return dict(status="waiting_device", code="offline", delay=5)
        if not self._admit():
            return None
        if not self.active():
            return dict(status="waiting_device", code="denied", delay=15)
        if self.step["params"].get("fetch") == "github" and not self.github_revision:
            return dict(status="failed", code="github_event_required")
        return steps.verify(self) if self.verifying else steps.execute(self)

    def perform(self):
        with _LIVE_LOCK:
            if self.lease in _LIVE:
                return
            _LIVE.add(self.lease)
        try:
            self._perform()
        finally:
            with _LIVE_LOCK:
                _LIVE.discard(self.lease)

    def _perform(self):
        try:
            with protocol.pinned(self.pins):
                result = self._execute()
        except (OSError, protocol.ResourceError):
            result = (dict(status="waiting_user", code="uncertain") if self.admitted else
                      dict(status="waiting_device", code="unavailable", delay=10))
        except Exception:
            # Unknown errors after admission cannot prove an operation was rejected.
            if not self.admitted:
                raise
            result = dict(status="waiting_user", code="uncertain")
        if not self.admitted and result is None:
            return
        with self.store.lock:
            if self.scheduler.stopped.is_set():
                return
            with self.repo.write():
                now = time.time()
                if self.admitted:
                    row = self.db.execute("SELECT * FROM workflow_steps WHERE key=? AND lease=?",
                                          (self.key, self.lease)).fetchone()
                else:
                    row = self._claimable(now)
                if not row:
                    return
                if not self.registered():
                    state.revoke(self.repo, self.repo.flow(self.workflow), now)
                    if not self.admitted:
                        return
                if self.admitted and (not self.active() or type(result) is dict
                                      and result.get("code") == "denied"):
                    result = dict(status="waiting_user", code="uncertain")
                # A newly chosen target can go offline before admission. The
                # database can still name the previous attempt's device here.
                state.record(self.repo, row, result, now, event_role=self._event_role(),
                             verifying=self.verifying, admitted=self.admitted)
            # The committed first wait is the one-shot boundary. A parked
            # step, a receipt check or a restored wait must never replay it.
            if (not self.admitted and row["status"] == "queued" and row["role"] != "auto"
                    and result.get("code") == "offline"):
                self.repo.wakes.offer(self)
