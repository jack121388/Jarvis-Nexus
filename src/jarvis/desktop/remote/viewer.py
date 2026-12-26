"""A disposable native window for one explicitly granted Jarvis desktop."""

import sys

from PySide6.QtCore import QEvent, QSize, Qt, Signal, Slot
from PySide6.QtGui import QAccessible, QAccessibleAnnouncementEvent, QPainter
from PySide6.QtWidgets import (
    QComboBox, QHBoxLayout, QLabel, QMainWindow, QPushButton, QSizePolicy, QStackedWidget,
    QToolButton, QVBoxLayout, QWidget,
)

from ..design import confirm_action, icon
from ..i18n import tr
from .canvas import Canvas


def reason(code: str) -> str:
    """Both sides show local, translated text only, even for an unknown code."""
    return {
        "ended": tr("远程桌面会话已结束。"),
        "declined": tr("对方拒绝了本次远程桌面请求。"),
        "cancelled": tr("远程桌面请求已取消。"),
        "timeout": tr("远程桌面连接超时，请重新发起请求。"),
        "busy": tr("设备已有远程桌面会话，请稍后再试。"),
        "offline": tr("设备未在线。请确认对方已打开 Jarvis 并连接到服务器。"),
        "unsupported": tr("此设备不支持远程桌面。"),
        "locked": tr("设备已锁定。请在该设备上解锁后重试。"),
        "screen": tr("无法获取屏幕画面，请在共享设备上检查显示器和屏幕录制权限。"),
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
        self.setProperty("muted", True)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._short = ""

    def describe(self, text, short=""):
        self._short = short
        self.setAccessibleName(text)
        self.setToolTip(text)
        self._fit()

    def _fit(self):
        text, metrics = self.accessibleName(), self.fontMetrics()
        if self._short and metrics.horizontalAdvance(text) > self.width():
            text = self._short
        self.setText(metrics.elidedText(text, Qt.ElideRight, self.width()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()


class _Quality(QComboBox):
    def wheelEvent(self, event):
        # Scrolling out of the picture must not silently change quality.
        event.ignore()


class Viewer(QMainWindow):
    outgoing = Signal(dict)
    stopped = Signal()

    def __init__(self, target: str, control: bool, parent=None):
        super().__init__(parent, Qt.Window)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setObjectName("desktopViewer")
        self._target = target
        self._requested = control is True
        self._ready = self._granted = self._maximized = False
        self._end = ""
        self._ack = 0
        self._shortcut = "⌃⌥Esc" if sys.platform == "darwin" else "Ctrl+Alt+Esc"

        shell = QWidget()
        self.setCentralWidget(shell)
        outer = QVBoxLayout(shell)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        bar = QHBoxLayout()
        bar.setContentsMargins(12, 7, 12, 7)
        bar.setSpacing(7)
        outer.addLayout(bar)
        self._device = _Symbol(21)
        self._device.name = target
        self._title = QLabel()
        self._title.setProperty("heading", True)
        self._title.setTextFormat(Qt.PlainText)
        self._status = _Status()
        bar.addWidget(self._device)
        bar.addWidget(self._title)
        bar.addSpacing(4)
        bar.addWidget(self._status, 1)
        self._mode = QToolButton()
        self._mode.setIcon(icon("keyboard"))
        self._mode.setCheckable(True)
        self._mode.clicked.connect(self._toggle_input)
        self._quality = _Quality()
        for value in ("auto", "sharp", "smooth"):
            self._quality.addItem("", value)
        self._quality.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self._quality.setMaximumWidth(164)
        self._quality.activated.connect(self._set_quality)
        self._full = QToolButton()
        self._full.clicked.connect(self._toggle_fullscreen)
        self._stop = QPushButton()
        self._stop.clicked.connect(self.close)
        for widget in (self._mode, self._quality, self._full, self._stop):
            widget.setMinimumSize(32, 32)
            widget.setCursor(Qt.PointingHandCursor)
            widget.setFocusPolicy(Qt.StrongFocus)
            bar.addWidget(widget)

        self._stack = QStackedWidget()
        outer.addWidget(self._stack, 1)
        state = QWidget()
        layout = QVBoxLayout(state)
        layout.setContentsMargins(24, 24, 24, 24)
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
        for label in (self._headline, self._detail):
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            label.setAlignment(Qt.AlignCenter)
            label.setMaximumWidth(520)
            layout.addWidget(label, 0, Qt.AlignHCenter)
        layout.addStretch()
        self._stack.addWidget(state)
        self._canvas = Canvas(target)
        self._stack.addWidget(self._canvas)
        self._canvas.outgoing.connect(self.outgoing)
        self._canvas.displayed.connect(self._displayed, Qt.QueuedConnection)
        self._canvas.focus_changed.connect(self._input_status)
        self._canvas.local.connect(self._focus_toolbar)
        self._canvas.exit_fullscreen.connect(self._leave_fullscreen)
        self._refresh()
        self._stop.setFocus()
        self.setMinimumSize(480, 300)
        available = (parent or self).screen().availableSize()
        self.resize(QSize(1248, 826).boundedTo(available - QSize(64, 90)))

    def _refresh(self):
        name = {"windows": tr("Windows"), "mac": tr("Mac"), "server": tr("服务器")}[self._target]
        self.setWindowTitle(tr("{} · 远程桌面", name))
        self._title.setText(name)
        self._canvas.setAccessibleName(tr("{} 的桌面", name))
        self._mode.setText(tr("键鼠控制"))
        self._mode.setAccessibleName(self._mode.text())
        self._quality.setAccessibleName(tr("画质"))
        for i, label in enumerate((tr("自动"), tr("清晰优先"), tr("流畅优先"))):
            self._quality.setItemText(i, label)
        self._quality.setToolTip(tr("画质") + " · " + self._quality.currentText())
        self._full_label()
        live = bool(self._ack and not self._end)
        self._quality.setEnabled(live)
        self._quality.setVisible(live)
        self._mode.setEnabled(live and self._granted)
        self._mode.setVisible(live and self._granted)
        self._full.setVisible(live or self.isFullScreen())
        self._stop.setText(tr("关闭") if self._end else tr("结束") if self._ready else tr("取消"))
        self._stop.setIcon(icon("close", 16) if self._end else icon("stop", 16, "error"))
        self._fit_toolbar()
        self._device.tone = "ok" if live else "muted"
        self._device.update()
        if live:
            self._input_status()
            return
        if self._end:
            normal = self._end in ("ended", "cancelled", "declined")
            self._symbol.name = self._target if normal else "alert"
            self._symbol.tone = "muted" if normal else "error"
            headline = tr("会话已结束") if self._ack else tr("未连接到 {}", name)
            detail = reason(self._end)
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
            headline = tr("等待 {} 确认", name)
            detail = (tr("请在对方的 Jarvis 中确认键鼠控制请求。")
                      if self._requested else tr("请在对方的 Jarvis 中确认屏幕查看请求。"))
        self._status.describe(tr("远程桌面"))
        self._symbol.update()
        self._headline.setText(headline)
        self._detail.setText(detail)

    def _announce(self, text):
        if QAccessible.isActive() and self.isVisible():
            QAccessible.updateAccessibility(QAccessibleAnnouncementEvent(self, text))

    def _input_status(self):
        if self._end or not self._ack:
            return
        enabled = self._granted and self._mode.isChecked()
        self._mode.setToolTip(tr("切换为仅查看") if enabled else tr("恢复键鼠控制"))
        self._mode.setAccessibleDescription(self._mode.toolTip())
        description = tr("仅查看")
        if enabled:
            description = tr("按 {} 返回本机工具栏", self._shortcut)
        self._canvas.setAccessibleDescription(description)
        if enabled and not self._canvas.hasFocus():
            description = tr("点击画面即可控制")
        self._status.describe(description, self._shortcut if enabled and self._canvas.hasFocus() else "")

    def _toggle_input(self, checked):
        if not self._end and self._ack and self._granted:
            self._canvas.allow_input(checked)
            self._input_status()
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
        label = tr("退出全屏") if full else tr("全屏")
        self._full.setText(label)
        self._full.setAccessibleName(label)
        self._full.setIcon(icon("compact" if full else "expand"))
        self._full.setToolTip(tr("退出全屏（Esc）") if full else label)

    def _fit_toolbar(self):
        # On smaller displays keep the end button and the local escape
        # shortcut readable. Collapse the other captions before eliding it.
        room = self.width() - self._title.sizeHint().width() - self._stop.sizeHint().width()
        room -= 98 + self._status.fontMetrics().horizontalAdvance(self._shortcut)
        if not self._quality.isHidden():
            room -= min(self._quality.maximumWidth(), self._quality.sizeHint().width())
        buttons = [button for button in (self._full, self._mode) if not button.isHidden()]
        room -= 32 * len(buttons)
        for button in buttons:
            extra = button.fontMetrics().horizontalAdvance(button.text()) + 12
            if room >= extra:
                button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
                room -= extra
            else:
                button.setToolButtonStyle(Qt.ToolButtonIconOnly)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_canvas"):
            self._fit_toolbar()

    def _toggle_fullscreen(self):
        if self.isFullScreen():
            self._leave_fullscreen()
        elif self._ack and not self._end:
            self._maximized = self.isMaximized()
            self._canvas.release_input()
            self.showFullScreen()

    def _leave_fullscreen(self):
        if self.isFullScreen():
            self._canvas.release_input()
            if self._maximized:
                self.showMaximized()
            else:
                self.showNormal()
            self._full.setFocus(Qt.ShortcutFocusReason)

    def changeEvent(self, event):
        super().changeEvent(event)
        if not hasattr(self, "_canvas"):
            return
        if event.type() == QEvent.WindowStateChange:
            if self.isMinimized():
                self._canvas.release_input()
            self._full_label()
            self._full.setVisible(self.isFullScreen() or bool(self._ack and not self._end))
            self._fit_toolbar()
        elif event.type() in (QEvent.ActivationChange, QEvent.LanguageChange):
            if self.isActiveWindow():
                self._refresh()
            else:
                self._canvas.release_input()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and not event.modifiers() and self.isFullScreen():
            self._leave_fullscreen()
            event.accept()
            return
        super().keyPressEvent(event)

    def ready(self, control: bool):
        if self._end:
            return
        if self._ready or type(control) is not bool:
            self.finish("protocol")
            return
        self._ready = True
        self._granted = self._requested and control
        self._mode.setChecked(self._granted)
        self._refresh()
        self._announce(self._detail.text())

    def picture(self, packet: bytes):
        if self._end:
            return
        if not self._ready:
            self.finish("protocol")
            return
        try:
            self._canvas.apply(packet)
        except (ValueError, RuntimeError, MemoryError):
            self.finish("protocol")
            return
        self._stack.setCurrentWidget(self._canvas)

    @Slot()
    def _displayed(self):
        # The queued signal runs outside paintEvent. Coalesce updates to
        # the last painted sequence, including after a minimized window opens.
        seq = self._canvas.displayed_seq
        if self._end or seq <= self._ack:
            return
        first = not self._ack
        self._ack = seq
        self.outgoing.emit(dict(type="ack", seq=seq))
        if first and not self._end:
            self._canvas.allow_input(self._granted)
            self._refresh()
            self._announce(self._status.accessibleName())

    def cursor(self, x: float, y: float):
        if self._end:
            return
        try:
            if not self._ready:
                raise ValueError
            self._canvas.pointer(x, y)
        except ValueError:
            self.finish("protocol")

    def finish(self, code: str):
        if self._end:
            return
        self._end = code if type(code) is str and code else "failed"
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
            self._canvas.clear()
            self.stopped.emit()
        super().closeEvent(event)
