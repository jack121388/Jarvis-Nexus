"""Bounded in-process scheduler. No external timers or background commands."""

import json
import logging
import threading
import time

from ...resources import protocol
from . import _workflow_state as state, triggers
from ._workflow_jobs import ELIGIBLE, Observation, Step, live_lease, reservations
from .store import bindings, journal_object, matches
from .validation import document


class Scheduler:
    def __init__(self, repo, dispatch):
        self.repo, self.dispatch = repo, dispatch
        self.store, self.db = repo.store, repo.db
        self.wake, self.stopped = threading.Event(), threading.Event()
        self._jobs = {}
        self._retry_after = {}
        self._step_cursor = (0., 0)
        self._clock_offset = None
        self._sweep = self._warning = 0.
        self._thread = threading.Thread(target=self._run, name="Jarvis workflows", daemon=True)

    def start(self):
        if not self.stopped.is_set() and self._thread.ident is None:
            self._thread.start()

    def close(self):
        self.stopped.set()
        self.wake.set()
        with self.store.lock:
            jobs = tuple(self._jobs.values())
            for job in jobs:
                job.cancelled.set()
        deadline = time.monotonic() + 8
        for thread in (self._thread, *(job.thread for job in jobs)):
            if thread.ident is not None and thread is not threading.current_thread():
                thread.join(max(0., deadline - time.monotonic()))

    def invalidate(self, workflow, *, rid=""):
        # Called with Store.lock following an edit, manual admission or cancellation.
        self._retry_after.pop("poll_" + workflow, None)
        for job in self._jobs.values():
            if job.workflow == workflow and job.run in ("", rid):
                job.cancelled.set()

    def _warn(self):
        if time.monotonic() >= self._warning:
            self._warning = time.monotonic() + 60
            logging.warning("workflow_journal_unavailable")

    def _work(self, job):
        failed = False
        try:
            job.perform()
        except Exception:
            # A storage failure leaves any committed lease for reconciliation.
            failed = True
            self._warn()
        finally:
            job.cancelled.set()
            with self.store.lock:
                self._jobs.pop(job.key, None)
                if failed and not self.stopped.is_set():
                    # A failed cursor commit must not spin on a remote source.
                    self._retry_after[job.key] = time.monotonic() + (1 if job.run else 60)
                self.wake.set()

    def _launch(self, job):
        if self.stopped.is_set():
            return
        job.thread = threading.Thread(target=self._work, args=(job,), daemon=True,
                                      name="Jarvis workflow step" if job.run else "Jarvis trigger")
        self._jobs[job.key] = job
        try:
            job.thread.start()
        except RuntimeError:
            del self._jobs[job.key]
            raise

    def _recover(self, now):
        # Never clear an in-memory worker's lease, even after a long offline call.
        rows = self.db.execute("""
            SELECT key,run,id,lease FROM workflow_steps WHERE lease<>''
        """).fetchall()
        for row in rows:
            if row["key"] in self._jobs or live_lease(row["lease"]):
                continue
            with self.repo.write():
                changed = self.db.execute("""
                    UPDATE workflow_steps SET lease='',verify=1,due=?,reason='interrupted'
                    WHERE key=? AND lease=?
                """, (now, row["key"], row["lease"]))
                if changed.rowcount:
                    self.repo.log(row["run"], now, "interrupted", row["id"])
                    state.reconcile(self.repo, row["run"], now, force=True)

    def _clock(self, now, monotonic):
        """Recover relative waits after a rollback. Calendar slots retain their high-water mark."""
        offset = now - monotonic
        rewind = 0 if self._clock_offset is None else self._clock_offset - offset
        if self._clock_offset is None or rewind > 1:
            with self.repo.write():
                # At cold start only reset impossible deadlines. Older journals
                # without a recorded retry delay use the result contract's bound.
                updates = []
                for step in self.db.execute("""
                    SELECT s.key,s.status,s.due,r.updated,d.seconds FROM workflow_steps s
                    JOIN workflow_runs r ON r.id=s.run LEFT JOIN workflow_retry_delays d ON d.step=s.key
                    WHERE s.lease='' AND s.due>? AND r.ended IS NULL
                          AND s.status IN ('queued','running','waiting_device')
                """, (now,)):
                    if step["status"] == "queued":
                        due = now
                    elif rewind:
                        due = max(now, step["due"] - rewind)
                    elif step["updated"] > now or step["due"] > now + (step["seconds"] or 3600):
                        due = min(step["due"], now + (step["seconds"] or 5))
                    else:
                        continue
                    updates.append((due, step["key"]))
                self.db.executemany("UPDATE workflow_steps SET due=? WHERE key=?", updates)
                rows = self.db.execute("""
                    SELECT id,trigger,state,next,reason FROM workflows
                    WHERE enabled=1 AND next>? AND trigger IN ('device','file','metric','task','github')
                """, (now,)).fetchall()
                for row in rows:
                    delay = triggers.poll_bound(row["trigger"], row["reason"])
                    if not rewind and row["next"] <= now + delay:
                        continue
                    due = max(now, min(now + delay, row["next"] - rewind))
                    cursor = journal_object(row["state"])
                    if cursor is None:
                        self.db.execute("UPDATE workflows SET next=?,reason='trigger_invalid' WHERE id=?",
                                        (now + 60, row["id"]))
                        continue
                    if row["trigger"] == "file":
                        cursor = triggers.interrupted(cursor)
                    if type(cursor.get("after")) in (int, float):
                        cursor["after"] = max(now, min(due, cursor["after"] - rewind))
                    self.db.execute("UPDATE workflows SET next=?,state=? WHERE id=?",
                                    (due, document(cursor, 8192), row["id"]))
            self._step_cursor = (0., 0)
        self._clock_offset = offset

    def _revoked(self, now):
        if time.monotonic() < self._sweep:
            return
        rows = self.db.execute("""
            SELECT w.id,w.latest,w.pins,w.version FROM workflows w
            LEFT JOIN workflow_runs r ON w.latest=r.id
            WHERE w.enabled=1 OR (r.id IS NOT NULL AND r.ended IS NULL AND r.control<>'revoked')
        """).fetchall()
        if rows:
            current = bindings(self.store)
            for row in rows:
                if not matches(json.loads(row["pins"]), current):
                    with self.repo.write():
                        if not self.db.execute("SELECT 1 FROM workflows WHERE id=? AND version=?",
                                               (row["id"], row["version"])).fetchone():
                            continue
                        state.revoke(self.repo, row, now)
                    self.invalidate(row["id"], rid=row["latest"])
        self._sweep = time.monotonic() + 5

    def _steps(self, now):
        self.repo.wakes.reconsider(now)
        running = [job for job in self._jobs.values() if job.run]
        if len(running) >= 4 or any(job.exclusive for job in running):
            return
        if not self.db.execute("SELECT 1 FROM workflow_steps WHERE due<=? LIMIT 1", (now,)).fetchone():
            return
        # Use the local roster only as a negative hint. Keep the original due
        # time so the very next scan after reconnection can claim the step.
        # A previously assigned health check may choose a different host.
        offline = {role for role in protocol.ROLES if self.store.resources.status(role) == "offline"}
        skip = ""
        if offline:
            marks = ",".join("?" for _ in offline)
            skip = f"""
                AND NOT (s.status='waiting_device' AND s.reason='offline'
                         AND s.role IN ({marks}) AND (s.action<>'health' OR s.attempts=0))
            """
        # Rotate the bounded scan past a page of conflicting scopes. Keep
        # live receipt checks first, irrespective of the previous page.
        rows = self.db.execute("""
            SELECT s.rowid AS position,s.* FROM workflow_steps s JOIN workflow_runs r ON s.run=r.id
            WHERE s.due<=? AND
        """ + ELIGIBLE + skip + """
            ORDER BY (s.status='running') DESC,
                (s.status<>'running' AND (s.due,s.rowid)<=(?,?)),s.due,s.rowid LIMIT 128
        """, (now, *offline, *self._step_cursor))
        self._step_cursor = (0., 0)
        pending = None
        busy = {job.recipe_slot for job in running}
        for index, row in enumerate(rows, 1):
            if index == 128:
                self._step_cursor = (row["due"], row["position"])
            if row["key"] in self._jobs or row["key"] in self._retry_after:
                continue
            # Skip decoding every queued definition behind a busy host. Keep
            # checks of earlier receipts eligible, including after a restart.
            if not row["verify"] and row["role"] in busy and row["action"] in ("build", "test"):
                continue
            job = Step(self, self.repo.run(row["run"]), row)
            if (offline and row["status"] == "waiting_device" and row["reason"] == "offline"
                    and job.waiting_on(offline)):
                continue
            # Loading reservations builds every pending recipe's definition.
            # Delay it until a candidate can actually run. Offline submissions
            # still reserve their original roots against that candidate.
            if pending is None:
                pending = list(reservations(self))
                busy.update(other.recipe_slot for other in pending)
                if sum(other.leased for other in pending) >= 4:
                    return
            if any(job.key != other.key and job.conflicts(other) for other in (*running, *pending)):
                continue
            self._launch(job)
            running.append(job)
            busy.add(job.recipe_slot)
            if len(running) >= 4 or job.exclusive:
                break

    def _triggers(self, now):
        slots = 2 - sum(not job.run for job in self._jobs.values())
        if slots <= 0:
            return
        for row in self.db.execute("""
            SELECT w.id FROM workflows w LEFT JOIN workflow_runs r ON r.id=w.latest
            WHERE w.enabled=1 AND w.next<=? AND (r.id IS NULL OR r.ended IS NOT NULL)
            ORDER BY w.next,w.id
        """, (now,)):
            key = "poll_" + row["id"]
            if key in self._jobs or key in self._retry_after:
                continue
            self._launch(Observation(self, self.repo.flow(row["id"])))
            slots -= 1
            if not slots:
                break

    def _run(self):
        while not self.stopped.is_set():
            self.wake.clear()
            try:
                with self.store.lock:
                    if self.stopped.is_set():
                        break
                    now = time.time()
                    monotonic = time.monotonic()
                    self._retry_after = {k: t for k, t in self._retry_after.items() if t > monotonic}
                    self._clock(now, monotonic)
                    self._recover(now)
                    self._revoked(now)
                    self._steps(now)
                    self._triggers(now)
            except Exception:
                self._warn()
            self.wake.wait(1)
