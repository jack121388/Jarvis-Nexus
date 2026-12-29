"""Primary-display frames for one locally approved, visible sharing session."""

from concurrent.futures import ThreadPoolExecutor
import sys
from time import monotonic

from PySide6.QtCore import QBuffer, QIODevice, QObject, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QCursor, QGuiApplication, QImage

from jarvis.remote import MAX_PACKET, frame, message, video_frame
from jarvis.video import Encoder, VideoError


# Maximum encoded width, height, resting JPEG quality, target bytes/second.
_PROFILES = {
    "auto": (1280, 800, 80, 640 * 1024),
    "sharp": (1920, 1200, 91, 1024 * 1024),
    "smooth": (960, 600, 72, 448 * 1024),
}
_INTERVAL = 1 / 16
_VIDEO_INTERVAL = 1 / 24
_VIDEO_BITRATE = {"smooth": 2_000_000, "auto": 4_000_000, "sharp": 8_000_000}


def _availability():
    if sys.platform == "win32":
        from .windows import availability
    elif sys.platform == "darwin":
        from .macos import availability
    else:
        return "unsupported"
    return availability(False)


def _changes(image, previous):
    """Find one JPEG-block-aligned update, comparing uncompressed RGB32 pixels."""
    if previous is None or previous.size() != image.size():
        return image.rect()
    if previous == image:
        return QRect()

    # Compare complete rows in native code. Only inspect blocks outside the
    # horizontal span already covered by the damaged rectangle.
    new, old = memoryview(image.constBits()), memoryview(previous.constBits())
    stride, old_stride = image.bytesPerLine(), previous.bytesPerLine()
    width, height = 4 * image.width(), image.height()
    left, right, top, bottom = width, 0, height, 0
    block = 16 * 4
    for y in range(height):
        a = new[y * stride:y * stride + width].tobytes()
        b = old[y * old_stride:y * old_stride + width].tobytes()
        if a == b:
            continue
        top, bottom = min(top, y), y + 1
        if a[:left] != b[:left]:
            for x in range(0, left, block):
                if a[x:x + block] != b[x:x + block]:
                    left = x
                    break
        if a[right:] != b[right:]:
            for x in reversed(range(right, width, block)):
                if a[x:x + block] != b[x:x + block]:
                    right = min(width, x + block)
                    break
        if left == 0 and right == width:
            # Once the full width has changed only the bottom edge is unknown.
            for row in range(height - 1, y, -1):
                a = new[row * stride:row * stride + width].tobytes()
                b = old[row * old_stride:row * old_stride + width].tobytes()
                if a != b:
                    bottom = row + 1
                    break
            break
    if not bottom:
        return QRect()
    top = top // 16 * 16
    bottom = min(height, (bottom + 15) // 16 * 16)
    return QRect(left // 4, top, (right - left) // 4, bottom - top)


def _jpeg(patch, quality):
    buffer = QBuffer()
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly) or not patch.save(buffer, "JPEG", quality):
        raise ValueError("screen")
    return bytes(buffer.data())


def _encode(image, previous, seq, mode, rtt, refine, encoder=None):
    """One serial worker owns the pixels and codec, never the GUI or transport."""
    width, height, quality, _ = _PROFILES[mode]
    size = image.size()
    if size.width() > width or size.height() > height:
        size = size.scaled(width, height, Qt.AspectRatioMode.KeepAspectRatio)
    if encoder is not None:
        # Scale the entire display to even chroma dimensions without cropping
        # the last column or row under the viewer's pointer.
        if min(size.width(), size.height()) < 64:
            raise ValueError("video")
        size.setWidth(size.width() & ~1)
        size.setHeight(size.height() & ~1)
    if size != image.size():
        image = image.scaled(size, Qt.AspectRatioMode.IgnoreAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
    image = image.convertToFormat(QImage.Format.Format_RGB32)
    if image.isNull():
        raise ValueError("screen")
    image.setDevicePixelRatio(1.)
    cw, ch = image.width(), image.height()
    if encoder is not None:
        if previous is not None and image == previous:
            return None
        # RGB32 is BGRA on the supported little-endian desktops. A native
        # screen buffer can include padding beyond the last pixel in a row.
        if image.bytesPerLine() != cw * 4:
            image = image.copy()
        data = encoder.encode(cw, ch, image.constBits(), _VIDEO_BITRATE[mode])
        return image, video_frame(seq, cw, ch, data), True, 0

    rect = _changes(image, previous)
    penalty = 0
    if rect.isEmpty():
        if not refine:
            return None
        # After motion settles, replace lossy updates once at reading quality.
        rect = image.rect()
    elif previous is not None and rect.width() * rect.height() > cw * ch // 6:
        # Qt JPEG keeps full colour resolution above 90. Reserve it for
        # static text and small patches in the sharp profile.
        penalty = 14 if rtt > .32 else 8 if rtt > .16 else (6 if mode == "sharp" else 0)

    full = rect == image.rect()
    patch = image if full else image.copy(rect)
    jpeg = _jpeg(patch, quality - penalty)
    if len(jpeg) > MAX_PACKET // 2 and quality - penalty > 75:
        jpeg = _jpeg(patch, 75)
    packet = frame(seq, cw, ch, *rect.getRect(), jpeg)
    return image, packet, full, penalty


class Capture(QObject):
    """The consent indicator's owner starts and stops this on the GUI thread."""

    packet = Signal(bytes)
    failed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._tick)
        self._worker = None
        self._encoder = None
        self._links = []
        self._mode = "auto"
        self._pending = {}

    def start(self, video=False):
        if self._worker is not None:
            return
        self._source = QGuiApplication.primaryScreen()
        if self._source is None or self._source.geometry().isEmpty():
            self.failed.emit("screen")
            return
        self._scale = self._source.devicePixelRatio()
        self._geometry = self._source.geometry()
        self._job = self._previous = self._cursor = None
        self._seq = self._last_video = 0
        self._rtt = .08
        self._next_grab = self._next_send = self._next_check = 0.
        self._refine_at = None
        if video:
            try:
                self._encoder = Encoder()
            except VideoError:
                self._encoder = None
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="JarvisCapture")
        app = QGuiApplication.instance()
        for signal in (app.screenAdded, app.screenRemoved, app.primaryScreenChanged):
            self._links.append(signal.connect(self._changed))
        for screen in app.screens():
            for signal in (screen.geometryChanged, screen.orientationChanged, screen.logicalDotsPerInchChanged):
                self._links.append(signal.connect(self._changed))
        # Let the indicator's show/paint events run before the first grab.
        self._timer.start(16)

    def stop(self):
        self._timer.stop()
        for link in self._links:
            QObject.disconnect(link)
        self._links.clear()
        self._stop_video()
        if self._worker is not None:
            self._worker.shutdown(wait=False, cancel_futures=True)
            self._worker = None
        # An already running encoder can finish privately. Dropping its future
        # prevents any late output, even if this object is reused.
        self._job = self._previous = self._cursor = self._source = None
        self._mode = "auto"
        self._pending.clear()

    def _fail(self, code):
        if self._worker is not None:
            self.stop()
            self.failed.emit(code)

    def _changed(self):
        self._fail("screen")

    def ack(self, seq: int):
        if self._worker is None:
            return
        if type(seq) is not int or not 1 <= seq <= self._seq:
            self._fail("protocol")
            return
        if seq in self._pending:
            elapsed = min(1., monotonic() - self._pending[seq])
            self._rtt = .75 * self._rtt + .25 * elapsed
            self._pending = {n: sent for n, sent in self._pending.items() if n > seq}

    def discard(self, seq: int):
        """Retire undecodable video cumulatively, including a second frame in flight."""
        if self._worker is None:
            return
        if type(seq) is not int or not 1 <= seq <= self._last_video:
            self._fail("protocol")
            return
        if seq in self._pending:
            self.ack(seq)
            self._stop_video()

    def _stop_video(self):
        encoder, self._encoder = self._encoder, None
        if encoder is None:
            return
        # Retire any queued or running video job before allowing a full JPEG
        # at the same unsent sequence. A late discard must not reset that JPEG.
        if self._job is not None:
            self._job.cancel()
        self._job = self._previous = self._refine_at = None
        self._next_grab = self._next_send = 0.
        encoder.close()

    def quality(self, value: str):
        if not isinstance(value, str) or value not in _PROFILES:
            self._fail("protocol")
        elif value != self._mode:
            self._mode = value
            self._previous = self._refine_at = None
            self._next_grab = 0.

    def _tick(self):
        worker = self._worker
        if worker is None:
            return
        now = monotonic()
        ready = self._job is not None and self._job.done() and now >= self._next_send
        poll = now >= self._next_check
        grab = self._job is None and len(self._pending) < 2 and now >= self._next_grab
        if not (ready or poll or grab):
            return
        try:
            screen = self._source
            if (screen is not QGuiApplication.primaryScreen() or screen.geometry() != self._geometry
                    or screen.devicePixelRatio() != self._scale):
                self._changed()
                return
            code = _availability()
            if self._worker is not worker:
                return
            if code:
                self._fail(code)
                return
            if poll:
                self._next_check = now + _INTERVAL
            if ready:
                self._deliver(now)
            if self._worker is not worker or len(self._pending) >= 2:
                return
            if self._seq and poll:
                self._position()
            if self._worker is not worker or self._job is not None or now < self._next_grab:
                return
            # A whole-screen grab avoids rounding the logical bounds on HiDPI
            # displays. Scale the returned physical pixels only in the worker.
            image = screen.grabWindow(0).toImage()
            if self._worker is not worker:
                return
            if image.isNull():
                self._changed()
                return
            self._next_grab = now + (_VIDEO_INTERVAL if self._encoder is not None else _INTERVAL)
            self._job_mode = self._mode
            refine = self._refine_at is not None and now >= self._refine_at and not self._pending
            self._job = worker.submit(_encode, image, self._previous, self._seq + 1,
                                      self._mode, self._rtt, refine, self._encoder)
        except Exception:
            if self._worker is worker:
                self._fail("screen")

    def _deliver(self, now):
        job, self._job = self._job, None
        video = self._encoder is not None
        changed = self._mode != self._job_mode
        if changed and not video:
            return
        try:
            result = job.result()
        except (VideoError, ValueError):
            if not video:
                raise
            self._stop_video()
            return
        if result is None:
            if not changed and now - self._next_send > .65:
                self._next_grab = now + .13
            return
        self._previous, packet, full, penalty = result
        if changed:
            # A completed inter-frame encode may already be a reference for
            # the next frame. Send it in order, then force the new profile.
            self._previous = None
        if penalty:
            self._refine_at = now + .6
        elif full:
            self._refine_at = None
        # Limit both the number of outstanding updates and sustained traffic.
        # The cap on spacing keeps interaction responsive after a large frame.
        budget = _PROFILES[self._job_mode][3]
        delay = min(.35, max(len(packet) / budget, self._rtt / 2))
        if video:
            # Overlap the next encode with pacing instead of adding the cost
            # of capture and compression to every frame interval.
            self._last_video = self._seq + 1
            self._next_send = now + max(_VIDEO_INTERVAL, delay)
            # Sample close to the next send. A large keyframe can otherwise
            # leave a stale drag position sitting in the worker for 350 ms.
            self._next_grab = max(self._next_grab, self._next_send - _VIDEO_INTERVAL)
        else:
            self._next_grab = max(self._next_grab, now + delay)
            self._next_send = now + _INTERVAL
        self._seq += 1
        self._pending[self._seq] = now
        self.packet.emit(packet)

    def _position(self):
        # Qt cursor positions and screen geometry are both logical coordinates.
        point = QCursor.pos()
        bounds = self._geometry
        if bounds.contains(point) and point != self._cursor:
            self._cursor = point
            x = (point.x() - bounds.x()) / max(1, bounds.width() - 1)
            y = (point.y() - bounds.y()) / max(1, bounds.height() - 1)
            self.packet.emit(message("cursor", x=x, y=y))
