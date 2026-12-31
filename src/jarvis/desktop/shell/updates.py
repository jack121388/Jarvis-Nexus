"""One update job shared by the main window and its preferences dialog."""
from __future__ import annotations

from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
import sys
import tempfile
import threading
from time import monotonic
from typing import Callable

from PySide6.QtCore import QEvent, QObject, QSettings, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QBoxLayout, QDialog, QHBoxLayout, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from .. import VERSION, i18n
from ..design import motion_enabled, tool
from ..i18n import tr
from ..services.release import ReleaseError, _version
from .actions import NewChatGuard, _button, _label
from .server_upgrade import ServerUpgrade, ServerUpgradeControl
from .server_repair import ServerRepairControl


_INTERVAL = 6 * 60 * 60 * 1000
_RETRY = (5 * 60_000, 15 * 60_000, 60 * 60_000)
_PENDING = "updates/previousVersion"
_MIN_SERVER = "1.1.0"
_API = 1


@dataclass(frozen=True)
class _Server:
    version: str
    minimum: str
    api: int | None

    @classmethod
    def read(cls, data):
        def valid(value):
            if value:
                with suppress(OSError):
                    _version(value)
                    return value
            return ""

        api = data.get("api")
        return cls(valid(data.get("serverVersion")), valid(data.get("minDesktopVersion")),
                   api if type(api) is int and api >= 0 else None)

    def label(self):
        return tr("服务器 {}", self.version) if self.version else tr("服务器未提供版本信息")

    def needs_desktop(self):
        return ((self.minimum and _version(self.minimum) > _version(VERSION))
                or (self.api is not None and self.api > _API))

    def warning(self):
        # Compatible point releases can be deployed independently. A legacy
        # server omitting these fields says nothing about incompatibility.
        if self.version and _version(self.version) < _version(_MIN_SERVER):
            return tr("请将服务器更新至 {} 或更高版本。", _MIN_SERVER)
        if self.minimum and _version(self.minimum) > _version(VERSION):
            return tr("此服务器要求 Jarvis {} 或更高版本，请更新桌面端。", self.minimum)
        if self.api is not None and self.api != _API:
            return (tr("服务器接口版本不兼容，请更新桌面端。") if self.api > _API else
                    tr("服务器接口版本不兼容，请更新服务器。"))
        return ""


