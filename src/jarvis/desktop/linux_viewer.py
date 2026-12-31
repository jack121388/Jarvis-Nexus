"""Standalone Linux entry point for Jarvis Remote."""
from __future__ import annotations

from contextlib import suppress
import os
import sys
import tempfile
import threading

from PySide6.QtCore import QEvent, QSettings, QSize, QStandardPaths, Qt, QTimer, Signal, Slot
from PySide6.QtGui import (
    QAccessible, QAccessibleAnnouncementEvent, QKeySequence, QShortcut, QTextLayout, QTextOption,
)
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton,
    QScrollArea, QSizePolicy, QToolButton, QVBoxLayout, QWidget,
)

from .. import crossdesk
from ..link.file_offer import LinuxFileRef
from . import VERSION
from .design import apply_theme, color, confirm_action, icon, tool
from .dialog_widgets import NewChatGuard
from .i18n import bind, initialize, selector, tr
from .linuxview.local import interactive
from .linuxview.session import ViewerSession
from .remote.file_dialog import FileDialog
from .remote.viewer import Viewer, reason
from .services.linux_service import LinuxService, ViewerError, invitation_base


def _request(service, invite, cancel, deliver):
    """The worker receives neither a Qt widget nor a full application session."""
    result, code = None, ""
    try:
        if invite is None:
            result = service.status(cancel)
        else:
            service.pair(invite, cancel)
    except ViewerError as exc:
        code = exc.code
    except Exception:
        # Never attach network exceptions, addresses or codes to a Qt event.
        code = "failed"
    with suppress(RuntimeError):
        deliver(cancel, result, code)


def _message(code):
    return {
        "invalid": tr("配对码格式无效，请重新复制完整的配对码。"),
        "rejected": tr("服务器未接受配对码。请在已连接的电脑上重新生成。"),
        "identity": tr("服务器身份已改变，请核对服务器后重新配对"),
        "storage": tr("无法读取或更改本机凭据，请检查配置目录的权限。"),
        "missing": tr("设备凭据缺失或无效，请重新配对"),
        "protocol": tr("当前服务器不支持远程桌面。"),
        "cancelled": tr("已停止等待配对。如果配对码已使用，请重新生成。"),
        "denied": tr("此设备没有远程桌面访问权限。"),
        "network": tr("连接已中断，请检查网络后重试。"),
        "timeout": tr("连接超时"),
        "theme": tr("未能保存外观设置。"),
    }.get(code, reason(code))


def _label(*, muted=False, heading=False):
    label = QLabel()
    label.setWordWrap(True)
    label.setTextFormat(Qt.PlainText)
    policy = label.sizePolicy()
    policy.setHorizontalPolicy(QSizePolicy.Ignored)
    label.setSizePolicy(policy)
    label.setProperty("muted", muted)
    label.setProperty("heading", heading)
    return label


def _lines(text, font, width):
    layout = QTextLayout(text, font)
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    layout.setTextOption(option)
    # QTextLine indexes UTF-16 units, including surrogate pairs.
    encoded = text.encode("utf-16-le")
    lines = []
    layout.beginLayout()
    while (line := layout.createLine()).isValid():
        line.setLineWidth(max(1, width))
        start = 2 * line.textStart()
        lines.append(encoded[start:start + 2 * line.textLength()].decode("utf-16-le").strip())
    layout.endLayout()
    return "\n".join(lines)


class _Address(QLabel):
    """Show every character of the validated origin, even for unbroken DNS labels."""

    def __init__(self):
        super().__init__()
        self.setTextFormat(Qt.PlainText)
        self.setLayoutDirection(Qt.LeftToRight)
        self.setProperty("heading", True)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)

    def describe(self, address):
        self.setAccessibleName(address)
        self._fit()

    def _fit(self):
        address = self.accessibleName()
        if self.width() > 0 and self.fontMetrics().horizontalAdvance(address) > self.width():
            address = _lines(address, self.font(), self.width() - 2)
        self.setText(address)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()


class _Action(QPushButton):
    """Keep the original action available when a long translation wraps."""

    def __init__(self):
        super().__init__()
        self._caption = ""
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def setText(self, text):
        self._caption = text
        self._wrap()

    def text(self):
        return self._caption

    def _wrap(self):
        width = self.width() - 28 - (0 if self.icon().isNull() else self.iconSize().width() + 5)
        label = self._caption
        if width > 0 and self.fontMetrics().horizontalAdvance(label) > width:
            label = _lines(label, self.font(), width)
        if label != super().text():
            super().setText(label)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._wrap()


