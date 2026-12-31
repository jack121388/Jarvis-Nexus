"""Choose a deployment, a private pairing code or an existing connection."""
from __future__ import annotations

from pathlib import Path
import threading

from PySide6.QtCore import QObject, QRegularExpression, QSize, Qt, Signal, Slot
from PySide6.QtGui import QRegularExpressionValidator, QTextLayout, QTextOption
from PySide6.QtWidgets import (
    QBoxLayout, QButtonGroup, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget,
)

from ..i18n import bind, labeled, tr
from ..design import icon, tool
from ..services import credentials, provision
from ..services.transport import normalize_base
from .setting_controls import bind_choice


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
            # A translated word can exceed the entire viewport. Use Qt's line
            # breaks so even unspaced scripts and long words remain readable.
            layout = QTextLayout(text, self.font())
            option = QTextOption()
            option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
            layout.setTextOption(option)
            # QTextLine reports offsets in UTF-16 code units.
            encoded = text.encode("utf-16-le")
            lines = []
            layout.beginLayout()
            while (line := layout.createLine()).isValid():
                line.setLineWidth(available)
                start = 2 * line.textStart()
                lines.append(encoded[start:start + 2 * line.textLength()].decode("utf-16-le").strip())
            layout.endLayout()
            text = "\n".join(lines)
        if text != super().text():
            super().setText(text)


def button(text, action=None, primary=False):
    item = _Action()
    item.setText(text)
    item.setAutoDefault(False)
    item.setFocusPolicy(Qt.StrongFocus)
    item.setProperty("primary", primary)
    if action is not None:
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


