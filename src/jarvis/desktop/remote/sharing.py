"""Local decisions for a single desktop connection. Never remember a grant."""
from __future__ import annotations

from math import ceil
import sys
from time import monotonic

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from ..design import color, icon
from ..i18n import tr
from .viewer import reason


def platform():
    if sys.platform == "darwin":
        from . import macos
        return macos
    if sys.platform == "win32":
        from . import windows
        return windows
    raise OSError


def name(key):
    return {"windows": "Windows", "mac": "Mac", "server": "Linux"}[key]


def _label(text="", *, muted=False):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    if muted:
        label.setProperty("muted", True)
    return label


def _button(text, action, *, primary=False):
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.setDefault(False)
    button.setProperty("focusVisible", True)
    if primary:
        button.setProperty("primary", True)
    button.setCursor(Qt.PointingHandCursor)
    button.clicked.connect(action)
    return button


def _prominent(label):
    font = label.font()
    font.setPixelSize(17)
    font.setBold(True)
    label.setFont(font)


class Decision(QDialog):
    """The result is read only after the user selects a mode."""
    def __init__(self, parent, key, offer=None):
        flags = Qt.Dialog | Qt.WindowTitleHint | Qt.WindowCloseButtonHint
        if offer:
            flags |= Qt.WindowStaysOnTopHint
        super().__init__(parent, flags)
        self.setWindowTitle(tr("远程桌面") + " · Jarvis")
        self.setObjectName("desktopDecision")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.key, self.offer, self.control = key, offer, None
        self._until = monotonic() + (offer["remaining"] if offer else 0)
        self._needs = ""
        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._refresh)
        column = QVBoxLayout(self)
        column.setContentsMargins(24, 21, 24, 20)
        column.setSpacing(13)
        row = QHBoxLayout()
        badge = QLabel()
        badge.setPixmap(icon(key, 24).pixmap(24, 24))
        row.addWidget(badge)
        title = _label()
        _prominent(title)
        row.addSpacing(4)
        row.addWidget(title, 1)
        column.addLayout(row)
        self._detail = _label()
        self._status = _label(muted=True)
        self._time = _label(muted=True)
        column.addWidget(self._detail)
        column.addWidget(self._status)
        self._enable = _button(tr("打开系统权限设置"), self._permission)
        column.addWidget(self._enable, 0, Qt.AlignLeading)
        column.addWidget(self._time)
        actions = QHBoxLayout()
        column.addSpacing(1)
        self._cancel = _button(tr("拒绝") if offer else tr("取消"), self.reject)
        self._view = _button(tr("仅查看"), lambda: self._choose(False))
        self._operate = _button(tr("允许控制") if offer else tr("远程控制"),
                                lambda: self._choose(True), primary=True)
        actions.addWidget(self._cancel)
        actions.addStretch(1)
        actions.addWidget(self._view)
        actions.addWidget(self._operate)
        column.addLayout(actions)
        self._cancel.setFocus()
        self._time.setVisible(bool(offer))
        self._enable.hide()
        if offer:
            # No key held in the foreground application may accept an offer.
            self.setAttribute(Qt.WA_ShowWithoutActivating)
            self._operate.setVisible(offer["control"])
            if offer["control"]:
                title.setText(tr("{} 想控制这台电脑", name(key)))
                self._detail.setText(tr("允许后，对方可以看到主屏幕并操作键盘和鼠标。你也可以只共享画面。"))
            else:
                title.setText(tr("{} 想查看你的屏幕", name(key)))
                self._detail.setText(tr("仅共享主屏幕。对方不能操作键盘和鼠标。"))
            self._refresh()
            self._timer.start()
        else:
            self.setWindowModality(Qt.WindowModal)
            self._detail.setText(tr("将在服务器上打开独立的 Linux 桌面，使用服务器账户的文件。断开时会关闭桌面和其中的程序，请先保存工作。")
                                 if key == "server" else
                                 tr("对方需要在这台设备上确认。连接后可查看对方的主屏幕，获得控制许可后可操作键盘和鼠标。"))
            title.setText(tr("连接到 {}", name(key)))
            self._status.setText(tr("正在检查远程桌面…"))
            self._view.setEnabled(False)
            self._operate.setEnabled(False)
        self.setMinimumWidth(426)
        self.adjustSize()

    def presentation(self, code):
        if self.offer:
            return
        self._status.setVisible(bool(code))
        if code in ("missing", "disabled"):
            self._status.setText(reason(code) + " " + tr("请按部署说明在服务器上启用 Linux 桌面。"))
        else:
            self._status.setText(reason(code) if code else "")
        self._cancel.setText(tr("关闭") if code else tr("取消"))
        self._view.setVisible(not code)
        self._operate.setVisible(not code)
        self._view.setEnabled(not code)
        self._operate.setEnabled(not code)
        self.adjustSize()

    def _refresh(self):
        remaining = ceil(self._until - monotonic())
        if remaining <= 0:
            self.reject()
            return
        self._time.setText(tr("仅本次有效，{} 秒后自动拒绝", remaining))
        try:
            check = platform().availability(self.offer["control"])
        except (OSError, RuntimeError):
            check = "unsupported"
        self._view.setEnabled(check in ("", "permission"))
        self._operate.setEnabled(not check)
        if check == self._needs and self._status.text():
            return
        self._needs = check
        self._enable.setVisible(sys.platform == "darwin" and check in ("screen", "permission"))
        if sys.platform == "darwin" and check == "screen":
            text = tr("请在 Mac 的“屏幕与系统录音”中允许 Jarvis 录屏。若系统提示重新打开应用，请重启后重新连接。")
        elif sys.platform == "darwin" and check == "permission":
            text = tr("控制需要在 Mac 的“辅助功能”中允许 Jarvis。现在仍可选择仅查看。")
        else:
            text = reason(check) if check else tr("共享时，屏幕上会显示停止按钮。请先关闭含有隐私信息的窗口。")
        self._status.setText(text)
        self.adjustSize()

    def _permission(self):
        if self.offer and self._needs in ("permission", "screen"):
            try:
                platform().request_permission(self._needs)
            except (OSError, RuntimeError):
                pass

    def _choose(self, control):
        if not self.isVisible() or self.control is not None:
            return
        if self.offer:
            if monotonic() >= self._until or control and not self.offer["control"]:
                self.reject()
                return
            if platform().availability(control):
                self._refresh()
                return
        self.control = control
        self.accept()

    def done(self, result):
        self._timer.stop()
        super().done(result)


