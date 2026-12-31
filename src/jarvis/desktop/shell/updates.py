"""One update job shared by the main window and its preferences dialog."""
from __future__ import annotations

from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
import sys
import tempfile
import threading
from typing import Callable

from PySide6.QtCore import QEvent, QObject, QSettings, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressBar, QPushButton

from .. import VERSION
from ..design import tool
from ..i18n import tr
from .actions import NewChatGuard


_INTERVAL = 6 * 60 * 60 * 1000
_RETRY = (5 * 60_000, 15 * 60_000, 60 * 60_000)
_PENDING = "updates/previousVersion"


def _clean(directory, installer):
    # Never recursively remove a directory in the user's temporary folder.
    if installer is not None and installer.parent == directory:
        with suppress(OSError):
            installer.unlink(missing_ok=True)
    with suppress(OSError):
        directory.rmdir()


@dataclass
class _Installer:
    path: Path
    start: Callable

    def discard(self):
        if hasattr(self.start, "cancel"):
            with suppress(OSError):
                self.start.cancel()
        _clean(self.path.parent, self.path)

    def launch(self, code):
        """The GUI event loop has exited. Only now may the installer take over."""
        if code:
            self.discard()
            return code
        prefs = QSettings()
        prefs.setValue(_PENDING, VERSION)
        prefs.sync()
        try:
            self.start()
        except OSError:
            self.discard()
            prefs.remove(_PENDING)
            prefs.sync()
            QMessageBox.warning(None, "Jarvis", tr("更新失败，已保留当前版本。"))
            return 1
        return 0


class _Job:
    """The worker never accesses the Qt object tree, even during teardown."""

    # The GUI accepts cancellation immediately. Let a previous socket or native
    # preparation finish unwinding before a manual retry starts another transfer.
    _worker = threading.Lock()

    def __init__(self, base, target):
        self.stop = threading.Event()
        self.result = Future()
        self.percent = 0
        # A package worker must finish cleaning its staging area and any
        # mounted disk image even if the user quits in the middle of a download.
        threading.Thread(target=self._work, args=(base, target), name="Jarvis update",
                         daemon=target is None).start()

    def cancel(self):
        self.stop.set()

        def cleanup(result):
            if result.exception() is None and isinstance(result.result(), _Installer):
                result.result().discard()

        self.result.add_done_callback(cleanup)

    def _work(self, base, target):
        try:
            with self._worker:
                if self.stop.is_set():
                    raise InterruptedError
                from ..services import release
                value = (release.check(base, self.stop) if target is None
                         else self._stage(release, base, target))
        except Exception as exc:
            self.result.set_exception(exc)
        else:
            self.result.set_result(value)

    def _stage(self, release, base, target):
        def progress(received, total):
            self.percent = received * 100 // total

        directory = Path(tempfile.mkdtemp(prefix="Jarvis-update-"))
        path = None
        try:
            path = release.download(base, target, directory, self.stop, progress)
            if self.stop.is_set():
                raise InterruptedError
            if target.platform == "windows" and sys.platform == "win32":
                from ..services.update_windows import prepare
            elif target.platform == "macos" and sys.platform == "darwin":
                from ..services.update_macos import prepare
            else:
                raise OSError
            return _Installer(path, prepare(path, target.sha256, target.version))
        except Exception:
            _clean(directory, path)
            raise


