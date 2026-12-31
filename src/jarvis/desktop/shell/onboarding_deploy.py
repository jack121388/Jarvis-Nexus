"""Consent, SSH identity confirmation and deployment progress."""
from __future__ import annotations

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QTextOption
from PySide6.QtWidgets import QApplication, QCheckBox, QHBoxLayout, QSizePolicy, QTextEdit, QVBoxLayout, QWidget

from ..i18n import bind, labeled, tr
from ..design import color, icon
from ..services import credentials, provision
from .onboarding_network import ActionRow, Job, button, heading, label

_CHECK_HOST = "ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub"
_PAIR_FAILURE = {
    "invalid": "配对码格式无效，请重新复制完整的配对码。",
    "cancelled": "本次授权已取消。",
    "identity": "服务器身份已改变，请重新连接。",
    "rejected": "服务器未接受配对码。请在已连接的电脑上重新生成。",
    "network": "无法连接 Jarvis，请检查网络和设备连接",
    "storage": "未能保存连接设置，请检查本机配置目录的写入权限。",
    "protocol": "请先升级 Jarvis 服务器后重试。",
}


class _Consent(QCheckBox):
    """Wrap the complete permission text beside a native, keyboard-operable checkbox."""

    def __init__(self, text):
        super().__init__()
        self.refresh_theme()
        row = QHBoxLayout(self)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        row.setContentsMargins(0, 2, 0, 2)
        row.addSpacing(26)
        self.caption = label()
        self.caption.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        row.addWidget(self.caption, 1)
        self.setText(text)

    def refresh_theme(self):
        self.setStyleSheet(
            "QCheckBox::indicator { width: 16px; height: 16px }"
            "QCheckBox::indicator:unchecked { border: 1px solid " + color("muted") +
            "; border-radius: 4px } QCheckBox::indicator:unchecked:focus { border-color: " +
            color("accent") + " }")

    def setText(self, text):
        self.caption.setText(text)
        self.setAccessibleName(text)

    def text(self):
        return self.caption.text()

    def sizeHint(self):
        return self.layout().sizeHint()

    def minimumSizeHint(self):
        return self.layout().minimumSize()

    def hitButton(self, pos):
        return self.rect().contains(pos)


class SelectableValue(QTextEdit):
    """Wrap long identifiers without inserting characters into copied text."""

    def __init__(self, name):
        super().__init__()
        self.setReadOnly(True)
        bind(self, 'accessibleName', name)
        self.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        self.setTabChangesFocus(True)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAnywhere)
        self.refresh_theme()
        self.document().setDocumentMargin(0)
        self.setFixedHeight(32)
        self.document().documentLayout().documentSizeChanged.connect(self._fit)

    def refresh_theme(self):
        self.setStyleSheet(
            "QTextEdit { border: none; padding: 5px 10px; border-radius: 8px; background: "
            + color("soft") + " }")

    def text(self):
        return self.toPlainText()

    def _fit(self, size):
        self.setFixedHeight(min(120, int(size.height()) + 12))


