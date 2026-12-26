"""Commands shared by the native menu bar, sidebar and message editor."""
import re
from unicodedata import normalize
from uuid import uuid4

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import (
    QBoxLayout, QDialog, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMessageBox, QProgressBar,
    QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from ..i18n import bind, labeled, project_name, tr
from ..design import color, icon, protect_ime
from ..services.changes import version
from ..services.session import context_usage
from .chat_groups import attention, attention_rank, busy, project_chat
from .project_picker import ProjectPicker
from .stop_task import WrappedLabel


def _label(text, *, muted=False, heading=False):
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    label.setWordWrap(True)
    label.setProperty("muted", muted)
    label.setProperty("heading", heading)
    return label


def _dialog(w, title):
    dialog = QDialog(w)
    dialog.setWindowTitle(title)
    dialog.setMinimumWidth(410)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(22, 20, 22, 18)
    layout.setSpacing(14)
    return dialog, layout


def _button(label, clicked, primary=False):
    button = QPushButton(label)
    button.setAutoDefault(False)
    button.setCursor(Qt.PointingHandCursor)
    button.setProperty("primary", primary)
    button.clicked.connect(lambda: clicked())
    return button


def _keep_visible(dialog):
    screen = dialog.screen().availableGeometry()
    frame = dialog.frameGeometry()
    x = max(screen.left(), min(frame.left(), screen.right() - frame.width() + 1))
    y = max(screen.top(), min(frame.top(), screen.bottom() - frame.height() + 1))
    if (x, y) != (frame.left(), frame.top()):
        dialog.move(x, y)


class _ActionRow(QWidget):
    """Stack groups when translations or font scaling exhaust a row."""

    def __init__(self):
        super().__init__()
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(8)
        self.row.setSizeConstraint(QHBoxLayout.SetNoConstraint)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)

    def arrange(self, width):
        row = self.row
        required = sum(row.itemAt(i).sizeHint().width() for i in range(row.count()))
        stack = required + (row.count() - 1) * row.spacing() > width
        target = QBoxLayout.TopToBottom if stack else QBoxLayout.LeftToRight
        if target != row.direction():
            row.setDirection(target)
            self.updateGeometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.arrange(event.size().width())

    def event(self, event):
        if event.type() == QEvent.Type.LayoutRequest:
            self.arrange(self.width())
        return super().event(event)


class _Panel(QDialog):
    """Keep the footer in reach even on a scaled display or a long translation."""

    def __init__(self, parent, title, width):
        super().__init__(parent)
        self.setWindowTitle(title)
        root = QVBoxLayout(self)
        self.compact = parent.screen().availableGeometry().height() < 580
        inset = 10 if self.compact else 14
        root.setContentsMargins(18, inset, 18, inset)
        root.setSpacing(8 if self.compact else 12)
        self.area = QScrollArea()
        self.area.setFocusPolicy(Qt.NoFocus)
        self.area.setWidgetResizable(True)
        self.area.setFrameShape(QScrollArea.NoFrame)
        root.addWidget(self.area, 1)
        body = QWidget()
        self.content = QVBoxLayout(body)
        self.content.setContentsMargins(2, 2, 6, 2)
        self.content.setSpacing(9 if self.compact else 14)
        self.content.setAlignment(Qt.AlignTop)
        self.area.setWidget(body)
        body.setAutoFillBackground(False)
        self.preferred_width = width

    def fit(self):
        self.ensurePolished()
        available = self.screen().availableGeometry()
        margins = self.layout().contentsMargins()
        gutter = margins.left() + margins.right()
        minimum = self.content.minimumSize().width() + gutter + self.area.verticalScrollBar().sizeHint().width()
        self.setMinimumWidth(min(max(420, minimum), available.width() - 32))
        width = min(self.width() if self.isVisible() else self.preferred_width, available.width() - 32)
        width = max(width, self.minimumWidth())
        for row in self.findChildren(_ActionRow):
            inner = self.content.contentsMargins()
            row.arrange(width - gutter - inner.left() - inner.right())
        self.content.invalidate()
        height = self.content.totalHeightForWidth(width - gutter)
        height = max(height, self.content.minimumSize().height())
        height += self.layout().minimumSize().height() - self.area.minimumSizeHint().height()
        if self.isVisible():
            height = max(self.height(), height)
        self.resize(width, min(height, available.height() - 56))
        if self.isVisible():
            _keep_visible(self)

    def showEvent(self, event):
        super().showEvent(event)
        _keep_visible(self)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.isVisible():
            _keep_visible(self)