class Updates(QObject):
    changed = Signal()
    install = Signal(object)

    def __init__(self, window, banner):
        super().__init__(window)
        self.w, self.banner = window, banner
        self.stage = "idle"
        self.target = self.job = self.dismissed = None
        self.percent = 0
        self._failures = 0
        self.closing = self._stopped = self._announced = self._started = False
        self._schedule = QTimer(self, singleShot=True)
        self._schedule.timeout.connect(self._automatic)
        self._poll = QTimer(self, interval=100)
        self._poll.timeout.connect(self._read_job)
        banner.hide()
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedSize(92, 5)
        self.progress.setStyleSheet(
            "QProgressBar { border: none; border-radius: 2px; background: palette(mid); }"
            "QProgressBar::chunk { border-radius: 2px; background: palette(link); }")
        banner.layout().insertWidget(1, self.progress)
        banner.button.setObjectName("updateNow")
        self.dismiss = tool("close", tr("关闭提示"), self._dismiss)
        banner.layout().addWidget(self.dismiss)
        self.bind(banner.button)
        app = QApplication.instance()
        self.enabled = (sys.platform in ("win32", "darwin") and bool(getattr(sys, "frozen", False))
                        and not app.property("temporarySettings") and window.s.api.base.startswith("https://"))
        if self.enabled:
            app.aboutToQuit.connect(self.stop)
            window.s.changed.connect(self._connected)
            self._connected()

    def bind(self, button):
        button.setAutoDefault(False)
        button.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        button.setCursor(Qt.PointingHandCursor)
        NewChatGuard(button, lambda: (self.stage, self.target, self.job))
        button.installEventFilter(self)
        button.clicked.connect(self.activate)

    def eventFilter(self, button, event):
        # A quick response can change "Check" to "Update now" between clicks.
        if event.type() == QEvent.MouseButtonDblClick and event.button() == Qt.LeftButton:
            button.setDown(False)
            return True
        return False

    def _connected(self):
        if self._stopped or self.w._closed:
            return
        if self.w.s.authorization_lost:
            self._cancel()
            self.banner.hide()
        elif self.w.s.online and not self._started:
            self._started = True
            prefs = QSettings()
            previous = prefs.value(_PENDING)
            if previous:
                prefs.remove(_PENDING)
                if previous == VERSION:
                    self._announced = True
                    self._set("failed")
                    self._schedule.start(_INTERVAL)
                    return
            if not self.job and not self._schedule.isActive():
                self._schedule.start(5000)
        elif self._announced and self.banner.isHidden():
            self.refresh_ui()

    def _automatic(self):
        if self._stopped or self.w._closed or self.closing or self.job:
            return
        if self.w.s.online and not self.w.s.authorization_lost and not self.w._locked:
            self._start(None)
        else:
            self._schedule.start(60000)

    def _next_check(self, *, retry=False):
        if not retry:
            self._failures = 0
        if self._stopped:
            return
        if retry and self._failures < len(_RETRY):
            self._schedule.start(_RETRY[self._failures])
            self._failures += 1
        else:
            self._schedule.start(_INTERVAL)

    def _dismiss(self):
        self.dismissed = self.target.version if self.target else None
        self._announced = False
        self.banner.hide()

    def _cancel(self):
        if self.job is not None:
            self._poll.stop()
            self.job.cancel()
            self.job = None
            self._next_check()
            if self.target is None:
                self._announced = False
            self._set("available" if self.target else "idle")

    def stop(self):
        self._stopped = True
        self._schedule.stop()
        self._cancel()

    def activate(self):
        if not self.enabled or self._stopped or self.closing or self.w._closed or self.w._locked:
            return
        if self.job:
            self._cancel()
        else:
            self._start(self.target)

    def _start(self, target):
        if self.job or self._stopped or self.closing:
            return
        if target:
            if self.blocked():
                self._set("blocked")
                return
            self._announced = True
        self._schedule.stop()
        self.percent = 0
        try:
            self.job = _Job(self.w.s.api.base, target)
        except RuntimeError:
            self._next_check()
            self._set("failed" if target else "unavailable")
            return
        self._set("downloading" if target else "checking")
        self._poll.start()

    def _read_job(self):
        job = self.job
        if job is None:
            return
        if not job.result.done():
            if self.percent != job.percent:
                self.percent = job.percent
                self._set("preparing" if self.percent == 100 else "downloading")
            return
        self._poll.stop()
        self.job = None
        error = job.result.exception()
        # Only a check may retry in the background. An installer download
        # always needs a fresh click, even if its connection failed.
        self._next_check(retry=self.stage == "checking" and isinstance(error, OSError)
                         and not isinstance(error, InterruptedError))
        if error is not None:
            if self.stage == "checking":
                self._set("available" if self.target else "unavailable")
            else:
                self.target = None
                self._set("failed")
            return
        result = job.result.result()
        if isinstance(result, _Installer):
            self._restart(result)
        else:
            self.target = result
            self._announced = bool(result and self.dismissed != result.version)
            self._set("available" if result else "current")

    def blocked(self):
        w = self.w
        modal = QApplication.activeModalWidget()
        return (w._closed or w._locked or w.local_drafts.closing or w.local_drafts._pending()
                or w.local_drafts.answers.blocking_reason() or w.workspace.review.git.busy
                or w.workspace.files.saving()
                or w.remote._stream or w.remote._opening_offer or getattr(w, "_transfer", None)
                or w.compose.input.composing or w.compose._choosing_files is not None
                or QApplication.activePopupWidget() or w._active_overlay
                or (modal and modal is not getattr(w, "_settings_dialog", None)))

    def _restart(self, installer):
        # An explicit click permits this update only. A cancelled close, a
        # different quit request or a late worker may never arm a later exit.
        self.closing = True
        self._set("preparing")
        try:
            settings = getattr(self.w, "_settings_dialog", None)
            if self.blocked():
                self._set("blocked")
            elif settings and settings.isVisible() and not settings.close():
                self._set("available")
            elif self.blocked() or not self.w.close() or not self.w._closed:
                self._set("blocked" if self.blocked() else "available")
            else:
                self.install.emit(installer)
                installer = None
                QApplication.quit()
        finally:
            if installer is not None:
                installer.discard()
                self.closing = False
                self.refresh_ui()

    def _set(self, stage):
        self.stage = stage
        self.refresh_ui()

    def label(self):
        if self.stage in ("checking", "downloading", "preparing"):
            return tr("取消")
        if self.target:
            return tr("立即更新")
        return tr("重试") if self.stage in ("unavailable", "failed") else tr("检查更新")

    def detail(self):
        if self.stage == "checking":
            return tr("正在检查更新…")
        if self.stage == "downloading":
            return tr("正在下载更新…") + f" {self.percent}%"
        if self.stage == "preparing":
            return tr("正在准备安装…")
        if self.stage == "current":
            return tr("已是最新版本")
        if self.stage == "unavailable":
            return tr("未能检查更新，请稍后重试。")
        if self.stage == "failed":
            return tr("更新失败，已保留当前版本。")
        if self.stage == "blocked":
            return tr("请先结束远程桌面或等待当前操作完成。")
        if self.target:
            return tr("发现新版本 Jarvis {}", self.target.version) + " · " + tr("更新完成后将自动重启 Jarvis。")
        return ""

    def refresh_ui(self):
        if self._stopped:
            return
        visible = self._announced and not self.w._locked
        if visible:
            self.banner.text.setText(self.detail())
            self.banner.button.setText(self.label())
            self.banner.button.setEnabled(not self.closing)
            self.banner.button.setAccessibleDescription(self.detail())
            self.progress.setVisible(self.stage == "downloading")
            self.progress.setAccessibleName(tr("正在下载更新…"))
            self.progress.setValue(self.percent)
            self.dismiss.setVisible(not self.job and not self.closing)
            self.dismiss.setAccessibleName(tr("关闭提示"))
            self.dismiss.setToolTip(tr("关闭提示"))
        self.banner.setVisible(visible)
        self.changed.emit()


class UpdateControl(QPushButton):
    """Settings can close and reopen without interrupting the shared job."""

    def __init__(self, page):
        super().__init__()
        self.updates = page.w.updates
        self.setObjectName("checkUpdates")
        self.updates.bind(self)
        self.note = page.row("软件更新", self).note
        self.note.show()
        self.updates.changed.connect(self.refresh_ui)
        self.refresh_ui()

    def refresh_ui(self):
        if self.updates.stage == "available":
            versions = f"\u2066{VERSION} → {self.updates.target.version}\u2069"
            self.note.setText(versions + " · " + tr("更新完成后将自动重启 Jarvis。"))
        else:
            status = self.updates.detail()
            self.note.setText(f"Jarvis {VERSION}" + (" · " + status if status else ""))
        self.setText(self.updates.label())
        self.setAccessibleDescription(self.note.text())
        self.setEnabled(self.updates.enabled and not self.updates.closing)