def _button(action, *, primary=False):
    button = _Action()
    button.setProperty("primary", primary)
    button.setMinimumHeight(36)
    button.setAutoDefault(False)
    button.setCursor(Qt.PointingHandCursor)
    button.clicked.connect(action)
    return button


class _Selector(QComboBox):
    def wheelEvent(self, event):
        event.ignore()

    def showPopup(self):
        width = max(self.fontMetrics().horizontalAdvance(self.itemText(i)) for i in range(self.count()))
        self.view().setMinimumWidth(min(width + 60, self.screen().availableSize().width()))
        super().showPopup()


class _Target(QFrame):
    def __init__(self, action):
        super().__init__()
        self.setObjectName("remoteTarget")
        row = QHBoxLayout(self)
        row.setContentsMargins(16, 13, 14, 13)
        row.setSpacing(12)
        self.symbol = QLabel()
        row.addWidget(self.symbol)
        labels = QVBoxLayout()
        labels.setSpacing(3)
        self.name = _label(heading=True)
        self.state = _label(muted=True)
        labels.addWidget(self.name)
        labels.addWidget(self.state)
        row.addLayout(labels, 1)
        self.connect_button = tool("newTab", "", action)
        self.connect_button.setFixedSize(36, 36)
        bind(self.connect_button, "text", "连接")
        row.addWidget(self.connect_button)

    def describe(self, key, online, enabled):
        name = {"windows": tr("Windows"), "mac": tr("Mac"), "server": tr("服务器")}[key]
        state = tr("在线") if online else tr("不可用") if key == "server" else tr("离线")
        self.name.setText(name)
        self.state.setText(state)
        self.symbol.setPixmap(icon(key, 26, "fg" if online else "muted").pixmap(26, 26))
        self.state.setStyleSheet("color: " + color("ok" if online else "muted"))
        self.connect_button.setEnabled(enabled and online)
        self.connect_button.setAccessibleName(tr("连接到 {}", name))
        self.connect_button.setToolTip(tr("连接到 {}", name))
        self.connect_button.setAccessibleDescription(state)
        self._fit()

    def _fit(self):
        button = self.connect_button
        labels = max(w.fontMetrics().horizontalAdvance(w.text()) for w in (self.name, self.state))
        width = max(84, button.fontMetrics().horizontalAdvance(button.text()) + 40)
        compact = width + labels + 92 > self.width()
        button.setToolButtonStyle(Qt.ToolButtonIconOnly if compact else Qt.ToolButtonTextBesideIcon)
        button.setFixedWidth(36 if compact else width)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()


