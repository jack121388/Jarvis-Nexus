"""Explicit, device-bound SSH upgrades of the connected Jarvis server."""
from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass, replace
from pathlib import Path
import re
import threading
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, QRegularExpression, Qt, QTimer, Signal
from PySide6.QtGui import QRegularExpressionValidator
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QHBoxLayout, QProgressBar, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ..design import color, icon, motion_enabled, on_motion_disabled, tool
from ..i18n import labeled, tr
from ..remote.access import scope_of
from ..services import credentials, server_upgrade as service
from ..services.release import _version
from .actions import NewChatGuard, _Panel
from .onboarding_deploy import _CHECK_HOST, _Consent, SelectableValue
from .onboarding_network import ActionRow, button, field, label
from .setting_controls import SettingsButton


_CHECK_SERVICE = "systemctl --user status jarvis-server.service --no-pager"
_CHANGED = "连接或设备授权已变化。请关闭此窗口，核对当前服务器后再试。"
_FAILURE = "未能确认升级结果。请先检查服务器状态和版本。"
_USER = r"[A-Za-z_][A-Za-z0-9_.-]{0,63}"
_PORT = r"[1-9][0-9]{0,4}"


@dataclass(frozen=True)
class _Connection:
    """Keep Qt objects and the session identity on the GUI thread."""
    api: object
    base: str
    current: str
    scope: str
    binding: tuple
    epoch: int

    def same_peer(self, session):
        return (session.api is self.api and session.api.base == self.base
                and session._binding == self.binding == session._identity(session.data)
                and scope_of(session.data) == self.scope
                and not session.authorization_lost and not session._closed and not session.api._closed)


def _connection(updates, *, repair=False):
    w = updates.w
    s = w.s
    if (updates._stopped or updates.closing or w._closed or w._locked or not s.online
            or s._closed or s.authorization_lost or s.api._closed or not s.api.token):
        return None
    base, current = s.api.base, s.data.get("serverVersion")
    try:
        if (credentials.normalize_base(base) != base or not base.startswith("https://")
                or not _version(service.MIN_SERVER_VERSION) <= _version(current) <= _version(service.BUNDLED_VERSION)
                or (not repair and current == service.BUNDLED_VERSION)):
            return None
    except (ValueError, OSError):
        return None
    scope = scope_of(s.data)
    if (scope and s.data.get("device") in ("windows", "mac") and s._binding
            and s._binding == s._identity(s.data)):
        return _Connection(s.api, base, current, scope, s._binding, s.connection_epoch)


class _Job:
    """No Qt calls in the worker. Cancellation and entry into commit share a lock."""

    repair = False

    def __init__(self, request):
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._cancellable = True
        self._message = ""
        self.result = Future()
        # Keep the bounded verification/rollback alive across application exit.
        threading.Thread(target=self._run, args=(request,), name="Jarvis server upgrade", daemon=False).start()

    def _run(self, request):
        try:
            result = service.ServerUpgradeService().upgrade(
                request, progress=self._progress, cancelled=self._cancel.is_set)
        except Exception:
            # An exception or its traceback can contain SSH arguments and credentials.
            result = None
        self.result.set_result(result)

    def cancel(self):
        with self._lock:
            if self._cancellable:
                self._cancel.set()

    def _progress(self, event):
        with self._lock:
            # The service checks cancelled() one final time after this callback.
            self._cancellable = self._cancellable and event.cancellable
            self._message = event.message

    def snapshot(self):
        with self._lock:
            return self._message, self._cancellable, self._cancel.is_set()


