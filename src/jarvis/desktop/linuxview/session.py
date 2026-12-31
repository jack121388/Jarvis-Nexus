"""One Linux viewer, one authenticated signaling stream and one native video peer."""
from __future__ import annotations

from collections import deque
import re
from time import monotonic
import unicodedata

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut, QTextOption
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QToolButton, QVBoxLayout,
)

from ... import crossdesk, remote
from ..design import icon
from ..remote.viewer import Viewer


# The standalone package has no clipboard bridge. Accept only plain text and
# ordinary X11 selection aliases, never a private marker or another payload.
_PLAIN = re.compile(r'text/plain(?:\s*;\s*charset\s*=\s*"?(?:utf-?8|us-ascii)"?)?', re.I)
_X11 = {"utf8_string", "string", "text", "compound_text", "targets", "timestamp", "multiple", "save_targets"}
_INVALID = "只支持一行纯文本，最多 64 个字符。请检查内容和格式后重试。"
_PRIVATE = "可能含有密码、验证码或其他敏感信息，已阻止粘贴。"
_SECRET = re.compile(
    r"密[码碼钥鑰]|金鑰|私[钥鑰]|[验驗][证證][码碼]|口令|安全[码碼]|配[对對][码碼]|"
    r"登[录錄入][码碼]|[动動][态態][码碼]|[凭憑][据據]|令牌|"
    r"(?:jarvis|otpauth)://|-----BEGIN |passw(?:or)?d|passphrase|passcode|credential|"
    r"(?:api|private|access|secret|session)[_. -]?key|secret|token|cookie|authorization|"
    r"\b(?:pwd|pin|otp|2fa|bearer|verification code|one[- ]time code)\b|session[_. -]?id|"
    r"\b(?:auth|key|session|login)['\" ]*[:=]|"
    r"(?:sk-|gh[pousr]_|github_pat_|glpat-|xox[baprs]-|AKIA|ASIA|eyJ)[a-z0-9_-]{4,}|"
    r"@|(?:\d[ -]?){4,}|(?:^|[/\\])(?:\.ssh[/\\]|\.env\b|id_(?:rsa|dsa|ed25519)\b)", re.I)


def _sensitive(text):
    # An unmarked password can look like ordinary words. Also require
    # deliberate review of the exact value and destination on every paste.
    value = "".join(c for c in unicodedata.normalize("NFKD", text) if unicodedata.category(c) != "Mn")
    if _SECRET.search(value) or _SECRET.search(re.sub(r"[-_. ]", "", value)):
        return True
    words = value.split()
    for word in words:
        if len(words) > 1:
            word = word.strip(".,!?;:，。！？；：")
        if len(word) < 6:
            continue
        lower, upper = any(c.islower() for c in word), any(c.isupper() for c in word)
        number = any(c.isdigit() for c in word)
        symbol = any(not c.isalnum() for c in word)
        if (number and (lower or upper) or lower and upper and symbol
                or re.search(r"[A-Za-z0-9+/_=-]{24,}", word)):
            return True
    return False


def _read_text(clipboard, current):
    try:
        if not current():
            return "", _INVALID
        mime = clipboard.mimeData()
        if mime is None:
            return "", _INVALID
        plain = None
        for name in mime.formats():
            if _PLAIN.fullmatch(name):
                if plain is None or name == "text/plain":
                    plain = name
            elif name.lower() not in _X11:
                return "", _INVALID
        # Querying the owner for formats can itself run a nested event loop.
        if plain is None or not current():
            return "", _INVALID
        raw = mime.data(plain)
        if not 1 <= len(raw) <= 64 * 4:
            return "", _INVALID
        text = bytes(raw).decode("ascii" if "us-ascii" in plain.lower() else "utf-8")
        if len(text) > 64 or not text.strip() or not text.isprintable():
            return "", _INVALID
        if _sensitive(text):
            return "", _PRIVATE
        remote.validate_input(dict(type="text", text=text))
        return text, ""
    except (OSError, RuntimeError, ValueError, TypeError, MemoryError):
        return "", _INVALID


