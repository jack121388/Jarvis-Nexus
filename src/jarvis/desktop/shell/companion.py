"""Opt-in screen sharing on a separate registration, outside the workspace."""
from __future__ import annotations

import re
import sys
from time import monotonic

from PySide6.QtCore import QEvent, QEventLoop, QSize, Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit, QScrollArea, QVBoxLayout, QWidget

from ... import crossdesk
from ...link.hosts import DeviceRef, PLATFORMS, valid_name
from ..design import color, confirm_action
from ..i18n import tr
from ..remote.companion import CompanionCall, availability
from ..remote.sharing import platform
from ..remote.viewer import reason
from ..services.host_service import HostError, HostService, invitation_base
from .actions import NewChatGuard
from .companion_stats import StatusShare
from .onboarding_deploy import SelectableValue
from .onboarding_network import ActionRow, Job, button, field, heading, label


def _error(code):
    return {
        "invalid": tr("仅接受「受邀共享屏幕」的一次性邀请。请重新复制完整邀请。"),
        "storage": tr("无法读取或更改本机凭据，请检查配置目录的权限。"),
        "missing": tr("设备凭据缺失或无效，请重新配对"),
        "identity": tr("服务器身份已改变，请核对服务器后重新配对"),
        "rejected": tr("邀请已失效或与本机系统不匹配，请联系邀请端核对。"),
        "changed": tr("设备登记已变化，请重新检查。"),
        "declined": tr("已拒绝本次查看。"),
        "denied": tr("未能验证受邀设备的授权，请向邀请端核对登记。"),
        "permission": tr("无法获取屏幕画面，请在共享设备上检查显示器和屏幕录制权限。"),
        "screen": reason("mac_recording" if sys.platform == "darwin" else "screen"),
    }.get(code, reason(code))


_SCREEN_TERMS = ("邀请端每次都需你同意，才能查看并切换本机显示器。"
                 "不授予键鼠控制、文件传输或工作区权限。")
_FILE_TERMS = ("邀请端每次都需你同意，才能查看并切换本机显示器。"
               "收发单个文件需双方另行确认。对方不能控制键鼠、浏览文件夹或进入工作区。")