def _footer(dialog, *buttons):
    row = QHBoxLayout()
    for button in buttons:
        row.addWidget(button)
    row.addStretch()
    row.addWidget(labeled(_button, "关闭", dialog.accept))
    dialog.layout().addLayout(row)


def _new(w, pid=""):
    w.s.new_chat(pid)
    w.compose.focus_input()


class NewChatGuard(QObject):
    """Cancel a held button if its project changed before release."""

    def __init__(self, button, project):
        super().__init__(button)
        self.project = project
        self.pressed = None
        button.installEventFilter(self)

    def eventFilter(self, button, event):
        kind = event.type()
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick, QEvent.Type.MouseButtonRelease):
            if event.button() != Qt.LeftButton:
                return False
        elif kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            if event.key() != Qt.Key_Space or event.isAutoRepeat():
                return False
        else:
            return False
        if kind in (QEvent.Type.MouseButtonRelease, QEvent.Type.KeyRelease):
            if self.pressed != self.project():
                button.setDown(False)
            self.pressed = None
        else:
            self.pressed = self.project()
        return False


def _active(w, key):
    dialog = getattr(w, key, None)
    if dialog is not None:
        dialog.raise_()
        dialog.activateWindow()
    return dialog


def _present(w, key, dialog, completed):
    # A native Invoke must return before assistive tools can inspect the dialog.
    setattr(w, key, dialog)

    def finish(result):
        if getattr(w, key, None) is dialog:
            setattr(w, key, None)
            dialog.deleteLater()
            completed(result)

    dialog.finished.connect(finish)
    dialog.open()
    return dialog


class _ProjectName(QInputDialog):
    def __init__(self, w):
        super().__init__(w)
        self.session = w.s
        self.setObjectName("createProject")
        bind(self, 'windowTitle', "新建项目")
        self.setLabelText(tr("服务器上的项目名称"))
        self.setOkButtonText(tr("创建"))
        self.setCancelButtonText(tr("取消"))
        self.setMinimumWidth(360)
        self.setTextValue("")
        self.field = self.findChild(QLineEdit)
        protect_ime(self.field)
        self.field.setObjectName("projectName")
        bind(self.field, 'accessibleName', "服务器上的项目名称")
        self.name = ""

    def done(self, result):
        if result == QDialog.DialogCode.Accepted:
            name = normalize("NFC", self.textValue().strip())
            if not name or len(name) > 52 or name.startswith("."):
                error = tr("名称限 1 到 52 个字符，不能以点开头")
            elif any(ord(c) < 32 or c in '<>:"/\\|?*' for c in name):
                error = tr('名称不能包含控制字符或 < > : " / \\ | ? *')
            elif any(p["name"] == name for p in self.session.data["projects"]):
                error = tr("已有同名项目，请换个名称")
            elif not self.session.online or self.session.loading:
                error = tr("请等待连接和页面更新完成，再点创建")
            else:
                self.name = name
                return super().done(result)
            self.setLabelText(error)
            self.field.setFocus()
            self.field.selectAll()
            return
        super().done(result)


def _project_context(s):
    # Leaving and returning to the same conversation is a new visit.
    return s.api, s.connection_epoch, s.navigation, s.pid, s.cid


