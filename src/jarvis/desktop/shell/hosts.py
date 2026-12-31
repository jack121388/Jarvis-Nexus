"""View-only companions in Settings. A list selection is never a platform alias."""

from time import monotonic
from unicodedata import normalize

from PySide6.QtCore import QEvent, QSignalBlocker, QSize, Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFrame, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QSizePolicy, QVBoxLayout,
)
from shiboken6 import isValid

from ...link.hosts import MAX_HOSTS, valid_name
from .. import i18n
from .._selection import bind_selection, selected_row
from ..design import color, icon, protect_ime
from ..i18n import bind, tr
from ..services.host_directory import host_status
from .actions import NewChatGuard, _ActionRow, _Panel, _button
from .hosts_actions import HostActions
from .setting_controls import SettingsButton, caption
from .stop_task import WrappedLabel


_PLATFORMS = {"windows": "Windows", "mac": "Mac"}
_SCOPE = "本机只能申请查看对方屏幕，每次都要对方同意。邀请不会授予对方访问本机或工作区的权限。"


class _Action(SettingsButton):
    """Accessible presses and mouse releases must use the same presented action."""

    def __init__(self, name, target, action, *, primary=False):
        super().__init__()
        self.setObjectName(name)
        self.setProperty("primary", primary)
        self._target, self._action = target, action
        self._press = None
        NewChatGuard(self, target)
        self.pressed.connect(self._begin)
        self.clicked.connect(self._commit)

    def _begin(self):
        self._press = self._target()

    def _commit(self):
        expected, self._press = self._press, None
        if expected and expected == self._target() and self.isVisible() and self.isEnabled():
            self._action()

    def mouseDoubleClickEvent(self, event):
        event.accept()


class _Invite(_Panel):
    def __init__(self, parent):
        super().__init__(parent, tr("邀请电脑共享屏幕"), 440)
        self.setObjectName("confirmHostInvite")
        self.content.addWidget(caption(_SCOPE))
        self.platform = QComboBox()
        self.platform.setObjectName("hostPlatform")
        for key, label in _PLATFORMS.items():
            self.platform.addItem(icon(key, 16), label, key)
        self.name = QLineEdit()
        self.name.setObjectName("hostName")
        protect_ime(self.name)
        bind(self.name, "placeholderText", "例如，会议室电脑")
        for source, control in (("操作系统", self.platform), ("设备名称", self.name)):
            label = caption(source, secondary=True)
            label.setBuddy(control)
            bind(control, "accessibleName", source)
            self.content.addWidget(label)
            self.content.addWidget(control)
        self.content.addWidget(caption("名称限 1 到 40 个字符，不能包含尖括号或控制字符。", secondary=True))
        self.content.addWidget(caption("配对码仅可使用一次，5 分钟内有效。请只发给你信任的电脑。", secondary=True))
        buttons = _ActionRow()
        cancel = _button(tr("取消"), self.reject)
        self.create = _Action("createHostInvite", self.parameters, self.accept, primary=True)
        bind(self.create, "text", "生成一次性配对码")
        self.create.setEnabled(False)
        self.name.returnPressed.connect(self.create.setFocus)
        buttons.row.addStretch()
        buttons.row.addWidget(cancel)
        buttons.row.addWidget(self.create)
        self.content.addWidget(buttons)
        self.name.textChanged.connect(lambda: self.create.setEnabled(bool(self.parameters())))
        self.content.addStretch(1)
        self.fit()
        self.name.setFocus()

    def parameters(self):
        name = normalize("NFC", self.name.text().strip())
        platform = self.platform.currentData()
        if platform in _PLATFORMS and valid_name(name):
            return dict(action="create", platform=platform, displayName=name, confirm=True)


def _identity(host):
    return host.origin, host.ref


