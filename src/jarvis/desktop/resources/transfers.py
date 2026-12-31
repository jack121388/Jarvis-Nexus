"""Qt boundary for the persistent device-to-device transfer queue."""
from __future__ import annotations

import secrets

from PySide6.QtCore import QObject, QTimer, Qt, Signal, Slot
from PySide6.QtWidgets import QWidget
from shiboken6 import isValid

from ...resources.protocol import ROLES, ResourceError, valid_binding
from ..i18n import tr
from .transfer_engine import require, validate
from .transfer_store import ACTIVE, FINISHED, WAITING, Job, batch_action
from .transfer_ui import Page, Prompt, failure
from .transfer_worker import Worker

__all__ = ["Manager", "Page"]


class Manager(QObject):
    changed = Signal()
    completed = Signal(str, object)
    failed = Signal(str, str)
    _event = Signal(object)

    def __init__(self, hub):
        super().__init__(hub if isinstance(hub, QObject) else None)
        self.hub = hub
        self.jobs = {}
        self.closed = self.unavailable = False
        self._worker = None
        self._pending = []
        self._dialog = None
        self._event.connect(self._receive, Qt.QueuedConnection)

    def start(self):
        if self.closed or self._worker or self.unavailable:
            return
        self._worker = Worker(self.hub, self._send)
        try:
            self._worker.thread.start()
        except RuntimeError:
            self._receive(("storage",))

    def _send(self, event):
        if not self.closed:
            try:
                self._event.emit(event)
            except RuntimeError:
                pass

    def close(self):
        self.closed = True
        if self._worker:
            self._worker.post("stop")
        if self._dialog and isValid(self._dialog):
            self._dialog.reject()

    def busy(self):
        return any(j["status"] in ACTIVE for j in self.jobs.values())

    def active_count(self):
        return sum(j["status"] in ACTIVE | WAITING | {"paused"} for j in self.jobs.values())

    def enqueue(self, source, paths, target, directory, move=False, conflict="ask", *,
                name="", version="", versions=None, expected_pins=None, parent_id=""):
        """Return a group ID immediately. No file or network I/O runs on the GUI thread."""
        self.start()
        require(not self.closed and not self.unavailable, "io")
        require(source in ROLES and target in ROLES and isinstance(paths, (tuple, list)) and paths)
        require(isinstance(name, str) and isinstance(version, str))
        require(versions is None or isinstance(versions, dict))
        pins = {role: self.hub.binding(role) for role in (source, target)}
        require(all(valid_binding(value) for value in pins.values()), "offline")
        # Selection and queueing are separated by asynchronous verification.
        # Compare the registrations we will actually persist, not a later lookup.
        if expected_pins is not None:
            require(isinstance(expected_pins, dict) and pins == expected_pins, "changed")
        require(isinstance(parent_id, str) and len(parent_id) <= 128)
        try:
            if version:
                require(len(paths) == 1 and not versions)
                versions = {paths[0]: version}
            job = Job(secrets.token_hex(16), source, list(paths), target, directory, move, conflict,
                      name, dict(versions or {}), pins, parent_id=parent_id)
            validate(job)
        except (TypeError, ValueError, OverflowError):
            raise ResourceError("invalid") from None
        self.jobs[job.id] = job.snapshot()
        self._worker.post("enqueue", job)
        self.changed.emit()
        return job.id

    def _post(self, *args):
        if self._worker and not self.closed and not self.unavailable:
            self._worker.post(*args)

    def pause(self, group):
        self._post("pause", group)

    def resume(self, group):
        self._post("resume", group)

    def retry(self, group):
        self.resume(group)

    def batch(self, action, groups):
        if action not in ("pause", "resume", "retry"):
            return
        targets = frozenset(group for group in groups if group in self.jobs
                            and batch_action(self.jobs[group]) == action)
        if targets:
            self._post("batch", action, targets)

    def cancel(self, group):
        self._post("cancel", group)

    def cleanup(self, group):
        self._post("cleanup", group)

    def clear_finished(self):
        self._post("clear")

    def resolve(self, group, choice, batch=False, *, token=None):
        job = self.jobs.get(group)
        if not job or job["status"] not in WAITING:
            return
        current = job["prompt"].get("token")
        if token is not None and token != current:
            return
        if choice == "cancel":
            self.cancel(group)
        elif choice in ("move", "rename", "merge", "skip", "replace"):
            self._post("resolve", group, current, choice, bool(batch))

    def prompt(self, group):
        job = self.jobs.get(group)
        if not self.closed and job and job["status"] in WAITING:
            if group not in self._pending and (not self._dialog or self._dialog.group != group):
                self._pending.append(group)
            self._ask()

    def _ask(self):
        if self.closed:
            return
        if self._dialog and isValid(self._dialog):
            self._dialog.raise_()
            self._dialog.activateWindow()
            return
        while self._pending:
            group = self._pending.pop(0)
            job = self.jobs.get(group)
            if job and job["status"] in WAITING:
                parent = getattr(self.hub, "window", None)
                if not isinstance(parent, QWidget) or not isValid(parent):
                    parent = None
                self._dialog = Prompt(self, job, parent)
                self._dialog.finished.connect(self._prompt_closed)
                self._dialog.show()
                return

    def _prompt_closed(self):
        if self._dialog:
            self._dialog.deleteLater()
            self._dialog = None
        QTimer.singleShot(0, self, self._ask)

    def refresh_language(self):
        if self._dialog and isValid(self._dialog):
            self._dialog.refresh_language()

    @Slot(object)
    def _receive(self, event):
        if self.closed:
            return
        op = event[0]
        if op == "storage":
            self.unavailable = True
            self._pending.clear()
            if self._dialog and isValid(self._dialog):
                self._dialog.reject()
            for group, job in self.jobs.items():
                if job["status"] not in FINISHED:
                    # The view caches non-running rows by snapshot identity.
                    self.jobs[group] = dict(job, status="failed", error="storage")
                    self.failed.emit(group, "storage")
            self.hub.notify(failure("storage"))
        elif op == "forget":
            self.jobs.pop(event[1], None)
        else:
            job = event[1]
            group, status = job["id"], job["status"]
            self.jobs[group] = job
            if (self._dialog and isValid(self._dialog) and self._dialog.group == group
                    and status not in WAITING):
                self._dialog.reject()
            if op == "cleanup" and job["cleanup"]:
                self.hub.notify(failure("abort_pending"))
            elif op == "job":
                if status in WAITING:
                    self.prompt(group)
                elif status == "done":
                    self.completed.emit(group, event[2])
                    if job["move"] and job.get("error"):
                        self.hub.notify(failure(job["error"]))
                    elif job["skipped"]:
                        self.hub.notify(tr("传输结束，已跳过 {} 项", job["skipped"]))
                    else:
                        self.hub.notify(tr("移动完成") if job["move"] else tr("传输完成"))
                elif status == "cancelled":
                    self.failed.emit(group, "cancelled")
                elif status == "failed":
                    self.failed.emit(group, job["error"])
                    self.hub.notify(failure(job["error"]))
        self.changed.emit()
