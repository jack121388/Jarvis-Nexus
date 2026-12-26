"""Session-scoped reads for message attachments and project pictures."""

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import re
import unicodedata

from PySide6.QtCore import QByteArray, QDataStream, QEvent, QObject, QThreadPool, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QImageReader


from ..i18n import tr
_MIB = 1 << 20
_LIMIT = 16 * _MIB
_PROJECT = 24 * _MIB
_AUTO_LIMIT = 4 * _MIB
_BUDGET = 24 * _MIB
_REQUESTS = 128
_PIXELS = 32_000_000
_ID = re.compile("[a-f0-9]{32}")
_PRIVATE = re.compile(
    r"(?:credentials?|secrets?|auth|tokens?|api[-_]?key|private[-_]?key|service[-_]?account)"
    r"(?:[.-].*)?|(?:id|ssh_host)_(?:rsa|dsa|ecdsa|ed25519)(?:_key)?(?:\..*)?|"
    r".*\.(?:pem|key|p12|pfx|jks|keystore|kdbx|der|ppk|gpg)|"
    r"netrc|npmrc|pypirc|git-credentials|htpasswd|node_modules|__pycache__", re.I)


@dataclass(frozen=True)
class Picture:
    name: str
    size: int = 0
    sha256: str = ""
    source: str = ""
    index: int = -1
    queued_chat: str = ""
    path: str = ""


class PreviewSkipped(str):
    """A thumbnail was intentionally skipped. Cached results can outlive the UI language."""


def _name(value):
    source = value.strip() if isinstance(value, str) else ""
    name = unicodedata.normalize("NFC", source)
    if (not name or name in (".", "..") or len(source) > 160
            or re.search(r'[\x00-\x1f<>:"/\\|?*]', name) or len(name.encode()) > 255):
        raise ValueError(tr("文件名过长或包含不支持的字符，请改名后重试"))
    return name


def attachment(turn, index, queued_chat=None):
    try:
        source = turn["id"]
        item = turn["files"][index]
        name, size = _name(item["name"]), item["size"]
        if (_ID.fullmatch(source) and type(index) is int and 0 <= index < 8
                and (queued_chat is None or _ID.fullmatch(queued_chat))
                and type(size) is int and 0 <= size <= _LIMIT
                and ("sha256" not in item or re.fullmatch("[a-f0-9]{64}", item["sha256"]))):
            return Picture(name, size, item.get("sha256", ""), source, index, queued_chat or "")
    except (KeyError, TypeError, IndexError):
        pass
    raise ValueError(tr("附件信息无效"))


def artifact(path):
    """Only accept decoded, project-relative raster names. Never open a local path."""
    if (not isinstance(path, str) or not path.isprintable() or len(path) > 2048
            or path.count("/") >= 60 or re.search(r'[\\:?#]|%[0-9a-fA-F]{2}', path)
            or not path.lower().endswith((".png", ".jpeg", ".jpg", ".webp"))
            or any(not p or p.startswith(".") or p != p.strip() or _PRIVATE.fullmatch(p)
                   for p in path.split("/"))):
        raise ValueError(tr("项目图片路径无效"))
    return Picture(path.rsplit("/", 1)[-1], path=path)


def _image_format(data):
    # Select the decoder by signature. In particular, never dispatch SVG or HTML.
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return b"png"
    if data.startswith(b"\xff\xd8\xff"):
        return b"jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return b"webp"
    return None


def _raster(data, *, thumb=False):
    fmt = _image_format(data)
    if not fmt:
        return None
    # Keep a native QBuffer alive for the reader. A Python-created QBuffer can
    # re-enter Python under Qt's image plugin lock and deadlock parallel reads.
    source = QDataStream(QByteArray(data))
    reader = QImageReader(source.device(), fmt)
    reader.setAutoDetectImageFormat(False)
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isEmpty() or size.width() * size.height() > _PIXELS:
        return None
    if thumb:
        width, height = (48, 48) if thumb is True else thumb
        if size.width() > width or size.height() > height:
            scaled = size.scaled(width, height, Qt.AspectRatioMode.KeepAspectRatio)
            scaled.setWidth(max(1, scaled.width()))
            scaled.setHeight(max(1, scaled.height()))
            reader.setScaledSize(scaled)
    image = reader.read()
    if image.isNull() or image.width() * image.height() > _PIXELS:
        return None
    return image


def pictures(w):
    if not hasattr(w, "_pictures"):
        w._pictures = _Pictures(w)
    return w._pictures


class _Read:
    def __init__(self, ref):
        self.ref = ref
        self.clients = {}
        self.automatic = self.cancel = None
        self.limit = 0

    def preview_only(self):
        return all(preview for _, preview in self.clients.values())


