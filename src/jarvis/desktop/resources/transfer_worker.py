"""Bounded parallel transfers with one serialized durable queue."""
from __future__ import annotations

from contextlib import nullcontext
import queue
import threading
import time
import unicodedata

from ...resources.protocol import ResourceError, cancel_digest, expect, guarded, pinned
from .browser_data import path_module
from .transfer_engine import Engine
from .transfer_store import ACTIVE, FINISHED, WAITING, Store, batch_action

_RETRY = (2, 6, 20)
# Leave channels, file descriptors and memory for browsing and other tools.
_LANES = 2


class _Stop(Exception):
    pass


class _Yield(Exception):
    pass


def _tree(role, path):
    # Compare whole components, including a drive/root. Be conservative on
    # case-insensitive volumes even when mounted by a Linux server.
    mod = path_module(path)
    normalized = mod.normpath(path).replace(mod.sep, "/").rstrip("/")
    return role + "\0" + unicodedata.normalize("NFC", normalized.casefold()) + "/"


def _claims(job):
    # The destination name can change during collision handling, or a merge
    # can write anywhere inside the folder. Reserve the entire subtree.
    roots = {_tree(job.target, job.directory)}
    roots.update(_tree(job.source, path) for path in job.paths)
    return tuple(roots)


class _Reservations:
    """Build a component tree for one admission pass, including earlier waiters."""

    def __init__(self):
        self.root = {}

    def add(self, trees):
        for path in trees:
            node = self.root
            for part in path[:-1].split("/"):
                if None in node:  # An ancestor already reserves this branch.
                    break
                node = node.setdefault(part, {})
            else:
                node.clear()
                node[None] = True

    def conflicts(self, trees):
        for path in trees:
            node = self.root
            for part in path[:-1].split("/"):
                if None in node:
                    return True
                node = node.get(part)
                if node is None:
                    break
            else:
                return True  # Equal to or above an existing reservation.
        return False


