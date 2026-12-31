"""One Linux viewer, one authenticated signaling stream and one native video peer."""
from __future__ import annotations

from collections import deque
from time import monotonic

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut

from ... import crossdesk, remote
from ..remote.viewer import Viewer


class ViewerSession(QObject):
    """Keep the viewer independent of the desktop host and full application session."""

    closed = Signal()

    def __init__(self, window, stream, target: str, control: bool):
        super().__init__(window)
        self._stream = stream
        self.target = target
        self._control = control
        self._engine = None
        self._waiting = self._connected = self._painted = False
        self._visible = True
        self._pending = deque()
        self._displays = {}
        self._selected = None
        self._next_stats = 0.
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.setInterval(8)
        self._timer.timeout.connect(self._pump)
        self.viewer = Viewer(target, control, window)
        # The shared canvas accepts ShortcutOverride when the remote desktop
        # has input focus. Ctrl+Q then belongs to the remote application.
        QShortcut(QKeySequence("Ctrl+Q"), self.viewer, window.close)
        self.viewer.outgoing.connect(self._outgoing)
        self.viewer.stopped.connect(self.stop)
        self.viewer.destroyed.connect(self._closed)
        stream.incoming.connect(self._incoming)
        stream.finished.connect(self._finish)
        stream.finished.connect(stream.deleteLater)

    def start(self):
        self.show()
        if self._stream:
            self._stream.start()

    def show(self):
        if self.viewer.isMinimized():
            self.viewer.showNormal()
        else:
            self.viewer.show()
        self.viewer.raise_()
        self.viewer.activateWindow()

    def _live(self):
        # The mTLS stream monitors revocation for the whole call, including
        # direct ICE paths. Its reader can stop before Qt delivers finished.
        if self._stream and self._stream.active:
            return True
        if self._engine:
            self._drop_engine()
            self.viewer.pause_picture()
        return False

    def _incoming(self, packet):
        if not self._live():
            return
        try:
            if self._engine and packet.startswith(b"S"):
                self._engine.send(packet)
                return
            event = remote.parse(packet)
            if event == {"type": "waiting"} and not self._waiting and not self._engine:
                self._waiting = True
                return
            if (self._engine or not self._waiting or event["type"] != "ready" or len(event) != 3
                    or type(event.get("control")) is not bool or event["control"] and not self._control):
                raise ValueError
            grant = remote.validate_direct(event["direct"], data_only=False)
            self._control = event["control"]
            self.viewer.ready(self._control)
            if self._live():
                self._engine = crossdesk.Engine(grant, viewer=True, control=self._control)
                self._timer.start()
        except (ValueError, TypeError, KeyError, OverflowError):
            self._finish("protocol")
        except (OSError, RuntimeError, MemoryError):
            self._finish("failed")

    def _outgoing(self, event):
        if not self._live():
            return
        try:
            kind = event["type"]
            if kind == "visible":
                if type(event["value"]) is not bool:
                    raise ValueError
                if self._connected and event["value"] != self._visible:
                    self._change_picture(kind, event["value"])
                return
            if self._pending or not self._visible or kind == "release" and not self._painted:
                return
            if not self._connected:
                raise ValueError
            if kind == "ack":
                # Only the existing Viewer's paint receipt can arm input.
                if len(event) != 2 or type(event["seq"]) is not int or not 1 <= event["seq"] <= 0xffffffff:
                    raise ValueError
                self._painted = True
            elif not self._painted:
                raise ValueError
            elif kind == "quality":
                if len(event) != 2 or event.get("value") not in ("auto", "sharp", "smooth"):
                    raise ValueError
            elif kind == "video" and self._displays:
                remote.validate_video(event)
            elif kind == "display":
                key = remote.validate_display(event, self._displays)
                if key != self._selected:
                    self._change_picture(kind, key)
                return
            elif self._control:
                remote.validate_input(event)
            else:
                raise ValueError
            fields = dict(event)
            del fields["type"]
            self._engine.send(remote.message(kind, **fields))
        except (ValueError, TypeError, KeyError, OverflowError):
            self._finish("protocol")
        except (OSError, RuntimeError, MemoryError):
            self._finish("failed")

    def _change_picture(self, kind, value):
        # Release held keys before retiring this display. Minimize and restore
        # can be queued behind a screen switch, so receipts must be FIFO.
        self.viewer.pause_picture(switching=kind == "display")
        if not self._live() or not self._connected:
            return
        if len(self._pending) >= 32:
            raise ValueError
        self._pending.append((kind, value))
        self._painted = False
        if kind == "visible":
            self._visible = value
            self._engine.send(remote.message(kind, value=value))
        else:
            self._engine.send(remote.message(kind, id=value))

    def _receipt(self, event):
        if not self._pending or event["type"] != self._pending[0][0]:
            raise ValueError
        kind, value = self._pending[0]
        if kind == "display":
            if remote.validate_display(event, self._displays, receipt=True) != value:
                raise ValueError
        elif len(event) != 3 or event.get("value") is not value:
            raise ValueError
        self.viewer.discard_through(event["seq"])
        if kind == "display":
            self._selected = value
            self.viewer.set_displays(self._displays, value)
        self._pending.popleft()

    def _native(self, packet):
        if packet.startswith(b"S"):
            self._stream.send(packet)
            return
        if packet.startswith(b"F"):
            if not self._connected:
                raise ValueError
            if self._visible and not self._pending:
                self.viewer.picture(packet)
            return
        event = remote.parse(packet)
        kind = event["type"]
        if kind == "end" and isinstance(event.get("code"), str):
            self._finish(event["code"])
        elif event == {"type": "connected"} and not self._connected:
            if not self._stream.connected():
                self._drop_engine()
                return
            self._connected = True
            if self.viewer.isMinimized():
                self._change_picture("visible", False)
        elif not self._connected:
            raise ValueError
        elif kind == "displays" and not self._displays:
            self._displays = remote.validate_displays(event)
            self._selected = event["selected"]
            self.viewer.set_displays(self._displays, self._selected)
        elif kind in ("visible", "display"):
            self._receipt(event)
        elif kind == "cursor" and len(event) == 3:
            if self._visible and not self._pending:
                self.viewer.cursor(event["x"], event["y"])
        else:
            raise ValueError

    def _pump(self):
        if not self._engine or not self._live():
            return
        try:
            self.viewer.check_picture()
            until = monotonic() + .005
            for _ in range(32):
                if not self._engine or not self._live():
                    return
                packet = self._engine.receive()
                if packet is None:
                    break
                if not self._live():
                    return
                self._native(packet)
                if monotonic() >= until:
                    break
            now = monotonic()
            if self._connected and now >= self._next_stats and self._live():
                self._next_stats = now + .25
                stats = self._engine.stats
                self.viewer.set_path(stats.get("path"))
                self.viewer.set_stats(stats)
        except (ValueError, TypeError, KeyError, OverflowError):
            self._finish("protocol")
        except (OSError, RuntimeError, MemoryError, BufferError):
            self._finish("failed")

    def _drop_engine(self):
        self._timer.stop()
        self._connected = self._painted = False
        engine, self._engine = self._engine, None
        if engine:
            engine.close()

    def _finish(self, code):
        stream, self._stream = self._stream, None
        if stream:
            self._drop_engine()
            recording = code == "screen" and self.target == "mac" and stream.awaiting_host
            stream.close(code)
            self.viewer.finish("mac_recording" if recording else code)

    def stop(self):
        stream, self._stream = self._stream, None
        ready = self._engine is not None
        self._drop_engine()
        if stream:
            stream.close("ended" if ready else "cancelled")

    def _closed(self):
        self.stop()
        self.closed.emit()
        self.deleteLater()