class _PasteReview(QDialog):
    """A short-lived local preview. Only the explicit button can send."""

    def __init__(self, parent, source):
        super().__init__(parent)
        self.source = source
        self.text = ""
        self.clipboard = None
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle("从本机粘贴")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)
        self.note = QLabel()
        self.note.setTextFormat(Qt.PlainText)
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.preview = QPlainTextEdit()
        self.preview.setAccessibleName("待粘贴的纯文本")
        self.preview.setReadOnly(True)
        self.preview.setUndoRedoEnabled(False)
        self.preview.setTextInteractionFlags(Qt.NoTextInteraction)
        self.preview.setContextMenuPolicy(Qt.NoContextMenu)
        self.preview.setAcceptDrops(False)
        self.preview.setWordWrapMode(QTextOption.WrapAnywhere)
        self.preview.setFixedHeight(self.preview.fontMetrics().lineSpacing() * 5 + 26)
        layout.addWidget(self.preview)
        actions = QHBoxLayout()
        actions.addStretch()
        self.cancel = QPushButton("取消")
        self.cancel.setDefault(True)
        self.cancel.clicked.connect(self.reject)
        actions.addWidget(self.cancel)
        self.confirm = QPushButton("确认粘贴一次")
        self.confirm.setProperty("primary", True)
        self.confirm.setAutoDefault(False)
        actions.addWidget(self.confirm)
        for button in (self.cancel, self.confirm):
            button.setMinimumHeight(32)
            button.setCursor(Qt.PointingHandCursor)
        layout.addLayout(actions)

    def present(self, destination, text, error):
        self.text = text
        self.note.setText(error or f"将向{destination}的当前输入位置发送 {len(text)} 个字符。"
                           "请核对内容和位置，勿发送密码、密钥或验证码。")
        self.preview.setPlainText(text)
        self.preview.setVisible(bool(text))
        self.confirm.setVisible(bool(text))
        if error:
            self.cancel.setText("关闭")
        self.resize(min(440, self.parentWidget().width() - 28), self.minimumSizeHint().height())
        self.cancel.setFocus()
        self.open()

    def changeEvent(self, event):
        super().changeEvent(event)
        if (event.type() == QEvent.ActivationChange and not self.isActiveWindow()
                or event.type() == QEvent.WindowStateChange and self.isMinimized()):
            self.reject()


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
        self._review = None
        self._paste_button = paste = QToolButton() if control is True else None
        self.viewer = Viewer(target, control, window, paste_button=paste)
        if paste is not None:
            paste.setText("粘贴文本")
            paste.setIcon(icon("copy"))
            paste.setAccessibleName("从本机粘贴文本")
            paste.setToolTip("从本机剪贴板预览并粘贴一行纯文本，最多 64 个字符")
            paste.clicked.connect(self._paste)
            paste.installEventFilter(self)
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

    def eventFilter(self, watched, event):
        # Losing the button, even for a single frame, retires the review.
        if event.type() == QEvent.Hide or event.type() == QEvent.EnabledChange and not watched.isEnabled():
            self._cancel_paste()
        return False

    def _paste_source(self, review=None):
        if (not self._control or not self._connected or not self._engine or not self._painted
                or self._pending or not self._visible or not self._stream or not self._stream.active
                or not self.viewer.accepts_paste(self.target, self._selected)
                or QApplication.activePopupWidget() or QApplication.activeModalWidget() is not review
                or QApplication.activeWindow() is not (review or self.viewer)
                or QApplication.applicationState() != Qt.ApplicationActive):
            return None
        return self._stream, self._engine, self.target, self._selected

    def _paste(self):
        if (self.sender() is not self._paste_button or self._review is not None
                or not (source := self._paste_source())):
            return
        review = self._review = _PasteReview(self.viewer, source)
        review.finished.connect(self._review_closed)
        review.confirm.clicked.connect(self._confirm_paste)

        def current():
            return self._review is review and source == self._paste_source()

        # X11 can process events while fetching selection data. Invalidate
        # on an owner change, without reading any replacement or monitoring
        # changes outside this user-initiated preview.
        try:
            clipboard = QApplication.clipboard()
            clipboard.dataChanged.connect(review.reject)
            review.clipboard = clipboard
            text, error = _read_text(clipboard, current)
        except (AttributeError, OSError, RuntimeError):
            text, error = "", _INVALID
        if self._review is not review:
            return
        if source != self._paste_source():
            review.reject()
            return
        name = {"windows": "Windows", "mac": "Mac", "server": "服务器桌面"}[self.target]
        if len(self._displays) > 1:
            name += f"（显示器 {list(self._displays).index(self._selected) + 1}）"
        review.present(name, text, error)

    def _review_closed(self):
        review = self.sender()
        if self._review is review:
            self._review = None
            if review.clipboard is not None:
                review.clipboard.dataChanged.disconnect(review.reject)
            review.source = review.clipboard = None
            review.text = ""
            review.preview.clear()

    def _cancel_paste(self):
        if self._review is not None:
            self._review.reject()

    def _confirm_paste(self):
        review = self._review
        if review is None or self.sender() is not review.confirm:
            return
        text = review.text
        if (not text or review.preview.toPlainText() != text or not review.confirm.isVisible()
                or review.source != self._paste_source(review)):
            review.reject()
            return
        # Retire the single-use approval before dispatching to the same
        # validated text path as an IME commit. Never synthesize Ctrl+V.
        review.text = ""
        self._outgoing(dict(type="text", text=text))
        if self._review is review:
            review.accept()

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
            self._cancel_paste()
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
        self._cancel_paste()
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
