"""Linux remote desktop authorization, separate from the paired computer."""

from math import ceil
import re
import sys
import threading
from time import monotonic, time

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QFrame, QMessageBox, QVBoxLayout

from ...link.file_offer import LinuxFileRef
from ..design import color
from ..i18n import bind, tr
from ..remote.sharing import linux_available
from ..services.credentials import parse_linux_invite
from ..services.host_peer import sponsor_peer
from ._private_clip import PrivateCopy
from .actions import NewChatGuard, _button
from .host_file import FileDialog, _interactive
from .pairing import _CLIP_TAG


def _scope(session):
    data = session.data
    return (session.api, session.api.base, data.get("device"), data.get("desktopScope"), data.get("initialProject"))


def _owner(session):
    if linux_available(session):
        return _scope(session), session.api.token, session.connection_epoch


def _status(data):
    if (not isinstance(data, dict) or type(data.get("registered")) is not bool
            or type(data.get("online")) is not bool or not isinstance(data.get("binding"), str)):
        return None
    if data["registered"]:
        if data.get("sponsor") not in ("windows", "mac") or not re.fullmatch("[0-9a-f]{64}", data["binding"]):
            return None
    elif data.get("sponsor") != "" or data["binding"] or data["online"]:
        return None
    return data


def _invitation(data, base):
    if not isinstance(data, dict) or data.get("role") != "linux":
        raise ValueError
    identifier, ttl = data.get("id"), data.get("ttl")
    server, secret = data.get("server"), data.get("secret")
    if (not isinstance(identifier, str) or not re.fullmatch("[0-9a-f]{32}", identifier)
            or type(ttl) is not int or not 0 < ttl <= 300
            or not isinstance(server, str) or not isinstance(secret, str)):
        raise ValueError
    code = f"jarvis://{base.removeprefix('https://')}/linux#{server}.{secret}"
    if parse_linux_invite(code) != (base, server, secret):
        raise ValueError
    return identifier, code, ttl


