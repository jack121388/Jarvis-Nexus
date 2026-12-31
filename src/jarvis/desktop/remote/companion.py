"""One locally confirmed, view-only desktop. No workspace or input channel."""
from __future__ import annotations

from time import monotonic

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication

from ... import crossdesk, remote
from .sharing import SharingBar, platform


def availability(window):
    if (not window.isVisible() or window.isMinimized() or QApplication.activeModalWidget()
            or not QApplication.primaryScreen()):
        return "unready"
    try:
        return platform().availability(False)
    except (OSError, RuntimeError):
        return "unready"


class CompanionCall(QObject):
    """The visible local grant and live authenticated signaling are both required."""

    connected = Signal()
    ended = Signal(str, bool)

    def __init__(self, window, sponsor, stream):
        super().__init__(window)
        self._window, self._stream = window, stream
        self._engine = self._selected = None
        self._next_check = 0.
        self._closed = self._connected = self._joined = False
        self._displays = {}
        self._bar = SharingBar(window, sponsor, sponsored=True)
        self._bar.stopped.connect(self.stop)
        self._bar.blocked.connect(self._blocked)
        stream.incoming.connect(self._incoming)
        stream.finished.connect(self.stop)
        stream.finished.connect(stream.deleteLater)
        self._tick = QTimer(self, timerType=Qt.PreciseTimer, interval=8)
        self._tick.timeout.connect(self._pump)

    def start(self):
        # Show Stop before even attempting to join the waiting viewer.
        self._bar.show()
        QTimer.singleShot(150, self, self._join)

    def _join(self):
        if self._visible():
            self._stream.start()

    def _visible(self):
        if self._closed:
            return False
        code = availability(self._window) if self._bar.available() else "unready"
        now = monotonic()
        if not code and now >= self._next_check:
            # Another local instance may have removed this registration.
            if not self._window.service.current():
                code = "changed"
            self._next_check = now + .5
        if code:
            self.stop(code)
        return not self._closed

    def _blocked(self):
        self.stop("unready")

    def _live(self):
        if not self._closed and not self._stream.active:
            # The queued Qt finished signal may still be in transit.
            self.stop("network")
        return not self._closed

    def _incoming(self, packet):
        if not self._live():
            return
        try:
            if self._engine and packet.startswith(b"S"):
                self._engine.send(packet)
                return
            event = remote.parse(packet)
            if (self._joined or event["type"] != "ready" or len(event) != 3
                    or event.get("control") is not False):
                raise ValueError
            direct = remote.validate_direct(event["direct"], data_only=False)
            self._joined = True
            self._bar.ready(False)
            if not self._visible():
                return
            app = QApplication.instance()
            for signal in (app.screenAdded, app.screenRemoved, app.primaryScreenChanged):
                signal.connect(self._screen_changed)
            for screen in app.screens():
                for signal in (screen.geometryChanged, screen.orientationChanged, screen.logicalDotsPerInchChanged):
                    signal.connect(self._screen_changed)
            screen = app.primaryScreen()
            if not screen or screen.geometry().isEmpty():
                self.stop("screen")
                return
            self._display = screen, screen.geometry(), screen.devicePixelRatio()
            if self._live():
                self._engine = crossdesk.Engine(direct, viewer=False, control=False)
                self._next_capture = 0.
                self._tick.start()
        except (ValueError, TypeError, KeyError, OverflowError):
            self.stop("protocol")
        except (OSError, RuntimeError, MemoryError):
            self.stop("failed")

    def _screen_changed(self):
        self.stop("screen")

    def _native(self, packet):
        if packet.startswith(b"S"):
            self._stream.send(packet)
            return
        event = remote.parse(packet)
        if event["type"] == "end" and isinstance(event.get("code"), str):
            self.stop(event["code"])
        elif event == {"type": "connected"} and not self._connected:
            if not self._stream.connected():
                self.stop("protocol")
                return
            self._connected = True
            self.connected.emit()
        elif self._connected and event["type"] in ("displays", "display"):
            if event["type"] == "displays":
                self._displays = remote.validate_displays(event, self._displays, self._selected)
                self._selected = event["selected"]
            else:
                self._selected = remote.validate_display(event, self._displays)
            self._bar.set_display(list(self._displays).index(self._selected) + 1)
        else:
            # An input event is never forwarded, even from the local engine.
            raise ValueError

    def _pump(self):
        if not self._live():
            return
        try:
            until = monotonic() + .005
            for _ in range(32):
                packet = self._engine.receive()
                if packet is None:
                    break
                self._native(packet)
                if not self._live():
                    return
                if monotonic() >= until:
                    break
            now = monotonic()
            if now < self._next_capture or not self._visible():
                return
            screen = QApplication.primaryScreen()
            if not screen or self._display != (screen, screen.geometry(), screen.devicePixelRatio()):
                self.stop("screen")
                return
            if now - self._next_capture >= remote.CAPTURE_INTERVAL:
                self._next_capture = now
            self._next_capture += remote.CAPTURE_INTERVAL
            if self._connected and self._live():
                self._engine.capture()
        except (ValueError, TypeError, KeyError, OverflowError):
            self.stop("protocol")
        except (OSError, RuntimeError, MemoryError, BufferError):
            self.stop("failed")

    def stop(self, code="ended"):
        if self._closed:
            return
        self._closed = True
        self._tick.stop()
        if self._engine:
            self._engine.close()
        self._stream.close("updated" if code == "changed" else code)
        self._bar.hide()
        self._bar.deleteLater()
        self.ended.emit(code, self._joined)
        self.deleteLater()