class Worker:
    """Own one exclusive journal, including while both RPCs are in flight.

    The scheduler and lanes hold the same lock for all job and SQLite access.
    Only a device request can run outside it. Posting a Qt control never waits
    for that lock, even during a disk flush or an unavailable device.
    """

    def __init__(self, hub, emit):
        self.hub = hub
        self.emit = emit
        self.events = queue.Queue()
        self.stopped = threading.Event()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._lanes = []
        self._ready = {}
        self._aborts = {}
        self.jobs = {}
        self.due = {}
        self.store = None
        self.thread = threading.Thread(target=self._run, name="Jarvis transfers", daemon=True)

    def post(self, *event):
        self.events.put(event)
        self._wake.set()

    def _active(self, job):
        return next((lane for lane in self._lanes if lane.job is job), None)

    def _snapshot(self, job):
        data = job.snapshot()
        # A failed commit can look like a retryable I/O error even though
        # the target was published. Keep receipt recovery a single-job action.
        if job.status in ("paused", "failed"):
            try:
                if self._cancel_error(job):
                    data["unconfirmed"] = True
            except (TypeError, ValueError):
                # A missing or malformed entry cannot authorize a batch or
                # prevent restoration of other, independent jobs.
                data["unconfirmed"] = True
        return data

    def report(self, job, results=None):
        data = self._snapshot(job)
        if job.status == "running":
            lane = self._active(job)
            lane.reported = time.monotonic()
            data.update(speed=lane.speed, sampled=lane.last_byte, activity=lane.activity)
        self.emit(("job", data, results))

    def _save(self, job, results=None):
        self.store.save(job)
        self.report(job, results)

    def _control(self, event):
        op, *args = event
        if op == "stop":
            raise _Stop
        if op == "enqueue":
            job = args[0]
            self.jobs[job.id] = job
            self._ready[job.id] = _claims(job)
            self._save(job)
            return
        if op == "clear":
            self._prune(0)
            return
        if op == "batch":
            action, groups = args
            if action in ("pause", "resume", "retry"):
                # Recheck under the journal lock, in original enqueue order.
                # A delayed Continue must not become a retry after a failure.
                for group, job in self.jobs.items():
                    if group in groups and batch_action(self._snapshot(job)) == action:
                        self._control(("pause" if action == "pause" else "resume", group))
            return
        job = self.jobs.get(args[0])
        if op == "cleanup":
            if job and job.status == "cancelled" and job.transfer:
                # Leave the durable state cancelled. A crash cannot turn
                # manual cleanup into a resumable copy.
                job.status = "cancelling"
                self._aborts[job.id] = (_claims(job), True)
                self.report(job)
            return
        if not job or job.status in FINISHED:
            return
        lane = self._active(job)
        if op == "cancel" and job.status != "cancelling":
            job.status = "cancelling"
            if not lane:
                self._ready.pop(job.id, None)
                self.due.pop(job.id, None)
                if not job.transfer:
                    job.status = "cancelled"
                    job.error = "uncertain" if job.intent else ""
                    job.intent = ""
                    self._finish(job)
                    return
                self._aborts[job.id] = (_claims(job), False)
        elif op == "pause" and job.status in ("running", "queued", "retrying"):
            self._ready.pop(job.id, None)
            job.status = "pausing" if lane else "paused"
        elif op == "resume" and job.status in ("paused", "failed", "retrying") and not job.intent:
            job.status, job.error, job.attempts = "queued", "", 0
        elif op == "resolve" and job.status in WAITING:
            _, token, choice, batch = args
            if token != job.prompt.get("token"):
                return
            if job.status == "confirm":
                if choice != "move":
                    return
                job.prompt = {}
            else:
                kind = job.prompt["kind"]
                if choice not in ("rename", "skip", {"file": "replace", "dir": "merge"}.get(kind)):
                    return
                job.choice = choice
                if batch:
                    job.policies[kind] = choice
            job.status = "queued"
        else:
            return
        if lane and job.status in ("pausing", "cancelling"):
            lane.interrupt.set()
        self.due.pop(job.id, None)
        if job.status == "queued":
            self._ready[job.id] = _claims(job)
        self._save(job)

    def _drain(self):
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                return
            self._control(event)

    def _cancel_error(self, job):
        if job.intent:
            return "uncertain"
        if job.transfer and job.phase == "copy" and job.position < job.count:
            # A lost commit acknowledgement may hide a published destination.
            if self.store.get(job, job.position).state == "committing":
                return "uncertain"
        return ""

    def _finish(self, job):
        job.prompt, job.versions = {}, {}
        if job.status != "cancelled":
            job.transfer = ""
        results, job.results = job.results, []
        self._save(job, results)
        self._prune(200)

    def _prune(self, keep):
        finished = [j for j in self.jobs.values() if j.status in FINISHED and not (keep and j.transfer)]
        for job in finished[:max(0, len(finished) - keep)]:
            self.store.forget(job)
            self.jobs.pop(job.id)
            self.emit(("forget", job.id))

    def _take(self, *, cleaning=None):
        # A lane at a safe checkpoint may service pending cleanup on its
        # own paths. Every other live reservation remains in effect.
        reserved = _Reservations()
        for lane in self._lanes:
            if lane is not cleaning:
                reserved.add(lane.trees)
                reserved.add(lane.cleaning)
        for key, (trees, cleanup) in self._aborts.items():
            if not reserved.conflicts(trees):
                del self._aborts[key]
                return self.jobs[key], trees, cleanup
            reserved.add(trees)
        if cleaning is not None:
            return None
        # New work can pass blocked jobs only on independent paths. Reserve
        # *every* skipped claim so chains of conflicts also stay FIFO.
        for key, trees in self._ready.items():
            if not reserved.conflicts(trees):
                del self._ready[key]
                return self.jobs[key], trees, False
            reserved.add(trees)
        return None

    def _schedule(self):
        now = time.monotonic()
        for key, when in list(self.due.items()):
            if when <= now:
                del self.due[key]
                self._ready[key] = _claims(self.jobs[key])
        while self._ready or self._aborts:
            idle = next((lane for lane in self._lanes if lane.job is None), None)
            if idle is None and len(self._lanes) >= _LANES:
                break
            request = self._take()
            if not request:
                break
            if idle is None:
                idle = _Lane(self)
                self._lanes.append(idle)
            idle.start(*request)
        delay = max(0., min(self.due.values()) - now) if self.due else None
        for lane in self._lanes:
            if lane.job and lane.job.status == "running" and lane.activity:
                if now - lane.reported >= .25:
                    self.report(lane.job)
                delay = min(delay, .25) if delay is not None else .25
        return delay

    def _restore(self):
        for job in self.store.load():
            self.jobs[job.id] = job
            if job.intent and job.status not in FINISHED:
                job.status, job.error = "failed", "uncertain"
                self.store.save(job)
            elif job.status in ACTIVE:
                if job.status == "cancelling":
                    job.status = "cancelled"
                    job.error = self._cancel_error(job) or ("abort_pending" if job.transfer else "")
                    job.versions, job.results, job.prompt = {}, [], {}
                else:
                    job.status, job.error = "paused", "interrupted"
                self.store.save(job)
            self.emit(("restored", self._snapshot(job)))
        self._prune(200)

    def _shutdown(self, *, failed=False):
        if self.stopped.is_set():
            return
        self.stopped.set()
        for lane in self._lanes:
            lane.interrupt.set()
            lane.wake.set()
        self._wake.set()
        if failed:
            self.emit(("storage",))

    def _run(self):
        with self._lock:
            try:
                self.store = Store(self.hub.root, shared=True)
                self._restore()
                while not self.stopped.is_set():
                    self._wake.clear()
                    self._drain()
                    delay = self._schedule()
                    self._lock.release()
                    try:
                        self._wake.wait(delay)
                    finally:
                        self._lock.acquire()
            except _Stop:
                self._shutdown()
            except Exception:
                # Never proceed without a durable checkpoint.
                self._shutdown(failed=True)
            finally:
                if self.store:
                    self.store.close()