class ServerUpgrade(QObject):
    """One operation per window, including while a closing dialog unwinds."""

    changed = Signal()
    finished = Signal(object)

    def __init__(self, updates):
        super().__init__(updates)
        self.updates = updates
        self.job = self.peer = self.after = None
        self.progress = None
        self._timer = QTimer(self, interval=100)
        self._timer.timeout.connect(self._poll)
        updates.w.s.changed.connect(self._sync)

    def _sync(self):
        s = self.updates.w.s
        if self.job and _connection(self.updates, repair=self.job.repair) != self.peer:
            self.job.cancel()
        if self.after is not None and (not self.peer.same_peer(s) or s.state_applied > self.after):
            self.after = self.peer = None
        self.changed.emit()

    def available(self):
        return (not self.job and self.after is None and self.updates.stage not in ("downloading", "preparing")
                and not (self.updates.server and self.updates.server.needs_desktop()))

    def start(self, dialog, peer, request, *, worker=None):
        # A library check shares the same job slot, lifetime and cancellation
        # gate. Only an upgrade requires a strictly newer desktop release.
        worker = worker or _Job
        if not self.available() or not peer or peer != _connection(self.updates, repair=worker.repair):
            return False
        try:
            self.job = worker(request)
        except RuntimeError:
            return False
        self.peer = peer
        self._lifetime = dialog.destroyed.connect(self.job.cancel)
        self.progress = self.job.snapshot()
        self._timer.start()
        self.changed.emit()
        return True

    def cancel(self):
        if self.job:
            self.job.cancel()
            self._poll()

    def stop(self):
        self._timer.stop()
        if self.job:
            self.job.cancel()

    def _poll(self):
        job = self.job
        if job is None or self.updates._stopped:
            return
        same = self.peer == _connection(self.updates, repair=job.repair)
        if not same:
            job.cancel()
        progress = job.snapshot()
        if not job.result.done():
            if self.progress != progress:
                self.progress = progress
                self.changed.emit()
            return
        self._timer.stop()
        QObject.disconnect(self._lifetime)
        self._lifetime = self.job = self.progress = None
        result = job.result.result()
        if result is None:
            if job.repair:
                result = service.ServerUpgradeResult("unknown", tr("无法确认运行库状态，请重新检查。"))
            else:
                result = service.ServerUpgradeResult("uncertain", tr(_FAILURE))
        if result.state in ("trust", "missing") and (progress[2] or not same):
            message = tr("已取消运行库检查。") if job.repair else tr("已取消服务器升级。")
            result = service.ServerUpgradeResult("cancelled", message)
        s = self.updates.w.s
        # A read issued before the restart may still carry the previous version.
        if result.state in ("ready", "current", "rollback", "recovery", "uncertain") and self.peer.same_peer(s):
            self.after = s.state_started
        else:
            self.peer = None
        self.finished.emit(result)
        self.changed.emit()
        if self.after is not None:
            s.refresh()


class ServerUpgradeControl(SettingsButton):
    def __init__(self, page):
        super().__init__()
        self.updates = page.w.updates
        self.owner = self.updates.server_upgrade
        self.setObjectName("upgradeServer")
        self.note = page.row("服务器升级", self).note
        self.note.show()
        NewChatGuard(self, lambda: _connection(self.updates))
        self.clicked.connect(self._open)
        self.updates.changed.connect(self.refresh_ui)
        self.owner.changed.connect(self.refresh_ui)
        self.refresh_ui()

    def refresh_ui(self):
        server = self.updates.server
        version = service.BUNDLED_VERSION
        available = False
        if self.owner.job:
            note = tr("正在检查服务器运行库…") if self.owner.job.repair else tr("正在升级服务器…")
        elif self.owner.after is not None:
            note = tr("正在核对服务器版本…")
        elif not server:
            note = tr("等待服务器连接")
        elif not server.version:
            note = server.label()
        elif _version(server.version) < _version(service.MIN_SERVER_VERSION):
            note = tr("仅支持从 {} 或更高版本直接升级。", service.MIN_SERVER_VERSION)
        elif _version(server.version) >= _version(version):
            note = (tr("与内置版本 {} 一致。", version) if server.version == version else
                    tr("服务器版本高于内置版本 {}，不会降级。", version))
        elif server.needs_desktop():
            note = server.warning()
        elif self.updates.stage in ("downloading", "preparing"):
            note = tr("请先完成桌面端更新。")
        elif _connection(self.updates) is None:
            note = tr("请通过 HTTPS 连接已配对的服务器。")
        else:
            note = tr("可通过 SSH 升级至内置版本 {}。", version)
            available = True
        self.setText(tr("升级服务器…"))
        self.note.setText(note)
        self.setAccessibleDescription(note)
        self.setEnabled(available and self.owner.available())

    def _open(self):
        peer = _connection(self.updates)
        if not self.isVisible() or not self.isEnabled() or not self.owner.available() or not peer:
            return
        parent = self.window()
        if not parent.findChild(_UpgradeDialog):
            _UpgradeDialog(parent, self.owner, peer).open()


def _group(layout):
    panel = QWidget()
    layout.addWidget(panel)
    content = QVBoxLayout(panel)
    content.setContentsMargins(0, 0, 0, 0)
    content.setSpacing(9)
    return panel


