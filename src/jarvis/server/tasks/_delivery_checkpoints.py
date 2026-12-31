"""Save verified worker receipts in the same running-turn flush as their public results."""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import threading
import time

from ..codex.engine import _HIDDEN
from . import _delivery_downloads as downloads, _delivery_files as files, _snapshot_files as safety
from .journal import public, worker_id


_SLOTS = threading.BoundedSemaphore(2)


def _proof(item, result):
    # Bind the receipt, including turn, worker and file version, to one exact
    # public final message. No duplicate message text goes into storage.
    data = json.dumps([item, result], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(data.encode()).hexdigest()


def recover(db, cid, tid, turn):
    """Promote only matching worker checkpoints in Store's interruption transaction."""
    from . import deliveries

    pending = turn.pop("_deliveries", None)
    if type(pending) is not dict or pending.keys() != {"workers"}:
        return
    try:
        items = pending["workers"]
        if (turn.get("state") != "stopped" or turn.get("collaboration", "default") != "default"
                or not deliveries._valid(items) or safety.redacted(turn)
                or public(turn.get("answer"), 8192) == _HIDDEN):
            return
        # The existing worker record must confirm the exact result used to
        # collect the receipt. Never recreate a claim from result text.
        results = {}
        for agent, result in db.execute("""
            SELECT s.id,s.result FROM subagents s
            WHERE s.chat=? AND s.turn=? AND s.status='done' AND s.result<>''
            AND NOT EXISTS(SELECT 1 FROM subagent_withdrawals w
                WHERE w.chat=s.chat AND w.turn=s.turn AND w.agent=s.id AND w.active=1)
        """, (cid, tid)):
            if isinstance(result, str) and public(result, 8192) != _HIDDEN:
                results[worker_id(tid, agent)] = result
        confirmed = []
        for item in items:
            proof = item.pop("workerProof", "")
            result = results.get(item.get("worker"))
            if result and item.get("workerTurn") == tid and proof == _proof(item, result):
                confirmed.append(item)
        if confirmed:
            turn["_deliveries"] = confirmed
    except (AttributeError, TypeError, ValueError, KeyError):
        # Damaged metadata must not prevent recovery of the conversation.
        return


class Checkpoint:
    """All transitions hold Store.lock. Only the pinned file reads run outside that lock."""

    def __init__(self, reports, store, cid, tid, turn, evidence, flush):
        self.reports, self.store = reports, store
        self.cid, self.tid, self.turn = cid, tid, turn
        self.evidence, self.flush = evidence, flush
        self.version = 0
        self.worker = None

    def clear(self):
        self.version += 1
        self.turn.pop("_deliveries", None)

    def changed(self, agent, new):
        # A status correction, withdrawal or a second claimant immediately
        # retires the old proof, even while a disk check is still in flight.
        previous = self.turn.get("_deliveries", {}).get("workers", ())
        self.clear()
        if previous:
            worker = worker_id(self.tid, agent)
            conflicts = set()
            if new and new[2]:
                for binary in (False, True):
                    conflicts.update(Path(p) for p in files.nominated(
                        self.reports.cwd, new[0], worker=True, downloads=binary))
            keep = [it for it in previous if it["worker"] != worker
                    and Path(it["path"]) not in conflicts
                    and hash(Path(it["path"])) not in self.reports.excluded]
            if keep:
                self.turn["_deliveries"] = {"workers": keep}
        if self.worker is not None or not any(done for _, _, done in self.reports.answers.values()):
            return
        try:
            self.worker = threading.Thread(target=self._verify, name="worker-delivery", daemon=True)
            self.worker.start()
        except (RuntimeError, OSError):
            self.worker = None  # The ordinary final collection will still run.

    def _live(self):
        task = self.evidence.task
        # A stop or engine return closes the observation window. An already
        # reported result can still be verified during snapshot finalization.
        # The terminal write owns the turn as soon as it acquires Store.lock.
        return (self.reports.current and self.store.running.get(self.cid) is task
                and task.final is None and self.turn.get("state") == "running")

    def _verify(self):
        from . import deliveries

        try:
            while True:
                with self.store.lock:
                    if not self._live():
                        return
                if not _SLOTS.acquire(timeout=.25):
                    continue
                try:
                    with self.store.lock:
                        if not self._live():
                            return
                        version = self.version
                        existing = self.turn.get("_deliveries", {}).get("workers", ())
                        if len(existing) >= files.MAX_FILES:
                            return
                        report = deliveries.Reports(self.reports.cwd)
                        report.answers = self.reports.answers.copy()
                        report.excluded = self.reports.excluded.copy()
                        # A completed worker fixes its own time window. Never
                        # finish the parent evidence or publish a running result.
                        end = self.evidence.ended or self.reports.ended or time.time_ns()
                        evidence = replace(self.evidence, ended=end)
                        turn = dict(self.turn, state="stopped", tools=[dict(t) for t in self.turn["tools"]])
                    items = deliveries.record(self.store, self.cid, self.tid, turn, report.cwd,
                                              evidence=evidence, reports=report,
                                              skip={Path(item["path"]) for item in existing})
                    results = {worker_id(self.tid, agent): answer
                               for agent, (answer, _, done) in report.answers.items() if done}
                    for item in items:
                        item["workerProof"] = _proof(item, results[item["worker"]])
                finally:
                    _SLOTS.release()
                with self.store.lock:
                    if not self._live():
                        return
                    if version != self.version:
                        continue
                    if (items and not safety.redacted(self.turn)
                            and downloads.consistent(self.store, evidence, self.cid, self.tid,
                                                     evidence.capture.project, self.turn)):
                        batch = [*existing, *items][:files.MAX_FILES]
                        if deliveries._valid(batch):
                            # Older versions strip this private field and
                            # accept only lists, even after a late completion.
                            self.turn["_deliveries"] = {"workers": batch}
                            self.flush()
                    self.worker = None
                    return
        except Exception:
            # An optional receipt can never fail, retry or release a turn.
            # Its terminal collection will perform a separate full check.
            return
        finally:
            with self.store.lock:
                if self.worker is threading.current_thread():
                    self.worker = None
