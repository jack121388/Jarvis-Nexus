"""Single-writer scheduler and a bounded, independently interruptible RPC lane."""
from __future__ import annotations

import queue
import threading
import time
from contextlib import nullcontext

from ...resources.protocol import ResourceError, cancel_digest, expect, pinned
from .transfer_engine import Engine
from .transfer_store import ACTIVE, FINISHED, WAITING, Store

_RETRY = (2, 6, 20)


class _Stop(Exception):
    pass


class _Yield(Exception):
    pass


def _rpc_lane(hub, requests, replies, stopped, interrupt):
    while True:
        request = requests.get()
        if request is None or stopped.is_set():
            return
        pins, role, action, params, data = request
        try:
            cancellation = cancel_digest(interrupt) if action == "files.digest" else nullcontext()
            with pinned(pins), cancellation:
                for peer in pins:
                    expect(peer, hub.binding(peer))
                result = hub.call(role, action, params, data)
            replies.put(("result", result, ""))
        except ResourceError as exc:
            replies.put(("result", None, exc.code))
        except Exception:
            # We cannot know if a mutation reached its device.
            replies.put(("result", None, "uncertain"))


class Worker:
    def __init__(self, hub, emit):
        self.hub = hub
        self.emit = emit
        self.events = queue.Queue()
        self.requests = queue.Queue(1)
        self.stopped = threading.Event()
        self.interrupt = threading.Event()
        self.jobs = {}
        self.due = {}
        self.aborts = []
        self.current = None
        self.store = None
        self.thread = threading.Thread(target=self._run, name="Jarvis transfers", daemon=True)

    def post(self, *event):
        self.events.put(event)

    def report(self, job, results=None):
        data = job.snapshot()
        if job.status == "running":
            self.reported = time.monotonic()
            data.update(speed=self.speed, sampled=self.last_byte, activity=self.activity)
        self.emit(("job", data, results))

    def _save(self, job, results=None):
        self.store.save(job)
        self.report(job, results)

    def _control(self, event):
        op, *args = event
        if op == "stop":
            self.interrupt.set()
            raise _Stop
        if op == "enqueue":
            job = args[0]
            self.jobs[job.id] = job
            self._save(job)
            return
        if op == "clear":
            self._prune(0)
            return
        job = self.jobs.get(args[0])
        if op == "cleanup":
            if job and job.status == "cancelled" and job.transfer:
                # The durable state stays cancelled until cleanup succeeds.
                # A crash here must never turn this into a resumable copy.
                job.status = "cancelling"
                self.aborts.append((job, True))
                self.report(job)
            return
        if not job or job.status in FINISHED:
            return
        if op == "cancel" and job.status != "cancelling":
            job.status = "cancelling"
            if self.current is not job:
                self.due.pop(job.id, None)
                if not job.transfer:
                    self._cancel(job)
                    self._finish(job)
                    return
                self.aborts.append((job, False))
        elif op == "pause" and job.status in ("running", "queued", "retrying"):
            job.status = "pausing" if self.current is job else "paused"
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
        if job is self.current and job.status in ("pausing", "cancelling"):
            self.interrupt.set()
        self.due.pop(job.id, None)
        self._save(job)

    def _drain(self):
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                return
            self._control(event)

    def checkpoint(self, job):
        self._drain()
        self._flush_aborts()
        if job.status != "running":
            raise _Yield
        if time.monotonic() - self.reported >= 0.15:
            self.report(job)

    def call(self, job, role, action, params, data=b"", *, intent=False):
        abort = action == "files.abort" and job.status == "cancelling"
        if not abort:
            try:
                self.checkpoint(job)
            except _Yield:
                if intent:
                    job.intent = ""  # control received before dispatch
                raise
        pins = {role: job.pins[role]} if abort else job.pins
        self.requests.put((pins, role, action, params, data))
        # Process controls and journal new jobs even during a long digest. The
        # result of an in-flight mutation must be recorded before yielding.
        while True:
            try:
                event = self.events.get(timeout=.25)
            except queue.Empty:
                if job.status == "running" and self.activity:
                    self.report(job)
                continue
            if event[0] == "result":
                _, result, error = event
                if error:
                    raise ResourceError(error)
                return result
            self._control(event)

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

    def _cancel_error(self, job):
        if job.intent:
            return "uncertain"
        if job.transfer and job.phase == "copy" and job.position < job.count:
            # An abort acknowledges cleanup even if publication succeeded.
            # Do not promise that the destination is absent after a lost ack.
            if self.store.get(job, job.position).state == "committing":
                return "uncertain"
        return ""

    def _cancel(self, job, *, cleanup=False):
        if not cleanup:
            job.error = self._cancel_error(job)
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
                # Keep the opaque handle in the private journal for manual
                # cleanup, bound only to the original receiving registration.
                job.error = job.error or "abort_pending"
        job.status = "cancelled"

    def _flush_aborts(self):
        # Inactive jobs may own a paused stage. Release it at the next RPC
        # boundary instead of waiting for a different large transfer to finish.
        while self.aborts:
            job, cleanup = self.aborts.pop()
            self._cancel(job, cleanup=cleanup)
            if cleanup:
                self.store.save(job)
                # Refresh the row without firing completion callbacks again.
                self.emit(("cleanup", job.snapshot()))
            else:
                self._finish(job)

    def _finish(self, job):
        job.prompt, job.versions = {}, {}
        if job.status != "cancelled":
            job.transfer = ""
        results, job.results = job.results, []
        self._save(job, results)
        self._prune(200)

    def _execute(self, job):
        self.current = job
        self.interrupt.clear()
        self.activity = ""
        self.speed = self.last_byte = self.sample = 0
        self.started = None
        self.saved = time.monotonic()
        if job.status != "cancelling":
            job.status, job.error = "running", ""
            self._save(job)
            try:
                Engine(self, job).run()
            except _Yield:
                pass
            except ResourceError as exc:
                if job.intent:
                    job.status, job.error = "failed", "uncertain"
                elif job.status == "running":
                    if exc.code == "changed" and job.choice:
                        # A stale prompt must never silently authorize a different
                        # target on the user's next manual retry.
                        job.policies[job.prompt["kind"]] = "ask"
                        job.prompt, job.choice = {}, ""
                    job.error = exc.code
                    if exc.code in ("offline", "timeout", "uncertain", "busy") and job.attempts < len(_RETRY):
                        job.status = "retrying"
                        self.due[job.id] = time.monotonic() + _RETRY[job.attempts]
                        job.attempts += 1
                    else:
                        job.status = "failed"
            except (ValueError, TypeError, KeyError, AttributeError, UnicodeError, OverflowError):
                job.status, job.error = "failed", "uncertain" if job.intent else "invalid"
        if job.status == "cancelling":
            self._cancel(job)
        elif job.status == "pausing":
            job.status = "paused"
        if job.status in FINISHED:
            self._finish(job)
        else:
            self._save(job)
        self.current = None

    def _prune(self, keep):
        finished = [job for job in self.jobs.values() if job.status in FINISHED and not (keep and job.transfer)]
        for job in finished[:max(0, len(finished) - keep)]:
            self.store.forget(job)
            self.jobs.pop(job.id)
            self.emit(("forget", job.id))

    def _next(self):
        self._drain()
        self._flush_aborts()
        now = time.monotonic()
        timeout = None
        for job in self.jobs.values():
            if job.status == "queued":
                return job
            if job.status == "retrying":
                delay = self.due[job.id] - now
                if delay <= 0:
                    self.due.pop(job.id)
                    return job
                timeout = min(delay, timeout) if timeout else delay
        try:
            self._control(self.events.get(timeout=timeout))
        except queue.Empty:
            pass
        return None

    def _run(self):
        try:
            self.store = Store(self.hub.root)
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
                self.emit(("restored", job.snapshot()))
            self._prune(200)
            lane = self.hub, self.requests, self.events, self.stopped, self.interrupt
            threading.Thread(target=_rpc_lane, args=lane,
                             name="Jarvis transfer I/O", daemon=True).start()
            while True:
                job = self._next()
                if job is not None:
                    self._execute(job)
        except _Stop:
            pass
        except Exception:
            # Never proceed without a durable checkpoint.
            self.emit(("storage",))
        finally:
            self.stopped.set()
            try:
                self.requests.put_nowait(None)
            except queue.Full:
                pass
            if self.store:
                self.store.close()
