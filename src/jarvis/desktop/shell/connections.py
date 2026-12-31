"""Live account, linked devices and mobile chat pages in Settings."""

from datetime import datetime
import sys

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAccessible
from PySide6.QtWidgets import (
    QAccessibleWidget, QApplication, QCheckBox, QFrame, QHBoxLayout, QLabel, QMessageBox, QSizePolicy, QVBoxLayout,
)
from shiboken6 import isValid

from ..design import color, icon, tool
from ..i18n import bind, tr
from ..remote.sharing import platform
from ..remote.viewer import reason
from ..services.channels import status_detail, status_kind, status_text, watch_expiry
from ..services.connection import read_server, save_server
from ..services.session import quota_duration
from .actions import NewChatGuard, _button, _change_connection, _channel, _login_state, _meter
from .devices import device_name, device_status
from .hosts import Hosts
from .linux_viewer import LinuxViewer
from .pairing import Pairing
from .setting_controls import Page, caption, rule
from .stop_task import WrappedLabel


class _Connections(Page):
    def __init__(self, dialog):
        super().__init__()
        self.dialog = dialog
        self.w, self.s = dialog.w, dialog.w.s

    def refresh(self):
        self.s.refresh()
        self.refresh_ui()

    def configure(self):
        # Keep the selected page and any unsaved controls alive through the wizard.
        _change_connection(self.w, self.dialog)


class Account(_Connections):
    def __init__(self, dialog):
        super().__init__(dialog)
        self.manual = False
        self.connect_button = _button("", self.configure)
        self.connect_button.setObjectName("configureAccount")
        self.account = self.row("Codex 账号", self.connect_button, symbol="account", divider=False)
        self.account.note.show()
        self.usage = QFrame()
        usage = QVBoxLayout(self.usage)
        usage.setContentsMargins(0, 0, 0, 0)
        usage.setSpacing(0)
        usage.addWidget(rule())
        usage.addSpacing(23)
        usage.addWidget(caption("使用额度"))
        usage.addSpacing(13)
        self.limits = QVBoxLayout()
        self.limits.setSpacing(20)
        usage.addLayout(self.limits)
        self.content.addWidget(self.usage)
        self.s.quotaChanged.connect(self._usage)
        self.s.changed.connect(self._status)
        self.s.profileRefreshChanged.connect(self._status)
        self.refresh_ui()

    def refresh(self):
        super().refresh()
        if self.s.online:
            self.manual = True
            if not self.s.profile_refreshing:
                self.s.refresh_profile()
            self.s.refresh_quota()
        self._status()

    def _status(self):
        self.manual = self.manual and self.s.online and self.s.profile_refreshing
        status, action = _login_state(self.s, manual=self.manual, details=True)
        self.account.note.setText(status)
        self.connect_button.setText(action)
        self.connect_button.setAccessibleDescription(self.account.title.text() + " · " + status)
        account = (self.s.profile or {}).get("account")
        self.usage.setVisible(self.s.online and not self.s.authorization_lost and not self.s.profile_unavailable
                              and isinstance(account, dict) and account.get("loggedIn") is True)

    def _usage(self):
        while self.limits.count():
            widget = self.limits.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        for item in self.s.quota_windows:
            remaining = 100 - item["usedPercent"]
            duration = quota_duration(item.get("windowDurationMins"))
            reset = ""
            if item.get("resetsAt"):
                try:
                    reset = datetime.fromtimestamp(item["resetsAt"]).strftime(tr("%m 月 %d 日 %H:%M 重置"))
                except (OSError, OverflowError, ValueError):
                    pass
            _meter(self.limits)(remaining, tr("{}额度剩余 {}%", duration, remaining), reset)
        if not self.s.quota_windows or self.s.quota_error:
            message = (tr("正在读取额度…") if self.s.quota_loading
                       else tr(self.s.quota_error) or tr("Codex 暂未提供额度信息"))
            note = caption(secondary=True)
            note.setText(message)
            self.limits.addWidget(note)

    def refresh_ui(self):
        self._status()
        self._usage()


class _SharingAccessibility(QAccessibleWidget):
    """Only an explicit accessible action may change a local sharing grant."""

    def state(self):
        state = super().state()
        if self.isValid():
            state.checkable = True
            state.checked = self.widget().isChecked()
            state.pressed = self.widget().isDown()
        return state

    def actionNames(self):
        if not self.isValid() or not self.widget().isEnabled():
            return []
        return [self.toggleAction(), self.pressAction(), *super().actionNames()]

    def doAction(self, name):
        if not self.isValid():
            return
        if name in (self.toggleAction(), self.pressAction()):
            button = self.widget()
            if button.isVisible() and button.isEnabled() and not button.isDown():
                button.click()
            return
        super().doAction(name)