class RemoteWindow(QWidget):
    """A masked pairing field, then exactly two possible destinations."""

    _completed = Signal(object, object, str)

    def __init__(self, service):
        super().__init__()
        self._service = service
        self._job = self._session = None
        self._file_dialog = self._file_ref = None
        self._file_safe = False
        self._status = {}
        self._error = self._preview = ""
        self._paired = self._closed = self._finished = False
        self._poll = QTimer(self, singleShot=True)
        self._poll.timeout.connect(self._refresh)
        self._completed.connect(self._received, Qt.QueuedConnection)
        QShortcut(QKeySequence("Ctrl+Q"), self, self.close)
        QApplication.instance().aboutToQuit.connect(self.shutdown)
        self.setWindowTitle("Jarvis Remote")
        size = self.screen().availableSize()
        self.setMinimumSize(QSize(350, 280).boundedTo(size))
        self.resize(QSize(600, 536).boundedTo(size - QSize(32, 56)))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        head = QHBoxLayout()
        head.setContentsMargins(18, 14, 18, 10)
        head.setSpacing(8)
        self._mark = QLabel()
        head.addWidget(self._mark)
        brand = QLabel("Jarvis Remote")
        brand.setWordWrap(True)
        brand.setStyleSheet("font-size: 17px; font-weight: 600")
        head.addWidget(brand)
        head.addStretch()
        self._language = selector(self, self._language_changed, factory=_Selector)
        self._language.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self._language.setMinimumWidth(96)
        self._language.setMaximumWidth(180)
        head.addWidget(self._language, 1)
        self._appearance = tool("sun", tr("外观"), None)
        bind(self._appearance, "accessibleName", "外观")
        bind(self._appearance, "toolTip", "外观")
        self._appearance.setFixedSize(34, 34)
        self._appearance.setPopupMode(QToolButton.InstantPopup)
        self._appearance.setStyleSheet("QToolButton::menu-indicator { image: none; }")
        theme_menu = QMenu(self._appearance)
        theme_menu.aboutToShow.connect(self._theme_menu)
        self._appearance.setMenu(theme_menu)
        head.addWidget(self._appearance)
        outer.addLayout(head)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setAlignment(Qt.AlignCenter)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        outer.addWidget(scroll, 1)
        area = QWidget()
        area.setMaximumWidth(528)
        scroll.setWidget(area)
        body = QVBoxLayout(area)
        body.setContentsMargins(22, 18, 22, 26)
        body.setSpacing(12)
        body.addStretch()
        self._title = _label(heading=True)
        self._title.setStyleSheet("font-size: 24px; font-weight: 600")
        heading = QHBoxLayout()
        heading.addWidget(self._title, 1)
        self._refresh_button = tool("refresh", tr("刷新设备状态"), self._refresh)
        self._refresh_button.setFixedSize(36, 36)
        bind(self._refresh_button, "toolTip", "刷新设备状态")
        bind(self._refresh_button, "accessibleName", "刷新设备状态")
        heading.addWidget(self._refresh_button)
        body.addLayout(heading)
        self._detail = _label(muted=True)
        body.addWidget(self._detail)
        self._invite = QLineEdit()
        bind(self._invite, "accessibleName", "一次性配对码")
        bind(self._invite, "placeholderText", "粘贴一次性配对码")
        self._invite.setEchoMode(QLineEdit.Password)
        self._invite.setStyleSheet("QLineEdit { lineedit-password-mask-delay: 0; }")
        self._invite.setMaxLength(513)  # One past the service limit. Never redeem a truncated paste.
        self._invite.setMinimumHeight(40)
        self._invite.setLayoutDirection(Qt.LeftToRight)
        self._invite.setDragEnabled(False)
        self._invite.textChanged.connect(self._edited)
        self._invite.returnPressed.connect(self._pair)
        body.addWidget(self._invite)
        self._address = _Address()
        body.addWidget(self._address)

        self._choices = QWidget()
        choices = QVBoxLayout(self._choices)
        choices.setContentsMargins(0, 0, 0, 0)
        choices.setSpacing(10)
        self._host = _Target(lambda: self._open(self._status.get("sponsor")))
        self._server = _Target(lambda: self._open("server"))
        choices.addWidget(self._host)
        choices.addWidget(self._server)
        self._mode = _Selector()
        self._mode.setMinimumHeight(34)
        self._mode.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self._mode.addItem(icon("keyboard"), tr("键鼠控制"), True)
        self._mode.addItem(icon("desktop"), tr("仅查看"), False)
        bind(self._mode, "accessibleName", "远程桌面")
        choices.addWidget(self._mode)
        self._file = _button(self._files)
        self._file.setObjectName("linuxViewerFiles")
        NewChatGuard(self._file, self._file_target)
        choices.addWidget(self._file)
        self._file_note = _label(muted=True)
        choices.addWidget(self._file_note)
        body.addWidget(self._choices)
        self._notice = _label()
        body.addWidget(self._notice)
        self._confirm = _button(self._pair, primary=True)
        body.addWidget(self._confirm)
        self._resume = _button(self._show_session, primary=True)
        body.addWidget(self._resume)
        self._disconnect = _button(self._disconnect_session)
        body.addWidget(self._disconnect)
        self._forget = _button(self._forget_credentials)
        self._forget.setFlat(True)
        bind(self._forget, "text", "清除本机配对")
        body.addWidget(self._forget)
        body.addStretch()
        self.refresh_theme()

    def _theme_menu(self):
        menu = self._appearance.menu()
        menu.clear()
        for key, label in (("system", tr("跟随系统")), ("light", tr("浅色")), ("dark", tr("深色"))):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(key == QApplication.instance()._jarvis_theme)
            action.triggered.connect(lambda checked=False, mode=key: self._theme(mode))

    def _theme(self, mode):
        settings = QSettings()
        settings.setValue("theme", mode)
        settings.sync()
        apply_theme(QApplication.instance(), mode)
        self.refresh_theme()
        if settings.status() != QSettings.Status.NoError:
            self._error = "theme"
            self._render()

    def refresh_theme(self):
        self._mark.setPixmap(icon("mark", 28).pixmap(28, 28))
        self._appearance.setIcon(icon("moon" if self.palette().window().color().lightness() < 128 else "sun"))
        self._choices.setStyleSheet(
            "QFrame#remoteTarget { border: 1px solid " + color("border") + "; border-radius: 12px; }")
        self._render()

    def _language_changed(self):
        self._mode.setItemText(0, tr("键鼠控制"))
        self._mode.setItemText(1, tr("仅查看"))
        self._render()
        if self._session:
            QApplication.sendEvent(self._session.viewer, QEvent(QEvent.LanguageChange))

    def start(self):
        if self._closed or self._job or self._session or self._file_dialog:
            return
        self._paired = self._service.has_credentials()
        if self._paired:
            self._refresh()
        else:
            self._render()
            self._invite.setFocus()

    def _edited(self, text):
        self._error = self._preview = ""
        if text:
            try:
                self._preview = invitation_base(text)
            except ViewerError:
                self._error = "invalid"
        self._render()

    def _pair(self):
        if self._closed or self._paired:
            return
        if self._job:
            self._job.set()
            self._render()
        elif self._preview:
            invite = self._invite.text()
            self._invite.setText("")  # Discard undo history as well.
            self._run(invite)

    def _refresh(self):
        if self._paired and not (self._closed or self._job or self._session or self._file_dialog):
            self._run(None)

    def _run(self, invite):
        self._poll.stop()
        self._error = ""
        cancel = self._job = threading.Event()
        self._render()
        try:
            threading.Thread(target=_request, args=(self._service, invite, cancel, self._completed.emit),
                             name="Jarvis Remote", daemon=True).start()
        except RuntimeError:
            self._received(cancel, None, "failed")

    @Slot(object, object, str)
    def _received(self, cancel, result, code):
        if self._closed or cancel is not self._job:
            return
        self._job = self._file_ref = None
        self._file_safe = False
        self._error = code
        if not self._paired or code == "missing":
            was_pairing = not self._paired
            self._paired = self._service.has_credentials()
            if self._paired and was_pairing:
                self._refresh()
                return
        elif not code:
            sponsor = result.get("sponsor") if isinstance(result, dict) else None
            online = result.get("online") if isinstance(result, dict) else None
            if (sponsor in ("windows", "mac") and set(result) == {"device", "sponsor", "online"}
                    and result["device"] == "linux"
                    and isinstance(online, dict) and set(online) == {sponsor, "server"}
                    and all(type(value) is bool for value in online.values())):
                self._status = result
                ref = getattr(self._service, "file_ref", None)
                if type(ref) is LinuxFileRef:
                    self._file_ref = ref
                    self._file_safe = interactive()
                self._poll.start(15000)
            else:
                self._error = "protocol"
        if self._error:
            self._status = {}
            if self._error in ("network", "timeout") and self._paired:
                self._poll.start(30000)
        self._render()
        if not self._paired:
            self._invite.setFocus()

    def _forget_credentials(self):
        if self._closed or self._file_dialog or self._session or self._job or not self._paired:
            return
        self._poll.stop()
        if not confirm_action(self, tr("清除本机配对"),
                              tr("这将删除本机保存的凭据。服务器上的授权仍会保留。重新配对前，请在 Windows 或 Mac 上移除原来的 Linux 设备。"),
                              tr("清除本机配对")):
            if self._status and not self._closed:
                self._poll.start(15000)
            return
        self._status = {}
        try:
            self._service.forget()
        except ViewerError as exc:
            self._error = exc.code
        else:
            self._paired = False
            self._error = ""
        self._render()
        if not self._paired:
            self._invite.setFocus()

    def _file_target(self):
        sponsor = self._status.get("sponsor")
        ref = self._file_ref
        if (self._closed or self._job or self._session or not self._paired
                or not self.isVisible() or self.isMinimized() or sponsor not in ("windows", "mac")
                or type(ref) is not LinuxFileRef or self._service.file_ref is not ref):
            return None
        # Equal bindings from a later poll must not inherit this button press.
        return self._service, self._service.base, sponsor, id(ref)

    def _files(self):
        target = self._file_target()
        if (not target or self._file_dialog or not self._file.isVisible() or not self._file.isEnabled()
                or QApplication.activeModalWidget() or not self.isActiveWindow()):
            return
        if not interactive():
            self._file_safe = False
            self._render()
            return
        if not crossdesk.available():
            self._error = "unsupported"
            self._render()
            return
        if self._file_target() != target:
            return
        service, _, sponsor, _ = target
        ref = self._file_ref

        def current():
            return self._file_dialog is box and self._file_ref is ref and self._file_target() == target

        def acquire():
            if not current():
                raise ValueError
            try:
                return service.file_peer(ref)
            except ViewerError:
                raise ValueError from None

        def finish():
            if self._file_dialog is not box:
                return
            service.stop_file()
            self._file_dialog = self._file_ref = None
            self._status = {}
            box.deleteLater()
            self._refresh()

        name = "Windows" if sponsor == "windows" else "Mac"
        box = FileDialog(self, name, acquire, current, interactive=interactive, viewer_pair=True)
        self._poll.stop()
        self._file_dialog = box
        box.finished.connect(finish)
        self._render()
        if current():
            box.open()
        else:
            finish()

    def _open(self, key):
        if (self._closed or self._file_dialog or self._session or self._job or not self._paired
                or key not in ("server", self._status.get("sponsor"))
                or self._status.get("online", {}).get(key) is not True):
            return
        self._poll.stop()
        if not crossdesk.available():
            self._error = "unsupported"
            self._render()
            return
        control = self._mode.currentData()
        try:
            stream = self._service.stream(key, self, control=control)
        except ViewerError as exc:
            self._error = exc.code
            self._status = {}
            self._render()
            return
        self._error = ""
        self._finished = False
        self._session = ViewerSession(self, stream, key, control)
        self._session.closed.connect(self._session_closed)
        self._session.viewer.stopped.connect(self._session_finished)
        self._render()
        self._session.start()

    def _show_session(self):
        if self._session:
            self._session.show()

    def _disconnect_session(self):
        if self._session:
            self._session.viewer.close()

    def _session_finished(self):
        self._finished = True
        if not self._closed:
            self._render()

    def _session_closed(self):
        self._session = None
        self._status = {}
        if not self._closed:
            self._refresh()

    def _render(self):
        if self._closed:
            return
        pairing = not self._paired
        idle = self._job is None
        active = self._session is not None
        enabled = idle and self._file_dialog is None
        files = self._file_ref is not None and bool(self._status) and not active
        self._title.setText(tr("配对这台电脑") if pairing else tr("远程桌面") if active else tr("选择设备"))
        self._detail.setText(
            tr("在已连接的 Windows 或 Mac 上打开 Jarvis，前往“设置 → 设备与权限 → Linux 远程桌面”。生成配对码后，在 5 分钟内粘贴到这里。")
            if pairing else "可连接授权电脑和服务器的远程桌面，文件仅可与授权电脑收发。"
            if files else tr("仅可连接授权电脑和服务器的远程桌面。"))
        self._invite.setVisible(pairing)
        self._invite.setEnabled(idle)
        self._confirm.setVisible(pairing)
        self._confirm.setText(tr("确认配对") if idle else tr("停止配对"))
        self._confirm.setEnabled(bool(self._preview) if idle else not self._job.is_set())
        address = self._preview if pairing else self._service.base
        self._address.describe(address)
        self._address.setVisible(bool(address))
        self._choices.setVisible(bool(self._status) and not active)
        if self._status:
            sponsor, online = self._status["sponsor"], self._status["online"]
            self._host.describe(sponsor, online[sponsor], enabled)
            self._server.describe("server", online["server"], enabled)
        self._mode.setEnabled(enabled)
        self._file.setVisible(files)
        self._file_note.setVisible(files and not self._file_safe)
        self._file.setEnabled(files and enabled and self._file_safe)
        if files:
            peer = "Windows" if sponsor == "windows" else "Mac"
            self._file.setText(f"与 {peer} 收发文件…")
            self._file.setAccessibleName(self._file.text())
            tip = ("请在两台电脑上同时打开收发文件，双方逐份确认。"
                   if self._file_safe else "无法确认本地桌面已解锁。请检查登录会话和锁屏服务后刷新。")
            self._file_note.setText(tip)
            self._file.setToolTip(tip)
            self._file.setAccessibleDescription(tip)
        for button in (self._refresh_button, self._forget):
            button.setVisible(self._paired and not active)
            button.setEnabled(enabled)
        self._resume.setVisible(active)
        self._disconnect.setVisible(active)
        if active:
            name = {"windows": tr("Windows"), "mac": tr("Mac"), "server": tr("服务器")}[self._session.target]
            self._resume.setText(tr("{} · 远程桌面", name))
            self._disconnect.setText(tr("关闭") if self._finished else tr("结束"))
            self._disconnect.setIcon(icon("close" if self._finished else "stop", 16, "error"))
        note = ""
        if self._error:
            note = _message(self._error)
            if pairing and self._error in ("cancelled", "network", "timeout", "busy", "rejected", "storage"):
                note += " " + tr("如果这台 Linux 电脑已在 Windows 或 Mac 上登记，请先移除它，再生成新的配对码。")
        elif not idle and not self._status:
            note = tr("正在连接此设备…") if pairing else tr("正在读取设备状态…")
        elif pairing and self._preview:
            note = tr("请核对服务器地址，确认无误后再配对。")
        elif active and self._finished:
            note = tr("远程桌面会话已结束。")
        changed = note != self._notice.text()
        self._notice.setText(note)
        self._notice.setStyleSheet("color: " + color("error" if self._error else "muted"))
        self._notice.setVisible(bool(note))
        if changed and note and self.isVisible() and QAccessible.isActive():
            QAccessible.updateAccessibility(QAccessibleAnnouncementEvent(self, note))

    def hideEvent(self, event):
        if self._file_dialog:
            self._file_dialog.reject()
        super().hideEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and self.isMinimized() and self._file_dialog:
            self._file_dialog.reject()

    def shutdown(self):
        self._closed = True
        self._poll.stop()
        if self._file_dialog:
            self._file_dialog.reject()
        if self._job:
            self._job.set()
        self._invite.setText("")
        if self._session:
            self._session.stop()

    def closeEvent(self, event):
        if self._session and not self._session.viewer.close():
            event.ignore()
            return
        self.shutdown()
        super().closeEvent(event)


