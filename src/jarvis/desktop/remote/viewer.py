"""A disposable native window for one explicitly granted Jarvis desktop."""

from concurrent.futures import ThreadPoolExecutor
import sys

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QAccessible, QAccessibleAnnouncementEvent, QImage, QPainter
from PySide6.QtWidgets import (
    QBoxLayout, QComboBox, QFrame, QHBoxLayout, QLabel, QMainWindow, QPushButton, QScrollArea,
    QSizePolicy, QStackedWidget, QToolButton, QVBoxLayout, QWidget,
)

from jarvis import remote
from jarvis.video import Decoder, VideoError

from ..design import confirm_action, icon
from ..i18n import tr
from .canvas import Canvas


def reason(code: str) -> str:
    """Both sides show local, translated text only, even for an unknown code."""
    return {
        "ended": tr("远程桌面会话已结束。"),
        "declined": tr("请在对方电脑的“设备与权限”中开启远程控制。"),
        "cancelled": tr("远程桌面请求已取消。"),
        "timeout": tr("远程桌面连接超时，请重新发起请求。"),
        "busy": tr("设备已有远程桌面会话，请稍后再试。"),
        "offline": tr("设备未在线。请确认对方已打开 Jarvis 并连接到服务器。"),
        "unsupported": tr("此设备不支持远程桌面。"),
        "locked": tr("设备已锁定或桌面暂不可用。"),
        "screen": tr("无法获取屏幕画面，请在共享设备上检查显示器和屏幕录制权限。"),
        "mac_recording": tr("请在 Mac 的“屏幕与系统录音”中允许 Jarvis 录屏。若系统提示重新打开应用，请重启后重新连接。"),
        "permission": tr("无法控制键盘和鼠标，请在共享设备上检查系统权限。"),
        "network": tr("连接已中断，请检查私网连接后重试。"),
        "protocol": tr("远程桌面数据无效，连接已关闭。"),
        "disabled": tr("服务器尚未启用远程桌面。"),
        "missing": tr("服务器缺少 Linux 图形桌面组件。"),
        "failed": tr("远程桌面连接失败，请稍后重试。"),
        "expired": tr("远程桌面请求已过期，请重新发起。"),
        "denied": tr("此设备没有远程桌面访问权限。"),
        "unready": tr("远程桌面尚未就绪，请稍后再试。"),
        "updated": tr("远程桌面设置已更改，请重新连接。"),
        "superseded": tr("旧的远程桌面请求已失效。"),
        "replaced": tr("此设备已在另一个窗口接收远程桌面请求。"),
        "unavailable": tr("当前服务器不支持远程桌面。"),
    }.get(code, tr("远程桌面连接失败，请稍后重试。"))


class _Symbol(QWidget):
    def __init__(self, size):
        super().__init__()
        self.setFixedSize(size, size)
        self.name = "desktop"
        self.tone = "muted"

    def paintEvent(self, event):
        with QPainter(self) as painter:
            icon(self.name, self.width(), self.tone).paint(painter, self.rect())


class _Status(QLabel):
    """Leave the session controls reachable even with a long translation."""
    def __init__(self):
        super().__init__()
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._short = ""

    def describe(self, text, short=""):
        self._short = short
        self.setAccessibleName(text)
        self.setToolTip(text)
        self._fit()

    def _fit(self):
        text, metrics = self.accessibleName(), self.fontMetrics()
        width = self.contentsRect().width()
        if self._short and metrics.horizontalAdvance(text) > width:
            text = self._short
        self.setText(metrics.elidedText(text, Qt.ElideRight, width))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()


class _Quality(QComboBox):
    def sizeHint(self):
        # The native macOS arrows can overlap the last glyph in a styled
        # combo. Allow for both insets and the arrows, for every translation.
        size = super().sizeHint()
        metrics = self.fontMetrics()
        widest = max((metrics.horizontalAdvance(self.itemText(i)) for i in range(self.count())), default=0)
        size.setWidth(max(size.width(), widest + max(44, 3 * metrics.height())))
        return size

    def showPopup(self):
        # The closed selector can shrink, but all three choices must be readable.
        self.view().setMinimumWidth(min(self.sizeHint().width(), self.screen().availableSize().width()))
        super().showPopup()

    def wheelEvent(self, event):
        # Scrolling out of the picture must not silently change quality.
        event.ignore()


