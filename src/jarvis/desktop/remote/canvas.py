"""The remote screen, its bounded RGB backing store and focused input."""

import struct
import sys
from time import monotonic

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget

from jarvis.remote import MAX_HEIGHT, MAX_WIDTH, coordinate, validate_input

from ..design import color
from ..i18n import tr
from ._viewport import Viewport, ZOOM_LEVELS


_K = Qt.Key
_FUNCTION = {
    _K.Key_Shift: "Shift", _K.Key_Alt: "Alt", _K.Key_Backspace: "Backspace",
    _K.Key_Tab: "Tab", _K.Key_Backtab: "Tab", _K.Key_Return: "Return", _K.Key_Enter: "Return",
    _K.Key_Escape: "Esc", _K.Key_Delete: "Delete", _K.Key_Home: "Home", _K.Key_End: "End",
    _K.Key_PageUp: "PageUp", _K.Key_PageDown: "PageDown", _K.Key_Left: "Left",
    _K.Key_Right: "Right", _K.Key_Up: "Up", _K.Key_Down: "Down", _K.Key_Insert: "Insert",
    **{_K.Key_F1 + i: f"F{i + 1}" for i in range(12)},
}
_SYMBOLS = {
    " ": "Space", "-": "Minus", "=": "Equal", "[": "BracketLeft", "]": "BracketRight",
    "\\": "Backslash", ";": "Semicolon", "'": "Apostrophe", ",": "Comma", ".": "Period",
    "/": "Slash", "\x60": "Grave",
}
_SHIFTED = dict(zip("!@#$%^&*()_+{}|:\"<>?~", "1234567890-=[]\\;',./\x60"))
_BUTTONS = {Qt.LeftButton: "left", Qt.RightButton: "right", Qt.MiddleButton: "middle"}
_SHORTCUTS = ((Qt.ControlModifier, _K.Key_Control), (Qt.MetaModifier, _K.Key_Meta),
              (Qt.AltModifier, _K.Key_Alt))
# Qt's ControlModifier denotes the Command key on macOS. Keep the local
# escape chord on physical Control so it cannot invoke Force Quit there.
_LOCAL = (Qt.MetaModifier if sys.platform == "darwin" else Qt.ControlModifier) | Qt.AltModifier


# A local frame from the native decoder. Never a network packet.
_PICTURE = struct.Struct("!cIHH")
_FRAME_LIFETIME = 2.5
_PAINT_RECHECK = .25