def _read_notes(base, target, stop, result):
    # This optional request must never delay discovery or block an installer.
    from ..services import release
    try:
        result.set_result(release.notes(base, target, stop))
    except Exception:
        result.set_result({})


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
            # Let the original client reopen after this warning and after the
            # pending marker has been cleared. Only an unstarted handoff may retry.
            resume = getattr(self.start, "resume", None)
            if resume is not None:
                with suppress(OSError, ValueError, RuntimeError):
                    resume()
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
        self.waiting = (bool(base), monotonic()) if target else None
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
        relay = bool(base)

        def progress(received, total):
            nonlocal relay
            if not received:
                # The first request may wait for the server to stage and
                # verify a complete file. A retry goes to the direct origin.
                self.waiting = (relay, monotonic())
                relay = False
            else:
                self.waiting = None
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
        self.waiting = None
        self.server = self._dismissed_server = None
        self._notes = {}
        self._notes_job = None
        self._notes_poll = QTimer(self, interval=120)
        self._notes_poll.timeout.connect(self._finish_notes)
        self._failures = 0
        self._failure = None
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
        self.more = _NotesButton(banner, self)
        banner.button.setObjectName("updateNow")
        self.dismiss = tool("close", tr("关闭提示"), self._dismiss)
        text_policy = banner.text.sizePolicy()
        text_policy.setHorizontalPolicy(QSizePolicy.Ignored)
        banner.text.setSizePolicy(text_policy)
        banner.layout().removeWidget(banner.button)
        self._actions = QHBoxLayout()
        self._actions.addStretch()
        for control in (self.progress, self.more, banner.button, self.dismiss):
            self._actions.addWidget(control)
        banner.layout().addLayout(self._actions)
        banner.installEventFilter(self)
        self.bind(banner.button)
        app = QApplication.instance()
        self.enabled = (sys.platform in ("win32", "darwin") and bool(getattr(sys, "frozen", False))
                        and not app.property("temporarySettings") and window.s.api.base.startswith("https://"))
        window.s.changed.connect(self._sync_server)
        self.server_upgrade = ServerUpgrade(self)
        app.aboutToQuit.connect(self.stop)
        self._sync_server()
        if self.enabled:
            window.s.changed.connect(self._connected)
            self._connected()

    def _sync_server(self):
        if self._stopped or self.w._closed:
            return
        session = self.w.s
        server = _Server.read(session.data) if session.online and not session.authorization_lost else None
        if server != self.server:
            self.server = server
            self.refresh_ui()

    def _cancel_notes(self):
        if self._notes_job:
            self._notes_job[0].set()
            self._notes_job = None
            self._notes_poll.stop()

    def load_notes(self):
        if not self.target or self._notes_job or self._stopped or self.w._locked:
            return
        stop, result = threading.Event(), Future()
        try:
            threading.Thread(target=_read_notes, args=(self.w.s.api.base, self.target, stop, result),
                             name="Jarvis release notes", daemon=True).start()
        except RuntimeError:
            return
        self._notes_job = stop, result
        self._notes_poll.start()
        self.refresh_ui()

    def _finish_notes(self):
        if self._notes_job and self._notes_job[1].done():
            self._notes = self._notes_job[1].result()
            self._notes_job = None
            self._notes_poll.stop()
            self.refresh_ui()

    def notes(self):
        code = i18n._active
        fallback = "zh-CN" if code.startswith("zh-") else "en-US"
        return (self._notes.get(code) or self._notes.get(fallback) or self._notes.get("en-US")
                or self._notes.get("zh-CN") or ())

    def bind(self, button):
        button.setAutoDefault(False)
        button.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        button.setCursor(Qt.PointingHandCursor)
        NewChatGuard(button, lambda: (self.stage, self.target, self.job))
        button.installEventFilter(self)
        button.clicked.connect(self.activate)

    def eventFilter(self, button, event):
        if button is self.banner:
            if event.type() in (QEvent.Resize, QEvent.LayoutRequest):
                # Keep long translated actions together below the message
                # instead of reducing it to a narrow column of single words.
                stack = self.banner.width() < self._actions.sizeHint().width() + 362
                direction = QBoxLayout.TopToBottom if stack else QBoxLayout.LeftToRight
                if self.banner.layout().direction() != direction:
                    self.banner.layout().setStretch(0, 0 if stack else 1)
                    self.banner.layout().setDirection(direction)
            return False
        # A quick response can change "Check" to "Update now" between clicks.
        if event.type() == QEvent.MouseButtonDblClick and event.button() == Qt.LeftButton:
            button.setDown(False)
            return True
        return False

    def _connected(self):
        if self._stopped or self.w._closed:
            return
        if self.w.s.authorization_lost:
            self._cancel_notes()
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
        if (self.w.s.online and not self.w.s.authorization_lost and not self.w._locked
                and not self.server_upgrade.job):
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
        self._dismissed_server = self.server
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
        self.server_upgrade.stop()
        self._schedule.stop()
        self._cancel_notes()
        self._cancel()

    def activate(self):
        if (not self.enabled or self._stopped or self.closing or self.w._closed
                or self.w._locked or self.server_upgrade.job):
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
        self._failure = None
        self.waiting = (bool(self.w.s.api.base), 0) if target else None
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
            pending = job.waiting
            waiting = (pending[0], int(monotonic() - pending[1])) if pending else None
            if self.percent != job.percent or self.waiting != waiting:
                self.waiting = waiting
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
            if isinstance(error, ReleaseError):
                self._failure = error.reason
            elif isinstance(error, TimeoutError):
                self._failure = "timeout"
            else:
                self._failure = "staging" if self.stage != "checking" else None
            if self.stage == "checking":
                self._set("available" if self.target else "unavailable")
            else:
                self._cancel_notes()
                self._notes = {}
                self.target = None
                self._set("failed")
            return
        result = job.result.result()
        if isinstance(result, _Installer):
            self._restart(result)
        else:
            if result != self.target:
                self._cancel_notes()
                self._notes = {}
            self.target = result
            self._announced = bool(result and self.dismissed != result.version)
            self._set("available" if result else "current")
            if result and not self._notes:
                self.load_notes()

    def _power(self):
        hub = getattr(self.w, "resource_hub", None)
        return hub.host.services.get("power") if hub and getattr(hub, "host", None) else None

    def blocked(self):
        w = self.w
        hub = getattr(w, "resource_hub", None)
        recipes = hub.host.services.get("recipes") if hub and getattr(hub, "host", None) else None
        power = self._power()
        modal = QApplication.activeModalWidget()
        return (w._closed or w._locked or self.server_upgrade.job is not None
                or (power and power.busy())
                or w.local_drafts.closing or w.local_drafts._pending()
                or w.local_drafts.answers.blocking_reason() or w.workspace.review.git.busy
                or w.workspace.files.saving()
                or (hub and hub.files.busy()) or (recipes and recipes.busy())
                or w.remote._stream or w.remote._opening_offer or getattr(w, "_transfer", None)
                or w.compose.input.composing or w.compose._choosing_files is not None
                or QApplication.activePopupWidget() or w._active_overlay
                or (modal and modal is not getattr(w, "_settings_dialog", None)))

    def can_close_for_update(self):
        # Called only after every other close prompt has been accepted.
        # A remote schedule may arrive while a prompt is open.
        if self.blocked():
            return False
        power = self._power()
        return power is None or power.close_for_update()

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
            if self.waiting:
                relay, seconds = self.waiting
                return (tr("正在等待服务器准备安装包… {} 秒", seconds) if relay else
                        tr("正在连接下载源… {} 秒", seconds))
            return tr("正在下载更新…") + (f" {self.percent}%" if self.percent else " <1%")
        if self.stage == "preparing":
            return tr("正在准备安装…")
        if self.stage == "current":
            return tr("已是最新版本")
        if self.stage == "unavailable":
            if self._failure == "timeout":
                return tr("检查更新超时，请稍后重试。")
            if self._failure == "verification":
                return tr("更新清单校验失败，请稍后重试。")
            return tr("未能检查更新，请稍后重试。")
        if self.stage == "failed":
            if self._failure == "timeout":
                return tr("下载更新超时，已保留当前版本。")
            if self._failure == "verification":
                return tr("更新校验失败，已保留当前版本。")
            if self._failure == "source":
                return tr("无法获取更新包，已保留当前版本。")
            if self._failure == "staging":
                return tr("无法准备安装包，请检查磁盘空间和写入权限。")
            return tr("更新失败，已保留当前版本。")
        if self.target:
            return self.offer_detail(tr("发现新版本 Jarvis {}", self.target.version))
        return ""

    def offer_detail(self, versions):
        text = versions + " · " + tr("更新完成后将自动重启 Jarvis。")
        if self.stage == "blocked":
            power = self._power()
            if power and power.busy():
                text += "\n" + tr("本机有电源或定时唤醒计划，更新已暂缓。请等计划执行完毕，或由发起人取消后重试。")
            else:
                text += "\n" + tr("请先结束远程桌面或等待当前操作完成。")
        return text

    def summary(self, label):
        lines = self.notes() if self.stage == "available" else ()
        if not lines:
            return ""
        # The full text stays in the dialog, including on narrow windows.
        return "\n" + label.fontMetrics().elidedText(lines[0], Qt.ElideRight, 420)

    def refresh_ui(self):
        if self._stopped:
            return
        warning = self.server.warning() if self.server and self.server != self._dismissed_server else ""
        visible = bool(self._announced or warning) and not self.w._locked and not self.w.s.authorization_lost
        if visible:
            text = self.detail() + self.summary(self.banner.text) if self._announced or self.job else ""
            if warning:
                text = (text + "\n" if text else "") + self.server.label() + " · " + warning
            self.banner.text.setText(text)
            self.banner.button.setText(self.label())
            # A dismissed release must not turn a compatibility notice into
            # an install prompt with the version and restart warning hidden.
            offer = self._announced or self.job or (not self.target and self.server.needs_desktop())
            self.banner.button.setVisible(bool(self.enabled and offer))
            self.banner.button.setEnabled(not self.closing)
            self.banner.button.setAccessibleDescription(text)
            self.progress.setVisible(self.stage == "downloading" and (not self.waiting or motion_enabled()))
            self.progress.setAccessibleName(self.detail())
            self.progress.setRange(0, 0 if self.waiting else 100)
            if not self.waiting:
                self.progress.setValue(self.percent)
            self.dismiss.setVisible(not self.job and not self.closing)
            self.dismiss.setAccessibleName(tr("关闭提示"))
            self.dismiss.setToolTip(tr("关闭提示"))
        self.banner.setVisible(visible)
        self.changed.emit()


