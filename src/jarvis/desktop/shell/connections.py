"""Live account, private network and mobile chat pages in Settings."""

from datetime import datetime

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QMessageBox, QSizePolicy, QVBoxLayout

from ..design import color, icon, tool
from ..i18n import bind, tr
from ..services.channels import status_kind, status_text
from ..services.connection import read_server, save_server
from ..services.session import quota_duration
from .actions import NewChatGuard, _button, _change_connection, _channel, _login_state, _meter
from .devices import device_name, device_status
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
        self.content.addWidget(rule())
        self.content.addSpacing(18)
        self.section("执行权限")
        for source in ("私网在线不代表能控制桌面。电脑需保持唤醒，远程连接和系统权限需在对应电脑上启用。",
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
        for key, source in (("dingtalk", "钉钉"), ("weixin", "微信 ClawBot")):
            button = _button("", lambda key=key: self._activate(key))
            button.setObjectName("channel_" + key)
            NewChatGuard(button, lambda key=key: self._target(key))
            row = self.row(source, button, symbol=key)
            row.note.setObjectName("status_" + key)
            row.note.show()
            self.entries[key] = row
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

    def refresh_ui(self):
        for key, row in self.entries.items():
            kind, _, cid, _ = self._target(key)
            state = status_text(self.s, key)
            if kind == "online" and not cid:
                state += " · " + tr("本人私聊已绑定到 Jarvis。")
            if row.note.text() != state:
                row.note.setText(state)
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
            button.setAccessibleDescription(state)