class Connection(QWidget):
    """Inspect pairing codes locally. No network access until the user continues."""

    def __init__(self, dialog, base):
        super().__init__()
        self.dialog = dialog
        self.mode = "manual" if base else "deploy"
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(12)
        layout.addWidget(labeled(heading, "连接你的设备"))

        choices = ActionRow()
        choices.setSpacing(4)
        self.group = QButtonGroup(self)
        self.options = {}
        for mode, symbol, caption in (
            ("deploy", "server", "部署服务器"),
            ("pair", "devices", "配对这台电脑"),
            ("manual", "link", "手动输入地址"),
        ):
            item = labeled(button, caption)
            item.setCheckable(True)
            bind_choice(item, lambda key=mode: self._selected(key))
            item.setProperty("flat", True)
            item.setIcon(icon(symbol, 16))
            self.group.addButton(item)
            self.options[mode] = item
            choices.addWidget(item, 1)
        layout.addLayout(choices)

        self.hint = label()
        self.hint.setProperty("heading", True)
        layout.addWidget(self.hint)
        self.target = field("SSH 连接目标", "ubuntu@服务器地址 或 SSH 别名", 320)
        self.invite = field("一次性配对码", "粘贴一次性配对码", 1024)
        self.invite.setEchoMode(QLineEdit.EchoMode.Password)
        self.invite.setStyleSheet("QLineEdit { lineedit-password-mask-delay: 0; }")
        self.server = field("服务器地址", "https://example.com:8787", 320)
        if base:
            try:
                self.server.setText(normalize_base(base))
            except ValueError:
                pass  # Never echo an invalid saved endpoint or invitation.
        for edit in (self.target, self.server):
            # Reject complete invitation pastes before Qt displays them or adds them to undo history.
            edit.setValidator(QRegularExpressionValidator(QRegularExpression(r"[^#]*"), edit))
            edit.inputRejected.connect(self._address_rejected)
        self.inputs = {"deploy": self.target, "pair": self.invite, "manual": self.server}
        for item in self.inputs.values():
            item.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
            item.textChanged.connect(self._edited)
            item.returnPressed.connect(dialog._forward)
            layout.addWidget(item)

        self.files = QWidget()
        files = ActionRow(self.files)
        files.setContentsMargins(0, 0, 0, 0)
        path = QHBoxLayout()
        self.key_file = field("本机 SSH 私钥文件", "使用默认 SSH 密钥或 SSH 代理", 4096)
        self.key_file.setReadOnly(True)
        path.addWidget(self.key_file, 1)
        self.clear_file = tool("x", tr("改用默认密钥"), self.key_file.clear)
        self.clear_file.hide()
        self.key_file.textChanged.connect(lambda text: self.clear_file.setVisible(bool(text)))
        self.key_file.textChanged.connect(self._edited)
        path.addWidget(self.clear_file)
        files.addLayout(path, 1)
        files.addWidget(labeled(button, "选择私钥", self._choose_file))
        layout.addWidget(self.files)
        self.help = label(muted=True)
        layout.addWidget(self.help)
        self.ports = labeled(label, "请使用固定公网 IPv4 地址，放行 TCP 8787、TCP 和 UDP 3478、UDP 49160–49259。", muted=True)
        layout.addWidget(self.ports)
        layout.addStretch()

    def pause(self):
        self.invite.setText("")  # Also discard its undo history.
        self.dialog.progress.busy(False)

    def begin(self):
        self.show_mode(self.mode)

    def _choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, tr("选择本机 SSH 私钥"), str(Path.home() / ".ssh"))
        if path:
            self.key_file.setText(path)

    def _edited(self):
        if self.dialog.step == 0 and self.isEnabled():
            self.dialog._message()
            self._updated()

    def _address_rejected(self):
        self.dialog._localized_message("请在“配对这台电脑”中粘贴一次性配对码。", True)

    def _selected(self, mode):
        if mode == self.mode:
            return
        # A stale accessible action must not reopen the form during a
        # connection check or change modes under a consent prompt.
        if not self.isVisible() or not self.isEnabled() or self.dialog.step != 0:
            self.options[self.mode].setChecked(True)
            return
        self.show_mode(mode)

    def show_mode(self, mode, *, translate=False):
        if not translate:
            if mode != self.mode:
                self.pause()
            self.mode = mode
            self.setEnabled(True)
            self.dialog._message()
        self.options[mode].setChecked(True)
        for key, item in self.inputs.items():
            item.setVisible(key == mode)
        self.files.setVisible(mode == "deploy")
        self.ports.setVisible(mode == "deploy")
        self.hint.setBuddy(self.inputs[mode])
        hint, help_text = {
            "deploy": ("服务器 SSH 地址", "使用 Ubuntu 22.04 或更高版本的普通用户，需密钥登录和免密 sudo。"),
            "pair": ("一次性配对码", "在已连接电脑的设置中打开「设备与权限」，生成并复制一次性配对码。"),
            "manual": ("服务器地址", "仅限这台电脑已配对的服务器。首次连接请使用配对码。"),
        }[mode]
        bind(self.hint, "text", hint)
        bind(self.help, "text", help_text)
        self._updated()
        if not translate:
            self.dialog.focus_action(self.inputs[mode])

    def _updated(self):
        self.dialog.next_button.setText(tr("检查连接") if self.mode == "manual" else tr("下一步"))
        self.dialog.next_button.setEnabled(self.isEnabled() and bool(self.inputs[self.mode].text().strip()))

    def _address_error(self):
        if self.mode == "deploy":
            return provision.target_error(self.target.text().strip())
        try:
            normalize_base(self.server.text())
        except ValueError:
            return tr("请填写有效的 Jarvis 服务器地址。")
        return ""

    def forward(self):
        if self.mode == "pair":
            code = self.invite.text().strip()
            try:
                base, _, _ = credentials.parse_invite(code)
            except ValueError:
                self.invite.setText("")
                self.dialog._localized_message("配对码格式无效，请重新复制完整的配对码。", True)
                self.dialog.focus_action(self.invite)
                return
            self.dialog.confirm_pairing(base, code)
            return
        if self._address_error():
            self.dialog._localized_message(self._address_error, True)
            self.dialog.focus_action(self.inputs[self.mode])
            return
        if self.mode == "manual":
            self.dialog._connect()
        else:
            try:
                role = credentials.role()
            except ValueError:
                self.dialog._localized_message("无法确认当前设备，请重新连接后再试", True)
                return
            self.dialog.confirm_deployment(self.target.text().strip(), role, self.key_file.text())