class Canvas(QWidget):
    displayed = Signal()
    outgoing = Signal(dict)
    input_rejected = Signal(bool)
    focus_changed = Signal()
    local = Signal()
    exit_fullscreen = Signal()

    def __init__(self, target):
        super().__init__()
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setMouseTracking(True)
        self._target = target
        self._image = QImage()
        self._pointer = None
        self._seq = self.displayed_seq = 0
        self.displayed_size = None
        self._received_until = self._displayed_until = self._painted_until = 0.
        self._paint_due = 0.
        self._control = False
        self._preedit = ""
        self._ime_point = None
        self._resetting_ime = False
        self._keys = {}
        self._buttons = set()
        self._motion = QTimer(self)
        self._motion.setSingleShot(True)
        self._motion.setInterval(16)
        self._motion.timeout.connect(self._send_move)
        self._move = None
        self._projection = None
        self._stalled = False
        self._viewport = Viewport(self, self._view_moved)

    def apply(self, packet, ack):
        if not isinstance(packet, bytes) or len(packet) < _PICTURE.size:
            raise ValueError
        tag, seq, width, height = _PICTURE.unpack_from(packet)
        if (tag != b"F" or seq != self._seq + 1 or seq > ack + 2
                or not 64 <= width <= MAX_WIDTH or not 64 <= height <= MAX_HEIGHT or (width | height) & 1
                or len(packet) != _PICTURE.size + width * height * 4):
            raise ValueError
        # Both supported desktop platforms are little-endian. Copy straight
        # into Qt's owned backing store before the engine releases the packet.
        resized = self._image.width() != width or self._image.height() != height
        if resized:
            self._image = QImage(width, height, QImage.Format_RGB32)
            if self._image.isNull():
                raise MemoryError
        self._image.bits().cast("B")[:] = memoryview(packet)[_PICTURE.size:]
        self._seq = seq
        now = monotonic()
        self._received_until = now + _FRAME_LIFETIME
        if not self._paint_due:
            self._paint_due = now + _PAINT_RECHECK
        if resized:
            self._refit()
        self.update()

    def clear(self, *, through=0):
        self.allow_input(False)
        self._image = QImage()
        self._pointer = None
        # A discarded sequence advances the decoder, never the paint receipt.
        self._seq = through
        self.displayed_seq = 0
        self.displayed_size = None
        self._received_until = self._displayed_until = self._painted_until = 0.
        self._paint_due = 0.
        self._projection = None
        self._stalled = False
        self._viewport.layout(self._image)
        self.update()

    def check_pending_paint(self):
        # Qt can keep a dirty widget without a queued window update after
        # updates were suspended. With both frame credits in use there may
        # be no further delivery to wake it. Only paintEvent grants credit.
        if not self._paint_due or (now := monotonic()) < self._paint_due:
            return
        self._paint_due = now + _PAINT_RECHECK
        if not self.isVisible() or not self.updatesEnabled() or self.window().isMinimized():
            return
        handle = self.window().windowHandle()
        if handle is not None and handle.isExposed():
            self.update()
            handle.requestUpdate()

    def fresh(self):
        return monotonic() < self._painted_until

    def _accept_displayed(self):
        # Keep the previous deadline until the queued paint ACK. A frame
        # arriving just after expiry must not erase a gap between UI ticks.
        continuous = self.fresh()
        self._painted_until = self._displayed_until
        return continuous

    @property
    def zoom(self):
        return self._viewport.zoom

    def set_zoom(self, percent):
        if type(percent) is not int or percent not in ZOOM_LEVELS:
            raise ValueError
        if percent != self.zoom:
            self.release_input()
            self._viewport.zoom = percent
            self._refit()

    @property
    def stalled(self):
        return self._stalled

    def set_stalled(self, stalled):
        self._stalled = stalled
        self.update()

    def _fit(self):
        return self._viewport.destination(self._image)

    def _refit(self):
        self._viewport.layout(self._image)
        self._view_moved()

    def _view_moved(self):
        # Never finish a drag using coordinates from a different picture.
        # A bitrate change with an identical projection needs no reset.
        if self._projection != (self._fit(), self._viewport.visible(), self.devicePixelRatioF()):
            self._motion.stop()
            self._move = None
            if self._buttons:
                self.release_input()
            if self._preedit:
                self._update_ime()
        self.update()

    def _span(self, rect):
        # Both ends refer to addressable pixels, including the final physical
        # pixel at the far edge of a Retina or fractionally scaled display.
        pixel = 1 / self.devicePixelRatioF()
        return max(0., rect.width() - pixel), max(0., rect.height() - pixel)

    def _hotspot(self, rect, position=None):
        if position is None:
            position = self._pointer
        if position is None:
            return rect.center()
        x, y = position
        width, height = self._span(rect)
        return QPointF(rect.x() + x * width, rect.y() + y * height)

    def pointer(self, x, y):
        if x == y == -1:
            # The host pointer is on a different monitor.
            position = None
        elif coordinate(x) and coordinate(y):
            position = x, y
        else:
            raise ValueError
        rect = self._fit()
        old = self._hotspot(rect)
        self._pointer = position
        for point in (old, self._hotspot(rect)):
            self.update(QRectF(point.x() - 10, point.y() - 10, 20, 20).toAlignedRect())

    def paintEvent(self, event):
        rect = self._fit()
        visible = self._viewport.visible()
        with QPainter(self) as painter:
            painter.fillRect(event.rect(), QColor("#101113"))
            if rect.isEmpty():
                return
            painter.setClipRect(visible)
            painter.setRenderHint(QPainter.SmoothPixmapTransform, self.zoom != 100)
            painter.drawImage(rect, self._image, QRectF(self._image.rect()))
            if self._stalled and (self._seq == self.displayed_seq or monotonic() >= self._received_until):
                painter.fillRect(visible, QColor(0, 0, 0, 160))
                painter.setPen(QColor("#ffffff"))
                painter.drawText(visible.adjusted(12, 4, -12, -4), Qt.AlignCenter | Qt.TextWordWrap,
                                 tr("画面已暂停，正在等待新画面。"))
            elif self._pointer is not None:
                painter.save()
                painter.setClipRect(rect, Qt.IntersectClip)
                painter.setRenderHint(QPainter.Antialiasing)
                point = self._hotspot(rect)
                for ink, width in (("#202124", 3.5), ("#ffffff", 1.8)):
                    painter.setPen(QPen(QColor(ink), width))
                    painter.drawEllipse(point, 5., 5.)
                painter.restore()
            if self._active():
                if self._preedit:
                    self._draw_preedit(painter, rect)
                painter.setPen(QPen(QColor(color("focus")), 2.))
                painter.drawRect(visible.adjusted(1, 1, -1, -1))
        self._projection = rect, visible, self.devicePixelRatioF()
        # Only painting a new picture renews input. Repaints of an old frame
        # (including cursor movement and focus changes) grant no extra time.
        if self._seq > self.displayed_seq and self.isVisible() and not self.window().isMinimized():
            self._paint_due = 0.
            self.displayed_seq = self._seq
            self.displayed_size = self._image.width(), self._image.height()
            self._displayed_until = self._received_until
            self.displayed.emit()

    def allow_input(self, enabled):
        armed = self._control
        self._control = enabled and bool(self.displayed_seq)
        if not self._control:
            # A final key-up can cross the native stale-frame cutoff in the
            # pipe. Always reset the peer when disarming a granted canvas.
            self.release_input(force=armed)
            self.clearFocus()
        # Click focus is explicit below. A click in a letterbox margin must
        # never arm the keyboard or map to a desktop edge.
        self.setFocusPolicy(Qt.TabFocus if self._control else Qt.NoFocus)
        self.setAttribute(Qt.WA_InputMethodEnabled, self._control)
        self.update()

    def _available(self):
        return (self._control and self.fresh() and self.isEnabled() and self.isVisible() and self.isActiveWindow()
                and not self.window().isMinimized() and not QApplication.activePopupWidget()
                and not QApplication.activeModalWidget())

    def _active(self):
        return self.hasFocus() and self._available()

    def release_input(self, *, force=False):
        self._cancel_preedit()
        self._ime_point = None
        self._motion.stop()
        self._move = None
        held = bool(self._buttons) or any(self._keys.values())
        self._buttons.clear()
        self._keys.clear()
        if held or force:
            self.outgoing.emit({"type": "release"})

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self.update()
        self.focus_changed.emit()

    def focusOutEvent(self, event):
        self.release_input()
        super().focusOutEvent(event)
        self.update()
        self.focus_changed.emit()

    def event(self, event):
        kind = event.type()
        if hasattr(self, "_viewport") and kind in (
                QEvent.DevicePixelRatioChange, QEvent.StyleChange, QEvent.LayoutDirectionChange, QEvent.LanguageChange):
            handled = super().event(event)
            if kind == QEvent.LanguageChange:
                self._viewport.translate()
            self._refit()
            return handled
        if (kind in (QEvent.WindowDeactivate, QEvent.Hide)
                or kind == QEvent.EnabledChange and not self.isEnabled()
                or kind == QEvent.UngrabMouse and self._buttons):
            self.release_input()
        elif kind in (QEvent.ShortcutOverride, QEvent.KeyPress, QEvent.KeyRelease):
            if self._active():
                # QWidget normally moves focus before keyPressEvent for Tab.
                event.accept()
                if kind != QEvent.ShortcutOverride:
                    self._key(event, kind == QEvent.KeyPress)
                return True
            if kind == QEvent.KeyRelease and self._keys:
                # Expiry, focus loss or a popup can precede the next UI tick.
                self.release_input()
        return super().event(event)

    def _position(self, point, drag=False):
        box = self._fit()
        visible = self._viewport.visible()
        # A resize, pan or DPI migration may still be queued for repaint.
        if not self._available() or self._projection != (box, visible, self.devicePixelRatioF()):
            return None
        shown = visible.intersected(box)
        if shown.isEmpty():
            return None
        if not drag and not (shown.left() <= point.x() < shown.right() and shown.top() <= point.y() < shown.bottom()):
            return None
        w, h = self._span(box)
        # Clamp an outside release to the last *visible* pixel. A scrollbar
        # or margin is never another part of the remote desktop.
        # Qt rounds the viewport to an integer number of physical pixels.
        # Do the rounding before subtracting the last pixel at fractional DPI.
        ratio = self.devicePixelRatioF()
        page = visible.size().toSize() * ratio
        px = visible.left() + max(0., min((page.width() - 1) / ratio, point.x() - visible.left()))
        py = visible.top() + max(0., min((page.height() - 1) / ratio, point.y() - visible.top()))
        x = (px - box.x()) / w if w else 0.
        y = (py - box.y()) / h if h else 0.
        return dict(x=max(0., min(1., x)), y=max(0., min(1., y)))

    def mouseMoveEvent(self, event):
        if self._active():
            self._move = self._position(event.position(), bool(self._buttons))
            if self._move and not self._motion.isActive():
                self._motion.start()

    def _send_move(self):
        pos, self._move = self._move, None
        if pos and self._active():
            self.outgoing.emit(dict(type="move", **pos))

    def mousePressEvent(self, event):
        button = _BUTTONS.get(event.button())
        if not button or button in self._buttons:
            return
        pos = self._position(event.position())
        if not pos:
            # clearFocus() can commit the native composition before focusOutEvent.
            self.release_input()
            self.clearFocus()
            return
        self.setFocus(Qt.MouseFocusReason)
        self._cancel_preedit()
        if self._active():
            self._move = None
            self._ime_point = pos["x"], pos["y"]
            self._buttons.add(button)
            self.outgoing.emit(dict(type="button", button=button, down=True, **pos))
            self._update_ime()

    def mouseDoubleClickEvent(self, event):
        self.mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        button = _BUTTONS.get(event.button())
        if button not in self._buttons:
            return
        pos = self._position(event.position(), drag=True)
        if not pos or not self._active():
            self.release_input()
            return
        # A short drag may fit between two timer ticks. Deliver its motion
        # while the button is still held so the host sees a drag, not a click.
        self._send_move()
        if button not in self._buttons:
            return
        self._buttons.remove(button)
        self.outgoing.emit(dict(type="button", button=button, down=False, **pos))

    def wheelEvent(self, event):
        pos = self._position(event.position())
        if not pos or not self._active():
            event.ignore()
            return
        delta = event.angleDelta()
        if delta.isNull():
            delta = event.pixelDelta()
        if not delta.isNull():
            self._move = None
            dx, dy = (max(-2400, min(2400, n)) for n in (delta.x(), delta.y()))
            self.outgoing.emit(dict(type="wheel", dx=dx, dy=dy, **pos))
        event.accept()

    def _token(self, key):
        # A terminal needs the physical Control key, including on macOS
        # where Qt reports it as Meta. Do not turn Command into Ctrl+C.
        if self._target == "server" and sys.platform == "darwin":
            if key == _K.Key_Meta:
                return "Ctrl"
            if key == _K.Key_Control:
                return "Meta"
        # The protocol names real Ctrl and Cmd/Win. Use the target's
        # conventional shortcut modifier for Qt's logical Control key.
        if key == _K.Key_Control:
            return "Meta" if self._target == "mac" else "Ctrl"
        if key == _K.Key_Meta:
            return "Ctrl" if self._target == "mac" else "Meta"
        if 32 <= key <= 126:
            char = _SHIFTED.get(chr(key), chr(key))
            return char.upper() if char.isalnum() else _SYMBOLS.get(char)
        return _FUNCTION.get(key)

    def _key(self, event, down):
        key, mods = event.key(), event.modifiers()
        # Keep the key chosen at press time even when Shift or the keyboard
        # layout changes before release. Repeats cannot cross a focus change.
        # Some Qt backends omit native codes. Shift may be released before
        # Tab or a punctuation key, changing its Qt key on the way up.
        base = _K.Key_Tab if key == _K.Key_Backtab else key
        if 32 <= key <= 126:
            base = ord(_SHIFTED.get(chr(key), chr(key)))
        physical = event.nativeScanCode() or event.nativeVirtualKey() or -base
        if not down:
            if not event.isAutoRepeat():
                token = self._keys.pop(physical, None)
                if token and token not in self._keys.values():
                    self.outgoing.emit(dict(type="key", key=token, down=False))
            return
        if key == _K.Key_Escape:
            if mods & _LOCAL == _LOCAL:
                self.local.emit()
                return
            if self._preedit:
                self._cancel_preedit()
                return
            if not mods and self.window().isFullScreen() and not event.isAutoRepeat():
                self.exit_fullscreen.emit()
                return
        # While composing, new keystrokes (including IME modifiers) belong
        # to the local input method. Earlier remote presses still get key-up.
        if self._preedit or event.isAutoRepeat() != (physical in self._keys):
            return
        token = self._token(key)
        modifier = token in ("Ctrl", "Alt", "Meta", "Shift")
        held = set(self._keys.values())
        if {"Ctrl", "Alt", "Delete"} <= held | {token}:
            return
        if not modifier:
            if mods & Qt.GroupSwitchModifier:
                return
            # A shortcut held before focus arrived must not turn into a
            # different action on the remote desktop (e.g. Ctrl+S into S).
            shortcut = {self._token(k) for flag, k in _SHORTCUTS if mods & flag}
            if shortcut != held.intersection(("Ctrl", "Alt", "Meta")):
                return
            if not shortcut and key not in _FUNCTION and event.text():
                text = event.text()
                # The dedicated Linux display has a US keymap. Send normal
                # ASCII as keystrokes there so shortcuts and terminal apps work.
                if self._target == "server" and len(text) == 1 and " " <= text <= "~":
                    token = self._token(ord(text))
                    needs_shift = text.isupper() or text in _SHIFTED
                    if needs_shift != ("Shift" in held):
                        token = None
                else:
                    token = None
                if token is None:
                    if self._keys.get(physical):
                        return  # Keep the original key paired through release.
                    self._keys[physical] = None
                    self._text(text)
                    return
            # Text carries its own case. A key such as Backtab or Shift+Left
            # needs the actual Shift press, which may predate canvas focus.
            shifted = bool(mods & Qt.ShiftModifier) or key == _K.Key_Backtab
            if shifted != ("Shift" in held):
                return
        if token is None:
            return
        if physical in self._keys:
            if modifier or self._keys[physical] != token:
                return
            self.outgoing.emit(dict(type="key", key=token, down=False))
            if self._keys.get(physical) != token or not self._active():
                return  # The synchronous receiver may have ended input.
        elif token in held:
            self._keys[physical] = token
            return
        self._keys[physical] = token
        self.outgoing.emit(dict(type="key", key=token, down=True))

    def _text(self, text):
        if not text or not self._active():
            return
        # A rejected IME commit must not leave its prefix in a remote
        # prompt. Check the entire bounded commit before sending any of it.
        try:
            if len(text) > 4096:
                raise ValueError
            packets = [validate_input(dict(type="text", text=text[i:i + 64]))
                       for i in range(0, len(text), 64)]
        except ValueError:
            self.input_rejected.emit(len(text) <= 4096)
            return
        for packet in packets:
            if not self._active():
                return
            self.outgoing.emit(packet)

    def _ime_box(self, rect):
        # Anchor to the remote click, not the moving pointer. Keep both the
        # preview and the native candidate panel's anchor in canvas coordinates.
        point = self._hotspot(rect, self._ime_point)
        area = rect.intersected(self._viewport.visible()).adjusted(4, 4, -4, -4)
        metrics = self.fontMetrics()
        height = metrics.height() + 10
        room = min(320, int(area.width()) - 20)
        if room < 1 or area.height() < height:
            return QRectF(), ""
        text = metrics.elidedText(self._preedit, Qt.ElideLeft, room)
        width = min(room, metrics.horizontalAdvance(text)) + 20
        x = max(area.left(), min(point.x() + 10, area.right() - width))
        y = point.y() + 12
        if y + height > area.bottom():
            y = max(area.top(), point.y() - 12 - height)
        y = max(area.top(), min(y, area.bottom() - height))
        return QRectF(x, y, width, height), text

    def _draw_preedit(self, painter, rect):
        # Paint after the remote image. Never put composition in its backing
        # store or add a child that could take focus or intercept a drag.
        box, text = self._ime_box(rect)
        if not text:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QColor("#a8c7fa"))
        painter.setBrush(QColor("#142033"))
        painter.drawRoundedRect(box, 7, 7)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(box, Qt.AlignCenter, text)
        painter.restore()

    def _update_ime(self):
        if self._active() and QApplication.focusObject() is self:
            QApplication.inputMethod().update(Qt.ImCursorRectangle)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # A late monitor list or a changed resource grant can reflow the
        # toolbar. A held drag must never jump to a newly mapped point.
        if self._buttons and event.oldSize() != event.size():
            self.release_input()
        self._refit()

    def _cancel_preedit(self):
        if not self._preedit:
            return
        self._preedit = ""
        self.update()
        if QApplication.focusObject() is self:
            # A native reset can synchronously deliver a final input event.
            self._resetting_ime = True
            try:
                QApplication.inputMethod().reset()
            finally:
                self._resetting_ime = False

    def inputMethodEvent(self, event):
        if self._resetting_ime:
            event.accept()
            return
        if not self._active():
            if self._preedit:
                self._preedit = ""
                self.update()
            event.ignore()
            return
        text = event.commitString()
        replacing = bool(event.replacementStart() or event.replacementLength())
        if (text or replacing) and any(self._keys.values()):
            # Release shortcut modifiers without resetting the native IME
            # mid-commit or dropping an unrelated held mouse button.
            held, self._keys = self._keys, {}
            for token in dict.fromkeys(reversed(held.values())):
                if token:
                    self.outgoing.emit(dict(type="key", key=token, down=False))
        self._preedit = event.preeditString().replace("\n", " ").replace("\r", " ")
        if replacing:
            # The protocol cannot edit surrounding text. Appending the commit
            # instead would silently change a replacement into an insertion.
            self._cancel_preedit()
            self.input_rejected.emit(False)
        else:
            if self._preedit and self._ime_point is None:
                self._ime_point = self._pointer or (.5, .5)
            self._text(text)
        self.update()
        self._update_ime()
        event.accept()

    def inputMethodQuery(self, query):
        if query == Qt.ImCursorRectangle:
            if not self._active():
                return QRectF()
            box, _ = self._ime_box(self._fit())
            if box.isEmpty():
                return QRectF()
            return QRectF(box.right() - 10, box.top(), 1, box.height())
        if query in (Qt.ImSurroundingText, Qt.ImCurrentSelection):
            return ""
        return super().inputMethodQuery(query)
