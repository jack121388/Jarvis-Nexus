"""Bounded in-process scheduler. No external timers or background commands."""

import json
import logging
import threading
import time

from . import _workflow_state as state
from ._workflow_jobs import ELIGIBLE, Observation, Step
from .store import bindings, matches


class Scheduler:
    def __init__(self, repo, dispatch):
        self.repo, self.dispatch = repo, dispatch
        self.store, self.db = repo.store, repo.db
        self.wake, self.stopped = threading.Event(), threading.Event()
        self._jobs = {}
        self._retry_after = {}
        self._step_cursor = (0., 0)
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
            SELECT key,run,id FROM workflow_steps WHERE lease<>''
        """).fetchall()
        for row in rows:
            if row["key"] not in self._jobs:
                with self.repo.write():
                    self.db.execute("""
                        UPDATE workflow_steps SET lease='',verify=1,due=?,reason='interrupted'
                        WHERE key=?
                    """, (now, row["key"]))
                    self.repo.log(row["run"], now, "interrupted", row["id"])
                    state.reconcile(self.repo, row["run"], now, force=True)

    def _revoked(self, now):
        if time.monotonic() < self._sweep:
            return
        rows = self.db.execute("""
            SELECT w.id,w.latest,w.pins FROM workflows w
            LEFT JOIN workflow_runs r ON w.latest=r.id
            WHERE w.enabled=1 OR (r.id IS NOT NULL AND r.ended IS NULL AND r.control<>'revoked')
        """).fetchall()
        if rows:
            current = bindings(self.store)
            for row in rows:
                if not matches(json.loads(row["pins"]), current):
                    with self.repo.write():
                        state.revoke(self.repo, row, now)
                    self.invalidate(row["id"], rid=row["latest"])
        self._sweep = time.monotonic() + 5

    def _steps(self, now):
        running = [job for job in self._jobs.values() if job.run]
        if len(running) >= 4 or any(job.exclusive for job in running):
            return
        # A lost connection while checking a submitted recipe cannot release
        # its workspace. An offline step that never submitted holds no scope.
        pending = []
        for row in self.db.execute("""
            SELECT * FROM workflow_steps
            WHERE run IN (SELECT id FROM workflow_runs WHERE ended IS NULL)
            AND lease='' AND action IN ('build','test','service')
            AND (status='running' OR (status='waiting_device' AND verify=1 AND action<>'service'))
        """):
            if row["status"] == "waiting_device" and not json.loads(row["checkpoint"]).get("sent"):
                continue
            pending.append(Step(self, self.repo.run(row["run"]), row))
        # Rotate the bounded scan past a page of conflicting scopes. Keep
        # live receipt checks first, irrespective of the previous page.
        rows = self.db.execute("""
            SELECT s.rowid AS position,s.* FROM workflow_steps s JOIN workflow_runs r ON s.run=r.id
            WHERE s.due<=? AND
        """ + ELIGIBLE + """
            ORDER BY (s.status='running') DESC,
                (s.status<>'running' AND (s.due,s.rowid)<=(?,?)),s.due,s.rowid LIMIT 128
        """, (now, *self._step_cursor))
        self._step_cursor = (0., 0)
        for index, row in enumerate(rows, 1):
            if index == 128:
                self._step_cursor = (row["due"], row["position"])
            if row["key"] in self._jobs or row["key"] in self._retry_after:
                continue
            job = Step(self, self.repo.run(row["run"]), row)
            if any(job.key != other.key and job.conflicts(other) for other in (*running, *pending)):
                continue
            self._launch(job)
            running.append(job)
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
                    self._recover(now)
                    self._revoked(now)
                    self._steps(now)
                    self._triggers(now)
            except Exception:
                self._warn()
            self.wake.wait(1)
