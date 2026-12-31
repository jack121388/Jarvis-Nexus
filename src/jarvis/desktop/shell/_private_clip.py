"""Short-lived copies of enrollment secrets, only used on the Qt GUI thread."""
import ctypes as c
from functools import lru_cache
from uuid import uuid4

from PySide6.QtCore import QMimeData, QObject, QTimer
from PySide6.QtWidgets import QApplication


_WINDOWS = 'application/x-qt-windows-mime;value="{}"'
_ERRORS = (AttributeError, OSError, RuntimeError, ValueError, c.ArgumentError)


@lru_cache(maxsize=1)
def _windows():
    user = c.WinDLL("user32", winmode=0x800)
    user.GetClipboardOwner.restype = c.c_void_p
    user.GetClipboardSequenceNumber.restype = c.c_uint32
    user.OpenClipboard.argtypes = [c.c_void_p]
    return user


def _clear_qt(data, name, marker, text, retries=3, expected=None):
    """Only the original Qt offer may be cleared, never a re-published copy."""
    try:
        clipboard = QApplication.clipboard()
        user = _windows() if QApplication.platformName() == "windows" else None
        if user:
            # OLE can render formats after setMimeData. Take the generation
            # here, not at publication, and recheck it under the Win32 lock.
            serial = user.GetClipboardSequenceNumber()
            owner = user.GetClipboardOwner()
            if not owner or expected and expected != (owner, serial):
                return
            if not clipboard.ownsClipboard():
                return
        if (clipboard.mimeData() is not data or bytes(data.data(name)) != marker
                or data.text() != text):
            return
        if not user:
            if clipboard.mimeData() is data:
                clipboard.clear()
            return
        if user.OpenClipboard(None):
            try:
                if owner != user.GetClipboardOwner() or serial != user.GetClipboardSequenceNumber():
                    return
                if user.EmptyClipboard():
                    return
            finally:
                user.CloseClipboard()
        # Never repeat a write. If a reader held the lock, recheck ownership
        # from scratch on each bounded cleanup attempt.
        if retries:
            QTimer.singleShot(100, lambda: _clear_qt(data, name, marker, text, retries - 1, (owner, serial)))
    except _ERRORS:
        pass


def _publish(name, marker, text):
    if QApplication.platformName() == "cocoa":
        from ._private_clip_macos import pasteboard
        return pasteboard().write(name, marker, text)
    # Publish all privacy flags with the text in one Qt offer.
    # Keep the Jarvis type for manual and automatic bridge reads.
    data = QMimeData()
    data.setData(name, marker)
    data.setData(_WINDOWS.format("ExcludeClipboardContentFromMonitorProcessing"), b"\1")
    for policy in ("CanIncludeInClipboardHistory", "CanUploadToCloudClipboard"):
        data.setData(_WINDOWS.format(policy), bytes(4))
    data.setText(text)
    clipboard = QApplication.clipboard()
    clipboard.setMimeData(data)
    if (clipboard.mimeData() is data and bytes(data.data(name)) == marker
            and data.text() == text):
        return data


def _release(offer, name, marker, text):
    if isinstance(offer, QMimeData):
        _clear_qt(offer, name, marker, text)
    else:
        from ._private_clip_macos import pasteboard
        try:
            pasteboard().clear(offer, name, marker, text)
        except _ERRORS:
            pass


class PrivateCopy(QObject):
    """A failed second copy must not lose the first copy's cleanup guard."""

    def __init__(self, parent, name):
        super().__init__(parent)
        self.name = name
        self.marker = self._offer = None
        self._busy = self._cancelled = False
        parent.destroyed.connect(self.clear)
        QApplication.instance().aboutToQuit.connect(self.clear)

    def write(self, text):
        """Return None if a synchronous clipboard signal interrupted the action."""
        if self._busy:
            return None
        if not text:
            return False
        marker = uuid4().bytes
        self._busy, self._cancelled = True, False
        try:
            try:
                offer = _publish(self.name, marker, text)
            except _ERRORS:
                offer = None
            if self._cancelled:
                if offer is not None:
                    _release(offer, self.name, marker, text)
                return None
            if offer is None:
                return False
            self.marker = marker
            self._offer = offer, text
            return True
        finally:
            self._busy = False

    def clear(self):
        self._cancelled = True
        if self._offer is None:
            return
        (offer, text), marker = self._offer, self.marker
        self.marker = self._offer = None
        busy, self._busy = self._busy, True
        try:
            _release(offer, self.name, marker, text)
        finally:
            self._busy = busy