def _launch(temporary=""):
    if temporary:
        QStandardPaths.setTestModeEnabled(True)
        fmt = QSettings.IniFormat
        QSettings.setDefaultFormat(fmt)
        for scope in (QSettings.UserScope, QSettings.SystemScope):
            QSettings.setPath(fmt, scope, temporary)
    app = QApplication([sys.argv[0]])
    app.setOrganizationName("Jarvis")
    app.setApplicationName("jarvis-remote")
    app.setApplicationVersion(VERSION)
    app.setDesktopFileName("jarvis-remote")
    app.setApplicationDisplayName("Jarvis Remote")
    app.setWindowIcon(icon("mark", 256))
    if temporary:
        app.setProperty("temporarySettings", temporary)
    initialize(app)
    apply_theme(app, QSettings().value("theme", "system"))
    window = RemoteWindow(LinuxService())
    if temporary:
        # The transport is imported lazily on the first connection. Check that
        # it was packaged, without a credential lookup, network request or peer.
        from .remote.stream import Stream
        if sys.platform == "linux":
            from PySide6.QtDBus import QDBusConnection
            if not callable(QDBusConnection.systemBus):
                return 1

        window.ensurePolished()
        viewer = Viewer("server", True, window)
        viewer.ensurePolished()
        healthy = (callable(Stream) and callable(FileDialog) and viewer.centralWidget() is not None
                   and not app.windowIcon().pixmap(32).isNull()
                   and (sys.platform != "linux" or crossdesk.available()))
        viewer.close()
        window.close()
        return 0 if healthy else 1
    window.show()
    window.start()
    try:
        return app.exec()
    finally:
        window.shutdown()


def main(argv=None) -> int:
    """No server, invitation, token or session identifier is accepted on the command line."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--check"]:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        with tempfile.TemporaryDirectory(prefix="jarvis-remote-") as directory:
            return _launch(directory)
    if args:
        return 2
    if sys.platform != "linux":
        return 1
    return _launch()


if __name__ == "__main__":
    raise SystemExit(main())