class Permissions(QWidget):
    def __init__(self, dialog):
        super().__init__()
        self.dialog = dialog
        self.job = Job(self)
        self._target = None
        self._fingerprint = self._pair_base = self._code = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(12)
        self.title = heading(tr("确认设备权限"))
        self.device = SelectableValue("服务器连接目标")
        self.details = label()
        self.note = label(muted=True)
        self.desktop_note = label(muted=True)
        bind(self.desktop_note, "text", "同一服务器上已配对的电脑可查看和切换本机的各个屏幕，并控制键盘和鼠标。可在“设备与权限”中关闭。")
        self.permission = _Consent(tr("我信任这台服务器，同意使用上述权限"))
        self.permission.toggled.connect(self._updated)
        self.copy_button = labeled(button, "复制核对命令", self._copy_command)
        self.copy_button.setIcon(icon("copy", 16))
        self.copy_button.hide()
        self.fingerprint = SelectableValue("核对服务器指纹")
        self.trust = _Consent(tr("已核对服务器指纹，确认一致"))
        self.trust.toggled.connect(self._updated)
        self.fingerprint.hide()
        self.trust.hide()
        for item in (self.title, self.device, self.details, self.note, self.desktop_note, self.permission):
            layout.addWidget(item)
        copy_row = ActionRow()
        copy_row.addWidget(self.copy_button)
        copy_row.addStretch()
        layout.addLayout(copy_row)
        layout.addWidget(self.fingerprint)
        layout.addWidget(self.trust)
        self.details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addStretch()

    def reset(self):
        self.job.stop()
        self._target = None
        self._fingerprint = self._pair_base = self._code = ""
        self.fingerprint.clear()
        self.copy_button.hide()
        self.permission.setChecked(False)
        self.trust.setChecked(False)

    def show_consent(self, name, target=None, *, code=""):
        self.reset()
        self._target = target
        self._pair_base = name if code else ""
        self._code = code
        self.title.setText(tr("确认部署与权限") if target else tr("确认设备权限"))
        self.device.setPlainText(name)
        self.details.setText(
            tr("Jarvis 会安装依赖和 Codex，登记这台电脑并启动服务器后台服务。退出 SSH 后服务仍会运行。") if target else
            tr("这台电脑将接入服务器。已登记的设备共享对话和项目文件。"))
        bind(self.note, "text", "Codex 可使用执行账户的全部权限运行命令、修改或删除文件。"
             "配置系统 SSH 后，服务器也可以管理这台电脑上的文件。")
        self.permission.setText(tr("同意部署，并信任这台服务器使用上述权限") if target else tr("我信任这台服务器，同意使用上述权限"))
        bind(self.trust, 'text', "已核对服务器指纹，确认一致")
        self._controls()
        self._updated()
        self._focus_consent(self.permission)

    def _focus_consent(self, check):
        check.setFocus()
        QTimer.singleShot(0, self, self._check_focus)

    def _check_focus(self):
        # On short displays start at the server identity. Tab then reveals the
        # consent box, without leaving an off-screen approval focused on Space.
        check = self.trust if self._fingerprint else self.permission
        if check.hasFocus() and not check.visibleRegion().contains(check.rect().bottomLeft()):
            self.dialog.focus_action(self.device)

    def _controls(self, busy=False):
        self.dialog.progress.busy(busy)
        self.permission.setVisible(not self._fingerprint and not busy)
        self.desktop_note.setVisible(bool(self._target or self._pair_base or self.dialog.desktop_scope)
                                     and not self._fingerprint and not busy)
        self.trust.setVisible(bool(self._fingerprint) and not busy)
        self.fingerprint.setVisible(bool(self._fingerprint) and not busy)
        self.copy_button.setVisible(bool(self._fingerprint) and not busy)
        stop = tr("停止配对") if self._pair_base else tr("停止部署")
        self.dialog.back_button.setText(stop if busy else tr("上一步"))
        self.dialog.next_button.setVisible(not busy)

    def _updated(self):
        if self.dialog.step != 1:
            return
        allowed = self.permission.isChecked() and (not self._fingerprint or self.trust.isChecked())
        self.dialog.next_button.setEnabled(allowed and not self.job.running)
        action = tr("开始部署") if self._target else tr("确认配对") if self._pair_base else tr("继续")
        self.dialog.next_button.setText(tr("确认并继续") if self._fingerprint else action)

    def forward(self):
        if self.job.running or not self.permission.isChecked():
            return
        if self._pair_base:
            self._pair()
            return
        if not self._target:
            self.dialog.approved()
            return
        if self._fingerprint and not self.trust.isChecked():
            return
        target, local, key_file = self._target
        trusted = self._fingerprint
        self.dialog._message()
        bind(self.title, 'text', "正在配置服务器")
        bind(self.details, 'text', "正在建立 SSH 连接…")
        self.note.clear()
        self._controls(busy=True)

        def run(emit, cancel):
            return provision.provision(target, local, emit, cancel, trusted=trusted, key_file=key_file)

        self.job.run(run, self._result, self._progress)

    def _copy_command(self):
        QApplication.clipboard().setText(_CHECK_HOST)
        self.copy_button.setIcon(icon("check", 16, "ok"))
        bind(self.copy_button, 'text', "已复制核对命令")

    @property
    def pairing(self):
        return bool(self._pair_base)

    def _pair(self):
        # The only copy retained during confirmation moves into this one job.
        # A failed, cancelled or stale job never retries a one-use invitation.
        if not self._code:
            return
        code, self._code = self._code, ""
        self.dialog._message()
        bind(self.title, "text", "正在连接此设备…")
        bind(self.details, "text", "正在检查连接和设备登记…")
        self.note.clear()
        self._controls(busy=True)

        def run(emit, cancel):
            try:
                return provision.Event("ready", base=credentials.pair(code, cancel))
            except credentials.PairError as error:
                return provision.Event("error", _PAIR_FAILURE.get(error.code, _PAIR_FAILURE["rejected"]))

        self.job.run(run, self._result)

    def _progress(self, event):
        self.details.setText(event.message)

    def _result(self, event):
        if self._pair_base and (not event or event.state != "ready" or event.base != self._pair_base):
            message = event.message if event and event.state == "error" else _PAIR_FAILURE["rejected"]
            self.dialog.connection_error(message, pair=True)
            return
        if event and event.state == "ready" and event.base and self.permission.isChecked():
            bind(self.details, "text", "正在检查连接和设备登记…")
            self.note.clear()
            bind(self.dialog.back_button, 'text', "上一步")
            self.dialog._connect(deployed=event.base)
            return
        if event and event.state == "trust" and event.fingerprint:
            self._fingerprint = event.fingerprint
            bind(self.title, 'text', "核对服务器指纹")
            bind(self.details, 'text', "在服务器控制台运行下方命令。只有 SHA256 指纹完全一致时才能继续。")
            self.note.setText(_CHECK_HOST)
            self.copy_button.setIcon(icon("copy", 16))
            bind(self.copy_button, 'text', "复制核对命令")
            self.fingerprint.setPlainText(self._fingerprint)
            self.trust.setChecked(False)
            self._controls()
            self._updated()
            self._focus_consent(self.trust)
            return
        self.dialog.connection_error(event.message if event else tr("部署没有完成，请核对连接与权限后重试。"))