class SharingBar(QWidget):
    """A host can stop the stream without finding the main Jarvis window."""
    stopped = Signal()

    def __init__(self, parent, key):
        super().__init__(parent, Qt.Window | Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint)
        self._key = key
        self.setWindowTitle(tr("正在共享屏幕") + " · Jarvis")
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setObjectName("desktopSharingBar")
        self.setStyleSheet(
            f"#desktopSharingBar {{background: {color('bg')}; border: 1px solid {color('error')};}}"
            "QPushButton {background:#b4232c; color:white; font-weight:600;}"
            "QPushButton:hover {background:#971b23;}"
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 7, 8, 7)
        layout.setSpacing(10)
        badge = QLabel()
        badge.setPixmap(icon(key, 18).pixmap(18, 18))
        layout.addWidget(badge)
        self._notice = _label(name(key) + " · " + tr("正在检查远程桌面…"))
        self._notice.setMaximumWidth(max(QApplication.primaryScreen().availableGeometry().width() - 300, 200))
        layout.addWidget(self._notice)
        self._elapsed = QLabel("00:00")
        self._elapsed.setProperty("muted", True)
        layout.addWidget(self._elapsed)
        self._stop = _button(tr("取消"), self.close)
        layout.addWidget(self._stop)
        self._start = monotonic()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._update)
        self._timer.start(500)
        self._place()

    def _place(self):
        self.layout().activate()
        self.setFixedSize(self.sizeHint())
        screen = QApplication.primaryScreen().availableGeometry()
        self.move(screen.center().x() - self.width() // 2, screen.top() + 10)

    def ready(self, control):
        self._notice.setText(tr("{} 正在控制主屏幕", name(self._key)) if control else
                             tr("{} 正在查看主屏幕", name(self._key)))
        self._stop.setText(tr("停止共享"))
        self._start = monotonic()
        self._place()

    def available(self):
        return (self.isVisible() and not self.isMinimized() and self._stop.isEnabled()
                and not QApplication.activeModalWidget() and QApplication.primaryScreen() is not None)

    def event(self, event):
        if event.type() == QEvent.WindowBlocked and self.isVisible():
            self.stopped.emit()
        return super().event(event)

    def _update(self):
        if not self.available():
            self.stopped.emit()
            return
        if not QApplication.primaryScreen().availableGeometry().contains(self.frameGeometry()):
            self._place()
        mins, seconds = divmod(int(monotonic() - self._start), 60)
        self._elapsed.setText(f"{mins:02}:{seconds:02}")

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.windowHandle():
            self.windowHandle().startSystemMove()
        else:
            super().mousePressEvent(event)

    def hideEvent(self, event):
        self._timer.stop()
        self.stopped.emit()
        super().hideEvent(event)
