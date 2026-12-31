"""Visible controls for a previously authorized desktop share."""
from __future__ import annotations

import sys
from time import monotonic

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QBoxLayout, QHBoxLayout, QLabel, QPushButton, QWidget

from .. import i18n
from ..design import color, icon
from ..i18n import tr
from .access import scope_of


def linux_available(session):
    """Both the sponsor UI and listener require a current, scoped HTTPS session."""
    data, api = session.data, session.api
    return bool(session.online and not session._closed and not session.authorization_lost
                and not api._closed and api.token and api.base.startswith("https://")
                and data.get("device") in ("windows", "mac") and data.get("initialProject")
                and scope_of(data) and type(data.get("remoteDesktop")) is int and data["remoteDesktop"] == 1
                and type(data.get("linuxViewer")) is int and data["linuxViewer"] == 1)


def platform():
    if sys.platform == "darwin":
        from . import macos
        return macos
    if sys.platform == "win32":
        from . import windows
        return windows
    raise OSError


class SharingBar(QWidget):
    """A host can stop the stream without finding the main Jarvis window."""
    stopped = Signal()
    blocked = Signal()

    def __init__(self, parent, key, *, sponsored=False):
        super().__init__(parent, Qt.Window | Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint)
        self._key = key
        self._sponsored = sponsored
        self._control = None
        self._display = 1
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
        info = QHBoxLayout()
        info.setSpacing(10)
        layout.addLayout(info)
        badge = QLabel()
        badge.setPixmap(icon("laptop" if key == "linux" else key, 18).pixmap(18, 18))
        info.addWidget(badge)
        self._notice = QLabel()
        self._notice.setTextFormat(Qt.PlainText)
        self._notice.setWordWrap(True)
        info.addWidget(self._notice, 1)
        self._elapsed = QLabel("00:00")
        self._elapsed.setProperty("muted", True)
        info.addWidget(self._elapsed)
        self._stop = QPushButton()
        self._stop.setAutoDefault(False)
        self._stop.setCursor(Qt.PointingHandCursor)
        self._stop.setProperty("focusVisible", True)
        self._stop.clicked.connect(self.close)
        layout.addWidget(self._stop)
        self._start = monotonic()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._update)
        self._timer.start(500)
        self._translate()

    def _translate(self):
        self._language = i18n._active
        self.setWindowTitle(tr("正在共享屏幕") + " · Jarvis")
        peer = {"windows": tr("Windows"), "mac": tr("Mac"), "linux": "Linux"}[self._key]
        if self._sponsored:
            peer = tr("{} 邀请端", peer)
        if self._control is None:
            self._notice.setText(peer + " · " + tr("正在检查远程桌面…"))
            self._stop.setText(tr("取消"))
        else:
            if self._display == 1:
                notice = tr("{} 可控制主屏幕", peer) if self._control else tr("{} 正在查看主屏幕", peer)
            else:
                notice = (tr("{} 可控制显示器 {}", peer, self._display) if self._control else
                          tr("{} 正在查看显示器 {}", peer, self._display))
            self._notice.setText(notice)
            self._stop.setText(tr("停止共享"))
        self._place()

    def set_display(self, number):
        if self._display != number:
            self._display = number
            self._translate()

    def _place(self):
        self._area = None
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        # Keep Stop fully legible even when a long translation cannot fit
        # beside the monitor notice on a high-DPI laptop.
        layout = self.layout()
        layout.setDirection(QBoxLayout.LeftToRight)
        layout.activate()
        if self.minimumSizeHint().width() > area.width():
            layout.setDirection(QBoxLayout.TopToBottom)
            layout.activate()
        hint = self.sizeHint()
        width = min(hint.width(), area.width())
        if area.isEmpty() or width < self.minimumSizeHint().width():
            return
        height = max(hint.height(), self.heightForWidth(width))
        if height > area.height():
            return
        self.setFixedSize(width, height)
        self.move(area.left() + (area.width() - width) // 2,
                  area.top() + min(10, area.height() - height))
        self._area = area

    def ready(self, control):
        self._control = control
        self._start = monotonic()
        self._translate()

    def available(self):
        screen = QApplication.primaryScreen()
        if (screen is None or not self.isVisible() or self.isMinimized() or QApplication.activeModalWidget()
                or not self._notice.isVisible() or not self._stop.isVisible() or not self._stop.isEnabled()):
            return False
        # On macOS a visible main window or menu bar item does not imply
        # that this share's stop control is on the active Space.
        if sys.platform == "darwin" and self._control is not None:
            window = self.windowHandle()
            if window is None or not window.isExposed():
                return False
        area = screen.availableGeometry()
        if area != self._area or not area.contains(self.frameGeometry()):
            self._place()
        return (self._area == area and area.contains(self.frameGeometry())
                and self.rect().contains(self._notice.geometry()) and self.rect().contains(self._stop.geometry()))

    def covers(self, x: float, y: float) -> bool:
        """Keep remote clicks and wheel events off the local sharing controls."""
        screen = QApplication.primaryScreen()
        if screen is None or not self.available() or not (0 <= x <= 1 and 0 <= y <= 1):
            return True
        bounds = screen.geometry()
        if bounds.isEmpty():
            return True
        px = bounds.left() + round(x * (bounds.width() - 1))
        py = bounds.top() + round(y * (bounds.height() - 1))
        # Include a rounding edge between Qt logical and native display pixels.
        return self.frameGeometry().adjusted(-1, -1, 1, 1).contains(px, py)

    def event(self, event):
        if event.type() == QEvent.WindowBlocked and self.isVisible():
            self.blocked.emit()
        return super().event(event)

    def _update(self):
        if self._language != i18n._active:
            self._translate()
        mins, seconds = divmod(int(monotonic() - self._start), 60)
        self._elapsed.setText(f"{mins:02}:{seconds:02}")
        if self._elapsed.sizeHint().width() > self._elapsed.width():
            self._place()
        if not self.available():
            self.blocked.emit()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.windowHandle():
            self.windowHandle().startSystemMove()
        else:
            super().mousePressEvent(event)

    def hideEvent(self, event):
        self._timer.stop()
        self.stopped.emit()
        super().hideEvent(event)
