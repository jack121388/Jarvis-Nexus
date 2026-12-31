"""A cancellable foreground demonstration or replay. No Qt objects on the OS adapter thread."""
from __future__ import annotations

from copy import deepcopy
from queue import SimpleQueue
from threading import Event, Lock, Thread, Timer
from time import monotonic

from . import teaching
from .teaching_common import CANCELLED, FAILED, MAX_ROWS, MAX_SECONDS, TIMEOUT, TeachingError


_ACTIVE = Lock()


class Job:
    def __init__(self, app, steps=None, rows=None):
        self.app = app
        self.recording = steps is None
        self.steps = deepcopy(steps)
        self.rows = deepcopy(rows)
        self.stop = Event()
        self.cancel = Event()
        self.events = SimpleQueue()
        self.started = monotonic()
        self.count = self.completed = 0

    def start(self):
        self.started = monotonic()
        Thread(target=self._run, daemon=True, name="JarvisLesson").start()

    def _recorded(self, step):
        # Never attach captured values to progress events.
        self.count += 1
        self.events.put(("step", self.count))

    def _verified(self, step):
        self.events.put(("step", step))

    def _ready(self):
        self.events.put(("ready", self.completed + 1))

    def _preflight(self):
        # Reject stale or malformed jobs before acquiring any accessibility handle.
        if type(self.rows) not in (list, tuple) or not 1 <= len(self.rows) <= MAX_ROWS:
            raise TeachingError(FAILED)
        self.steps = teaching.validate(self.app, self.steps)
        for row in self.rows:
            if self.cancel.is_set():
                raise TeachingError(CANCELLED)
            if type(row) not in (tuple, list) or len(row) != 2:
                raise TeachingError(FAILED)
            params, expected = row
            if type(expected) is not str or teaching.evaluate(self.app, self.steps, params) != expected:
                raise TeachingError(FAILED)

    def _run(self):
        if not _ACTIVE.acquire(blocking=False):
            self.events.put(("finished", (None, "请先停止进行中的任务", 0)))
            return
        deadline = Timer(MAX_SECONDS, self.cancel.set)
        deadline.daemon = True
        captured, error = None, ""
        try:
            deadline.start()
            if self.cancel.is_set():
                raise TeachingError(CANCELLED)
            if not self.recording:
                self._preflight()
            with teaching.Session(self.app) as session:
                if self.recording:
                    steps = session.record(self.stop, self.cancel, self._recorded, self._ready)
                    captured = teaching.validate(self.app, steps)
                else:
                    for params, expected in self.rows:
                        if self.cancel.is_set():
                            raise TeachingError(CANCELLED)
                        actual = session.replay(self.steps, params, self.cancel, self._verified, self._ready)
                        if actual != expected:
                            raise TeachingError(FAILED)
                        self.completed += 1
        except TeachingError as exc:
            error = exc.key
        except Exception:
            # OS errors may contain local paths or accessibility metadata.
            error = "执行失败"
        finally:
            deadline.cancel()
            _ACTIVE.release()
            if self.cancel.is_set():
                error = TIMEOUT if monotonic() - self.started >= MAX_SECONDS else CANCELLED
            self.events.put(("finished", (None if error else captured, error, self.completed)))