class _NotesButton(QPushButton):
    def __init__(self, parent, updates):
        super().__init__(parent)
        self.updates = updates
        self.setObjectName("releaseNotes")
        self.setAutoDefault(False)
        self.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        self.setCursor(Qt.PointingHandCursor)
        self.clicked.connect(self._show)
        updates.changed.connect(self.refresh_ui)
        self.refresh_ui()

    def refresh_ui(self):
        self.setText(tr("更新说明"))
        self.setVisible(self.updates.target is not None and self.updates.stage in ("available", "blocked")
                        and (self.parentWidget() is not self.updates.banner or self.updates._announced))

    def _show(self):
        if self.updates.target and not self.updates.job and not self.updates.w._locked:
            _NotesDialog(self.window(), self.updates).open()


class _NotesDialog(QDialog):
    """Show only plain text for the release the user selected."""

    def __init__(self, parent, updates):
        super().__init__(parent)
        self.updates, self.target = updates, updates.target
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setObjectName("releaseNotesDialog")
        self.setWindowTitle(tr("更新说明"))
        area = self.screen().availableGeometry()
        self.resize(min(540, area.width() - 32), min(422, area.height() - 60))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(12)
        layout.addWidget(_label(f"Jarvis {self.target.version}", heading=True))
        self.body = QPlainTextEdit()
        self.body.setAccessibleName(tr("更新说明"))
        self.body.setReadOnly(True)
        self.body.setTabChangesFocus(True)
        layout.addWidget(self.body)
        footer = QHBoxLayout()
        self.retry = _button(tr("重试"), updates.load_notes)
        footer.addWidget(self.retry)
        footer.addStretch()
        footer.addWidget(_button(tr("关闭"), self.accept))
        layout.addLayout(footer)
        self._refresh()
        updates.changed.connect(self._refresh)

    def _refresh(self):
        if self.updates.target != self.target or self.updates.w._locked:
            self.reject()
            return
        lines = self.updates.notes()
        if lines:
            text = "\n\n".join([lines[0], *("• " + line for line in lines[1:])])
        else:
            text = tr("正在加载更新说明…") if self.updates._notes_job else tr("暂时无法获取此版本的更新说明。")
        if self.body.toPlainText() != text:
            self.body.setPlainText(text)
        self.retry.setVisible(not lines and not self.updates._notes_job)


