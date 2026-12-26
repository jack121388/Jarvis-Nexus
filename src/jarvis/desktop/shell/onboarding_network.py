"""First-run network access, server selection and background work."""
from __future__ import annotations

from functools import partial
from pathlib import Path
import sys
import threading
import time

from PySide6.QtCore import QEvent, QObject, QSize, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QBoxLayout, QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget,
)

from ..i18n import bind, labeled, tr
from ..design import color, icon, tool
from ..services import provision, tailscale
from ..services.transport import normalize_base


def label(text="", muted=False):
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    item.setWordWrap(True)
    policy = item.sizePolicy()
    policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
    item.setSizePolicy(policy)
    item.setProperty("muted", muted)
    return item


class ActionRow(QHBoxLayout):
    """Stack actions only when their translated captions no longer fit."""

    def minimumSize(self):
        # Let the parent shrink far enough to trigger a change of direction.
        size = super().minimumSize()
        return QSize(0, size.height())

    def setGeometry(self, rect):
        items = [self.itemAt(i) for i in range(self.count())]
        for item in items:
            widget = item.widget()
            if isinstance(widget, _Action) and not item.isEmpty():
                widget.wrap(rect.width())
        widths = [item.sizeHint().width() for item in items if not item.isEmpty()]
        required = sum(widths) + self.spacing() * (len(widths) - 1)
        direction = (QBoxLayout.Direction.TopToBottom if required > rect.width()
                     else QBoxLayout.Direction.LeftToRight)
        if self.direction() != direction:
            self.setDirection(direction)
        super().setGeometry(rect)


class _Action(QPushButton):
    """Keep the original caption available to live language switching."""

    def setText(self, text):
        self._caption = text
        super().setText(text)

    def text(self):
        return self._caption

    def wrap(self, width):
        available = width - 28 - (0 if self.icon().isNull() else self.iconSize().width() + 5)
        metrics = self.fontMetrics()
        text = self._caption
        if available > 0 and metrics.horizontalAdvance(text) > available:
            lines = []
            for word in text.split():
                if lines and metrics.horizontalAdvance(lines[-1] + " " + word) <= available:
                    lines[-1] += " " + word
                else:
                    lines.append(word)
            text = "\n".join(lines)
        if text != super().text():
            super().setText(text)


def button(text, action, primary=False):
    item = _Action()
    item.setText(text)
    item.setAutoDefault(False)
    item.setProperty("primary", primary)
    item.clicked.connect(action)
    item.setMinimumHeight(36)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    return item


def heading(text):
    item = label(text)
    item.setStyleSheet("font-size: 22px; font-weight: 600")
    return item


def field(name, placeholder, length):
    item = QLineEdit()
    bind(item, "accessibleName", name)
    bind(item, "placeholderText", placeholder)
    item.setMaxLength(length)
    item.setMinimumHeight(38)
    return item


class Job(QObject):
    """Only deliver results on the GUI thread while the originating page owns this job."""

    _event = Signal(object, bool, object)

    def __init__(self, parent):
        super().__init__(parent)
        self._cancel = None
        self._event.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    @property
    def running(self):
        return self._cancel is not None

    def stop(self):
        if self._cancel is not None:
            self._cancel.set()
            self._cancel = self._done = self._progress = None

    def run(self, task, done, progress=None, *, daemon=False):
        self.stop()
        cancel = self._cancel = threading.Event()
        self._done, self._progress = done, progress

        def send(value, final=False):
            if not cancel.is_set():
                try:
                    self._event.emit(cancel, final, value)
                except RuntimeError:
                    cancel.set()

        def work():
            try:
                result = task(send, cancel)
            except Exception:
                # Never include subprocess arguments, credentials or output in errors.
                result = None
            send(result, True)

        try:
            threading.Thread(target=work, name="Jarvis setup", daemon=daemon).start()
        except RuntimeError:
            send(None, True)

    @Slot(object, bool, object)
    def _deliver(self, ticket, final, value):
        if ticket is not self._cancel:
            return
        callback = self._done if final else self._progress
        if final:
            self.stop()
        if callback:
            callback(value)