def _create_project(w):
    active = _active(w, "_project_dialog")
    if active is not None:
        return active
    if getattr(w, "_project_request", None) is not None:
        w.notify(tr("正在等待上一次项目操作的结果"))
        return
    if not w.s.online or w.s.loading:
        w.notify(tr("连接服务器后才能新建项目"))
        return
    dialog = _ProjectName(w)
    original = _project_context(w.s)

    def submit(result):
        if result != QDialog.DialogCode.Accepted:
            return
        if original != _project_context(w.s) or not w.s.online or w.s.loading:
            w.notify(tr("对话或连接已变化，请重新确认项目"))
            return
        name = dialog.name
        previous = {p["id"] for p in w.s.data["projects"]}
        editor = w.compose.input
        revision = editor.document().revision()
        token = w._project_request = object()

        def failed(error):
            if w._project_request is not token:
                return
            w._project_request = None
            status = getattr(error, "status", 0)
            if not getattr(error, "sent", True) or (400 <= status < 500 and status not in (403, 408, 499)):
                w.notify(str(error))
            else:
                # There is no project receipt endpoint. A matching name alone
                # cannot prove which device created a project.
                w.notify(tr("未确认是否创建“{}”，请先核对项目列表", name))
            w.s.refresh()

        def created(reply):
            if w._project_request is not token:
                return
            pid = reply.get("id") if isinstance(reply, dict) else None
            if not isinstance(pid, str) or not re.fullmatch("[0-9a-f]{32}", pid) or pid in previous:
                failed(tr("未收到有效的项目编号"))
                return
            w._project_request = None
            if (original == _project_context(w.s) and w.s.online and not w.s.loading
                    and not w.s.authorization_lost and not w._project_dialog
                    and not editor.composing and editor.document().revision() == revision):
                w.reveal_chat()
                w.s.new_chat(pid, created=True)
                w.compose.focus_input()
            else:
                w.s.refresh()
            w.notify(tr("已创建项目“{}”", name))

        w.s.api.post("projects", {"name": name}, created, failed)

    return _present(w, "_project_dialog", dialog, submit)


