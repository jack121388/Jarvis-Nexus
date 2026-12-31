"""Desktop clipboard consent, local ephemeral history and Qt-thread delivery."""
from __future__ import annotations

from collections import OrderedDict
from contextvars import copy_context
from dataclasses import dataclass, field
from hashlib import sha256
import re
import threading
import time
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer, Signal, Slot
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from ...resources import protocol
from ...resources.clipboard import DESKTOP, Grant
from ...resources.protocol import ResourceError
from ..i18n import tr
from . import clipbridge_native as native
from .browser_data import absolute, same_path
from .clipbridge_content import Clip, echo_key, file_name, image_of, incoming, prepare, verify_files

_RETENTION = 30 * 60
_BYTES = 32 * 1024 * 1024
_UNKNOWN = object()
_ROUTES = ("direct", "relay", "server", "connected")
_FAILURE = {
    "sensitive": "已跳过可能含有敏感信息的内容。",
    "own": "这条内容已从剪贴板历史复制，请在历史中选择记录。",
    "empty": "剪贴板中没有可用的内容。",
    "too_large": "内容过大，无法同步到剪贴板。",
    "unsupported": "暂不支持此剪贴板格式。文件夹请使用文件传输。",
    "changed": "剪贴板内容或文件已变化，请重新复制。",
    "not_found": "剪贴板内容或文件已变化，请重新复制。",
    "denied": "请确认两台电脑均已允许剪贴板同步。",
    "offline": "目标设备已离线。",
    "busy": "正在处理剪贴板内容…",
    "uncertain": "未能确认发送结果，请检查对方的剪贴板历史。",
}


@dataclass(repr=False)
class _Record:
    source: str
    clip: Clip
    digest: bytes
    at: float = field(default_factory=time.time)
    started: float = field(default_factory=time.monotonic)
    key: str = field(default_factory=lambda: uuid4().hex)
    synced_until: float = 0.
    applied_revision: int = -1

    def summary(self):
        clip = self.clip
        return dict(id=self.key, source=self.source, at=self.at, kind=clip.kind, size=clip.size,
                    count=len(clip.paths) or 1, preview=clip.preview, width=clip.width, height=clip.height,
                    paths=list(clip.paths))


@dataclass(repr=False)
class _Delivery:
    grant: Grant
    clip: Clip
    image: QImage | None
    context: object
    revision: int
    ready: threading.Event = field(default_factory=threading.Event)
    error: str = "denied"


@dataclass(eq=False, frozen=True, repr=False)
class _FileOffer:
    """Ephemeral menu selection minted only after authenticated delivery."""
    key: str
    grant: Grant
    count: int


