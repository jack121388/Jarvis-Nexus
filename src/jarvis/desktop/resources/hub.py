"""Desktop owner for the enrolled resource host and its native tools."""
from __future__ import annotations

from collections import deque
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import secrets
import threading
import time
import weakref

from PySide6.QtCore import QObject, QMimeData, QSettings, QTimer, QUrl, Qt, Signal, Slot
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from ...resources import protocol
from ...resources.host import Host
from ...resources.protocol import ResourceError
from ..i18n import tr
from ..remote import access
from ..services.connection import settings_directory
from .clipbridge import Bridge
from .labels import error_text
from .transfers import Manager

_ROUTES = ("server", "connected", "direct", "relay")
_MOVE = "application/x-jarvis-queue-id"
_PATHS = "application/x-jarvis-paths+json"
_calls = ContextVar("resource_job_calls", default=None)


@dataclass(repr=False)
class _Calls:
    hub: Hub
    pins: dict[str, str]
    used: set[str] = field(default_factory=set)


class Hub(QObject):
    changed = Signal()
    _resolved = Signal(object)

    def __init__(self, window, scope, transport):
        super().__init__(window)
        self.window, self.scope, self.transport = window, scope, transport
        self.role = window.s.data["device"]
        self.root = settings_directory() / "resources" / protocol.binding(scope)
        self._consent = access.consent(window.s.api.base, scope)
        self.dialog = self._copy = None
        self._current = {}
        self._seen = {}
        self._previews = set()
        self._paired = None
        self._closed = False
        self._jobs = deque()
        self._lock = threading.Lock()
        self._workers = 0
        self._resolved.connect(self._finish, Qt.QueuedConnection)
        self.host = Host(self.root / "services", self.role, transport)
        self.files = self.clipboard = None
        try:
            self.transport.set_host(self.host, scope)
            self.files = Manager(self)
            self.clipboard = Bridge(self, self.host.services["clipboard"])
            self._timer = QTimer(self, interval=1000)
            self._timer.timeout.connect(self.refresh)
            self.refresh()
            self._timer.start()
            self.files.start()
        except BaseException:
            self.shutdown()
            raise

    def binding(self, role):
        return self.host.binding(role)

    def route(self, role):
        if not self.host.enabled:
            return "denied"
        return self.transport.status(role) if role != self.role else "connected"

    def roles(self):
        return {role: record[0] in _ROUTES for role, record in self._current.items()}

    def features(self, role):
        record = self._current.get(role)
        return list(record[2]) if record and record[0] in _ROUTES else []

    def last_seen(self, role):
        return self._seen.get(role, 0)

    def call(self, role, action, params, data=b""):
        calls = _calls.get()
        if calls is not None and calls.hub is self:
            # A destination absent at submit time cannot be supplied by a
            # newly paired device while the job waits for a free worker.
            if role not in calls.pins:
                raise ResourceError("offline")
            calls.used.add(role)
        return self.host.call(role, action, params, data)

    def refresh(self):
        if self._closed:
            return
        w, peer = self.window, protocol.SIBLING[self.role]
        active = (not w._locked and not w._closed and not w.s.authorization_lost
                  and self.scope == access.scope_of(w.s.data)
                  and w.remote.sharing_requested and not w.remote.revocation_pending)
        # Existing local and remote leases stop even while deletion is blocked.
        revoked = self._consent.revoked
        active = active and access.enabled(w.s.api.base, self.scope, expected=self._consent)
        self.host.set_enabled(active, revoked=revoked)
        signals = w.s.data.get("resources") or {}
        pair = w.s.data.get("pairedDevice")
        if w.s.online and "pairedDevice" in w.s.data:
            confirmed = pair.get("binding") if isinstance(pair, dict) and pair.get("id") == peer else None
            if self._paired is not None and self._paired != confirmed:
                self._clear_registration(peer)
            self._paired = confirmed
        current = {}
        now = int(time.time())
        for role in ("server", "windows", "mac"):
            if role == peer and not self._paired:
                continue
            route, registration = self.route(role), self.binding(role)
            features = tuple(signals.get(role, ())) if isinstance(signals, dict) else ()
            prev = self._current.get(role)
            if registration and prev and prev[1] and prev[1] != registration:
                self._clear_registration(role)
            saved = registration or (prev[1] if prev else "")
            current[role] = route, saved, features
            if not saved:
                continue
            key = "resources/seen/" + saved
            if route in _ROUTES:
                self._seen[role] = now
                if not prev or prev[0] not in _ROUTES or now % 60 == 0:
                    QSettings().setValue(key, now)
            elif prev and prev[0] in _ROUTES:
                QSettings().setValue(key, self.last_seen(role))
            elif role not in self._seen:
                self._seen[role] = QSettings().value(key, 0, type=int)
        if current != self._current:
            self._current = current
            self.changed.emit()

    def _clear_registration(self, role):
        self._copy = None
        self._seen.pop(role, None)
        self.clipboard.revoke(role)
        self._dismiss_previews()

    def submit(self, owner, work, done, failed):
        """Bound resource work independently of chat polling and long transfers."""
        if self._closed or not isValid(owner):
            return
        identities = {role: ident for role in protocol.ROLES if (ident := self.binding(role))}
        with self._lock:
            calls = _Calls(self, identities)
            job = (weakref.ref(owner), copy_context(), self.host.epoch, calls, work, done, failed)
            if len(self._jobs) >= 64:
                self._resolved.emit((job, None, "busy"))
                return
            self._jobs.append(job)
            if self._workers < 6:
                self._workers += 1
                try:
                    threading.Thread(target=self._drain, name="Jarvis resource", daemon=True).start()
                except RuntimeError:
                    self._workers -= 1
                    self._jobs.pop()
                    self._resolved.emit((job, None, "busy"))

    @staticmethod
    def _run(work, calls):
        token = _calls.set(calls)
        try:
            with protocol.pinned(calls.pins):
                return work()
        finally:
            _calls.reset(token)

    def _drain(self):
        while True:
            with self._lock:
                if self._closed or not self._jobs:
                    self._workers -= 1
                    return
                job = self._jobs.popleft()
            _, context, epoch, calls, work, _, _ = job
            result, error = None, ""
            try:
                if epoch != self.host.epoch:
                    raise ResourceError("denied")
                result = context.run(self._run, work, calls)
            except ResourceError as exc:
                error = exc.code
            except Exception as exc:
                logging.warning("Resource operation failed (%s)", type(exc).__name__)
                error = "io"
            try:
                if not self._closed:
                    self._resolved.emit((job, result, error))
            except RuntimeError:
                return

    @Slot(object)
    def _finish(self, completion):
        job, result, error = completion
        ref, _, epoch, calls, _, done, failed = job
        obj = ref()
        if self._closed or obj is None or not isValid(obj):
            return
        if not error:
            # Qt can deliver this completion after a registration change.
            # Preserve unrelated receipts, including server-only operations.
            if epoch != self.host.epoch or (calls.used and not self.host.enabled):
                error = "denied"
            elif any(self.binding(role) != calls.pins[role] for role in calls.used):
                error = "changed"
        if error:
            failed(error)
        else:
            done(result)

    def open(self, kind="files", role=""):
        if self._closed:
            return
        from .shell import Shell

        if not self.dialog:
            self.dialog = Shell(self)
        self.dialog.activate(kind, role)

    def notify(self, text):
        if not self._closed:
            if self.dialog and self.dialog.isVisible():
                self.dialog.notify(text)
            else:
                self.window.notify(text)

    def attach(self, role, paths, *, version="", versions=None):
        from .attachments import attach
        return attach(self, role, paths, version=version, versions=versions)

    def preview(self, role, path):
        from .preview import open_preview
        if self._closed:
            return
        preview = open_preview(self, role, path, self.dialog or self.window)
        if preview is not None:
            self._previews.add(preview)
            preview.destroyed.connect(lambda *_: self._previews.discard(preview))

    def browse(self, role, path):
        self.open("files", role)
        if self.dialog:
            self.dialog.pages["files"].browse(role, path)

    def copy_paths(self, role, paths, move=False, versions=None):
        identity = self.binding(role)
        if not paths or not identity or self._closed:
            self.notify(error_text("offline"))
            return
        marker = secrets.token_hex(16).encode("ascii")
        mime = QMimeData()
        mime.setData(_MOVE, marker)
        if role == self.role and not move:
            mime.setUrls([QUrl.fromLocalFile(p) for p in paths])
        if versions:
            mime.setData(_PATHS, json.dumps(dict(role=role, paths=list(paths))).encode())
        self._copy = (marker, role, list(paths), identity, move, dict(versions or {}))
        QApplication.clipboard().setMimeData(mime)

    def paste_paths(self, target, folder, target_id, parent_id):
        if self._closed:
            return
        mime = QApplication.clipboard().mimeData()
        try:
            if mime is not None and self._copy and bytes(mime.data(_MOVE)) == self._copy[0]:
                _, source, paths, identity, move, versions = self._copy
                if self.binding(source) != identity:
                    raise ResourceError("changed")
            elif mime is not None and mime.hasUrls():
                urls = mime.urls()
                if not urls or not all(url.isLocalFile() and not url.host() for url in urls):
                    raise ResourceError("invalid")
                source, paths = self.role, [url.toLocalFile() for url in urls]
                identity = self.binding(source)
                if not all(Path(p).is_absolute() for p in paths):
                    raise ResourceError("invalid")
                move, versions = False, None
            else:
                self.notify(tr("请先复制文件或文件夹"))
                return
            if not parent_id or (source == target and identity != target_id):
                raise ResourceError("changed")
            self.files.enqueue(source, paths, target, folder, move=move, versions=versions,
                               expected_pins={source: identity, target: target_id}, parent_id=parent_id)
            if move:
                self._copy = None
            self.notify(tr("已添加到传输队列"))
        except ResourceError as exc:
            self.notify(error_text(exc.code))

    def _dismiss_previews(self):
        for preview in tuple(self._previews):
            if isValid(preview):
                preview.shutdown()
                preview.close()
        self._previews.clear()

    def refresh_language(self):
        self.files.refresh_language()
        for component in (self.dialog, *tuple(self._previews)):
            if component and isValid(component):
                component.refresh_language()

    def refresh_theme(self):
        for component in (self.dialog, *tuple(self._previews)):
            if component and isValid(component):
                component.refresh_theme()

    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        self._copy = None
        if hasattr(self, "_timer"):
            self._timer.stop()
        if self.window._closed and self.host.enabled and not self._consent.revoked.is_set():
            # A final roster heartbeat between set_host(None) and process exit
            # would report a withdrawal. Retire the connection atomically on
            # normal quit, but leave explicit sharing denials visible.
            self.transport.close()
        else:
            self.transport.set_host(None)
        with self._lock:
            self._jobs.clear()
        self._dismiss_previews()
        if self.dialog:
            self.dialog.shutdown()
            self.dialog = None
        if self.clipboard:
            self.clipboard.close()
        if self.files:
            self.files.close()
        self.host.close()
        self.deleteLater()


def sync(window):
    """Destroy all private models on account change, revocation or reenrollment."""
    old = window.resource_hub
    s = window.s
    scope = access.scope_of(s.data)
    link = getattr(s.api, "link", None)
    transport = getattr(link, "resources", None)
    if (window._closed or window._locked or s.authorization_lost or s._closed
            or not s.api.token or s.data.get("device") not in protocol.SIBLING):
        scope = ""
    if old and (scope != old.scope or transport is not old.transport or old.role != s.data.get("device")):
        window.resource_hub = None
        old.shutdown()
    if (window.resource_hub is None and scope and transport and s.online
            and isinstance(s.data.get("resources"), dict) and window._resource_failed != scope):
        try:
            window.resource_hub = Hub(window, scope, transport)
        except Exception as exc:
            logging.warning("Resource host unavailable (%s)", type(exc).__name__)
            window._resource_failed = scope
            window.notify(tr("无法打开设备资源，请检查本机存储权限并重试"))