def delete_project(w, project):
    """Confirm the exact project and conversations shown when the menu was opened."""
    if _active(w, "_project_dialog") is not None:
        return
    s = w.s
    original = _project_context(s)
    pid, name = project["id"], project_name(project, s)
    count = project.get("chatCount")

    def unavailable():
        if getattr(w, "_project_request", None) is not None or s.deleting_project():
            return tr("正在等待上一次项目操作的结果")
        if (not s.online or s.loading or s.authorization_lost or s.switching_editor
                or _project_context(s) != original):
            return tr("对话或连接已变化，请重新选择项目")
        if project.get("unscoped"):
            return tr("不能删除无项目工作区")
        if not version(project, "delete", project=True) or type(count) is not int:
            return tr("请升级 Jarvis 服务器后再删除项目")
        current = next((p for p in s.data["projects"] if p["id"] == pid), None)
        if (not current or current.get("unscoped") or current["name"] != project["name"]
                or project_name(current, s) != name
                or current.get("deleteVersion") != project["deleteVersion"] or current.get("chatCount") != count):
            return tr("项目或对话已变化，请重新确认")
        chats = [c for c in s.data["chats"] if c["project"] == pid]
        if len(chats) != count or w.changes.busy(pid) or any(w.changes.busy(c["id"]) for c in chats):
            return tr("项目或对话正在更新，请稍后再试")
        if any(busy(c) or c.get("waiting") or c.get("steering") or c.get("queued", 0) > c.get("pausedQueued", 0)
               or c["id"] in getattr(w, "_branch_tasks", {}) for c in chats):
            return tr("请先停止或完成这个项目中的任务，再删除项目")
        if w.workspace.files.has_edits(pid) or w.workspace.review.has_edits(pid):
            return tr("请先保存或关闭这个项目中未完成的文件编辑和审阅批注")
        return ""

    reason = unavailable()
    if reason:
        w.notify(reason)
        return
    dialog, layout = _dialog(w, tr("删除项目"))
    dialog.setObjectName("deleteProjectDialog")
    title = WrappedLabel(dialog)
    title.setProperty("heading", True)
    title.setTextFormat(Qt.TextFormat.PlainText)
    title.ensurePolished()
    margins = layout.contentsMargins()
    width = dialog.minimumWidth() - margins.left() - margins.right()
    title.setText(tr("删除项目“{}”？", name))
    title.setFixedSize(width, title.heightForWidth(width))
    layout.addWidget(title)
    layout.addWidget(_label(tr("项目内的全部 {} 个对话（含已归档对话）、聊天草稿和已暂停的待发消息都将删除，无法撤销。", count)))
    layout.addWidget(labeled(_label, "服务器上的项目文件夹和文件将保留。", muted=True))
    warning = _label("")
    warning.hide()
    layout.addWidget(warning)
    buttons = QHBoxLayout()
    buttons.addStretch()
    cancel = labeled(_button, "取消", dialog.reject)
    cancel.setObjectName("cancelDeleteProject")
    cancel.setDefault(True)
    buttons.addWidget(cancel)
    remove = labeled(_button, "删除项目", dialog.accept)
    remove.setObjectName("confirmDeleteProject")
    remove.setIcon(icon("trash", 16, "error"))
    remove.setStyleSheet("QPushButton:enabled { color: " + color("error") + "; }")
    buttons.addWidget(remove)
    layout.addLayout(buttons)
    cancel.setFocus()

    def recheck():
        reason = unavailable()
        if reason:
            remove.setEnabled(False)
            warning.setText(reason)
            warning.show()

    def submit(result):
        QObject.disconnect(connection)
        if result != QDialog.DialogCode.Accepted:
            return
        reason = unavailable()
        if reason or not remove.isEnabled():
            w.notify(reason or tr("项目已变化，请重新确认"))
            return
        token = w._project_request = object()

        def finish(message):
            if w._project_request is token:
                w._project_request = None
                w.notify(message)

        s.delete_project(project, lambda: finish(tr("已删除项目“{}”", name)), finish)

    connection = s.changed.connect(recheck)
    return _present(w, "_project_dialog", dialog, submit)


def _projects(w, anchor=None):
    anchor = anchor or w.compose.project
    active = getattr(w, "_project_dialog", None)
    if isinstance(active, ProjectPicker):
        active.close()
        if active.anchor is anchor:
            if w.compose.input.isVisible():
                w.compose.focus_input()
            return
    elif active is not None:
        return _active(w, "_project_dialog")
    s = w.s
    if not s.online or s.loading or s.authorization_lost:
        w.notify(tr("连接服务器后才能切换项目"))
        return
    w.reveal_chat()
    original = _project_context(s)
    projects = s.data["projects"]
    current = dict(s.project())
    choices = {p["id"]: p["name"] for p in projects}
    picker = w._project_dialog = ProjectPicker(w, projects, s.pid)

    def recheck():
        # Keep the popup's keyboard grab through first-send receipts and sync.
        # Closing it here could route the next Return to the message editor.
        live = {p["id"]: p["name"] for p in s.data["projects"]}
        if choices == live:
            return
        for row in range(picker.items.count()):
            item = picker.items.item(row)
            pid = item.data(Qt.UserRole)
            if pid and choices.get(pid) != live.get(pid):
                item.setFlags(Qt.NoItemFlags)
                bind(item, 'toolTip', "项目已变化，请重新打开项目列表")
                if pid == current.get("id") and picker.remove:
                    if picker.remove.hasFocus():
                        picker.query.setFocus(Qt.OtherFocusReason)
                    picker.remove.setEnabled(False)

    def dismissed():
        QObject.disconnect(connection)
        if w._project_dialog is picker:
            w._project_dialog = None
        picker.deleteLater()

    def remove():
        if original != _project_context(s):
            w.notify(tr("对话或连接已变化，请重新选择项目"))
        elif current:
            delete_project(w, current)

    def chosen(pid, unscoped):
        if original != _project_context(s) or not s.online or s.loading or s.authorization_lost:
            w.notify(tr("对话或连接已变化，请重新选择项目"))
        elif not pid:
            _create_project(w)
        elif not any(p["id"] == pid and p["name"] == choices.get(pid)
                     and (p.get("unscoped") is True) == unscoped for p in s.data["projects"]):
            w.notify(tr("项目列表已变化，请重新选择"))
        else:
            # A resize while the menu was open can hide the entire editor.
            w.reveal_chat()
            if pid != s.pid:
                s.new_chat(pid, reroll=bool(s.cid))
            w.compose.focus_input()

    def cancelled():
        if (original == _project_context(s) and w.compose.input.isVisible()
                and not s.loading and not s.authorization_lost):
            w.compose.focus_input()

    connection = s.changed.connect(recheck)
    picker.aboutToHide.connect(dismissed)
    picker.chosen.connect(chosen)
    if picker.remove:
        picker.remove.setEnabled(getattr(w, "_project_request", None) is None)
        picker.delete_current.connect(remove)
    picker.cancelled.connect(cancelled)
    picker.open_at(anchor)
    return picker