def _decode(ref, data, preview):
    if not ref.path and (len(data) != ref.size or
                         ref.sha256 and hashlib.sha256(data).hexdigest() != ref.sha256):
        return None, None, tr("附件内容已变化，请重新加载")
    size = (384, 300)
    image = _raster(data, thumb=size if preview else False)
    if image is None:
        # Non-image attachments still support plain text, saving, and reuse.
        return None, None, tr("无法预览这张图片") if preview or ref.path else ""
    small = image
    if image.width() > size[0] or image.height() > size[1]:
        scale = min(size[0] / image.width(), size[1] / image.height())
        small = image.scaled(max(1, round(image.width() * scale)), max(1, round(image.height() * scale)),
                             Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    return image, small, ""


class _Pictures(QObject):
    """One in-memory thumbnail cache and one priority queue per window."""

    reset = Signal()
    revision_changed = Signal()
    updated = Signal(object, object)
    _decoded = Signal(object, object, bool, object)

    def __init__(self, w):
        super().__init__(w if isinstance(w, QObject) else None)
        self.w = w
        self._jobs = {}
        self._decoding = set()
        self._cache = OrderedDict()
        self._failed = {}
        self._remaining = _BUDGET
        self._issued = 0
        self._navigation = self._identity()
        self._origin = self.scope()
        self._revision = self._version()
        self._timer = QTimer(self, singleShot=True)
        self._timer.timeout.connect(self._pump)
        self._decoded.connect(self._ready, Qt.ConnectionType.QueuedConnection)
        w.s.changed.connect(self._sync)
        if self.parent() is not None:
            w.installEventFilter(self)
            w.destroyed.connect(self._clear)

    def eventFilter(self, obj, event):
        # Close can still be vetoed by unsaved drafts. Recheck after closeEvent,
        # including a window that was already hidden when it was closed.
        if event.type() == QEvent.Type.Close:
            QTimer.singleShot(0, self, self._sync)
        elif event.type() == QEvent.Type.Hide and getattr(obj, "_closed", False):
            self._sync()
        return False

    def _clear(self):
        for job in list(self._jobs.values()):
            self._remove(job)
            job.clients.clear()
        self._timer.stop()
        self._cache.clear()
        self._failed.clear()

    def scope(self):
        s = self.w.s
        if (not s.online or s.loading or not s.pid or not s.cid or getattr(s, "authorization_lost", False)
                or getattr(self.w, "_locked", False) or getattr(self.w, "_closed", False)
                or getattr(s, "_closed", False) or getattr(s.api, "_closed", False)):
            return None
        return self._identity()

    def _identity(self):
        s = self.w.s
        return s.api, getattr(s, "_binding", None), s.pid, s.cid, getattr(s, "navigation", 0)

    def _version(self):
        return self.w.s.project().get("fileRevision")

    def present(self, ref):
        s = self.w.s
        try:
            if ref.path:
                return artifact(ref.path) == ref
            if ref.queued_chat:
                if ref.queued_chat != s.cid:
                    return False
                rows = s.data.get("queue", ())
            else:
                rows = (row for turn in s.data.get("turns", ())
                        for row in (turn, *turn.get("steers", ())))
            return any(row.get("id") == ref.source and
                       attachment(row, ref.index, ref.queued_chat or None) == ref for row in rows)
        except ValueError:
            return False

    def _sync(self):
        origin, revision = self.scope(), self._version()
        changed = self._origin != origin
        revised = self._revision != revision
        self._origin, self._revision = origin, revision
        if self._navigation != self._identity():
            self._navigation = self._identity()
            self._remaining, self._issued = _BUDGET, 0
        if changed:
            self._clear()
            self.reset.emit()
            return
        for ref in set(self._jobs) | set(self._cache) | set(self._failed):
            if (revised and ref.path) or not self.present(ref):
                self._cache.pop(ref, None)
                self._failed.pop(ref, None)
                job = self._jobs.get(ref)
                if job:
                    self._remove(job)
                    for key, (callback, preview) in list(job.clients.items()):
                        if not preview and key in job.clients and origin == self.scope():
                            callback(None, None, tr("内容已变化，请重新打开"))
                    job.clients.clear()
                if not ref.path:
                    self.updated.emit(ref, None)
        if revised:
            self.revision_changed.emit()

    def load(self, ref, callback, *, preview=False):
        """Always asynchronous. Return a cancellation function for this subscriber."""
        if self._origin != self.scope() or self._revision != self._version():
            self._sync()
        job = self._jobs.setdefault(ref, _Read(ref))
        key = object()
        job.clients[key] = callback, preview
        self._timer.start(0)

        def cancel():
            job.clients.pop(key, None)
            if not job.clients and self._jobs.get(ref) is job:
                self._remove(job)
        return cancel

    def _remove(self, job):
        self._jobs.pop(job.ref, None)
        if job.cancel:
            job.cancel()
            job.cancel = None
        if self._jobs:
            self._timer.start(0)

    def _pump(self):
        # An explicit open has its own slot, even while two thumbnails are loading.
        for job in list(self._jobs.values()):
            ref = job.ref
            if job.automatic is not None or self._jobs.get(ref) is not job:
                continue
            if not self._origin or self._origin != self.scope() or not self.present(ref):
                self._finish(job, error=tr("附件不可用，请重新打开"))
                continue
            auto = job.preview_only()
            if auto:
                if ref in self._cache:
                    self._cache.move_to_end(ref)
                    self._finish(job, small=self._cache[ref])
                    continue
                if ref in self._failed:
                    self._finish(job, error=self._failed[ref])
                    continue
                if ref.size > _AUTO_LIMIT or self._remaining < max(1, ref.size) or self._issued >= _REQUESTS:
                    self._finish(job, error=PreviewSkipped(tr("点击查看原图")))
                    continue
            # A running decoder keeps its slot after cancellation. Rapid scrolling
            # must not turn the thread pool into a backlog of large image buffers.
            busy = self._decoding.union(self._jobs.values())
            if sum(other.automatic is auto for other in busy) >= (2 if auto else 1):
                continue
            job.automatic = auto
            job.limit = _PROJECT if ref.path else _LIMIT
            if auto:
                job.limit = min(ref.size or _AUTO_LIMIT, self._remaining)
                self._remaining -= job.limit
                self._issued += 1
            params = {}
            if ref.path:
                path = "artifact"
                params.update(project=self.w.s.pid, path=ref.path)
            else:
                prefix = "files"
                if ref.queued_chat:
                    prefix = "queued-files"
                    params["chat"] = ref.queued_chat
                path = f"{prefix}/{ref.source}/{ref.index}"
            job.cancel = self.w.s.api.get(path, params, lambda data, j=job: self._received(j, data),
                                          lambda err, j=job: self._error(j, err), raw=job.limit)

    def _error(self, job, error):
        if self._jobs.get(job.ref) is not job:
            return
        job.cancel = None
        if getattr(error, "status", None) == 413:
            if job.automatic and not job.preview_only():
                job.automatic = None
                self._timer.start(0)
                return
            error = PreviewSkipped(tr("文件较大，点击查看原图")) if job.automatic else tr("文件过大，无法查看")
        else:
            error = str(error)
        self._finish(job, error=error)

    def _received(self, job, data):
        if self._jobs.get(job.ref) is not job:
            return
        job.cancel = None
        if not isinstance(data, bytes) or len(data) > job.limit:
            self._finish(job, error=tr("图片内容无效"))
            return
        if job.automatic:
            self._remaining += job.limit - len(data)
        self._start_decode(job, data)

    def _start_decode(self, job, data):
        self._decoding.add(job)
        preview = job.preview_only()

        def read():
            try:
                result = _decode(job.ref, data, preview)
            except (MemoryError, ValueError, RuntimeError, OverflowError):
                result = (None, None, tr("无法读取图片"))
            try:
                self._decoded.emit(job, data, preview, result)
            except RuntimeError:
                pass  # Window already destroyed.

        QThreadPool.globalInstance().start(read)

    @Slot(object, object, bool, object)
    def _ready(self, job, data, preview, result):
        self._decoding.discard(job)
        if self._jobs.get(job.ref) is not job:
            if self._jobs:
                self._timer.start(0)
            return
        if preview and not job.preview_only():
            self._start_decode(job, data)
            return
        self._finish(job, data, *result)

    def _finish(self, job, data=None, image=None, small=None, error=""):
        ref = job.ref
        self._remove(job)
        origin = self._origin
        if origin != self.scope():
            return
        revision = self._revision
        if origin and not self.present(ref):
            image = small = None
            error = tr("内容已变化，请重新打开")
        if origin and job.automatic is not None:
            self._cache.pop(ref, None)
            self._failed.pop(ref, None)
            if small is not None:
                self._cache[ref] = small
                while len(self._cache) > 32 or sum(i.sizeInBytes() for i in self._cache.values()) > 12 * _MIB:
                    self._cache.popitem(last=False)
            elif error and len(self._failed) < _REQUESTS:
                self._failed[ref] = error
            if not job.preview_only():
                self.updated.emit(ref, small)
        for key, (callback, preview) in list(job.clients.items()):
            if origin != self.scope() or key not in job.clients:
                continue
            if not error and ((ref.path and revision != self._version()) or not self.present(ref)):
                continue
            if preview:
                callback(None, small, error or ("" if small is not None else tr("无法预览这张图片")))
            else:
                callback(None if error else data, image, error)
        job.clients.clear()