class Companion(QDialog):
    """A fresh visible request and a fresh click are needed for every call."""

    def __init__(self, service):
        super().__init__()
        self.service = service
        self._job = Job(self)
        self._poll = QTimer(self, singleShot=True)
        self._poll.timeout.connect(self._listen)
        self._clock = QTimer(self, interval=200)
        self._clock.timeout.connect(self._check)
        self._closed = False
        self._state = self._preview = ""
        self._identity = self._offer = self._call = None
        self._file_dialog = self._file_press = None
        self._pressed = None
        self.setWindowTitle("Jarvis · " + tr("受邀共享屏幕"))
        size = self.screen().availableSize()
        self.setMinimumSize(QSize(340, 280).boundedTo(size))
        self.resize(QSize(556, 438).boundedTo(size - QSize(32, 56)))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        scroll = self._scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        layout.addWidget(scroll, 1)
        page = QWidget()
        scroll.setWidget(page)
        body = QVBoxLayout(page)
        body.setContentsMargins(4, 4, 4, 4)
        body.setSpacing(12)
        self._title = heading(tr("受邀共享屏幕"))
        self._terms = label(tr(_SCREEN_TERMS), muted=True)
        self._invite = field("一次性配对码", "粘贴受邀共享屏幕的邀请", 513)
        self._invite.setEchoMode(QLineEdit.Password)
        self._invite.setStyleSheet("QLineEdit { lineedit-password-mask-delay: 0; }")
        self._invite.setLayoutDirection(Qt.LeftToRight)
        self._invite.textChanged.connect(self._edited)
        self._address = SelectableValue("服务器连接目标")
        self._device = SelectableValue("设备")
        self._notice = label()
        self._time = label(muted=True)
        self._files = button(tr("收发文件"), self._open_files)
        self._files.setObjectName("fileCompanion")
        NewChatGuard(self._files, self._file_target)
        self._files.pressed.connect(self._press_files)
        self._file_note = label(tr("请先停止状态共享，再收发文件。"), muted=True)
        for item in (self._title, self._files, self._file_note, self._notice, self._time,
                     self._terms, self._invite, self._address, self._device):
            body.addWidget(item)
        body.addStretch()
        self._stats = StatusShare(self)
        self._stats._stop.installEventFilter(self)
        layout.addWidget(self._stats)
        actions = ActionRow()
        self._pair = button(tr("登记这台电脑"), self._register, True)
        self._retry = button(tr("重新检查"), self._verify, True)
        self._permission = button(tr("打开录屏权限设置"), self._request_screen)
        self._receive = button(tr("接收查看请求"), self._receive_requests, True)
        self._reject = button(tr("拒绝"), lambda: self._decline())
        self._allow = button(tr("仅允许这一次"), self._approve, True)
        self._allow.pressed.connect(self._press)
        self._stop = button("", self._stop_clicked, True)
        self._stop.setStyleSheet("QPushButton { background:#b4232c; color:white; }")
        self._forget = button(tr("清除本机配对"), self._forget_clicked)
        self._revoke = button(tr("撤销登记"), self._revoke_clicked)
        for item in (self._revoke, self._forget, self._permission):
            actions.addWidget(item)
        actions.addStretch()
        for item in (self._reject, self._allow, self._pair, self._retry, self._receive, self._stop):
            actions.addWidget(item)
        layout.addLayout(actions)
        self.finished.connect(self.shutdown)
        QApplication.instance().aboutToQuit.connect(self.shutdown)
        self._show("new", tr("请粘贴邀请，在登记前核对服务器地址。"))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        compact = self.height() < 360
        margin = 8 if compact else 18
        self.layout().setContentsMargins(20, margin, 20, margin)
        self.layout().setSpacing(6 if compact else 12)

    def start(self):
        if self.service.has_credentials():
            self._verify()
        else:
            self._invite.setFocus()

    def _show(self, state, message, *, code=""):
        self._state = state
        # Keep the caller and requested scope above the fold on compact displays.
        self._title.setVisible(state != "offer")
        self._terms.setVisible(state != "offer")
        self._scroll.verticalScrollBar().setValue(0)
        self._notice.setText(message)
        tone = "error" if code else "ok" if state == "sharing" else "fg"
        self._notice.setStyleSheet("color: " + color(tone))
        self._time.setVisible(state == "offer")
        self._invite.setVisible(state == "new")
        self._pair.setVisible(state == "new")
        self._pair.setEnabled(bool(self._preview))
        self._receive.setVisible(state == "idle")
        self._revoke.setVisible(state in ("idle", "waiting", "sharing"))
        self._retry.setVisible(state == "offline")
        self._forget.setVisible(state == "offline")
        self._permission.setVisible(state == "idle" and code == "screen" and sys.platform == "darwin")
        self._allow.setVisible(state == "offer")
        self._reject.setVisible(state == "offer")
        self._stop.setText(tr("停止接收") if state == "waiting" else
                           tr("停止共享") if state == "sharing" else tr("取消"))
        self._stop.setVisible(state in ("waiting", "connecting", "sharing"))
        self._device.setVisible(self._identity is not None)
        address = self._preview if state == "new" else self.service.base
        self._address.setVisible(bool(address))
        if self._address.text() != address:
            self._address.setPlainText(address)
        self._stats.sync()
        self._sync_files()

    def eventFilter(self, obj, event):
        if (event.type() in (QEvent.ShowToParent, QEvent.HideToParent)
                and obj is self._stats._stop):
            self._sync_files()
        return super().eventFilter(obj, event)

    def _files_supported(self):
        return (self._identity is not None and getattr(self.service, "files_supported", False) is True
                and callable(getattr(self.service, "file_peer", None)))

    def _file_target(self):
        if (self._state == "idle" and not self._closed and self._files_supported()
                and self._stats._feed is None and self._stats._prompt is None):
            return self.service, self.service.base, DeviceRef.read(self._identity), self._identity["sponsor"]

    def _sync_files(self):
        supported = self._files_supported()
        visible = supported and self._state == "idle"
        self._title.setText(tr("受邀电脑") if visible else tr("受邀共享屏幕"))
        self._terms.setText(tr(_FILE_TERMS if supported else _SCREEN_TERMS))
        self._files.setVisible(visible)
        self._files.setEnabled(bool(self._file_target()))
        self._file_note.setVisible(visible and self._stats._feed is not None)
        if self._file_dialog and not self._file_target():
            self._file_dialog.reject()

    def _press_files(self):
        self._file_press = self._file_target()

    def _open_files(self):
        target, self._file_press = self._file_press, None
        if not target or target != self._file_target() or self._file_dialog or not self._files.isVisible():
            return
        from .host_file import FileDialog
        name = self._sponsor + "\n" + tr("本机登记　{} · {}", self._identity["displayName"], target[2].code)
        box = self._file_dialog = FileDialog(self, name, self.service.file_peer,
                                             lambda: target == self._file_target())

        def finish():
            self._file_dialog = None
            box.deleteLater()
            if self._state == "idle" and not self._closed and not self._files_supported():
                self._stats_failed("changed")

        box.finished.connect(finish)
        box.open()

    def _edited(self, text):
        self._preview = ""
        if self._state != "new":
            return
        if text:
            try:
                self._preview = invitation_base(text)
            except HostError:
                self._show("new", _error("invalid"), code="invalid")
                return
        self._show("new", tr("请粘贴邀请，在登记前核对服务器地址。"))

    def _run(self, operation, done, *args):
        def task(_, cancel):
            try:
                return operation(*args, cancel=cancel), ""
            except HostError as exc:
                return None, exc.code

        def result(reply):
            if not self._closed:
                value, code = reply or (None, "failed")
                if code:
                    self._failed(code)
                else:
                    done(value)

        self._job.run(task, result, daemon=True)

    def _register(self):
        if self._state != "new" or not self._preview:
            return
        invite = self._invite.text()
        self._invite.setText("")  # Discard the editor's undo history as well.
        self._show("registering", tr("正在登记这台电脑…"))
        self._run(self.service.pair, lambda _: self._verify(), invite)

    def _failed(self, code):
        registering = self._state == "registering"
        self._clear()
        self._identity = None
        message = _error(code)
        saved = self.service.has_credentials()
        if registering and not saved and code in ("network", "timeout", "storage", "protocol", "failed"):
            message += tr(" 如邀请已使用，请在邀请端核对并移除未完成的登记。")
        self._show("offline" if saved else "new", message, code=code)

    def _verify(self):
        if not self._closed:
            self._show("busy", tr("正在检查连接和设备登记…"))
            self._run(self.service.status, self._verified)

    def _stats_failed(self, code):
        # A rejected status credential requires fresh verification. A screen
        # session independently monitors its own authenticated connection.
        if not self._closed and self._state == "idle":
            self._clear()
            self._identity = None
            self._show("offline", _error(code), code=code)

    def _verified(self, data):
        try:
            ref = DeviceRef.read(data)
            if (data["sponsor"] not in PLATFORMS or not valid_name(data["displayName"])
                    or data["platform"] != {"win32": "windows", "darwin": "mac"}.get(sys.platform)):
                raise ValueError
        except (KeyError, ValueError, TypeError):
            self._failed("protocol")
            return
        self._identity = data
        self._sponsor = tr("{} 邀请端", tr("Mac") if data["sponsor"] == "mac" else tr("Windows"))
        self._device.setPlainText(tr("本机 {} · {}　|　{}", data["displayName"], ref.code, self._sponsor))
        self._show("idle", tr("已登记，尚未接收查看请求。最小化或关闭窗口会停止接收与共享。"))

    def _receive_requests(self):
        if self._state != "idle" or not self._identity:
            return
        expected = self._identity

        def listen(data):
            if data != expected:
                self._failed("changed")
                return
            code = availability(self) if crossdesk.available() else "unsupported"
            if code:
                self._show("idle", _error(code), code=code)
                return
            self._show("waiting", tr("正在等待 {} 发来查看请求。最小化或关闭窗口会停止接收。", self._sponsor))
            self._listen()

        self._show("checking", tr("正在检查连接和设备登记…"))
        self._run(self.service.status, listen)

    def _request_screen(self):
        if self._state == "idle" and self._permission.isVisible() and sys.platform == "darwin":
            try:
                platform().request_permission("screen")
            except (OSError, RuntimeError):
                self._show("idle", _error("screen"), code="screen")

    def _listen(self):
        if self._state == "waiting" and not self._closed:
            self._run(self.service.listen, self._received)

    def _received(self, offer):
        code = availability(self)
        if offer == {} and not code:
            self._poll.start(1000)
            return
        if offer == {}:
            self._pause(code)
            return
        if (not isinstance(offer, dict) or set(offer) != {"id", "from", "control", "remaining"}
                or not isinstance(offer["id"], str) or not re.fullmatch("[a-f0-9]{32}", offer["id"])
                or offer["from"] != self._identity["sponsor"] or offer["control"] is not False
                or type(offer["remaining"]) is not int or not 0 < offer["remaining"] <= 45):
            self._failed("protocol")
            return
        self._offer = offer
        if code:
            self._decline(code)
            return
        now = monotonic()
        self._expires, self._checked, self._next = now + offer["remaining"], now, now
        # A double-click on Receive must never roll over to Allow once.
        self._arm_at = now + QApplication.doubleClickInterval() / 1000
        self._pressed = None
        self._approved = False
        self._allow.setEnabled(False)
        self._show("offer", tr("{} 请求查看屏幕。对方仅可查看，可切换本机所有显示器。是否允许这一次？", self._sponsor))
        self._reject.setFocus()
        QApplication.alert(self, 6000)
        self._clock.start()
        self._check()

    def _press(self):
        self._pressed = self._offer

    def _approve(self):
        if (self._state == "offer" and self._offer and self._pressed is self._offer
                and self._allow.isVisible() and self._allow.isEnabled() and not self._approved):
            self._approved = True
            self._allow.setEnabled(False)
            self._check()

    def _check(self):
        if self._state != "offer":
            return
        now = monotonic()
        if now >= self._expires or now - self._checked >= 5:
            self._pause("expired")
            return
        self._time.setText(tr("剩余 {} 秒", int(self._expires - now + .999)))
        if not self._approved and self._next > self._checked and now >= self._arm_at:
            self._allow.setEnabled(True)
        if self._job.running or not self._approved and now < self._next:
            return
        # A check started before the user's click cannot authorize the call.
        approving = self._approved

        def checked(pending):
            if pending is not True or monotonic() >= self._expires:
                self._pause("expired")
                return
            self._checked = monotonic()
            self._next = self._checked + 1.5
            if approving:
                self._join()
            elif self._approved:
                self._check()

        self._run(self.service.check, checked, self._offer["id"])

    def _join(self):
        self._clock.stop()
        code = availability(self)
        if code:
            self._decline(code)
            return
        try:
            stream = self.service.stream(self._offer["id"], self)
        except HostError as exc:
            self._failed(exc.code)
            return
        self._show("connecting", tr("正在检查远程桌面…"))
        call = self._call = CompanionCall(self, self._identity["sponsor"], stream)
        call.connected.connect(self._sharing)
        call.ended.connect(self._ended)
        call.start()

    def _sharing(self):
        if self.sender() is self._call:
            self._show("sharing", tr("{} 正在查看屏幕。停止共享后，再次连接仍需你同意。", self._sponsor))

    def _ended(self, code, joined):
        if self.sender() is self._call:
            self._call = None
            if not joined:
                self._decline(code)
            else:
                self._pause(code)

    def _decline(self, code="declined"):
        if not self._offer:
            return
        self._allow.setEnabled(False)
        self._clock.stop()
        self._show("busy", _error(code))
        cause = code if code in ("locked", "permission", "screen", "unready", "unsupported", "updated") else "declined"
        self._run(self.service.decline, lambda _: self._pause(code), self._offer["id"], cause)

    def _clear(self):
        if self._file_dialog:
            self._file_dialog.reject()
        self._file_press = None
        self._stats.clear()
        self._clock.stop()
        self._poll.stop()
        self._job.stop()
        self._pressed = self._offer = None
        call, self._call = self._call, None
        if call:
            call.stop()
        self.service.stop()

    def _stop_clicked(self):
        if self._call:
            self._call.stop()
        elif self._state == "waiting":
            self._pause("cancelled")

    def _pause(self, code):
        if code in ("denied", "updated", "identity", "changed", "network", "protocol"):
            self._failed(code)
            return
        self._clear()
        if not self._closed:
            if code in ("cancelled", "ended"):
                self._show("idle", tr("已停止接收与共享。"))
            else:
                self._show("idle", _error(code), code=code)

    def _revoke_clicked(self):
        if not self._identity or self._state not in ("idle", "waiting", "sharing"):
            return
        self._pause("cancelled")
        if confirm_action(self, tr("撤销登记"), tr("将从服务器移除这台电脑，今后需要新的邀请。"),
                          tr("撤销登记"), detail=self._device.text()) and not self._closed:
            self._show("busy", tr("正在撤销登记…"))
            self._run(self.service.revoke, self._revoked)

    def _revoked(self, _):
        self._identity = None
        self._show("new", tr("已撤销登记。"))

    def _forget_clicked(self):
        if self._state != "offline" or not confirm_action(
                self, tr("清除本机配对"), tr("只删除这台电脑上的凭据。请在邀请端另行撤销服务器上的登记。"),
                tr("清除本机配对")):
            return
        try:
            self.service.forget()
        except HostError as exc:
            self._failed(exc.code)
        else:
            self._show("new", tr("已清除本机配对。请在邀请端核对服务器上的登记。"))

    def _hidden(self):
        if self._file_dialog:
            self._file_dialog.reject()
        self._file_press = None
        self._stats.clear()
        if not self._closed and self._state in ("checking", "waiting", "offer", "connecting", "sharing"):
            self._pause("cancelled")

    def hideEvent(self, event):
        self._hidden()
        super().hideEvent(event)

    def changeEvent(self, event):
        if event.type() == QEvent.WindowStateChange and self.isMinimized():
            self._hidden()
        super().changeEvent(event)

    def shutdown(self):
        if not self._closed:
            self._closed = True
            self._clear()
            self._invite.setText("")


def run_companion():
    # Keep this window non-modal. Modal UI must block every native share.
    window = Companion(HostService())
    wait = QEventLoop()
    window.finished.connect(wait.quit)
    try:
        window.show()
        window.start()
        wait.exec()
    finally:
        window.shutdown()
        window.deleteLater()