class Bridge(QObject):
    changed = Signal()
    _incoming = Signal(object)

    def __init__(self, hub, service):
        super().__init__(hub)
        self.hub, self.service = hub, service
        self._peer = DESKTOP.get(hub.role)
        self._closed = self._loaded = False
        self._grant = self._saved = self._job = None
        self._report_after = 0.
        self._history = OrderedDict()
        self._writes = OrderedDict()
        self._downloads = {}
        self._file_offer = None
        self._trimmed = QTimer(self, interval=0, singleShot=True)
        self._trimmed.timeout.connect(self.changed)
        self._clipboard = QApplication.clipboard()
        self._watching = self._writing = self._queued = False
        self._revision, self._serial = 0, None
        self._debounce = QTimer(self, interval=160, singleShot=True)
        self._debounce.timeout.connect(self._automatic)
        self._poll = QTimer(self, interval=750)
        self._poll.timeout.connect(self._new_copy)
        self._expiry = QTimer(self, interval=5000)
        self._expiry.timeout.connect(self._expire)
        self._expiry.start()
        self._incoming.connect(self._accept)
        self.service.attach(self._receive)
        hub.changed.connect(self._refresh)
        hub.files.completed.connect(self._downloaded)
        hub.files.failed.connect(self._failed_download)
        QTimer.singleShot(0, self._refresh)

    def _notify(self, message):
        if not self._closed:
            self.hub.notify(tr(message))

    def _error(self, code, automatic=False):
        if automatic:
            if code not in ("too_large", "denied", "offline", "uncertain") or time.monotonic() < self._report_after:
                return
            self._report_after = time.monotonic() + 60
        self._notify(_FAILURE.get(code, "未能完成剪贴板操作。"))

    def settings(self, role):
        supported = bool(self._peer and role == self._peer)
        identity = self.hub.binding(role) if supported else ""
        online = bool(supported and protocol.valid_binding(identity)
                      and protocol.valid_binding(self.hub.binding(self.hub.role))
                      and self.hub.route(role) in _ROUTES and "clipboard" in self.hub.features(role))
        enabled = bool(supported and self._saved and self.service.current()
                       and (not identity or self._saved["identity"] == identity))
        return dict(enabled=enabled, automatic=bool(enabled and self._saved["automatic"]),
                    supported=supported, online=online, identity=identity)

    def configure(self, role, enabled, automatic=False):
        if self._closed or role != self._peer or not role or type(enabled) is not bool:
            return False
        if not enabled:
            self.revoke(role)
            return True
        state = self.settings(role)
        if not state["online"] or type(automatic) is not bool:
            self._error("offline")
            return False
        item = dict(peer=role, local=self.hub.binding(self.hub.role),
                    identity=state["identity"], automatic=automatic)
        if not protocol.valid_binding(item["local"]):
            self._error("offline")
            return False
        try:
            self.service.save(item)
        except OSError:
            self.revoke(role)
            self._notify("未能保存剪贴板同步设置。")
            return False
        if (self.hub.binding(self.hub.role) != item["local"]
                or self.hub.binding(role) != item["identity"]):
            self.revoke(role)
            self._error("changed")
            return False
        self._loaded, self._saved = True, item
        self._refresh()
        self.changed.emit()
        return True

    def revoke(self, role):
        if role != self._peer or not role or self._closed:
            return
        self._loaded, self._saved = True, None
        self.service.revoke(role)
        self._grant = None
        self._watch(False)
        self._stop_job()
        self._cancel_downloads()
        try:
            self.service.forget()
        except OSError:
            self._notify("本次会话已关闭同步，未能清除已保存的设置。")
        self.clear()

    def _refresh(self):
        """A disconnected device may return. A different registration never inherits consent."""
        if self._closed or not self._peer:
            return
        first = not self._loaded
        if first:
            self._loaded, self._saved = True, self.service.preference()
        state = self.settings(self._peer)
        local = self.hub.binding(self.hub.role)
        if self._saved and (not self.service.current() or (local and local != self._saved["local"])
                            or (state["identity"] and not state["enabled"])):
            return self.revoke(self._peer)
        if state["enabled"] and state["online"] and not self.paused():
            grant = self.service.enable(self._peer, state["identity"], state["automatic"], local)
        else:
            self.service.revoke(self._peer)
            grant = None
        if self._grant is not grant:
            self._stop_job()
            self._watch(False)
            self._file_offer = None
            self._grant = grant
            if grant and grant.automatic:
                self._watch(True)
            self.changed.emit()
        elif first:
            self.changed.emit()

    def _active(self, grant):
        if self._closed or self.paused() or grant is not self._grant or not self.service.active(grant):
            return False
        state = self.settings(grant.peer)
        return state["enabled"] and state["online"] and self.hub.binding(self.hub.role) == self._saved["local"]

    def pause(self, paused):
        if self._closed or paused == self.paused():
            return
        self.service.pause(bool(paused))
        if self.paused():
            self._stop_job()
        self._refresh()
        self.changed.emit()

    def paused(self):
        return self.service.paused()

    def busy(self):
        return self._job is not None

    def _watch(self, watch):
        if self._watching == watch:
            return
        if watch:
            self._clipboard.dataChanged.connect(self._new_copy)
            self._serial = self._sequence()
            # Qt observes the macOS pasteboard on activation. Check its generation
            # while in the background, without fetching any pre-opt-in content.
            if QApplication.platformName() == "cocoa":
                self._poll.start()
        else:
            self._poll.stop()
            self._debounce.stop()
            self._clipboard.dataChanged.disconnect(self._new_copy)
        self._watching = watch

    @staticmethod
    def _sequence():
        try:
            serial = native.sequence()
        except ResourceError:
            return _UNKNOWN
        if serial is None and QApplication.platformName() in ("windows", "cocoa"):
            return _UNKNOWN
        return serial

    def _unchanged(self, serial):
        return serial is not _UNKNOWN and serial == self._sequence()

    def _new_copy(self):
        if self._writing or not self._watching:
            return
        previous, serial = self._serial, self._sequence()
        if serial is not None and serial == previous:
            return
        self._serial = serial
        self._revision += 1
        # A transport outage may begin and end between two periodic Hub.refresh calls.
        # Content copied while offline must never be picked up by the delayed reader.
        # A failed pasteboard read is not a copy event. Re-establish the
        # baseline after recovery before observing any further changes.
        if serial is _UNKNOWN or previous is _UNKNOWN or not self._active(self._grant):
            self._queued = False
            self._debounce.stop()
            return
        self._debounce.start()

    def _automatic(self):
        if self._active(self._grant) and self._grant.automatic:
            if self.busy():
                self._queued = True
            else:
                self._capture(self._peer, True)

    def _stop_job(self):
        self._queued = False
        self._debounce.stop()
        if self._job:
            self._job.set()
            self._job = None

    def _run(self, work, done, automatic=False):
        self._job = cancelled = threading.Event()

        def finished(value=None, error=""):
            if cancelled.is_set() or self._job is not cancelled:
                return
            self._job = None
            if error:
                self._error(error, automatic)
            else:
                done(value)
            if self._queued and not self.busy():
                self._queued = False
                self._debounce.start()
            self.changed.emit()

        self.hub.submit(self, lambda: work(cancelled), finished, lambda code: finished(error=code))
        self.changed.emit()

    def capture(self, role=""):
        self._capture(role, False)

    def _capture(self, role, automatic):
        if self._closed or self.paused() or self.busy():
            return
        grant, revision, serial = self._grant, self._revision, self._serial
        if automatic and not self._unchanged(serial):
            return
        if role and (role != self._peer or not self._active(grant)):
            if not automatic:
                self._error("denied")
            return
        # A slow image encoder or file metadata lookup must not expire this check.
        observed = time.monotonic()
        recent = tuple(key for key, until in self._writes.items() if until > observed) if automatic else ()
        try:
            snap = native.snapshot(self._clipboard)
        except ResourceError as exc:
            self._error(exc.code, automatic)
            return
        except (AttributeError, OSError, ValueError, RuntimeError):
            if not automatic:
                self._error("io")
            return

        def encode(cancelled):
            if not cancelled.is_set():
                clip = prepare(self.hub.role, snap, self.hub.call)
                if not recent or echo_key(clip) not in recent:
                    return clip

        def prepared(clip):
            if clip is None or (automatic and (revision != self._revision or not self._unchanged(serial))):
                return
            if role and not self._active(grant):
                return
            # A deliberate local read should select the captured item even
            # when the same value is already first and hidden by a search.
            record, repeat = self._remember(self.hub.role, clip, renew=not role)
            # A failed attempt must not suppress the next deliberate copy of the same value.
            if role and not (automatic and repeat and time.monotonic() < record.synced_until):
                self._send(record, grant, automatic)

        self._run(encode, prepared, automatic)

    def send(self, key, role):
        record = self._record(key)
        if self.paused() or self._closed or self.busy():
            return
        if (not record or record.source != self.hub.role or role != self._peer
                or not self._active(self._grant)):
            self._error("denied")
            return
        self._send(record, self._grant, False, from_history=True)

    def _send(self, record, grant, automatic, from_history=False):
        def work(cancelled):
            if from_history and record.clip.kind == "files":
                verify_files(record.source, record.clip, self.hub.call, cancelled)
            self.service.send(self.hub.call, grant, record.clip.kind, record.clip.data, automatic, cancelled)

        def sent(_result):
            record.synced_until = time.monotonic() + 3
            self._report_after = 0.
            if not automatic and self._active(grant):
                self._notify("已发送到对方的剪贴板历史。")

        self._run(work, sent, automatic)

    def _receive(self, grant, kind, data):
        """Called by the authenticated RPC worker. Only an accepted history entry is acknowledged."""
        revision = self._revision
        clip, image = incoming(grant.peer, kind, data)
        if not self.service.active(grant) or not protocol.authorized():
            raise ResourceError("denied")
        request = _Delivery(grant, clip, image, copy_context(), revision)
        self._incoming.emit(request)
        if not request.ready.wait(4):
            request.ready.set()
            request.clip = request.image = None
            raise ResourceError("uncertain")
        if request.error:
            raise ResourceError(request.error)

    @Slot(object)
    def _accept(self, request):
        grant, clip, image = request.grant, request.clip, request.image
        try:
            if (request.ready.is_set() or not self._active(grant)
                    or not request.context.run(protocol.authorized)):
                return
            record, repeat = self._remember(grant.peer, clip)
            if request.ready.is_set() or not self._active(grant) or not request.context.run(protocol.authorized):
                self._history.pop(record.key, None)
                self._trimmed.start()
                return
            record.synced_until = time.monotonic() + 3
            if clip.kind == "files":
                self._file_offer = _FileOffer(record.key, grant, len(clip.paths))
            request.error = ""
        finally:
            request.ready.set()
        if (grant.automatic and self._active(grant) and clip.kind != "files"
                and record.applied_revision != self._revision
                and request.revision == self._revision and not self.busy() and self._unchanged(self._serial)
                and not self._debounce.isActive() and not self._queued):
            self._write(record, image=image, automatic=True)
        elif not repeat and clip.kind == "files" and self.file_offer():
            self._notify("已收到文件列表。在 Jarvis 的本机文件夹中右键，从另一台电脑粘贴。")
        elif not repeat:
            self._notify("收到新的剪贴板内容。")
        self.changed.emit()

    def _remember(self, source, clip, *, renew=False):
        self._file_offer = None
        self._trim()
        digest = clip.pixels_digest or sha256(clip.data).digest()
        first = next(iter(self._history), None)
        repeat = False
        record = _Record(source, clip, digest)
        for key, old in self._history.items():
            if old.digest == digest and old.clip.kind == clip.kind:
                repeat = first == key
                if repeat and old.source == source and not renew:
                    return old, True
                if repeat:
                    record.synced_until = old.synced_until
                del self._history[key]
                break
        self._history[record.key] = record
        self._history.move_to_end(record.key, last=False)
        self._trim()
        return record, repeat

    def _trim(self):
        now, wall = time.monotonic(), time.time()
        total = 0
        for i, (key, record) in enumerate(list(self._history.items())):
            clip = record.clip
            total += len(clip.data) + sum(map(len, clip.paths))
            if clip.thumbnail is not None:
                total += clip.thumbnail.sizeInBytes()
            if i >= 30 or total > _BYTES or max(now - record.started, wall - record.at) >= _RETENTION:
                self._history.pop(key)
                self._trimmed.start()

    def _expire(self):
        self.service.expire()
        self.service.retry_removal()
        if self._grant and not self._active(self._grant):
            self._refresh()
        self._trim()
        now = time.monotonic()
        for key, until in list(self._writes.items()):
            if until <= now:
                self._writes.pop(key)

    def _record(self, key):
        self._trim()
        return self._history.get(key)

    def history(self):
        self._trim()
        return [record.summary() for record in self._history.values()]

    def thumbnail(self, key):
        record = self._record(key)
        if record and record.clip.thumbnail is not None:
            return QImage(record.clip.thumbnail)
        return None

    def remove(self, key):
        if self._history.pop(key, None):
            self._stop_job()
            self.changed.emit()

    def clear(self):
        self._stop_job()
        self._file_offer = None
        self._history.clear()
        self._writes.clear()
        if self._active(self._grant):
            # A payload queued before Clear must not reappear when the Qt loop resumes.
            self.service.revoke(self._peer)
            self._refresh()
        self.changed.emit()

    def copy(self, key):
        record = self._record(key)
        if not record or self._closed or self.paused() or self.busy():
            return
        clip = record.clip
        if clip.kind == "files" and record.source != self.hub.role:
            self._error("denied")
        elif clip.kind in ("image", "files"):
            serial = self._sequence()

            def decode(cancelled):
                if clip.kind == "image":
                    return image_of(clip.data)
                verify_files(record.source, clip, self.hub.call, cancelled)

            def decoded(image):
                if self._record(key) is record and self._unchanged(serial):
                    self._write(record, image=image)
                else:
                    self._error("changed")

            self._run(decode, decoded)
        else:
            self._write(record)

    def _write(self, record, *, image=None, paths=None, automatic=False):
        self._writing = True
        self._queued = False
        self._debounce.stop()
        self._revision += 1
        # Track what was actually published, including local destinations of downloaded
        # files. A clipboard manager may re-publish these without the Jarvis marker.
        key = echo_key(record.clip, paths)
        self._writes[key] = time.monotonic() + 3
        self._writes.move_to_end(key)
        if len(self._writes) > 8:
            self._writes.popitem(last=False)
        try:
            native.apply(self._clipboard, record.clip, image, paths, automatic)
        except (ResourceError, OSError, RuntimeError, ValueError, AttributeError):
            if automatic:
                self._notify("已存入历史记录，未能替换本机剪贴板。")
            else:
                self._error("io")
        else:
            record.applied_revision = self._revision
            if not automatic:
                self._notify("已复制")
        finally:
            self._writing = False
            self._serial = self._sequence()

    def file_offer(self):
        offer = self._file_offer
        if (not offer or self.busy() or not self._active(offer.grant)
                or DESKTOP.get(self.hub.role) != offer.grant.peer
                or "files" not in self.hub.features(self.hub.role)
                or "files" not in self.hub.features(offer.grant.peer)
                or any(item[0] == offer.key for item in self._downloads.values())):
            return None
        record = self._record(offer.key)
        if (record and record.source == offer.grant.peer and record.clip.kind == "files"
                and next(iter(self._history), None) == offer.key):
            return offer
        return None

    def paste_files(self, offer, role, directory, identity):
        """Copy a received selection to a specific local folder, without touching the pasteboard."""
        if (not offer or offer is not self.file_offer() or role != self.hub.role
                or not absolute(directory) or not isinstance(identity, str) or not 0 < len(identity) <= 128):
            self._error("changed")
            return
        grant, clip = offer.grant, self._history[offer.key].clip
        pins = {grant.peer: grant.identity, role: grant.local}
        service, call = self.service, self.hub.call

        def check(cancelled):
            def ready():
                # The peer may have disabled clipboard sharing after it sent
                # the file names. This request never reads a remote clipboard.
                if cancelled.is_set() or not service.active(grant):
                    raise ResourceError("denied")
                answer, _ = call(grant.peer, "clipboard.ready", {"automatic": False})
                token = answer.get("generation") if isinstance(answer, dict) else None
                if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{32}", token):
                    raise ResourceError("denied")
                return token

            with protocol.pinned(pins), protocol.guarded(lambda: not cancelled.is_set()):
                generation = ready()
                folder, _ = call(role, "files.stat", {"path": directory})
                if (folder.get("kind") != "dir" or folder.get("identity") != identity
                        or not absolute(folder.get("path")) or not same_path(directory, folder["path"])):
                    raise ResourceError("changed")
                verify_files(grant.peer, clip, call, cancelled)
                if ready() != generation:
                    raise ResourceError("changed")

        def enqueue(_result):
            if offer is not self.file_offer():
                self._error("changed")
                return
            try:
                group = self.hub.files.enqueue(
                    grant.peer, list(clip.paths), role, directory, versions=dict(zip(clip.paths, clip.versions)),
                    expected_pins=pins, parent_id=identity)
            except ResourceError as exc:
                self._error(exc.code)
                return
            if group:
                if not self._active(grant):
                    self.hub.files.cancel(group)
                    return
                self._downloads[group] = offer.key, grant, None, None
                self._notify("已加入传输队列。")

        self._run(check, enqueue)

    def download(self, key, directory):
        record = self._record(key)
        if (not record or record.source != self._peer or record.clip.kind != "files"
                or not directory or not self._active(self._grant)):
            self._error("denied")
            return
        if self.busy() or any(item[0] == key for item in self._downloads.values()):
            self._error("busy")
            return
        clip, grant, serial, revision = record.clip, self._grant, self._sequence(), self._revision

        def check(cancelled):
            with protocol.pinned({grant.peer: grant.identity, self.hub.role: grant.local}):
                verify_files(record.source, clip, self.hub.call, cancelled)

        def enqueue(_result):
            if self._record(key) is not record or not self._active(grant):
                return
            try:
                group = self.hub.files.enqueue(record.source, list(clip.paths), self.hub.role, directory,
                                               versions=dict(zip(clip.paths, clip.versions)))
            except (ResourceError, ValueError, OSError):
                self._error("io")
                return
            if group:
                self._downloads[group] = key, grant, serial, revision
                self._notify("已加入传输队列。")

        self._run(check, enqueue)

    def _cancel_downloads(self):
        for group in list(self._downloads):
            self._downloads.pop(group)
            self.hub.files.cancel(group)

    def _downloaded(self, group, paths):
        item = self._downloads.pop(group, None)
        if not item:
            return
        key, grant, serial, revision = item
        if revision is None:  # Direct file browser paste already has an explicit destination.
            return
        record = self._record(key)
        if not record or not self._active(grant):
            return
        try:
            if (not paths or len(paths) != len(record.clip.paths) or not self._unchanged(serial)
                    or revision != self._revision):
                raise ResourceError("changed")
            for path in paths:
                file_name(self.hub.role, path)
        except ResourceError:
            self._notify("文件已下载，本机剪贴板保持不变。")
            return
        self._write(record, paths=paths)

    def _failed_download(self, group, code):
        if self._downloads.pop(group, None):
            self._notify("文件未下载完成，请查看传输队列。")

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._stop_job()
        self._expiry.stop()
        self._trimmed.stop()
        self._watch(False)
        self._history.clear()
        self._writes.clear()
        self._downloads.clear()
        self._file_offer = None
        self._grant = None
        self.service.close()