class Devices(_Connections):
    def __init__(self, dialog):
        super().__init__(dialog)
        self.section("服务器地址")
        self.copy = tool("copy", tr("复制"), self._copy)
        self.copy.setObjectName("copyServer")
        NewChatGuard(self.copy, lambda: self.s.api.base)
        bind(self.copy, "accessibleDescription", "服务器地址")
        bind(self.copy, "toolTip", "复制")
        bind(self.copy, "accessibleName", "复制")
        self.restore = QTimer(self)
        self.restore.setSingleShot(True)
        self.restore.timeout.connect(self._reset_copy)
        frame = QFrame()
        frame.setObjectName("addressBar")
        line = QHBoxLayout(frame)
        line.setContentsMargins(13, 5, 5, 5)
        self.address = WrappedLabel()
        self.address.setWordWrap(True)
        self.address.setTextFormat(Qt.PlainText)
        self.address.setLayoutDirection(Qt.LeftToRight)
        self.address.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.address.setText(self.s.api.base)
        line.addWidget(self.address, 1)
        line.addWidget(self.copy)
        self.content.addWidget(frame)
        self.content.addSpacing(5)
        self._pending_server = ""
        cancel = _button("", self._cancel_switch)
        cancel.setObjectName("cancelServerSwitch")
        bind(cancel, "text", "取消切换")
        NewChatGuard(cancel, lambda: (self.s.api.base, self._pending_server))
        self.pending_switch = self.row("重启 Jarvis 后使用新地址。在此之前，消息仍会发往当前服务器。", cancel, divider=False)
        self.pending_switch.hide()
        self.devices = {}
        for key in ("server", "windows", "mac"):
            if key == "server":
                self.configure_button = button = _button("", self.configure)
                button.setObjectName("configureServer")
            else:
                button = QLabel()
                button.setFixedSize(20, 20)
            row = self.row("", button, symbol=key, divider=key != "server")
            row.note.show()
            row.title.setProperty("heading", True)
            self.devices[key] = row
        self.pairing = Pairing(self)
        self.linux_viewer = LinuxViewer(self)
        self.hosts = Hosts(self)
        self._sharing_rule = rule()
        self._sharing_rule.hide()
        self.content.addWidget(self._sharing_rule)
        self._permission = None
        self._asking = self._save_failed = False
        title = "允许已配对设备远程控制本机"
        toggle = QCheckBox()
        # Native Toggle normally calls setChecked(), just like a refresh.
        # Route explicit actions through click() and leave state sync passive.
        self._sharing_access = _SharingAccessibility(toggle, QAccessible.Role.CheckBox)
        QAccessible.registerAccessibleInterface(self._sharing_access)
        toggle.setObjectName("allowRemoteControl")
        toggle.setFocusPolicy(Qt.StrongFocus)
        toggle.setCursor(Qt.PointingHandCursor)
        toggle.setStyleSheet("QCheckBox::indicator { width: 18px; height: 18px; }")
        bind(toggle, "accessibleName", title)
        self._sharing_context = self._sharing_press = None
        NewChatGuard(toggle, lambda: (self._sharing_target(), toggle.isChecked()))
        toggle.pressed.connect(self._begin_sharing)
        toggle.clicked.connect(self._set_sharing)
        self.sharing = self.row(title, toggle, symbol="desktop", divider=False)
        self.sharing.note.show()
        self.sharing.hide()
        bind(self.sharing, "toolTip", "共享时，屏幕上会显示停止按钮。请先关闭含有隐私信息的窗口。")
        self._mac_checks = None, None
        recheck = _button("", lambda: self._refresh_sharing(check=True))
        recheck.setObjectName("refreshSharingPermissions")
        bind(recheck, "text", "重新检查")
        self.mac_permissions = self.row("此 Mac 的系统权限", recheck, symbol="mac", divider=False)
        self.mac_permissions.note.show()
        self.mac_permissions.hide()
        settings = _button("", self._request_permission)
        settings.setObjectName("openSharingPermissions")
        bind(settings, "text", "打开系统权限设置")
        NewChatGuard(settings, lambda: (self.s.connection_epoch, self._permission))
        self.permissions = self.row("权限", settings, symbol="gear", divider=False)
        self.permissions.note.show()
        self.permissions.hide()
        self.resource_note = caption("已启用共享，已配对的 Windows 或 Mac 可以管理这里的文件、查看资源和发起电源操作。", secondary=True)
        self.resource_note.hide()
        self.content.addWidget(self.resource_note)
        self.content.addWidget(caption("剪贴板和文件索引需单独开启。", secondary=True))
        QApplication.instance().applicationStateChanged.connect(self._app_state)
        self.content.addWidget(rule())
        self.content.addSpacing(18)
        self.section("执行权限")
        for source in ("设备在线不代表能控制桌面。电脑需保持唤醒，远程连接和系统权限需在对应电脑上启用。",
                       "服务器上的 Codex 可在运行账户的权限内直接执行命令和修改文件。"
                       "指定其他电脑时，实际权限取决于该电脑的远程账户和系统授权。"):
            self.content.addWidget(caption(source, secondary=True))
            self.content.addSpacing(8)
        self.s.changed.connect(self.refresh_ui)
        self.s.profileRefreshChanged.connect(self.refresh_ui)
        self.refresh_ui()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_pending()
        self._refresh_sharing(check=True)

    def refresh(self):
        self._permission = None
        super().refresh()
        self.linux_viewer.refresh()
        self.s.refresh_hosts()

    def _app_state(self, state):
        if state == Qt.ApplicationActive and self.isVisible():
            # Let macOS finish transferring focus out of System Settings.
            QTimer.singleShot(150, self, lambda: self._refresh_sharing(check=True))

    def _sharing_target(self):
        remote = getattr(self.w, "remote", None)
        if not self._asking and getattr(remote, "sharing_supported", False):
            s = self.s
            return (remote, s.api, s.api.base, s.connection_epoch, s.data.get("device"),
                    s.data.get("initialProject"), s.data.get("desktopScope"),
                    remote.sharing_requested, remote.can_enable_sharing)

    def _begin_sharing(self):
        self._sharing_press = self._sharing_context

    def _set_sharing(self, enabled):
        pressed, self._sharing_press = self._sharing_press, None
        if (pressed is not None and pressed == self._sharing_target()
                and self.sharing.control.isVisible() and self.sharing.control.isEnabled()
                and enabled != self.w.remote.sharing_requested):
            self._save_failed = not self.w.remote.set_sharing_enabled(enabled)
            if getattr(self.w, "resource_hub", None):
                self.w.resource_hub.refresh()
        self._refresh_sharing(check=True)

    def _show_mac_checks(self):
        def status(value):
            if value is None:
                return tr("无法确认")
            return tr("已允许") if value else tr("未允许")

        recording, control = self._mac_checks
        text = (tr("屏幕录制 · {}", status(recording)) + "\n"
                + tr("辅助功能（键盘和鼠标） · {}", status(control)))
        if False in self._mac_checks:
            text += "\n" + tr("更新后若权限已开启却仍未生效，请在“隐私与安全性”中核对当前版本的 Jarvis，完全退出并重新打开应用，再点“重新检查”。")
        self.mac_permissions.note.setText(text)
        self.mac_permissions.control.setAccessibleDescription(text)

    def _refresh_sharing(self, *, check=False):
        if not self.isVisible():
            return
        remote = getattr(self.w, "remote", None)
        supported = getattr(remote, "sharing_supported", False)
        self._sharing_context = self._sharing_target()
        self.resource_note.setVisible(bool(supported and remote.sharing_requested and
                                           not remote.revocation_pending and self.s.data.get("resources")))
        legacy = (not supported and self.s.online and self.s.data.get("device") in ("windows", "mac")
                  and not self.s.data.get("desktopScope"))
        self._sharing_rule.setVisible(supported or legacy)
        self.sharing.setVisible(supported or legacy)
        self.sharing.control.setChecked(bool(supported and remote.sharing_requested))
        mac = sys.platform == "darwin"
        self.mac_permissions.setVisible(supported and mac)
        if not supported:
            self._permission = None
            self._save_failed = False
            self.permissions.hide()
            if legacy:
                note = reason("unavailable") + " " + tr("请先核对服务器版本")
                self.sharing.control.setEnabled(False)
                self.sharing.control.setAccessibleDescription(note)
                self.sharing.note.setStyleSheet("")
                self.sharing.note.setText(note)
            return
        self.sharing.control.setToolTip(tr("共享文件和设备资源"))
        self.sharing.control.setEnabled(remote.can_enable_sharing or remote.sharing_requested)
        if self._asking:
            return
        if check or self._permission is None:
            self._mac_checks = None, None
            try:
                host = platform()
                if mac:
                    checks = host.permission_status()
                    if isinstance(checks, tuple) and len(checks) == 2:
                        self._mac_checks = checks
                self._permission = host.availability(True)
                if self._permission == "locked" and mac:
                    self._permission = host.permission_guidance(True) or "locked"
            except (OSError, RuntimeError):
                self._permission = "unsupported"
        if mac:
            self._show_mac_checks()
        need = self._permission
        # Invalid main-display geometry also returns "screen" on macOS.
        display_unavailable = mac and need == "screen" and self._mac_checks[0] is True
        show_settings = mac and not display_unavailable and need in ("screen", "permission")
        self.permissions.setVisible(show_settings)
        if show_settings:
            guidance = (reason("mac_recording")
                        if need == "screen" else tr("请在 Mac 的“辅助功能”中允许 Jarvis 控制键盘和鼠标。"))
            self.permissions.note.setText(guidance)
            self.permissions.control.setAccessibleDescription(guidance)
        note = tr("默认共享主屏幕，对方可切换到其他屏幕。你可以随时停止共享。")
        if need == "permission" and sys.platform == "win32":
            note = tr("请以普通用户身份运行 Jarvis 才能共享屏幕。")
        elif need == "permission":
            note += "\n" + tr("仅查看")
        elif display_unavailable:
            note += "\n" + tr("主显示器暂时无法共享。请确认显示器已唤醒且可用，再点“重新检查”。")
        elif need and not show_settings:
            note += "\n" + reason(need)
        failed = self._save_failed or remote.revocation_pending
        if remote.revocation_pending and remote.revocation_recorded:
            note = tr("当前版本已暂停共享，重启后仍会保持关闭。旧授权尚未清除，请再次关闭共享，清理完成前请勿使用旧版。")
        elif remote.revocation_pending:
            note = tr("共享已暂停，但未能保存关闭设置。重启后共享可能恢复，请在退出前再次关闭共享。")
        elif failed:
            note = tr("未能保存，请核对后重试") + "\n" + note
        style = "color: " + color("error") + ";" if failed else ""
        if self.sharing.note.styleSheet() != style:
            self.sharing.note.setStyleSheet(style)
        self.sharing.note.setText(note)
        self.sharing.control.setAccessibleDescription(note + "\n" + self.sharing.toolTip())

    def _request_permission(self):
        if sys.platform != "darwin" or not self.permissions.isVisible() or self._asking:
            return
        need = self._permission
        self._refresh_sharing(check=True)
        if need not in ("screen", "permission") or need != self._permission or not self.permissions.isVisible():
            return
        # A native permission sheet can run a nested event loop.
        self._asking = True
        self.permissions.control.setEnabled(False)
        self.mac_permissions.control.setEnabled(False)
        try:
            platform().request_permission(need)
        except (OSError, RuntimeError):
            self._permission = "unsupported"
        finally:
            self._asking = False
            if isValid(self):
                self.permissions.control.setEnabled(True)
                self.mac_permissions.control.setEnabled(True)
                # A foreground System Settings pane intentionally reports a locked desktop.
                if QApplication.applicationState() == Qt.ApplicationActive:
                    self._refresh_sharing(check=self._permission == need)

    def refresh_pending(self):
        # Check disk on entry and after a switch, not on each live session update.
        saved = read_server()
        self._pending_server = saved if saved != self.s.api.base else ""
        self.pending_switch.setVisible(bool(self._pending_server))

    def _cancel_switch(self):
        current, pending = self.s.api.base, self._pending_server
        if (not pending or self.address.text() != current or self.s.authorization_lost
                or read_server() != pending):
            self.refresh_pending()
            return
        try:
            save_server(current)
        except (OSError, ValueError):
            QMessageBox.warning(self.dialog, tr("更改连接"), tr("未能保存连接，请检查本机配置目录"))
            return
        self.refresh_pending()

    def _copy(self):
        if self.address.text() != self.s.api.base:
            return self.refresh_ui()
        QApplication.clipboard().setText(self.address.text())
        self.copy.setIcon(icon("check", 18, "ok"))
        bind(self.copy, "toolTip", "已复制")
        bind(self.copy, "accessibleName", "已复制")
        self.restore.start(1600)

    def _reset_copy(self):
        self.restore.stop()
        self.copy.setIcon(icon("copy"))
        bind(self.copy, "toolTip", "复制")
        bind(self.copy, "accessibleName", "复制")

    def refresh_ui(self):
        if self.address.text() != self.s.api.base:
            self.address.setText(self.s.api.base)
            self._reset_copy()
        self.pairing.refresh_ui()
        self.linux_viewer.refresh_ui()
        self.hosts.refresh_ui()
        self._refresh_sharing()
        self.configure_button.setText(_login_state(self.s)[1])
        for key, row in self.devices.items():
            row.title.setText(device_name(self.s, key))
            healthy, status = device_status(self.s, key)
            row.note.setText(status)
            if key != "server":
                row.control.setPixmap(icon("dot", 18, "ok" if healthy else "error").pixmap(18))
                row.control.setAccessibleName(status)
            else:
                row.control.setAccessibleDescription(row.title.text() + " · " + status)