class _ServerPicker(QComboBox):
    def wheelEvent(self, event):
        # Scrolling the setup page must not silently change the deployment target.
        event.ignore()

    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as painter:
            x = 10 if self.isRightToLeft() else self.width() - 26
            icon("down", 16, "muted").paint(painter, x, (self.height() - 16) // 2, 16, 16)


class Connection(QWidget):
    """Read the local Tailscale inventory. Never probe peers other than the chosen server."""

    def __init__(self, dialog, base):
        super().__init__()
        self.dialog = dialog
        self.network = None
        self.job = Job(self)
        self.poll = QTimer(self, singleShot=True)
        self.poll.timeout.connect(self.inspect)
        self._until = 0
        self._open_login = False
        self._enroll_ip = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(12)
        self.title = labeled(heading, "连接你的设备")
        layout.addWidget(self.title)

        self.summary = QWidget()
        self.summary.setObjectName("networkSummary")
        self.summary.setStyleSheet(
            "QWidget#networkSummary { background: " + color("side") + "; border: 1px solid "
            + color("line") + "; border-radius: 12px }")
        row = QHBoxLayout(self.summary)
        row.setContentsMargins(14, 11, 12, 11)
        row.setSpacing(12)
        self.symbol = QLabel()
        row.addWidget(self.symbol)
        info = QVBoxLayout()
        info.setSpacing(3)
        self.name = label()
        self.name.setProperty("heading", True)
        self.description = label(muted=True)
        self.description.installEventFilter(self)
        info.addWidget(self.name)
        info.addWidget(self.description)
        row.addLayout(info, 1)
        self.refresh = tool("refresh", tr("重新检测本机网络"), self.inspect)
        row.addWidget(self.refresh)
        layout.addWidget(self.summary)

        self.hint = label(muted=True)
        layout.addWidget(self.hint)
        self.peers = _ServerPicker()
        bind(self.peers, 'accessibleName', "在线的 Linux 设备")
        self.peers.setMinimumHeight(38)
        self.peers.setStyleSheet(
            "QComboBox { padding: 5px 10px; border: 1px solid " + color("border") +
            "; border-radius: 8px; background: " + color("bg") + " }"
            "QComboBox:focus { border-color: " + color("focus") + " }"
            "QComboBox::drop-down { width: 32px; border: none }"
            "QComboBox::down-arrow { width: 0px; height: 0px }")
        self.peers.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.peers.currentIndexChanged.connect(self._updated)
        self.peers.currentIndexChanged.connect(self._clear_registration)
        layout.addWidget(self.peers)

        self.server = field("服务器地址", "Tailscale IP:端口", 128)
        self.server.setText(base)
        self.server.textChanged.connect(self._clear_registration)
        self.key = field("一次性 Tailscale 密钥", "tskey-auth-…", 512)
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.target = field("SSH 连接目标", "ubuntu@服务器地址 或 SSH 别名", 320)
        self.target.textEdited.connect(self._clear_registration)
        for item in (self.server, self.key, self.target):
            item.textChanged.connect(self._updated)
            item.returnPressed.connect(dialog._forward)
            layout.addWidget(item)

        files = ActionRow()
        path = QHBoxLayout()
        self.key_file = field("本机 SSH 私钥文件", "使用默认 SSH 密钥或 SSH 代理", 4096)
        self.key_file.setReadOnly(True)
        path.addWidget(self.key_file, 1)
        files.addLayout(path, 1)
        self.pick_file = labeled(button, "选择私钥", self._choose_file)
        files.addWidget(self.pick_file)
        self.clear_file = tool("x", tr("改用默认密钥"), self.key_file.clear)
        self.key_file.textChanged.connect(lambda text: self.clear_file.setVisible(bool(text)))
        path.addWidget(self.clear_file)
        layout.addLayout(files)

        self.help = label(muted=True)
        layout.addWidget(self.help)
        layout.addStretch()
        row = ActionRow()
        self.key_button = labeled(button, "使用一次性密钥", self._key_mode)
        self.website = labeled(button, "官方下载", self._website)
        self.website.setIcon(icon("newTab", 16))
        self.deploy_button = labeled(button, "自动部署或登记", self._deploy)
        self.manual_button = labeled(button, "手动输入地址", self._manual)
        for item in (self.website, self.key_button, self.deploy_button, self.manual_button):
            item.setProperty("flat", True)
            row.addWidget(item)
        row.addStretch()
        layout.addLayout(row)
        self.mode = "manual" if base else "network"

    def eventFilter(self, widget, event):
        if widget is self.description and event.type() == QEvent.Type.Resize:
            self._local_name()
        return super().eventFilter(widget, event)

    def _local_name(self):
        if self.network and self.network.local:
            local = self.network.local
            metrics = self.description.fontMetrics()
            suffix = f"    ·    {local.ip}"
            width = max(30, self.description.width() - metrics.horizontalAdvance(suffix) - 4)
            name = metrics.elidedText(local.name, Qt.TextElideMode.ElideMiddle, width)
            self.description.setText(name + suffix)
            self.description.setToolTip(local.name if name != local.name else "")

    def pause(self):
        self.job.stop()
        self.poll.stop()
        self.dialog.progress.busy(False)
        self._open_login = False
        self._until = 0
        self.key.setText("")

    def begin(self):
        if self.mode == "network":
            self.inspect()
        else:
            self.show_mode(self.mode)

    def _manual(self):
        if self.mode == "manual":
            self._enroll_ip = ""
            self.inspect()
        else:
            self.show_mode("manual")

    def _key_mode(self):
        self.show_mode("network" if self.mode == "key" else "key")

    def _choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, tr("选择本机 SSH 私钥"), str(Path.home() / ".ssh"))
        if path:
            self.key_file.setText(path)

    def _deploy(self):
        if self.mode == "deploy":
            self.show_mode("choose")
            return
        host = self.peers.currentData() if self.mode == "choose" else self._enroll_ip
        if not self.network or self.network.state != "ready":
            self.inspect()
            return
        if host:
            self.target.setText("ubuntu@" + host)
        self._enroll_ip = ""
        self.show_mode("deploy")

    def _clear_registration(self):
        if self.mode in ("manual", "choose"):
            self._enroll_ip = ""
            bind(self.deploy_button, 'text', "自动部署或登记")
            self.deploy_button.setVisible(self.mode == "choose")
        if self.mode in ("manual", "choose", "deploy") and self.dialog.status.text():
            self.dialog._message()

    def registration(self, ip):
        if ip and ":" in ip:
            ip = f"[{ip}]"
        self._enroll_ip = ip if self.mode == "manual" else ""
        if self.mode in ("manual", "choose"):
            self.deploy_button.setVisible(bool(ip))
            bind(self.deploy_button, 'text', "登记这台电脑")
            if ip:
                self.dialog.focus_action(self.deploy_button)

    def _website(self):
        url = tailscale.KEYS_URL if self.mode == "key" else tailscale.download_page()
        if self.dialog.browse(url) and self.mode != "key":
            self._watch()

    def _watch(self):
        # Waiting is finite. No login, installer or authorization action is replayed.
        self._until = time.monotonic() + 300
        self.poll.start(2200)

    def inspect(self):
        if not self.job.running:
            self._run(tailscale.inspect_network, "正在检测 Tailscale…")

    def _run(self, operation, text):
        self.poll.stop()

        def work(emit, cancel):
            if cancel.is_set():
                return None
            if operation == tailscale.inspect_network:
                return operation()
            return operation(cancel=cancel)

        self.job.run(work, self._received, daemon=operation != tailscale.install_network)
        if self.mode != "network" or not self.network:
            self.show_mode("network")
        self.refresh.setEnabled(False)
        self.key_button.setEnabled(False)
        self.dialog.next_button.setEnabled(False)
        self.dialog.progress.busy(True)
        if operation != tailscale.inspect_network or not self.network:
            self.dialog._localized_message(text)

    def _received(self, info):
        self.dialog.progress.busy(False)
        self.refresh.setEnabled(True)
        self.key_button.setEnabled(True)
        if info is None:
            self.network = None
            self.show_mode("network")
            self.dialog._localized_message("未能读取本机网络，请重新检测。", True)
            return
        if info.state == "ready" and info.local:
            self.network = info
            current = self.peers.currentData()
            self.peers.clear()
            for peer in info.peers:
                if peer.os == "linux":
                    name = f"{peer.ip}    ·    {peer.name}"
                    self.peers.addItem(name, peer.ip)
                    self.peers.setItemData(self.peers.count() - 1, name, Qt.ItemDataRole.ToolTipRole)
            index = self.peers.findData(current)
            if index >= 0 or self.peers.count() > 1:
                self.peers.setCurrentIndex(index)
            bind(self.peers, 'placeholderText', "请选择一台在线服务器")
            if self._enroll_ip:
                self.target.setText("ubuntu@" + self._enroll_ip)
                self._enroll_ip = ""
                self.show_mode("deploy")
            else:
                self.show_mode("choose" if self.peers.count() else "deploy")
            return
        # Retain only the state and instructions, never an authorization link.
        self.network = tailscale.Network(info.state, info.message)
        if info.state in ("starting", "approval") and not self._until:
            self._watch()
        self.show_mode("network")
        if self._open_login and info.state == "login" and tailscale.validate_login_url(info.auth_url):
            self._open_login = False
            if not self.dialog.browse(info.auth_url):
                self._until = 0
                bind(self.hint, 'text', "也可以在 Tailscale 中直接登录，再回来重新检测。")
        if self._until > time.monotonic():
            self.poll.start(2200)
        else:
            self._open_login = False

    def show_mode(self, mode, *, translate=False):
        if not translate:
            if mode != "network":
                self.pause()
            elif self.mode == "key":
                self.key.setText("")
            self.mode = mode
            self.setEnabled(True)
            self.dialog._message()
            self.deploy_button.setVisible(mode == "choose" or (mode == "deploy" and self.peers.count() > 0))
            bind(self.deploy_button, 'text', "选择已有服务器" if mode == "deploy" else "自动部署或登记")
        state = self.network.state if self.network else ""
        local = self.network.local if self.network else None
        self.title.setText({"network": tr("连接你的设备"), "key": tr("使用一次性密钥"),
                            "choose": tr("选择 Jarvis 服务器"), "deploy": tr("自动部署或登记"),
                            "manual": tr("连接已有服务器")}[mode])
        self.summary.setVisible(mode != "manual")
        # The machine name is already elided for the available width. Letting
        # it wrap on resize can repeatedly add and remove the page scrollbar.
        self.description.setWordWrap(local is None)
        if local:
            self.symbol.setPixmap(icon("check", 22, "ok").pixmap(22, 22))
            bind(self.name, 'text', "已连接 Tailscale")
            self._local_name()
        else:
            self.description.setToolTip("")
            self.symbol.setPixmap(icon("devices", 22, "accent").pixmap(22, 22))
            bind(self.name, 'text', "Tailscale 私人网络")
            self.description.setText(tr(self.network.message if self.network else "正在检测本机网络…"))
        self.refresh.setVisible(mode != "key")
        self.peers.setVisible(mode == "choose")
        self.server.setVisible(mode == "manual")
        self.key.setVisible(mode == "key")
        self.key_button.setVisible(mode == "key" or (mode == "network" and state == "login"))
        self.key_button.setText(tr("改用网页登录") if mode == "key" else tr("使用一次性密钥"))
        self.website.setVisible(mode == "key" or (mode == "network" and state == "missing"))
        self.website.setText(tr("创建密钥") if mode == "key" else tr("官方下载"))
        self.manual_button.setText(tr("自动配置") if mode == "manual" else tr("手动输入地址"))
        self.manual_button.setVisible(mode != "key")
        for item in (self.target, self.key_file, self.pick_file):
            item.setVisible(mode == "deploy")
        self.clear_file.setVisible(mode == "deploy" and bool(self.key_file.text()))
        hint, help_text = {
            "network": (tr("请在这台电脑和服务器上使用同一个 Tailscale 账号。"), ""),
            "key": (tr("粘贴为本机创建的一次性密钥"), tr("提交后立即清空。请勿输入账号密码。")),
            "choose": (tr("同一私网内的 Linux 设备"), tr("默认连接端口 8787。使用其他端口时，请手动输入地址。")),
            "deploy": (tr("服务器 SSH 地址"), tr("使用 Ubuntu 22.04 或更高版本的普通用户，需密钥登录和免密 sudo。")),
            "manual": (tr("服务器私网地址"), tr("仅在完成授权后将地址保存在这台电脑上。")),
        }[mode]
        if mode == "network":
            if state == "missing" and sys.platform == "darwin":
                hint = tr("下载后打开安装包，按系统提示允许网络扩展。")
            elif state == "missing":
                hint = tr("安装时请批准系统提示。也可以从官网下载后重新检测。")
            elif state == "approval":
                hint = tr("批准后返回此窗口，Jarvis 会自动检测连接。")
            elif state == "login" and self._until > time.monotonic():
                hint = tr("在 Chrome 中允许这台电脑加入后，请回到此窗口。Jarvis 会自动检测连接。")
            elif self._until > time.monotonic():
                help_text = tr("完成后会自动检测，无需重复操作。")
        self.hint.setText(hint)
        self.help.setText(help_text)
        self.help.setVisible(bool(help_text))
        self._updated()
        if not translate:
            field = {"key": self.key, "manual": self.server, "deploy": self.target, "choose": self.peers}.get(mode)
            if field is not None:
                self.dialog.focus_action(field)

    def _updated(self):
        if not hasattr(self, "mode") or self.dialog.step != 0:
            return
        state = self.network.state if self.network else ""
        action = {
            "missing": tr("下载安装包") if sys.platform == "darwin" else tr("安装 Tailscale"),
            "unavailable": tr("打开 Tailscale") if sys.platform == "darwin" else tr("重新检测"),
            "login": tr("登录 Tailscale"), "stopped": tr("连接 Tailscale"), "approval": tr("打开设备管理"),
        }.get(state, tr("重新检测"))
        text, enabled = {
            "network": (action, True), "choose": (tr("检查连接"), self.peers.currentData()),
            "key": (tr("连接此设备"), self.key.text().strip()),
            "manual": (tr("检查连接"), self.server.text().strip()),
            "deploy": (tr("下一步"), self.target.text().strip()),
        }[self.mode]
        self.dialog.next_button.setText(text)
        self.dialog.next_button.setEnabled(bool(enabled) and not self.job.running and self.isEnabled())

    def _address_error(self):
        if self.mode == "deploy":
            return provision.target_error(self.target.text().strip())
        try:
            normalize_base(self.server.text())
        except ValueError as exc:
            return str(exc)
        return ""

    def forward(self):
        if self.mode in ("manual", "deploy") and self._address_error():
            self.dialog._localized_message(self._address_error, True)
            self.dialog.focus_action(self.server if self.mode == "manual" else self.target)
            return
        if self.mode == "manual":
            self.dialog._connect()
        elif self.mode == "choose":
            self.server.setText(f"{self.peers.currentData()}:8787")
            self.dialog._connect()
        elif self.mode == "deploy":
            self.dialog.confirm_deployment(self.target.text().strip(), self.network.local, self.key_file.text())
        elif self.mode == "key":
            key = self.key.text().strip()
            self.key.setText("")
            self._open_login = False
            self._run(partial(tailscale.connect_network, key), "正在连接此设备…")
        else:
            state = self.network.state if self.network else ""
            self._open_login = False
            if state == "missing":
                if sys.platform == "win32":
                    self._run(tailscale.install_network, "请在系统窗口中确认安装 Tailscale。")
                elif self.dialog.browse(tailscale.install_url()):
                    self._watch()
            elif state == "approval":
                if self.dialog.browse(tailscale.APPROVAL_URL):
                    self._watch()
            elif state in ("login", "stopped") or (state == "unavailable" and sys.platform == "darwin"):
                self._open_login = True
                self._watch()
                self._run(tailscale.connect_network, "正在连接 Tailscale…")
            else:
                self.inspect()