def _change_connection(w, parent=None):
    from .. import i18n
    from ..services.connection import save_server
    from .onboarding import setup

    language = i18n._active
    base = setup(parent or w, w.s.api.base)
    # Changing the language takes effect even when the wizard is cancelled.
    settings = getattr(w, "_settings_dialog", None)
    if language != i18n._active:
        if settings is not None:
            settings.refresh_language()
        else:
            w._refresh_shortcuts()
            w.sidebar.refresh_shortcuts()
    if not base:
        return
    if base == w.s.api.base:
        # Rechecking this session must preserve a different next-launch address.
        w.remote.reload_sharing(approved=True)
        if settings is not None and "devices" in settings.pages:
            settings.pages["devices"].refresh_ui()
        w.s.refresh()
        w.s.recheck_account()
        w.notify(tr("已重新验证连接"))
        return
    try:
        save_server(base)
    except (OSError, ValueError):
        QMessageBox.warning(parent or w, tr("更改连接"), tr("未能保存连接，请检查本机配置目录"))
        return
    if settings is not None and "devices" in settings.pages:
        settings.pages["devices"].refresh_pending()
    QMessageBox.information(parent or w, tr("服务器已更改"), tr("重启 Jarvis 后使用新地址。在此之前，消息仍会发往当前服务器。"))


def _login_state(session, *, manual=False, details=False):
    if getattr(session, "authorization_lost", False):
        return tr("设备授权已失效"), tr("重新验证连接")
    if not session.online:
        return tr("等待连接"), tr("重新连接服务器")
    account = (getattr(session, "profile", None) or {}).get("account")
    logged_in = account.get("loggedIn") if isinstance(account, dict) else None
    unknown = getattr(session, "profile_unavailable", False)
    # Keep a confirmed result visible during routine background checks.
    if (manual or unknown) and getattr(session, "profile_refreshing", False):
        return tr("正在确认登录状态"), tr("检查连接与登录")
    if unknown:
        retry = tr("，将自动重试") if details else ""
        return tr("暂时无法确认登录状态") + retry, tr("检查连接与登录")
    if logged_in is True:
        return tr("已登录"), tr("设置连接与登录")
    if logged_in is False:
        return tr("未登录"), tr("连接服务器并登录")
    return tr("正在确认登录状态"), tr("检查连接与登录")


def _channel(w, key, parent=None):
    from .channel_dialog import ChannelDialog

    if _active(w, "_channel_dialog") is not None:
        return
    dialog = w._channel_dialog = ChannelDialog(w, key, parent=parent)
    try:
        dialog.exec()
    finally:
        w._channel_dialog = None
        dialog.deleteLater()


def _settings(w, page=None):
    from .settings import Settings

    dialog = _active(w, "_settings_dialog")
    if dialog is not None:
        if page:
            dialog.select(page)
        return dialog
    return _present(w, "_settings_dialog", Settings(w, page or "general"), lambda _: None)