class _Registration(QObject):
    """Keep the guarded copy and pending write alive across Settings windows."""

    changed = Signal()

    def __init__(self, session):
        super().__init__(session)
        self.s = session
        self.owner = _owner(session)
        self.status = self._ticket = self._invite_scope = None
        self._clipboard = PrivateCopy(self, _CLIP_TAG)
        self.busy = self.identifier = self._code = self.message = ""
        self.seconds = self._copied_until = 0
        self._timer = QTimer(self, interval=250)
        self._timer.timeout.connect(self._tick)
        session.changed.connect(self._sync)
        session.api.unauthorized.connect(self._sync)

    @property
    def _tag(self):
        return self._clipboard.marker

    def _sync(self):
        owner = _owner(self.s)
        if owner != self.owner:
            self.owner = owner
            self.status = self._ticket = None
            self.busy = self.message = ""
            # A lost connection must clear the secret immediately. Keep only
            # the cancellable ID for the same sponsor until the original TTL.
            if (self.identifier and not self.s.authorization_lost and not self.s._closed
                    and not self.s.api._closed and self._invite_scope == _scope(self.s)):
                self._clear_copy()
                self._code = ""
            else:
                self._forget()
            self.changed.emit()

    def _clear_copy(self):
        self._copied_until = 0
        self._clipboard.clear()

    def _forget(self):
        self._timer.stop()
        self._clear_copy()
        self._invite_scope = None
        self.identifier = self._code = ""
        self.seconds = self._copied_until = 0

    def _tick(self):
        self._sync()
        if not self.identifier:
            return
        now = monotonic()
        left = ceil(min(self._until - now, self._wall_until - time()))
        if left <= 0:
            self._forget()
            self.message = "配对码已过期"
            self.changed.emit()
            self.refresh()
        else:
            if self.seconds != left:
                self.seconds = left
                self.changed.emit()
            # A copied code may be redeemed after Settings is dismissed.
            if now >= self._next_check:
                self._next_check = now + 3
                self.refresh()

    def refresh(self):
        self._sync()
        if self.owner and not self._ticket:
            self._post("status")

    def target(self):
        if (self.owner and self.owner == _owner(self.s) and not self.busy
                and self.status is not None and not self.identifier):
            return self.owner, self.status["sponsor"], self.status["binding"]

    def confirm(self, target):
        if not target or target != self.target():
            return
        if target[2]:
            self._post("revoke", binding=target[2], confirm=True)
        else:
            self._discard = False
            self._post("invite", confirm=True)

    def copy(self):
        self._tick()
        if not self._code or self.busy or self.status is None or self.status["registered"]:
            return
        copied = self._clipboard.write(self._code)
        if copied is None:
            return
        if copied:
            self._copied_until = monotonic() + 1.6
            self.message = ""
        else:
            self._copied_until = 0
            self.message = "点击重试"
        self.changed.emit()

    def cancel(self):
        self._sync()
        if self.owner and self.identifier and not self.busy:
            self._clear_copy()
            self._code = ""
            self._post("cancel", id=self.identifier)

    def dismiss(self):
        if self.busy == "invite":
            self._discard = True
        elif self._code and not self._tag:
            self.cancel()

    def _post(self, action, **params):
        # A write supersedes an older status read. Never replay a POST after a
        # token change or use a response for another Settings connection.
        self._ticket = ticket = object()
        started, wall = monotonic(), time()
        if action != "status":
            self.busy = action
            self.message = ""
        self.changed.emit()

        def finish(data=None, error=None):
            self._sync()
            if self._ticket is not ticket:
                return
            self._ticket = None
            self.busy = ""
            conflict = getattr(error, "status", None) == 409
            if action == "status":
                previous, self.status = self.status, _status(data)
                if self.status and self.status["registered"]:
                    self._forget()
                    if not previous or previous["binding"] != self.status["binding"]:
                        self.message = ""
            elif action == "invite":
                try:
                    self.identifier, self._code, ttl = _invitation(data, self.s.api.base)
                except ValueError:
                    self.message = "无法生成配对码，请重试"
                else:
                    self._invite_scope = _scope(self.s)
                    self._until, self._wall_until = started + ttl, wall + ttl
                    self._next_check = monotonic() + 3
                    self._timer.start()
                    self._tick()
                    if self._discard:
                        self.cancel()
            elif action == "cancel":
                # A concurrent redemption can turn an invitation into a
                # registration. Query it before offering a replacement.
                self.status = None
                if isinstance(data, dict) and data.get("ok") is True:
                    self._forget()
                    self.message = "配对码已撤销"
                elif conflict:
                    self._forget()
                else:
                    self.message = "未能确认撤销，请重试"
            elif action == "revoke":
                self.status = _status(data)
                if not self.status or self.status["registered"]:
                    self.message = "未能确认撤销，请重试"
                else:
                    self.message = "已撤销授权"
            if conflict:
                self.status = None
                self.message = "配对状态已更改，请刷新后核对。"
            self.changed.emit()
            if conflict or action == "cancel" or (action == "revoke" and not self.status):
                self.refresh()

        self.s.api.post("linux-viewer", {"action": action, **params}, finish, lambda err: finish(error=err))