class UpdateControl(QPushButton):
    """Settings can close and reopen without interrupting the shared job."""

    def __init__(self, page):
        super().__init__()
        self.updates = page.w.updates
        self.setObjectName("checkUpdates")
        self.updates.bind(self)
        controls = QWidget()
        actions = QVBoxLayout(controls)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(5)
        actions.addWidget(self)
        self.more = _NotesButton(controls, self.updates)
        actions.addWidget(self.more)
        row = page.row("软件更新", controls)
        row.title.setBuddy(self)
        self.note = row.note
        self.note.show()
        self.server_control = ServerUpgradeControl(page)
        self.repair_control = ServerRepairControl(page)
        self.updates.changed.connect(self.refresh_ui)
        self.refresh_ui()

    def refresh_ui(self):
        if self.updates.target and self.updates.stage in ("available", "blocked"):
            versions = f"\u2066{VERSION} → {self.updates.target.version}\u2069"
            text = self.updates.offer_detail(versions) + self.updates.summary(self.note)
        else:
            status = self.updates.detail()
            text = f"Jarvis {VERSION}" + (" · " + status if status else "")
        server = self.updates.server
        if server:
            warning = server.warning()
            text += "\n" + server.label() + (" · " + warning if warning else "")
        self.note.setText(text)
        self.setText(self.updates.label())
        self.setAccessibleDescription(self.note.text())
        self.setEnabled(self.updates.enabled and not self.updates.closing)