class Hosts(QFrame):
    """Keep the existing Settings page bounded even with many same-name hosts."""

    def __init__(self, page):
        super().__init__()
        self.s, self.w, self.dialog = page.s, page.w, page.dialog
        if not hasattr(self.s, "_host_actions"):
            self.s._host_actions = HostActions(self.s)
        self.link = self.s._host_actions
        self._opening = False
        self._confirmation = self._rendered = None
        self._entries = ()
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        self.invite = _Action("inviteDesktopHost", self._invite_target, self._invite)
        self.cancel = _Action("cancelHostInvite", self.link.target, self.link.cancel)
        bind(self.cancel, "text", "撤销配对码")
        box.addWidget(self.invite)
        box.addWidget(self.cancel)
        self.row = page.row("受邀电脑", self, symbol="devices")
        self.row.note.show()

        self.directory = QFrame()
        self.directory.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        column = QVBoxLayout(self.directory)
        column.setContentsMargins(0, 0, 0, 17)
        column.setSpacing(9)
        self.listing = QListWidget()
        self.listing.setObjectName("desktopHosts")
        bind(self.listing, "accessibleName", "受邀电脑")
        self.listing.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.listing.setUniformItemSizes(True)
        self.listing.setFrameShape(QFrame.NoFrame)
        self.listing.setIconSize(QSize(18, 18))
        self.listing.viewport().setCursor(Qt.PointingHandCursor)
        bind_selection(self.listing, self._selection, guard_click=True)
        column.addWidget(self.listing)
        self.detail = WrappedLabel()
        self.detail.setTextFormat(Qt.PlainText)
        self.detail.setWordWrap(True)
        self.detail.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        column.addWidget(self.detail)
        actions = _ActionRow()
        self.view = _Action("viewDesktopHost", self._view_target, self._view, primary=True)
        self.remove = _Action("revokeDesktopHost", self._remove_target, self._remove)
        bind(self.view, "text", "申请查看")
        bind(self.remove, "text", "撤销登记")
        actions.row.addWidget(self.view)
        actions.row.addWidget(self.remove)
        actions.row.addStretch()
        column.addWidget(actions)
        page.content.addWidget(self.directory)
        self.link.changed.connect(self.refresh_ui)
        self.dialog.finished.connect(self._dismiss)
        self.row.note.installEventFilter(self)
        self.refresh_ui()

    def eventFilter(self, widget, event):
        if event.type() == QEvent.Resize and self.link.key:
            self.refresh_ui()
        return super().eventFilter(widget, event)

    def _dismiss(self):
        if not self._opening:
            self.link.dismiss()

    def showEvent(self, event):
        super().showEvent(event)
        self.s.refresh_hosts()

    def hideEvent(self, event):
        if self._confirmation:
            self._confirmation[0].reject()
        super().hideEvent(event)

    def _invite_target(self):
        if len(self.s.hosts) < MAX_HOSTS and (not self.link.key or self.link.can_copy):
            return self.link.target()

    def _invite(self):
        if self._confirmation or not self.invite.isVisible():
            return
        if self.link.key:
            return self.link.copy()
        if not self.link.target():
            return
        box = _Invite(self.window())

        def submit():
            params = box.parameters()
            if box.result() == QDialog.Accepted and params:
                self.link.submit("create", params)

        self._confirm(box, self._invite_target, submit)

    def _confirm(self, box, target, submit):
        original = target()
        self._confirmation = box, target, original

        def finish():
            self._confirmation = None
            box.deleteLater()
            if self.isVisible() and target() == original:
                submit()

        box.finished.connect(finish)
        box.open()

    def _selected(self):
        row = selected_row(self.listing)
        if self.link.target() and 0 <= row < len(self._entries):
            selected = self._entries[row]
            if selected.origin == self.link.owner and selected in self.s.hosts:
                return selected

    def _view_target(self):
        host = self._selected()
        if host and host.available:
            return self.link.owner, host

    def _remove_target(self):
        host = self._selected()
        if host:
            return self.link.owner, _identity(host)

    def _view(self):
        selected = self._view_target()
        if not selected or not self.view.isVisible() or self._confirmation:
            return
        # Closing Settings can reenter the event loop and invalidate a target.
        window, link = self.w, self.link
        owner, host = selected
        # Cancelling an unrelated, uncopied code starts a directory refresh.
        # Let the viewer verify the selected entry before starting that write.
        pending = link.key
        self._opening = True
        try:
            closed = self.dialog.close()
        finally:
            self._opening = False
        if closed and isValid(window) and isValid(link) and owner == link.owner:
            try:
                if link.target() and host in window.s.hosts:
                    window.remote.open_host(host)
            finally:
                if isValid(link) and pending and pending == link.key and owner == link.owner:
                    link.dismiss()

    def _remove(self):
        host = self._selected()
        if not host or self._confirmation or not self.remove.isVisible():
            return
        box = QMessageBox(self.window())
        box.setObjectName("confirmRevokeHost")
        box.setIcon(QMessageBox.Warning)
        box.setTextFormat(Qt.PlainText)
        box.setWindowTitle(tr("撤销登记"))
        box.setText(tr("撤销 {} 的登记？", _PLATFORMS[host.platform] + " · " + host.label))
        box.setInformativeText(tr("如果正在查看这台电脑的屏幕，本次连接会断开。再次查看需要重新邀请。"))
        proceed = box.addButton(tr("撤销登记"), QMessageBox.DestructiveRole)
        cancel = box.addButton(tr("取消"), QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)

        def submit():
            if box.clickedButton() is proceed:
                self.link.submit("revoke", dict(host.ref.fields(), confirm=True))

        self._confirm(box, self._remove_target, submit)

    def _selection(self):
        if self._confirmation:
            box, target, original = self._confirmation
            if target() != original:
                box.reject()
        host = self._selected()
        note = tr("请选择一台受邀电脑")
        if host:
            note = f"{_PLATFORMS[host.platform]} · {host.label} · {host_status(host.state)}"
        self.detail.setText(note)
        for button in (self.view, self.remove):
            button.setAccessibleDescription(note)
        self.view.setEnabled(bool(host and host.available))
        self.remove.setEnabled(bool(host))

    def _directory(self):
        owner = self.s.host_origin
        hosts = self.s.hosts if owner and owner == self.link.owner else ()
        if self.s.hosts_status not in ("ready", "loading") or any(h.origin != owner for h in hosts):
            hosts = ()
        self.listing.setEnabled(bool(self.link.target()))
        height = max(34, self.listing.fontMetrics().height() + 14)
        stamp = hosts, height, color("muted"), i18n._active
        if self._rendered == stamp:
            return self._selection()
        self._rendered = stamp
        old = tuple(map(_identity, self._entries))
        keys = tuple(map(_identity, hosts))
        with QSignalBlocker(self.listing):
            if old != keys:
                row = selected_row(self.listing)
                identity = old[row] if 0 <= row < len(old) else None
                self.listing.clear()
                for _ in hosts:
                    self.listing.addItem(QListWidgetItem())
                if identity in keys:
                    self.listing.setCurrentRow(keys.index(identity))
            self._entries = hosts
            for row, host in enumerate(hosts):
                item = self.listing.item(row)
                label = f"{host.code} · {host_status(host.state)} · {_PLATFORMS[host.platform]} · {host.name}"
                item.setText(label)
                item.setSizeHint(QSize(1, height))
                item.setIcon(icon(host.platform, 18, "ok" if host.available else "muted"))
            self.listing.setFixedHeight(min(len(hosts), 4) * height)
        self.directory.setVisible(bool(hosts))
        self._selection()

    def refresh_ui(self):
        link = self.link
        ready = bool(link.target())
        active = bool(ready and link.key)
        label, note = tr("邀请电脑"), tr(_SCOPE)
        pending = ""
        if self.s.authorization_lost:
            note = tr("设备授权已失效")
        elif link.busy:
            note = tr("正在生成配对码…") if link.busy == "create" else tr("正在撤销…")
        elif self.s.hosts_status == "unsupported":
            note = tr("请先核对服务器版本")
        elif self.s.hosts_status == "error":
            note = tr("暂时无法确认状态")
        elif self.s.hosts_status == "loading":
            note = tr("刷新中…")
        elif not ready:
            note = tr("等待服务器连接")
        elif len(self.s.hosts) >= MAX_HOSTS:
            note = tr("受邀电脑数量已达上限，请先撤销不再使用的登记。")
        elif active:
            _, platform, name = link.key
            label = tr("复制配对码")
            minutes, seconds = divmod(link.seconds, 60)
            pending = f"{_PLATFORMS[platform]} · {name}"
            note = ""
            if link.can_copy:
                if link.copied_until > monotonic():
                    note += tr("已复制") + " · "
                note += tr("配对码将在 {} 后失效", f"{minutes:02}:{seconds:02}")
                note += "\n" + tr("在另一台电脑的 Jarvis 首次设置页选择“受邀共享屏幕”，粘贴配对码。")
            else:
                note += tr("要重新邀请，请先撤销原配对码。")
        if ready and link.message:
            note = tr(link.message) + "\n" + note
        self.cancel.setVisible(active)
        self.invite.setVisible(not active or link.can_copy)
        self.invite.setEnabled(bool(self._invite_target()))
        self.invite.setText(label)
        self.row.title.setBuddy(self.cancel if self.invite.isHidden() else self.invite)
        detail = note
        if pending:
            detail = pending + "\n" + note
            width = max(1, self.row.note.width() - 4)
            note = self.row.note.fontMetrics().elidedText(pending, Qt.ElideMiddle, width) + "\n" + note
        self.row.note.setToolTip(pending)
        self.row.note.setText(note)
        for button in (self.invite, self.cancel):
            button.setAccessibleDescription(detail)
        style = "QPushButton:enabled {color: " + color("error") + ";}"
        if self.remove.styleSheet() != style:
            self.remove.setStyleSheet(style)
        self._directory()