class LinuxViewer(QFrame):
    """One role-specific Settings row. Never put an invitation into a label."""

    def __init__(self, page):
        super().__init__()
        self.s = page.s
        self.w = getattr(page, "w", None)
        self._file_dialog = self._file_claim = self._file_snapshot = None
        if not hasattr(self.s, "_linux_registration"):
            self.s._linux_registration = _Registration(self.s)
        self.link = self.s._linux_registration
        self._confirmation = None
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        self.files = _button("收发文件…", self._files)
        self.files.setObjectName("linuxViewerFiles")
        self.files.setAccessibleName("与 Linux 收发文件")
        self.files.setFocusPolicy(Qt.StrongFocus)
        NewChatGuard(self.files, self._file_target)
        column.addWidget(self.files)
        self.files.hide()
        self.primary = _button("", self._activate)
        self.cancel = _button("", self.link.cancel)
        bind(self.cancel, "text", "撤销配对码")
        for button, name in ((self.primary, "linuxViewerAction"), (self.cancel, "cancelLinuxInvite")):
            button.setObjectName(name)
            button.setFocusPolicy(Qt.StrongFocus)
            NewChatGuard(button, self._target)
            column.addWidget(button)
        self.row = page.row("Linux 远程桌面", self, symbol="laptop")
        self.row.note.show()
        self._poll = QTimer(self, interval=5000)
        self._poll.timeout.connect(self.refresh)
        self.link.changed.connect(self.refresh_ui)
        page.dialog.finished.connect(self._dismiss)
        page.dialog.finished.connect(self.link.dismiss)

    def showEvent(self, event):
        super().showEvent(event)
        self._poll.start()
        self.refresh()

    def hideEvent(self, event):
        self._poll.stop()
        self._dismiss()
        super().hideEvent(event)

    def refresh(self):
        if self.isVisible():
            self.link.refresh()

    def _target(self):
        return self.link.target(), self.link.owner, self.link.identifier, self.link.busy

    def _file_ref(self):
        status = self.link.status
        if (self.link.target() and status["registered"] and status["sponsor"] == self.s.data["device"]):
            return LinuxFileRef.from_status(status)

    def _file_target(self, claim=None):
        ref = self._file_ref()
        remote = getattr(self.w, "remote", None)
        if (ref is not None and remote is not None and self.w.s is self.s
                and not self.w._closed and not self.w._locked and self.isVisible()
                and not self.window().isMinimized() and not self._confirmation
                and remote.file_available(claim)):
            return self.link.target(), ref, remote

    def _files(self):
        target = self._file_target()
        if (not target or self._file_dialog or not self.files.isVisible() or not self.files.isEnabled()
                or not self.window().isActiveWindow() or QApplication.activeModalWidget() not in (None, self.window())
                or not _interactive()):
            return
        _, ref, remote = target
        claim = threading.Event()

        def current():
            if (self._file_dialog is box and not claim.is_set() and self._file_target(claim) == target):
                return True
            claim.set()
            return False

        def acquire():
            if not current():
                raise ValueError
            return sponsor_peer(self.s.api.base, self.s.api.token, ref, claim)

        def finish():
            claim.set()
            remote.release_file(claim)
            if self._file_dialog is box:
                self._file_dialog = self._file_claim = self._file_snapshot = None
                box.deleteLater()
                self.refresh_ui()

        box = FileDialog(self.window(), "Linux", acquire, current, viewer_pair=True)
        if self._file_target() != target or not remote.reserve_file(claim):
            box.deleteLater()
            return
        self._file_dialog, self._file_claim, self._file_snapshot = box, claim, target
        box.finished.connect(finish)
        box.destroyed.connect(lambda *_: remote.release_file(claim))
        self.refresh_ui()
        if current():
            box.open()
        else:
            finish()

    def _dismiss(self):
        if self._file_dialog:
            self._file_claim.set()
            self._file_dialog.reject()
        if self._confirmation:
            self._confirmation[0].reject()

    def _activate(self):
        if not self.primary.isVisible() or self._confirmation or self._file_dialog:
            return
        if self.link.identifier:
            return self.link.copy()
        target = self.link.target()
        if not target:
            return self.refresh()
        box = QMessageBox(self.window())
        self._confirmation = box, target
        box.setIcon(QMessageBox.Warning)
        box.setTextFormat(Qt.PlainText)
        bind(box, "windowTitle", "Linux 远程桌面")
        if target[2]:
            box.setObjectName("confirmRevokeLinux")
            box.setText(tr("解除与 {} 的配对？", "Linux"))
            box.setInformativeText("将断开 Linux 的远程桌面和文件传输，并撤销访问权限。Windows 和 Mac 之间的授权不变。")
            proceed = box.addButton(tr("解除配对"), QMessageBox.DestructiveRole)
        else:
            box.setObjectName("confirmInviteLinux")
            box.setText(tr("允许 Linux 远程控制桌面？"))
            box.setInformativeText(
                tr("持有配对码的人可控制服务器桌面。本机开启共享时，对方也能查看本机各屏幕，用键盘和鼠标操作应用和文件。权限持续到解除配对。")
                + "\n\n支持收发文件时，双方须逐份确认。文件传输不会开放目录或工作区。"
                + "\n\n" + tr("新配对码会替换未使用的 Linux 配对码，有效期 5 分钟。"))
            proceed = box.addButton(tr("生成一次性配对码"), QMessageBox.AcceptRole)
        cancel = box.addButton(tr("取消"), QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)

        def finish():
            self._confirmation = None
            box.deleteLater()
            if box.clickedButton() is proceed and self.primary.isVisible():
                self.link.confirm(target)

        box.finished.connect(finish)
        box.open()

    def refresh_ui(self):
        link = self.link
        if self._confirmation and self._confirmation[1] != link.target():
            self._dismiss()
        if self._file_dialog and self._file_target(self._file_claim) != self._file_snapshot:
            self._dismiss()
        registered = bool(link.status and link.status["registered"])
        supported = self._file_ref() is not None
        can_open = bool(supported and self._file_target() and _interactive())
        self.files.setVisible(supported)
        self.files.setEnabled(can_open)
        active = bool(link.identifier)
        self.cancel.setVisible(active)
        self.cancel.setEnabled(bool(link.owner and not link.busy))
        self.primary.setVisible(not active or bool(link._code))
        self.primary.setEnabled(bool(not self._file_dialog and link.owner and not link.busy
                                     and (not active or link.status is not None)))
        self.row.title.setBuddy(self.cancel if self.primary.isHidden() else self.primary)
        if active:
            label = tr("复制配对码")
            minutes, seconds = divmod(link.seconds, 60)
            note = tr("配对码将在 {} 后失效", f"{minutes:02}:{seconds:02}")
            if link._copied_until > monotonic():
                note = tr("已复制") + " · " + note
            if link._code:
                note += "\n" + tr("仅在你自己的 {} 上粘贴。", "Linux")
        elif registered:
            label = tr("解除配对")
            sponsor = link.status["sponsor"]
            name = tr("本机") if sponsor == self.s.data["device"] else {"windows": "Windows", "mac": "Mac"}[sponsor]
            note = tr("设备已连接") if link.status["online"] else tr("未检测到设备在线")
            note += "\n" + tr("可控制服务器桌面，也可在 {} 开启共享时控制其桌面。", name)
            if sys.platform == "win32" and sponsor == self.s.data["device"]:
                note += "\n" + tr("连接本机前，请先关闭设置窗口。")
            if supported:
                detail = ("文件需双方逐份确认，收发时无法使用远程桌面。"
                          if can_open or self._file_dialog else "请结束远程桌面会话并解锁本机后再收发文件。")
                self.files.setAccessibleDescription(detail)
                self.files.setToolTip(detail)
                note += "\n" + detail
        else:
            label = tr("配对 Linux")
            note = "可配对一台 Linux 电脑使用远程桌面。支持收发文件时，每份文件都需双方确认。"
        if self.s.authorization_lost:
            note = tr("设备授权已失效")
        elif not self.s.online or not self.s.api.token:
            note = tr("等待服务器连接")
        elif not link.owner:
            note = tr("请先核对服务器版本")
        elif link.busy:
            note = tr("正在生成配对码…") if link.busy == "invite" else tr("正在撤销…")
        elif link.status is None and not active:
            label = tr("点击重试")
            note = tr("刷新中…") if link._ticket else tr("暂时无法确认状态")
            self.primary.setEnabled(not link._ticket)
        if link.message:
            note = tr(link.message) + "\n" + note
        style = "QPushButton:enabled {color: " + color("error") + ";}" if registered else ""
        if style != self.primary.styleSheet():
            self.primary.setStyleSheet(style)
        self.primary.setText(label)
        self.primary.setAccessibleName(label + " · " + tr("Linux 远程桌面"))
        self.primary.setAccessibleDescription(note)
        self.cancel.setAccessibleDescription(note)
        self.row.note.setText(note)
