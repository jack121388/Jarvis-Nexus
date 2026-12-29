"""The remote screen, its bounded RGB backing store and focused input."""

import sys

from PySide6.QtCore import QByteArray, QBuffer, QEvent, QIODevice, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget

from jarvis.remote import coordinate, unframe, validate_input

from ..design import color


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


def _jpeg(data, width, height):
    # Each legacy full frame or tile is a complete JPEG. Never probe for
    # another image codec or allocate pixels from an unchecked JPEG header.
    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    if not buffer.open(QIODevice.ReadOnly):
        raise ValueError
    reader = QImageReader(buffer, b"jpeg")
    reader.setAutoDetectImageFormat(False)
    reader.setAutoTransform(False)
    expected = QSize(width, height)
    if not reader.canRead() or reader.size() != expected:
        raise ValueError
    image = reader.read()
    if image.isNull() or image.size() != expected:
        raise ValueError
    image.setDevicePixelRatio(1.)
    return image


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

    def video(self, seq, image):
        # The decoder hands over an owned RGB32 image on the GUI thread.
        if seq != self._seq + 1 or image.isNull():
            raise ValueError
        self._image = image
        self._seq = seq
        self.update()

    def apply(self, packet, *, after_video=None):
        # unframe enforces the byte, canvas and tile bounds before decoding.
        seq, cw, ch, x, y, w, h, jpeg = unframe(packet)
        full = (x, y, w, h) == (0, 0, cw, ch)
        if after_video is not None:
            # A switch can overtake pending video decodes. Never patch an
            # older video frame, even when its dimensions happen to match.
            if not full or seq != after_video + 1:
                raise ValueError
        elif seq != self._seq + 1:
            raise ValueError
        if not full and self._image.size() != QSize(cw, ch):
            raise ValueError
        image = _jpeg(jpeg, w, h)
        if full:
            self._image = image.convertToFormat(QImage.Format_RGB32)
            if self._image.isNull():
                raise ValueError
            self.update()
        else:
            with QPainter(self._image) as painter:
                painter.drawImage(x, y, image)
            rect = self._fit()
            sx, sy = rect.width() / cw, rect.height() / ch
            # Include the filter footprint on both sides of a changed tile.
            dirty = QRectF(rect.x() + (x - 1) * sx, rect.y() + (y - 1) * sy,
                           (w + 2) * sx, (h + 2) * sy)
            self.update(dirty.toAlignedRect())
        self._seq = seq

    def clear(self):
        self.allow_input(False)
        self._image = QImage()
        self._pointer = None
        self._seq = self.displayed_seq = 0
        self.update()

    def _fit(self):
        if self._image.isNull() or self.width() < 1 or self.height() < 1:
            return QRectF()
        # Use the same logical rectangle for painting, pointer and input,
        # including when the window moves between displays at different DPI.
        ratio = self.devicePixelRatioF()
        size = self.size() * ratio
        image = self._image.size().scaled(size, Qt.KeepAspectRatio).expandedTo(QSize(1, 1))
        x = (size.width() - image.width()) // 2
        y = (size.height() - image.height()) // 2
        return QRectF(x / ratio, y / ratio, image.width() / ratio, image.height() / ratio)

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
        if not coordinate(x) or not coordinate(y):
            raise ValueError
        rect = self._fit()
        old = self._hotspot(rect)
        self._pointer = (x, y)
        for point in (old, self._hotspot(rect)):
            self.update(QRectF(point.x() - 10, point.y() - 10, 20, 20).toAlignedRect())

    def paintEvent(self, event):
        rect = self._fit()
        with QPainter(self) as painter:
            painter.fillRect(event.rect(), QColor("#101113"))
            if rect.isEmpty():
                return
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            painter.drawImage(rect, self._image, QRectF(self._image.rect()))
            if self._pointer is not None:
                painter.save()
                painter.setClipRect(rect)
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
                painter.drawRect(QRectF(self.rect()).adjusted(1, 1, -1, -1))
        if self._seq > self.displayed_seq:
            self.displayed_seq = self._seq
            self.displayed.emit()

    def allow_input(self, enabled):
        self._control = enabled and bool(self.displayed_seq)
        if not self._control:
            self.release_input()
            self.clearFocus()
        # Click focus is explicit below. A click in a letterbox margin must
        # never arm the keyboard or map to a desktop edge.
        self.setFocusPolicy(Qt.TabFocus if self._control else Qt.NoFocus)
        self.setAttribute(Qt.WA_InputMethodEnabled, self._control)
        self.update()

    def _available(self):
        return (self._control and self.isEnabled() and self.isVisible() and self.isActiveWindow()
                and not self.window().isMinimized() and not QApplication.activePopupWidget()
                and not QApplication.activeModalWidget())

    def _active(self):
        return self.hasFocus() and self._available()

    def release_input(self):
        self._cancel_preedit()
        self._ime_point = None
        self._motion.stop()
        self._move = None
        held = bool(self._buttons) or any(self._keys.values())
        self._buttons.clear()
        self._keys.clear()
        if held:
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
        if (kind in (QEvent.WindowDeactivate, QEvent.Hide)
                or kind == QEvent.EnabledChange and not self.isEnabled()
                or kind == QEvent.UngrabMouse and self._buttons):
            self.release_input()
        elif kind in (QEvent.ShortcutOverride, QEvent.KeyPress, QEvent.KeyRelease) and self._active():
            # QWidget normally moves focus before keyPressEvent for Tab.
            event.accept()
            if kind != QEvent.ShortcutOverride:
                self._key(event, kind == QEvent.KeyPress)
            return True
        return super().event(event)

    def _position(self, point, drag=False):
        box = self._fit()
        if not self._available() or box.isEmpty():
            return None
        if not drag and not (box.left() <= point.x() < box.right() and box.top() <= point.y() < box.bottom()):
            return None
        w, h = self._span(box)
        x = (point.x() - box.x()) / w if w else 0.
        y = (point.y() - box.y()) / h if h else 0.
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
        physical = event.nativeScanCode() or event.nativeVirtualKey() or -key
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
        area = rect.adjusted(4, 4, -4, -4)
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
        if self._preedit:
            self._update_ime()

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