def _compact(w):
    s = w.s
    chat = s.chat()
    last = chat.get("latestTurn")
    status = chat.get("compact") or {}
    if s.loading or not s.online:
        w.notify(tr("请等待对话连接后再压缩"))
        return
    if not chat.get("canCompact") or not last:
        if status:
            w.notify(status.get("message") or tr("请先查看当前压缩状态"))
        elif s.data.get("queue") or chat.get("status") == "running":
            w.notify(tr("请等任务完成、待发消息处理完毕后再压缩"))
        else:
            w.notify(tr("需要一段已有回复的 Codex 对话"))
        return
    key = (s.cid, last)
    if not hasattr(w, "_compactions"):
        w._compactions = {}
    tickets = w._compactions
    for cid, turn in list(tickets):
        if cid == s.cid and turn != last:
            del tickets[cid, turn]
    if key in tickets:
        _, phase, started = tickets[key]
        if phase == "pending":
            w.notify(tr("正在提交压缩请求"))
            return
        if started != status.get("started"):
            tickets.pop(key)
        elif phase == "accepted":
            s.refresh()
            w.notify(tr("已收到压缩回执，正在更新对话"))
            return
    prompt = QMessageBox(w)
    bind(prompt, 'windowTitle', "压缩上下文")
    prompt.setTextFormat(Qt.TextFormat.PlainText)
    prompt.setText(tr("压缩“{}”的上下文？", chat["title"]))
    prompt.setInformativeText(
        tr("Codex 会将较早的上下文整理成摘要，可能遗漏细节。原消息和附件会保留。"
        "压缩会消耗账号额度。期间可以继续输入，暂时无法发送新消息。")
        + (tr("\n\n上次未收到回执。将用原请求编号核对，如未送达则继续提交。") if key in tickets else ""))
    confirm = prompt.addButton(tr("核对并重试") if key in tickets else tr("开始压缩"), QMessageBox.ButtonRole.AcceptRole)
    cancel = prompt.addButton(tr("取消"), QMessageBox.ButtonRole.RejectRole)
    prompt.setDefaultButton(cancel)
    prompt.exec()
    requested = prompt.clickedButton() == confirm
    prompt.deleteLater()
    if not requested:
        return
    if (s.loading or not s.online or key != (s.cid, s.chat().get("latestTurn"))
            or not s.chat().get("canCompact")):
        w.notify(tr("对话状态已更新，请核对最新消息"))
        return
    request_id = tickets[key][0] if key in tickets else uuid4().hex
    pending = tickets[key] = (request_id, "pending", status.get("started"))

    def received(result):
        if tickets.get(key) != pending:
            return
        tickets[key] = (request_id, "accepted", status.get("started"))
        s.refresh()
        w.notify((result.get("compact") or {}).get("message") or tr("已提交压缩请求"))

    def failed(message):
        # A lost response must never produce a second compaction request.
        if tickets.get(key) != pending:
            return
        tickets[key] = (request_id, "retry", status.get("started"))
        s.refresh()
        w.notify(message + tr("。可再次选择压缩以核对原请求。"))

    s.api.post("compact", dict(chat=s.cid, expectedTurn=last, requestId=request_id), received, failed)


def _meter(layout):
    group = QWidget()
    layout.addWidget(group)
    layout = QVBoxLayout(group)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    heading = _label("", heading=True)
    layout.addWidget(heading)
    bar = QProgressBar()
    bar.setTextVisible(False)
    bar.setFixedHeight(8)
    bar.setStyleSheet(
        "QProgressBar { border: none; border-radius: 4px; background: palette(mid); }"
        "QProgressBar::chunk { border-radius: 4px; background: palette(link); }")
    bar.setRange(0, 1000)
    layout.addWidget(bar)
    detail = _label("", muted=True)
    layout.addWidget(detail)

    def display(percent, label, note):
        heading.setText(label)
        bar.setVisible(percent is not None)
        if percent is not None:
            bar.setAccessibleName(label)
            bar.setValue(max(0, min(1000, round(percent * 10))))
        detail.setText(note)
        detail.setVisible(bool(note))

    return display