class _Lane:
    """Keep one transfer's mutable state and interruption token private."""

    def __init__(self, worker):
        self.worker = worker
        self.store = worker.store
        self.wake = threading.Event()
        self.interrupt = threading.Event()
        self.job = None
        self.trees = self.cleaning = ()
        threading.Thread(target=self._run, name="Jarvis transfer I/O", daemon=True).start()

    def start(self, job, trees, cleanup):
        self.job, self.trees, self.cleanup = job, trees, cleanup
        self.interrupt.clear()
        self.activity = ""
        self.speed = self.last_byte = self.sample = 0
        self.started = None
        self.saved = self.reported = time.monotonic()
        if job.status != "cancelling":
            job.status, job.error = "running", ""
            self.worker._save(job)
        self.wake.set()

    def checkpoint(self, job):
        self.worker._drain()
        if job.status != "running":
            raise _Yield
        if time.monotonic() - self.reported >= .15:
            self.worker.report(job)

    def call(self, job, role, action, params, data=b"", *, intent=False):
        abort = action == "files.abort" and job.status == "cancelling"
        if not abort:
            try:
                self.checkpoint(job)
                # Never run someone else's cleanup inside a journal cursor
                # or between persisting a mutation intent and sending it.
                if not intent and self.worker._aborts:
                    self._flush_abort()
                    self.checkpoint(job)
            except _Yield:
                if intent:
                    job.intent = ""  # control received before dispatch
                raise
        pins = {role: job.pins[role]} if abort else job.pins
        worker = self.worker
        if self.activity:
            worker._wake.set()
        worker._lock.release()
        try:
            cancellation = cancel_digest(self.interrupt) if action == "files.digest" else nullcontext()
            with guarded(lambda: not worker.stopped.is_set()), pinned(pins), cancellation:
                for peer in pins:
                    expect(peer, worker.hub.binding(peer))
                return worker.hub.call(role, action, params, data)
        except ResourceError:
            raise
        except Exception:
            # We cannot know whether a mutation reached its device.
            raise ResourceError("uncertain") from None
        finally:
            worker._lock.acquire()
            # Shutdown can close the journal while a peer is still replying.
            # The write-ahead marker belongs to the next launch in that case.
            if worker.stopped.is_set():
                raise _Stop

    def transferred(self, job, delta):
        now = time.monotonic()
        self.activity = ""
        if delta:
            self.sample += delta
            self.last_byte = now
            job.attempts = 0
        if self.started is None:
            self.started = now
        elapsed = now - self.started
        if elapsed >= .3 and self.sample:
            rate = self.sample / elapsed
            self.speed = rate if not self.speed else .65 * self.speed + .35 * rate
            self.sample, self.started = 0, now
        if now - self.saved >= .5:
            self.store.save(job)
            self.saved = now

    def _cancel(self, job, cleanup):
        if not cleanup:
            job.error = self.worker._cancel_error(job)
        elif job.error == "abort_pending":
            job.error = ""
        job.intent = ""
        if job.transfer:
            try:
                answer, _ = self.call(job, job.target, "files.abort", {"transfer": job.transfer})
                if not isinstance(answer, dict) or answer.get("ok") is not True:
                    raise ResourceError("uncertain")
                job.transfer = ""
            except ResourceError:
                # Retain only the original registration's handle for explicit retry.
                job.error = job.error or "abort_pending"
        job.status = "cancelled"
        if cleanup:
            self.store.save(job)
            self.worker.emit(("cleanup", job.snapshot()))
        else:
            self.worker._finish(job)

    def _flush_abort(self):
        # A paused stage may share the current destination. Service one at
        # a safe RPC boundary, holding both reservations until it settles.
        request = self.worker._take(cleaning=self)
        if request:
            job, self.cleaning, cleanup = request
            try:
                self._cancel(job, cleanup)
            finally:
                self.cleaning = ()
                self.worker._wake.set()

    def _execute(self):
        job = self.job
        if job.status == "running":
            try:
                Engine(self, job).run()
            except _Yield:
                pass
            except ResourceError as exc:
                if job.intent:
                    job.status, job.error = "failed", "uncertain"
                elif job.status == "running":
                    if exc.code == "changed" and job.choice:
                        # A stale prompt must never authorize a different target.
                        job.policies[job.prompt["kind"]] = "ask"
                        job.prompt, job.choice = {}, ""
                    job.error = exc.code
                    if exc.code in ("offline", "timeout", "uncertain", "busy") and job.attempts < len(_RETRY):
                        job.status = "retrying"
                        self.worker.due[job.id] = time.monotonic() + _RETRY[job.attempts]
                        job.attempts += 1
                    else:
                        job.status = "failed"
            except (ValueError, TypeError, KeyError, AttributeError, UnicodeError, OverflowError):
                job.status, job.error = "failed", "uncertain" if job.intent else "invalid"
        if job.status == "cancelling":
            self._cancel(job, self.cleanup)
            return
        if job.status == "pausing":
            job.status = "paused"
        if job.status in FINISHED:
            self.worker._finish(job)
        else:
            self.worker._save(job)

    def _run(self):
        while True:
            self.wake.wait()
            with self.worker._lock:
                self.wake.clear()
                if self.worker.stopped.is_set():
                    return
                try:
                    self._execute()
                except _Stop:
                    self.worker._shutdown()
                    return
                except Exception:
                    self.worker._shutdown(failed=True)
                    return
                finally:
                    self.job = None
                    self.trees = ()
                    self.worker._wake.set()