class Mobile(_Connections):
    def __init__(self, dialog):
        super().__init__(dialog)
        self.content.addWidget(caption("在手机上收发 Jarvis 消息，每个应用都有独立的对话。", secondary=True))
        self.content.addSpacing(16)
        self.entries = {}
        self.details = {}
        self._heartbeat = QTimer(self, singleShot=True)
        self._heartbeat.timeout.connect(self.refresh_ui)
        for key, source in (("dingtalk", "钉钉"), ("weixin", "微信 ClawBot")):
            button = _button("", lambda key=key: self._activate(key))
            button.setObjectName("channel_" + key)
            NewChatGuard(button, lambda key=key: self._target(key))
            row = self.row(source, button, symbol=key)
            row.note.setObjectName("status_" + key)
            row.note.show()
            self.entries[key] = row
            detail = self.details[key] = caption(secondary=True)
            detail.setObjectName("activity_" + key)
            detail.setContentsMargins(0 if self.isRightToLeft() else 46, 0, 46 if self.isRightToLeft() else 0, 17)
            self.content.addWidget(detail)
        self.content.addWidget(rule())
        self.s.changed.connect(self.refresh_ui)
        self.refresh_ui()

    def _target(self, key):
        kind = status_kind(self.s, key)
        # A paired phone may have no message yet. Never open an older thread.
        if kind == "online":
            for chat in self.s.data.get("chats", ()):
                if (chat.get("channel") == key and chat.get("channelCurrent") is True
                        and not chat.get("archived")):
                    return kind, self.s.connection_epoch, chat["id"], chat["project"]
        return kind, self.s.connection_epoch, None, None

    def _activate(self, key):
        target = self._target(key)
        _, _, cid, pid = target
        if not cid:
            _channel(self.w, key, self.dialog)
            return
        if self.dialog.close() and self._target(key) == target:
            self.w.sidebar.open_chat({"id": cid, "project": pid})

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_details()

    def _fit_details(self):
        # QScrollArea can reuse the label height for the previous width when
        # its scrollbar changes. Reserve every wrapped line in the new width.
        margins = self.content.contentsMargins()
        width = self.viewport().width() - margins.left() - margins.right()
        if width > 0:
            for detail in self.details.values():
                detail.setMinimumHeight(detail.heightForWidth(width) if detail.text() else 0)

    def refresh_ui(self):
        watch_expiry(self._heartbeat, self.s, *self.entries)
        for key, row in self.entries.items():
            kind, _, cid, _ = self._target(key)
            state = status_text(self.s, key)
            if kind == "online" and not cid:
                state += " · " + tr("本人私聊已绑定到 Jarvis。")
            if row.note.text() != state:
                row.note.setText(state)
            activity = status_detail(self.s, key)
            detail = self.details[key]
            if detail.text() != activity:
                detail.setText(activity)
            detail.setVisible(bool(activity))
            fg = color(dict(online="ok", offline="error", pending="permission").get(kind, "muted"))
            if row.note.property("tone") != fg:
                row.note.setProperty("tone", fg)
                row.note.setStyleSheet(f"font-size: 13px; color: {fg};")
            action = tr("打开") if cid else tr("添加") if kind == "idle" else tr("设置")
            glyph = "chat" if cid else "plus" if kind == "idle" else "gear"
            if kind == "pending":
                info = self.s.data["channels"][key]
                if info.get("state") == "connected" and info.get("paired") is False:
                    action = tr("继续绑定")
            button = row.control
            button.setVisible(kind != "online" or bool(cid))
            if button.text() != action:
                button.setText(action)
                button.setIcon(icon(glyph, 16))
            button.setAccessibleName(action + " " + row.title.text())
            button.setAccessibleDescription(state + "\n" + activity if activity else state)
        self._fit_details()