class _VideoReceiver:
    """One serial decoder per session. The worker never touches a widget."""

    def __init__(self):
        self._decoder = Decoder()
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="JarvisAV1")
        self._failed = False

    def submit(self, frame, notify):
        self._worker.submit(self._decode, frame, notify)

    def _decode(self, frame, notify):
        if self._failed:
            return
        seq, width, height, data = frame
        image = None
        try:
            pixels = self._decoder.decode(width, height, data)
            if isinstance(pixels, bytes) and len(pixels) == width * height * 4:
                # Detach from the temporary decoder buffer before handing the
                # image across threads. The GUI only swaps the backing store.
                image = QImage(pixels, width, height, width * 4, QImage.Format_RGB32).copy()
        except (VideoError, MemoryError, RuntimeError, OSError, TypeError, ValueError, OverflowError):
            pass
        self._failed = image is None or image.isNull()
        try:
            notify((seq, None if self._failed else image))
        except RuntimeError:
            pass  # The window was destroyed while the codec was stopping.

    def close(self):
        self._worker.shutdown(wait=False, cancel_futures=True)
        self._decoder.close()


class Viewer(QMainWindow):
    outgoing = Signal(dict)
    stopped = Signal()
    _decoded = Signal(object)

    def __init__(self, target: str, control: bool, parent=None):
        super().__init__(parent, Qt.Window)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setObjectName("desktopViewer")
        self._target = target
        self._requested = control is True
        self._ready = self._granted = self._maximized = False
        self._end = ""
        self._ack = 0
        self._video = False
        self._receiver = None
        self._last_video = self._discarded = 0
        self._decoded.connect(self._show_video, Qt.QueuedConnection)
        self._shortcut = "⌃⌥Esc" if sys.platform == "darwin" else "Ctrl+Alt+Esc"

        shell = QWidget()
        self.setCentralWidget(shell)
        outer = QVBoxLayout(shell)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        bar = self._bar = QHBoxLayout()
        bar.setContentsMargins(12, 7, 12, 7)
        bar.setSpacing(7)
        outer.addLayout(bar)
        info = self._info = QHBoxLayout()
        actions = QHBoxLayout()
        bar.addLayout(info, 1)
        bar.addLayout(actions)
        actions.addStretch()
        self._device = _Symbol(21)
        self._device.name = target
        self._title = QLabel()
        self._title.setProperty("heading", True)
        self._title.setTextFormat(Qt.PlainText)
        self._status = _Status()
        info.addWidget(self._device)
        info.addWidget(self._title)
        info.addWidget(self._status, 1)
        self._mode = QToolButton()
        self._mode.setIcon(icon("keyboard"))
        self._mode.setCheckable(True)
        self._mode.clicked.connect(self._toggle_input)
        self._quality = _Quality()
        self._quality_label = QLabel()
        self._quality_label.setTextFormat(Qt.PlainText)
        self._quality_label.setProperty("muted", True)
        self._quality_label.setBuddy(self._quality)
        for value in ("auto", "sharp", "smooth"):
            self._quality.addItem("", value)
        self._quality.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self._quality.activated.connect(self._set_quality)
        self._full = QToolButton()
        self._full.clicked.connect(self._toggle_fullscreen)
        self._stop = QPushButton()
        self._stop.setAutoDefault(False)
        self._stop.clicked.connect(self.close)
        for widget in (self._mode, self._quality, self._full, self._stop):
            widget.setMinimumSize(32, 32)
            widget.setCursor(Qt.PointingHandCursor)
            widget.setFocusPolicy(Qt.StrongFocus)
            if widget is self._quality:
                actions.addWidget(self._quality_label)
            actions.addWidget(widget)

        self._stack = QStackedWidget()
        outer.addWidget(self._stack, 1)
        # A long explanation can scroll in a short window without changing
        # the minimum size of the live desktop or taking space from the bar.
        state = QScrollArea()
        state.setFrameShape(QFrame.NoFrame)
        state.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        state.setWidgetResizable(True)
        state.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        state.setAlignment(Qt.AlignCenter)
        message = QWidget()
        message.setMaximumWidth(520 + 2 * 18)
        layout = QVBoxLayout(message)
        layout.setContentsMargins(18, 12, 18, 12)
        layout.setSpacing(10)
        layout.addStretch()
        self._symbol = _Symbol(42)
        layout.addWidget(self._symbol, 0, Qt.AlignHCenter)
        self._headline = QLabel()
        font = self._headline.font()
        font.setPixelSize(20)
        self._headline.setFont(font)
        self._headline.setProperty("heading", True)
        self._detail = QLabel()
        self._detail.setProperty("muted", True)
        # Center the text inside full-width labels. Centering each widget
        # would shrink it after Qt calculated its height for the wider column.
        for label in (self._headline, self._detail):
            label.setTextFormat(Qt.PlainText)
            label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            label.setWordWrap(True)
            label.setAlignment(Qt.AlignCenter)
            layout.addWidget(label)
        layout.addStretch()
        state.setWidget(message)
        message.setAutoFillBackground(False)
        self._stack.addWidget(state)
        self._canvas = Canvas(target)
        self._stack.addWidget(self._canvas)
        self._canvas.outgoing.connect(self.outgoing)
        self._warning = QTimer(self)
        self._warning.setSingleShot(True)
        self._warning.timeout.connect(self._input_status)
        self._canvas.input_rejected.connect(self._invalid_input)
        self._canvas.displayed.connect(self._displayed, Qt.QueuedConnection)
        self._canvas.focus_changed.connect(self._input_status)
        self._canvas.local.connect(self._focus_toolbar)
        self._canvas.exit_fullscreen.connect(self._leave_fullscreen)
        self._refresh()
        self._stop.setFocus()
        self.setMinimumSize(360, 260)
        available = (parent or self).screen().availableSize()
        self.resize(QSize(1248, 826).boundedTo(available - QSize(64, 90)))

    def _refresh(self):
        name = {"windows": tr("Windows"), "mac": tr("Mac"), "server": tr("服务器")}[self._target]
        self.setWindowTitle(tr("{} · 远程桌面", name))
        self._title.setText(name)
        self._canvas.setAccessibleName(tr("{} 的桌面", name))
        self._quality_label.setText(tr("画质"))
        self._quality.setAccessibleName(self._quality_label.text())
        for i, label in enumerate((tr("自动"), tr("清晰优先"), tr("流畅优先"))):
            self._quality.setItemText(i, label)
            self._quality.setItemData(i, label, Qt.ToolTipRole)
        self._quality.setToolTip(tr("画质") + " · " + self._quality.currentText())
        self._full_label()
        live = bool(self._ack and not self._end)
        self._quality.setEnabled(live)
        self._quality.setVisible(live)
        can_control = live and self._granted
        self._mode.setEnabled(can_control and self._discarded <= self._ack)
        self._mode.setVisible(can_control)
        label = action = ""
        if can_control:
            label = tr("键鼠控制") if self._mode.isChecked() else tr("恢复键鼠控制")
            action = tr("切换为仅查看") if self._mode.isChecked() else label
        self._mode.setText(label)
        self._mode.setAccessibleName(label)
        self._mode.setToolTip(action)
        self._mode.setAccessibleDescription(action if action != label else "")
        self._full.setVisible(live or self.isFullScreen())
        self._stop.setText(tr("关闭") if self._end else tr("结束") if self._ready else tr("取消"))
        self._stop.setAccessibleName(self._stop.text())
        self._stop.setIcon(icon("close", 16) if self._end else icon("stop", 16, "error"))
        self._device.tone = "ok" if live else "muted"
        self._device.update()
        if live:
            self._input_status()
            self._fit_toolbar()
            return
        if self._end:
            normal = self._end in ("ended", "cancelled", "declined")
            self._symbol.name = self._target if normal else "alert"
            self._symbol.tone = "muted" if normal else "error"
            headline = tr("会话已结束") if self._ack else tr("未连接到 {}", name)
            detail = reason(self._end)
            if self._target == "server" and self._end in ("disabled", "missing"):
                detail += " " + tr("请按部署说明在服务器上启用 Linux 桌面。")
            elif self._target != "server" and self._end == "unready":
                detail += " " + tr("请先关闭对方电脑上的弹窗，再重新连接。")
            elif self._target != "server" and self._end == "offline":
                detail = tr("请先在对方电脑上打开 Jarvis。")
        elif self._ready:
            self._symbol.name = "shield"
            self._symbol.tone = "ok"
            headline = tr("正在接收画面")
            detail = tr("已获准控制键盘和鼠标。") if self._granted else tr("本次仅可查看屏幕。")
        elif self._target == "server":
            self._symbol.name = "server"
            headline = tr("正在连接服务器桌面")
            detail = tr("正在准备独立的 Linux 图形桌面。")
        else:
            self._symbol.name = self._target
            headline = tr("正在连接 {}", name)
            detail = tr("正在建立远程桌面连接…")
        self._status.describe(tr("会话已结束") if self._end and self._ack else tr("远程桌面"))
        self._canvas.setAccessibleDescription("")
        self._fit_toolbar()
        self._symbol.update()
        self._headline.setText(headline)
        self._detail.setText(detail)

    def _announce(self, text):
        if QAccessible.isActive() and self.isVisible():
            QAccessible.updateAccessibility(QAccessibleAnnouncementEvent(self, text))

    def _invalid_input(self, invalid_character):
        if self._end or not self._ack:
            return
        message = (tr("本次输入包含不支持的字符，未发送。") if invalid_character else
                   tr("· 当前输入未发送").lstrip("· "))
        self._status.describe(message)
        self._announce(message)
        self._warning.start(3500)

    def _input_status(self):
        if self._end or not self._ack:
            return
        if self._discarded > self._ack:
            hint = tr("正在接收画面")
            self._status.describe(hint)
            self._canvas.setAccessibleDescription(hint)
            return
        codec = " · CrossDesk · AV1" if self._ack <= self._last_video else ""
        enabled = self._granted and self._mode.isChecked()
        if not enabled:
            description = (tr("仅查看") if self._granted else
                           tr("本次只能查看，请检查对方电脑的键鼠控制权限。") if self._requested else
                           tr("本次仅可查看屏幕。"))
            self._status.describe(description + codec, tr("仅查看"))
            self._canvas.setAccessibleDescription(description)
            return
        hint = tr("按 {} 返回本机工具栏", self._shortcut)
        self._canvas.setAccessibleDescription(hint)
        if self._canvas.hasFocus():
            self._status.describe(hint + codec, self._shortcut)
        else:
            hint = tr("点击画面即可控制")
            self._status.describe(hint + codec, hint)

    def _toggle_input(self, checked):
        if not self._end and self._ack and self._granted and self._discarded <= self._ack:
            self._canvas.allow_input(checked)
            self._refresh()
            self._announce(self._status.accessibleName())

    def _focus_toolbar(self):
        self._canvas.release_input()
        self._mode.setFocus(Qt.ShortcutFocusReason)

    def _set_quality(self, index):
        if self._ack and not self._end:
            self._quality.setToolTip(tr("画质") + " · " + self._quality.currentText())
            self.outgoing.emit(dict(type="quality", value=self._quality.itemData(index)))

    def _full_label(self):
        full = self.isFullScreen()
        label = tr("退出全屏（Esc）") if full else tr("全屏")
        self._full.setText(label)
        self._full.setAccessibleName(label)
        self._full.setIcon(icon("compact" if full else "expand"))
        self._full.setToolTip(label)

    def _fit_toolbar(self):
        # Reserve the same space before and after a click. Moving the canvas
        # as it takes focus would change the mapping of the first drag.
        metrics = self._status.fontMetrics()
        status = preferred = metrics.horizontalAdvance(self._status.accessibleName())
        if self._ack and not self._end:
            if self._granted and self._mode.isChecked():
                status = max(metrics.horizontalAdvance(self._shortcut),
                             metrics.horizontalAdvance(tr("点击画面即可控制")))
                preferred = max(status, metrics.horizontalAdvance(tr("按 {} 返回本机工具栏", self._shortcut)))
            else:
                status = metrics.horizontalAdvance(tr("仅查看"))
        margins = self._bar.contentsMargins()
        width = self.contentsRect().width() - margins.left() - margins.right()
        gap = self._bar.spacing()
        room = width - self._info.sizeHint().width() - status - gap
        self._stop.setMinimumWidth(max(32, self._stop.sizeHint().width()))
        buttons = [b for b in (self._mode, self._full) if not b.isHidden()]
        for button in buttons:
            button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        controls = [*buttons, self._stop]
        if not self._quality.isHidden():
            controls.append(self._quality)

        def required():
            sizes = (max(w.minimumWidth(), w.sizeHint().width()) for w in controls)
            return sum(sizes) + gap * (len(controls) - 1)

        # Give the device and status their own line before dropping the
        # control caption. Keep the stop action readable in every mode.
        stacked = required() > room
        direction = QBoxLayout.Direction.TopToBottom if stacked else QBoxLayout.Direction.LeftToRight
        self._bar.setDirection(direction)
        if stacked:
            room = width
            for button in reversed(buttons):
                if required() <= room:
                    break
                button.setToolButtonStyle(Qt.ToolButtonIconOnly)
        else:
            room -= max(0, preferred - status)
        label_space = room - required() - gap
        self._quality_label.setVisible(not self._quality.isHidden()
                                       and self._quality_label.sizeHint().width() <= label_space)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_canvas"):
            self._fit_toolbar()

    def _toggle_fullscreen(self):
        if self.isFullScreen():
            self._leave_fullscreen()
        elif self._ack and not self._end:
            self._canvas.release_input()
            self.showFullScreen()

    def _leave_fullscreen(self):
        if self.isFullScreen():
            self._canvas.release_input()
            if self._maximized:
                self.showMaximized()
            else:
                self.showNormal()
            button = self._full if self._ack and not self._end else self._stop
            button.setFocus(Qt.ShortcutFocusReason)

    def changeEvent(self, event):
        super().changeEvent(event)
        if not hasattr(self, "_canvas"):
            return
        if event.type() == QEvent.WindowStateChange:
            # Native window controls can enter full screen without our button.
            was_full = bool(event.oldState() & Qt.WindowFullScreen)
            if self.isFullScreen() and not was_full:
                self._maximized = bool(event.oldState() & Qt.WindowMaximized)
            if self.isMinimized() or was_full != self.isFullScreen():
                self._canvas.release_input()
            self._full_label()
            self._full.setVisible(self.isFullScreen() or bool(self._ack and not self._end))
            self._fit_toolbar()
        elif event.type() in (QEvent.LanguageChange, QEvent.FontChange, QEvent.StyleChange):
            self._refresh()
        elif event.type() == QEvent.ActivationChange:
            if self.isActiveWindow():
                self._refresh()
            else:
                self._canvas.release_input()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and not event.modifiers() and self.isFullScreen():
            if not event.isAutoRepeat():
                self._leave_fullscreen()
            event.accept()
            return
        super().keyPressEvent(event)

    def ready(self, control: bool, video=False):
        if self._end:
            return
        if self._ready or type(control) is not bool or type(video) is not bool:
            raise ValueError
        self._ready = True
        self._video = video
        self._granted = self._requested and control
        self._mode.setChecked(self._granted)
        self._refresh()
        self._announce(self._detail.text())

    def picture(self, packet: bytes):
        if self._end:
            return
        if not self._ready or not isinstance(packet, bytes):
            raise ValueError
        if packet.startswith(b"V"):
            self._queue_video(packet)
            return
        try:
            self._canvas.apply(packet, after_video=self._last_video if self._video else None)
        except (RuntimeError, MemoryError) as exc:
            raise ValueError from exc
        if self._video:
            self._video = False
            self._stop_video()
        self._stack.setCurrentWidget(self._canvas)

    def _queue_video(self, packet):
        if not self._video:
            raise ValueError
        frame = remote.unvideo(packet)
        seq = frame[0]
        # Freeze the video window at the last real ACK on decoder failure.
        # A discard can open credit for JPEG recovery, never for more AV1.
        if seq != self._last_video + 1 or seq > self._ack + 2:
            raise ValueError
        self._last_video = seq
        if self._discarded:
            # One more unit may have been in transit at the time of failure.
            self._discard(seq)
            return
        try:
            if self._receiver is None:
                self._receiver = _VideoReceiver()
                self.destroyed.connect(self._receiver.close)
            self._receiver.submit(frame, self._decoded.emit)
        except (VideoError, RuntimeError, MemoryError, OSError):
            self._discard(seq)

    def _stop_video(self):
        receiver, self._receiver = self._receiver, None
        if receiver is not None:
            receiver.close()

    def _discard(self, seq):
        self._stop_video()
        if not self._discarded and self._ack:
            # The last painted image can no longer be trusted as a click
            # target. Release any held keys before requesting a new picture.
            self._discarded = seq
            self._warning.stop()
            self._canvas.allow_input(False)
            self._refresh()
        # Discards free transport credit only. A delayed paint notification
        # must never turn a discarded sequence into an ACK or grant input.
        for n in range(seq, self._last_video + 1):
            if self._end:
                return
            self._discarded = n
            self.outgoing.emit(dict(type="discard", seq=n))

    @Slot(object)
    def _show_video(self, result):
        if self._end or self._receiver is None:
            return  # A full JPEG can supersede queued decodes.
        seq, image = result
        if image is None:
            self._discard(seq)
            return
        try:
            self._canvas.video(seq, image)
            self._stack.setCurrentWidget(self._canvas)
        except (ValueError, RuntimeError, MemoryError):
            self.finish("protocol")

    @Slot()
    def _displayed(self):
        # The queued signal runs outside paintEvent. Coalesce updates to
        # the last painted sequence, including after a minimized window opens.
        seq = self._canvas.displayed_seq
        if self._end or seq <= max(self._ack, self._discarded):
            return
        first = not self._ack
        switched = self._ack <= self._last_video < seq
        self._ack = seq
        self.outgoing.emit(dict(type="ack", seq=seq))
        if (first or (switched and self._discarded)) and not self._end:
            self._canvas.allow_input(self._granted and self._mode.isChecked())
            self._refresh()
            self._announce(self._status.accessibleName())
        elif switched and not self._warning.isActive():
            self._input_status()

    def cursor(self, x: float, y: float):
        if self._end:
            return
        if not self._ready:
            raise ValueError
        self._canvas.pointer(x, y)

    def finish(self, code: str):
        if self._end:
            return
        self._end = code if type(code) is str and code else "failed"
        self._stop_video()
        self._canvas.clear()
        self._granted = False
        self._mode.setChecked(False)
        self._quality.hidePopup()
        self._stack.setCurrentIndex(0)
        if self.isActiveWindow() and not self.isMinimized():
            self._leave_fullscreen()
        self._refresh()
        self._stop.setFocus()
        self._announce(self._detail.text())
        self.stopped.emit()

    def can_disconnect(self):
        if self._end or not self._granted or not self._ack or self._target != "server":
            return True
        if getattr(self, "_confirming", False):
            return False
        self._confirming = True
        try:
            self._canvas.release_input()
            return confirm_action(self, tr("远程桌面"),
                                  tr("断开会关闭此 Linux 桌面和其中的应用。请先保存工作。"), tr("结束"))
        finally:
            self._confirming = False

    def closeEvent(self, event):
        if not self.can_disconnect():
            event.ignore()
            return
        if not self._end:
            self._end = "ended" if self._ready else "cancelled"
            self._stop_video()
            self._canvas.clear()
            self.stopped.emit()
        super().closeEvent(event)
