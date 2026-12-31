"""A visible, one-session CPU and memory share, independent of screen capture."""
from __future__ import annotations

import sys
from time import monotonic

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import QApplication, QSizePolicy, QWidget

from ...link.hosts import HostStats, STATS_TTL_MS
from ..design import color, confirm_action
from ..i18n import tr
from ..services.host_service import HostError
from .onboarding_network import ActionRow, Job, button, label


def _interactive():
    """Check the local session without probing or requesting screen recording."""
    try:
        if sys.platform == "win32":
            from ..remote.windows import _windows
            api = _windows()
            return api.interactive() and api.ordinary_token()
        if sys.platform == "darwin":
            from ..remote.macos import _api
            api = _api()
            return bool(api and api.visible_session())
    except (AttributeError, OSError, RuntimeError, ValueError):
        pass
    return False


class StatusShare(QWidget):
    def __init__(self, window):
        super().__init__(window)
        self._owner = window
        self._feed = self._prompt = self._identity = None
        self._job = Job(self)
        self._timer = QTimer(self, timerType=Qt.PreciseTimer, interval=250)
        self._timer.timeout.connect(self._tick)
        self._notice = label()
        self._notice.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self._start = button(tr("共享设备状态"), self._confirm)
        self._stop = button(tr("停止状态共享"), self.clear)
        self._stop.setStyleSheet("QPushButton { background:#b4232c; color:white; }")
        row = ActionRow(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self._notice, 1)
        row.addWidget(self._start)
        row.addWidget(self._stop)
        window.installEventFilter(self)

    def _enabled(self):
        w = self._owner
        return (not w._closed and w._state == "idle" and w._identity is not None
                and getattr(w.service, "stats_supported", False) is True)

    def _same(self):
        w = self._owner
        return (not w._closed and w._state in ("idle", "checking", "waiting", "offer", "connecting", "sharing")
                and self._identity == (w.service, w.service.base, w._identity)
                and w.service.stats_supported is True)

    def sync(self):
        if self._prompt and (not self._enabled() or not self._same()):
            self.clear()
            return
        if self._feed and (not self._same() or not self._feed.active):
            self._end(tr("设备状态共享已中断。"))
            return
        active = self._feed is not None
        self.setVisible(active or self._enabled())
        self._start.setVisible(not active)
        self._stop.setVisible(active)
        if not active:
            self._notice.setStyleSheet("color: " + color("muted"))
            self._notice.setText(tr("CPU 和内存未共享"))

    def _visible(self):
        w = self._owner
        handle = w.windowHandle()
        return (self.isVisible() and not w.isMinimized() and handle and handle.isExposed()
                and not QApplication.activeModalWidget() and _interactive())

    def _confirm(self):
        if self._feed or self._prompt or not self._enabled() or not self._start.isVisible():
            return
        w = self._owner
        self._identity = w.service, w.service.base, dict(w._identity)
        prompt = self._prompt = object()
        consent = confirm_action(
            w, tr("共享设备状态"),
            tr("通过服务器仅向 {} 分享本机的 CPU 使用率、逻辑处理器数量、内存使用率和内存总容量。", w._sponsor),
            tr("开始共享状态"),
            detail=tr("本次不共享屏幕、进程或文件，也不授予控制权限。仅在窗口可见时发送。"
                      "锁屏、停止接收请求或结束屏幕会话都会停止状态共享。邀请端可能短暂显示上次读数。"))
        # The modal event loop may have hidden, closed or reverified this window.
        if prompt is not self._prompt:
            return
        self._prompt = None
        if not consent or not self._enabled() or not self._same():
            self.clear()
            return
        if not self._visible():
            self._end(tr("请解锁设备并保持窗口可见。"))
            return
        try:
            self._feed = w.service.stats_feed()
        except HostError:
            self._end(tr("设备状态暂时不可用，请稍后重试。"))
            return
        self._notice.setStyleSheet("color: " + color("ok"))
        self._notice.setText(tr("正在连接设备状态共享…"))
        self._next = 0.
        self._expires = monotonic() + STATS_TTL_MS / 1000
        self.sync()
        if self._feed:
            self._timer.start()

    def _guard(self):
        return (self._feed and self._feed.active and self._same() and self._visible()
                and self._stop.isVisible() and self._stop.isEnabled()
                and QApplication.screenAt(self._stop.mapToGlobal(self._stop.rect().center())) is not None
                and monotonic() < self._expires)

    def _tick(self):
        feed = self._feed
        if not feed:
            return
        if not self._guard():
            self._end(tr("设备状态共享已中断。"))
            return
        sent = monotonic()
        if self._job.running or sent < self._next:
            return
        self._next = sent + 2.5

        def publish(_, cancel):
            return feed.publish(cancel=cancel)

        def completed(sample):
            if feed is not self._feed:
                return
            if not isinstance(sample, HostStats) or not self._guard():
                self._end(tr("设备状态共享已中断。"))
                return
            self._expires = sent + STATS_TTL_MS / 1000
            cpu, ram = (tr("暂无读数") if v is None else f"{v}%" for v in (sample.cpu_pct, sample.memory_pct))
            self._notice.setText(tr("正在共享设备状态") + "\n" + tr("CPU {} · 内存 {}", cpu, ram))

        self._job.run(publish, completed, daemon=True)

    def _end(self, message):
        failure = getattr(self._feed, "failure", "")
        self.clear()
        self._notice.setText(message)
        if failure:
            self._owner._stats_failed(failure)

    def clear(self):
        self._timer.stop()
        self._job.stop()
        feed, self._feed = self._feed, None
        self._prompt = self._identity = None
        if feed:
            feed.stop()
        self.sync()

    def eventFilter(self, obj, event):
        if self._feed and event.type() == QEvent.WindowBlocked:
            self.clear()
        return False