def _context(w):
    dialog = _Panel(w, tr("上下文使用情况"), 460)
    layout = dialog.content
    s = w.s
    selected = s.cid
    display = _meter(layout)
    message = _label("", muted=True)
    layout.addWidget(message)
    compact = labeled(_button, "压缩上下文", lambda: dialog.done(2))
    _footer(dialog, compact)

    def update():
        if selected != s.cid:
            dialog.reject()
            return
        chat = s.chat()
        display(*context_usage(chat, s.data.get("turns")))
        status = chat.get("compact") or {}
        message.setText(status.get("message") or "")
        message.setVisible(bool(message.text()))
        compact.setEnabled(bool(chat.get("canCompact") and s.online and not s.loading))
        dialog.fit()

    connection = s.changed.connect(update)
    try:
        update()
        result = dialog.exec()
    finally:
        QObject.disconnect(connection)
        dialog.deleteLater()
    if result == 2 and selected == s.cid:
        _compact(w)


def _navigate(w, action, number=1):
    if action in ("previous", "next"):
        return w.sidebar.select_relative(-1 if action == "previous" else 1)
    if action == "attention":
        # Older servers resolve paused queues only while a chat is open.
        # Anchor at its list position so resolving it cannot restart the cycle.
        current = w.s.chat()
        cursor = attention_rank(current) if not current.get("archived") and attention(current) else ()

        def position(chat):
            rank = attention_rank(chat)
            return chat["id"] == w.s.cid, rank <= cursor, rank

        active = (project_chat(w.s, c) for c in w.s.data["chats"] if not c.get("archived"))
        target = min(filter(attention, active), key=position, default=None)
        if target is None:
            w.notify(tr("没有需要关注的任务"))
            return
        return w.sidebar.open_chat(target)
    rows = w.sidebar.order()
    if action == "recent":
        rows = sorted(rows, key=lambda c: c["updated"], reverse=True)
    if 1 <= number <= len(rows):
        w.sidebar.open_chat(rows[number-1])


def dispatch(w, action, *args):
    if action == "new":
        return _new(w, *args)
    if action == "project":
        return _create_project(w)
    if action == "projects":
        return _projects(w, *args)
    if action in ("previous", "next", "number", "recent", "attention"):
        return _navigate(w, action, *args)
    if action == "settings":
        return _settings(w)
    if action in ("personalization", "shortcuts", "devices"):
        return _settings(w, action)
    if action in ("login", "connection"):
        return _change_connection(w, *args)
    if action == "channel":
        return _channel(w, *args)
    if action in ("limits", "usage"):
        return _settings(w, "account")
    if action == "context":
        return _context(w)
    if action == "compact":
        return _compact(w)
    if action in ("plan", "default"):
        if action == "plan" and not args:
            return w.compose.toggle_plan()
        return w.compose.set_plan(action == "plan" and bool(args[0]))
    if action == "recall":
        return w.compose.recall()
    if action == "find":
        return w.conversation.find()
    if action == "outline":
        return w.conversation.outline()
    if action in ("files", "review", "tasks", "agents"):
        return w.show_panel(action, *args)
    if action in ("commit", "history"):
        return w.show_panel("review", action)
    if action in ("search", "commands", "archive"):
        from . import library
        return library.dispatch(w, action, *args)
    if action in ("stop", "answer", "question", "queue", "fork", "edit", "retry",
                  "implement", "modify"):
        from ..chat import flow
        return flow.dispatch(w, action, *args)
    if action == "attachment":
        from ..chat.attachments import open_attachment
        return open_attachment(w, *args)
    if action == "export":
        from ..workspace.transfer import export_project
        return export_project(w)
    raise ValueError(tr("无法识别的操作"))