class _UpgradeDialog(_Panel):
    def __init__(self, parent, owner, peer):
        super().__init__(parent, tr("升级服务器"), 520)
        self.setObjectName("serverUpgradeDialog")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self.owner, self.peer = owner, peer
        self.mode = "form"
        self.request = None
        self.state = ""
        self._revision = 0
        self.title = label()
        self.title.setProperty("heading", True)
        self.content.addWidget(self.title)
        self.address = SelectableValue("服务器连接目标")
        self.address.setObjectName("upgradeAddress")
        self.address.setPlainText(peer.base)
        self.content.addWidget(self.address)

        self.form = _group(self.content)
        self._fields()
        self.message = label()
        self.message.setObjectName("upgradeStatus")
        self.message.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.content.addWidget(self.message)
        self.progress = QProgressBar()
        self.progress.setObjectName("upgradeProgress")
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(5)
        self.progress.setRange(0, 0)
        self.progress.setStyleSheet(
            "QProgressBar { border: none; border-radius: 2px; background: palette(mid); }"
            "QProgressBar::chunk { border-radius: 2px; background: palette(link); }")
        on_motion_disabled(self.progress.hide)
        self.content.addWidget(self.progress)
        self.details = _group(self.content)
        self.command = SelectableValue("复制命令")
        self.command.setObjectName("upgradeCommand")
        self.details.layout().addWidget(self.command)
        copy_row = ActionRow()
        self.copy = labeled(button, "复制命令", self._copy)
        self.copy.setObjectName("upgradeCopyCommand")
        self.copy.setIcon(icon("copy", 16))
        copy_row.addWidget(self.copy)
        copy_row.addStretch()
        self.details.layout().addLayout(copy_row)
        self.fingerprint = SelectableValue("核对服务器指纹")
        self.fingerprint.setObjectName("upgradeFingerprint")
        self.details.layout().addWidget(self.fingerprint)
        self.trust = _Consent(tr("已核对服务器指纹，确认一致"))
        self.trust.setObjectName("upgradeTrust")
        self.trust.setFocusPolicy(Qt.StrongFocus)
        self.trust.toggled.connect(self._enable)
        self.details.layout().addWidget(self.trust)
        self.hint = label(muted=True)
        self.content.addWidget(self.hint)
        actions = ActionRow()
        self.back = button(tr("取消"), self.reject)
        self.back.setObjectName("upgradeCancel")
        self.primary = button(tr("开始升级"), self._forward, primary=True)
        self.primary.setObjectName("upgradeConfirm")
        NewChatGuard(self.primary, lambda: (self.mode, self._revision, self._valid()))
        actions.addStretch()
        actions.addWidget(self.back)
        actions.addWidget(self.primary)
        self.layout().addLayout(actions)
        self.owner.changed.connect(self._sync)
        self.owner.finished.connect(self._complete)
        self._render()
        self.user.setFocus()

    def showEvent(self, event):
        super().showEvent(event)
        # After the first layout the localized key picker may have wrapped onto
        # its own line. Keep consent in view when the screen has room.
        QTimer.singleShot(0, self, self.fit)

    def _instructions(self):
        return labeled(label, "仅支持用 Jarvis 向导部署的 Ubuntu 服务器。请确认服务器没有待执行的电源或唤醒计划。请先结束任务和传输，在其他电脑上退出 Jarvis，再等待至少 45 秒。", muted=True)

    def _fields(self):
        layout = self.form.layout()
        layout.addWidget(self._instructions())
        login = QHBoxLayout()
        for source, attr, pattern, stretch in (
            ("SSH 登录用户", "user", _USER, 3), ("SSH 端口", "port", _PORT, 2),
        ):
            group = QVBoxLayout()
            group.setSpacing(5)
            caption = labeled(label, source)
            group.addWidget(caption)
            edit = field(source, "", 320)
            edit.setObjectName("upgrade" + attr.title())
            edit.setLayoutDirection(Qt.LeftToRight)
            edit.setValidator(QRegularExpressionValidator(QRegularExpression(pattern), edit))
            edit.inputRejected.connect(self._rejected)
            caption.setBuddy(edit)
            group.addWidget(edit)
            login.addLayout(group, stretch)
            setattr(self, attr, edit)
        self.port.setText("22")
        layout.addLayout(login)
        layout.addWidget(labeled(label, "请使用部署时的普通用户。Jarvis 不保存本次 SSH 登录信息。", muted=True))
        files = ActionRow()
        self.key_file = field("本机 SSH 私钥文件", "使用默认 SSH 密钥或 SSH 代理", 4096)
        self.key_file.setObjectName("upgradeKeyFile")
        self.key_file.setReadOnly(True)
        self.key_file.setLayoutDirection(Qt.LeftToRight)
        path = QHBoxLayout()
        path.addWidget(self.key_file, 1)
        clear = tool("x", tr("改用默认密钥"), self.key_file.clear)
        clear.hide()
        self.key_file.textChanged.connect(lambda text: clear.setVisible(bool(text)))
        path.addWidget(clear)
        files.addLayout(path, 1)
        files.addWidget(labeled(button, "选择私钥", self._choose_file))
        layout.addLayout(files)
        self.consent = _Consent(tr("同意通过 SSH 升级并重启 Jarvis 服务。连接将短暂中断。"))
        self.consent.setObjectName("upgradeConsent")
        self.consent.setFocusPolicy(Qt.StrongFocus)
        self.consent.toggled.connect(self._enable)
        layout.addWidget(self.consent)
        for edit in (self.user, self.port, self.key_file):
            edit.textChanged.connect(self._edited)

    def _valid(self):
        return self.peer == _connection(self.owner.updates) and self.owner.available()

    def _choose_file(self):
        if self.mode != "form" or not self._valid():
            return
        path, _ = QFileDialog.getOpenFileName(self, tr("选择本机 SSH 私钥"), str(Path.home() / ".ssh"))
        if path and isValid(self) and self.isVisible() and self.mode == "form" and self._valid():
            self.key_file.setText(path)
            self.key_file.setCursorPosition(len(path))

    def _copy(self):
        command = _CHECK_HOST if self.mode == "trust" else _CHECK_SERVICE
        if self.details.isVisible() and self.command.text() == command:
            QApplication.clipboard().setText(command)
            self.copy.setIcon(icon("check", 16, "ok"))
            self.copy.setText(tr("已复制"))

    def _edited(self):
        self._revision += 1
        self.consent.setChecked(False)
        self._enable()

    def _rejected(self):
        self._edited()
        self.hint.setText(tr("请使用非 root 用户和 1 到 65535 之间的端口。"))
        self.hint.show()

    def _target(self):
        user, port = self.user.text(), self.port.text()
        if (self.user.hasAcceptableInput() and user.lower() != "root" and self.port.hasAcceptableInput()
                and int(port) <= 65535):
            target = f"{user}@{urlsplit(self.peer.base).hostname}:{port}"
            if not service.target_error(target):
                return target
        return ""

    def _enable(self):
        if self.mode == "form":
            valid = bool(self._target())
            self.primary.setEnabled(valid and self.consent.isChecked() and self._valid())
            invalid = (self.user.text().lower() == "root" or
                       self.port.text() and (not self.port.hasAcceptableInput() or int(self.port.text()) > 65535))
            self.hint.setText(tr("请使用非 root 用户和 1 到 65535 之间的端口。") if invalid else "")
            self.hint.setVisible(bool(invalid))
        elif self.mode == "trust":
            self.primary.setEnabled(self.trust.isChecked() and self._valid())

    def _clear(self):
        # setText also clears the line editor's undo history.
        self.request = None
        if self.address.text() != self.peer.base:
            self.address.setPlainText(self.peer.base)
        self.user.setText("")
        self.key_file.setText("")
        self.port.setText("22")
        self.fingerprint.clear()
        self.trust.setChecked(False)
        self.consent.setChecked(False)

    def _forward(self):
        if not self.isVisible() or not self.primary.isVisible() or not self.primary.isEnabled():
            return
        if self.mode == "result":
            if self.state in ("recovery", "uncertain"):
                self._refresh()
            elif self._valid():
                self.mode = "form"
                self._render()
                self.user.setFocus()
            return
        if self.mode not in ("form", "trust"):
            return
        if not self._valid():
            self._result("stale", tr(_CHANGED))
            return
        if self.mode == "trust":
            if not self.request or not self.trust.isChecked():
                return
            request = self.request
        else:
            target = self._target()
            if not target or not self.consent.isChecked():
                return
            request = service.ServerUpgradeRequest(
                base=self.peer.base, current=self.peer.current, target=target, key_file=self.key_file.text(),
                authorized=True, scope=self.peer.scope)
        self.mode = "busy"
        self._clear()
        self.request = request if not request.trusted else None
        if not self.owner.start(self, self.peer, request):
            self._result("error", tr("无法启动升级，请稍后重试。"))
        else:
            self._render()

    def _sync(self):
        if self.mode in ("form", "trust") and not self._valid():
            self._result("stale", tr(_CHANGED))
        elif self.mode == "busy" and self.owner.job:
            self._progress()
        elif self.mode == "result":
            self._result_actions()

    def _progress(self):
        message, cancellable, stopping = self.owner.progress
        status = tr("正在取消升级…") if stopping else message or tr("正在核对服务器身份…")
        self.message.setText(status)
        self.progress.setAccessibleName(status)
        self.progress.setVisible(motion_enabled())
        self.hint.setText(tr("正在切换服务，无法取消。请等待检查完成。"))
        self.hint.setVisible(not cancellable and not stopping)
        self.back.setEnabled(cancellable and not stopping)

    def _complete(self, result):
        if self.mode != "busy":
            return
        if result.state == "trust":
            if (not self._valid() or not self.request or not isinstance(result.fingerprint, str)
                    or not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", result.fingerprint)):
                self._result("stale", tr(_CHANGED))
                return
            self.request = replace(self.request, trusted=result.fingerprint)
            self.mode = "trust"
            self.address.setPlainText(self.peer.base + "\nSSH · " + self.request.target)
            self.fingerprint.setPlainText(result.fingerprint)
            self._render()
            self.command.setFocus()
        else:
            self._result(result.state, result.message or tr(_FAILURE))

    def _result(self, state, message):
        self.mode, self.state = "result", state
        self._clear()
        self.message.setText(message)
        self._render()
        self.back.setFocus()

    def _refresh(self):
        s = self.owner.updates.w.s
        if not self.owner.updates._stopped and self.peer.same_peer(s):
            self.primary.setEnabled(False)
            self.hint.setText(tr("正在核对服务器版本…"))
            s.refresh()

    def _result_actions(self):
        s = self.owner.updates.w.s
        check = self.state in ("uncertain", "recovery") and self.peer.same_peer(s)
        self.primary.setVisible(check or (self.state in ("error", "cancelled", "rollback") and self._valid()))
        self.primary.setEnabled(True)
        self.primary.setText(tr("核对版本") if check else tr("重新填写"))
        self.hint.setVisible(check)
        if check:
            version = self.owner.updates.server
            note = version.label() if version else tr("等待服务器连接")
            self.hint.setText(tr("正在核对服务器版本…") if version and self.owner.after is not None else note)

    def refresh_theme(self):
        for item in (self.consent, self.trust, self.address, self.command, self.fingerprint):
            item.refresh_theme()
        self._message_tone()

    def _message_tone(self):
        tone = ("fg" if self.mode != "result" or self.state == "cancelled" else
                "ok" if self.state in ("ready", "current") else "permission" if self.state == "rollback" else "error")
        self.message.setStyleSheet("color: " + color(tone))

    def _render(self):
        form, trust, busy = self.mode == "form", self.mode == "trust", self.mode == "busy"
        recovery = self.mode == "result" and self.state in ("uncertain", "recovery")
        self._message_tone()
        self.form.setVisible(form)
        self.message.setVisible(not form)
        self.progress.setVisible(False)
        self.details.setVisible(trust or recovery)
        self.fingerprint.setVisible(trust)
        self.trust.setVisible(trust)
        self.hint.hide()
        self.primary.setVisible(not busy)
        self.back.setEnabled(True)
        self.back.setText(tr("关闭") if self.mode == "result" else tr("取消"))
        version = f"\u2066{self.peer.current} → {service.BUNDLED_VERSION}\u2069"
        self.title.setText(tr("核对服务器指纹") if trust else tr("服务器 {}", version))
        if self.mode == "result":
            self.title.setText(tr("服务器升级"))
        if trust or recovery:
            self.command.setPlainText(_CHECK_HOST if trust else _CHECK_SERVICE)
            self.copy.setText(tr("复制命令"))
            self.copy.setIcon(icon("copy", 16))
        if form or trust:
            self.primary.setText(tr("确认并升级") if trust else tr("开始升级"))
            if trust:
                self.message.setText(tr("在服务器控制台运行下方命令。只有 SHA256 指纹完全一致时才能继续。"))
            self._enable()
        elif busy:
            self._progress()
        else:
            self._result_actions()
        self.area.verticalScrollBar().setValue(0)
        self.fit()

    def done(self, result):
        if self.mode == "busy" and self.owner.job:
            # Escape and the native close button stop only the cancellable phase.
            self.owner.cancel()
            return
        self.mode = "closed"
        self._clear()
        super().done(result)
