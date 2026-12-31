"""A server-wide, ordered list of display names for new workers."""

from PySide6.QtCore import QObject, Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QDialog, QHBoxLayout, QPlainTextEdit, QVBoxLayout, QWidget
from shiboken6 import isValid

from ...agent_names import MAX_NAME_LENGTH, MAX_NAMES, clean_name, clean_names, name_key
from ..chat.answer_text import TextOnlyEdit
from ..design import color, confirm_action, icon, tool
from ..i18n import bind, labeled, tr
from .actions import NewChatGuard, _ActionRow, _button, _keep_visible, _label
from .setting_controls import caption


def _valid(data):
    if (not isinstance(data, dict) or type(data.get("revision")) is not int
            or not 0 <= data["revision"] < 2**53
            or data.get("maximum") != MAX_NAMES or data.get("maxLength") != MAX_NAME_LENGTH
            or not isinstance(data.get("names"), list)):
        return False
    try:
        return clean_names(data["names"]) == data["names"]
    except ValueError:
        return False


def _limits():
    return tr("最多 {} 个名字，每个名字最多 {} 个字符。", MAX_NAMES, MAX_NAME_LENGTH)


def _parse(text):
    # Blank lines are harmless, but an error should point at the actual
    # line in the editor, not its position in a trimmed list.
    rows = [(i, name.strip()) for i, name in enumerate(text.split("\n"), 1) if name.strip()]
    if len(rows) > MAX_NAMES:
        return None, len(rows), _limits()
    names, seen = [], set()
    for number, value in rows:
        try:
            name = clean_name(value)
        except ValueError:
            return None, len(rows), tr("第 {} 行含有无效字符或超过 {} 个字符。", number, MAX_NAME_LENGTH)
        key = name_key(name)
        if key in seen:
            return None, len(rows), tr("第 {} 行的名字重复了。", number)
        names.append(name)
        seen.add(key)
    return names, len(rows), ""


class AgentNames(QObject):
    """Keep the summary and its editor on the same server revision."""

    def __init__(self, page):
        super().__init__(page)
        self.w = page.w
        self.parent_dialog = page.dialog
        self.s = page.w.s
        self.api = self.s.api
        self.current = self.editor = None
        self.closed = self.supported = False
        self.edit = labeled(_button, "编辑", self._open)
        self.edit.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        self.edit.setObjectName("editAgentNames")
        self.profiles = labeled(_button, "员工档案", self._profiles)
        self.profiles.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        self.profiles.setObjectName("editEmployeeProfiles")
        controls = QWidget()
        controls.setFocusProxy(self.edit)
        buttons = QHBoxLayout(controls)
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        buttons.addWidget(self.edit)
        buttons.addWidget(self.profiles)
        self.summary = page.row("员工名单", controls).note
        self.summary.show()
        self.connection = self.s.changed.connect(self.sync)
        self.sync()

    def sync(self, receipt=None):
        if self.closed:
            return
        if self.s.api is not self.api or self.s.authorization_lost:
            return self.detach()
        data = self.s.data.get("agentNames")
        self.supported = (self.current is not None and data == self.current) or _valid(data)
        if self.supported:
            for update in (data, receipt):
                if update and (self.current is None or update["revision"] > self.current["revision"]):
                    self.current = update
        self._render()
        if self.editor:
            self.editor.sync()

    def _render(self):
        self.edit.setEnabled(self.supported and not self.closed)
        # A legacy server supports the plain list without exposing any profile data.
        self.profiles.setVisible(self._profile_support())
        self.profiles.setEnabled(self._profile_support() and self.edit.isEnabled() and self.s.online
                                 and not self.s.loading)
        if self.closed:
            text = tr("连接已变更")
        elif not self.supported:
            text = tr("请更新 Jarvis 服务器") if self.s.online else tr("等待服务器连接")
        else:
            names = self.current["names"]
            text = tr("{} 个名字", len(names)) if names else tr("自动命名")
        self.summary.setText(text)
        self.edit.setAccessibleDescription(tr("{} · {}", tr("员工名单"), text))

    def _profile_support(self):
        revision = self.s.data.get("employeeRevision")
        return type(revision) is int and 0 <= revision < 2**53

    def _profiles(self):
        self.sync()
        if not self._profile_support() or not self.profiles.isEnabled() or self.editor:
            return
        from ..office.employees import edit
        edit(self.w, self.parent_dialog)

    def refresh_ui(self):
        self._render()
        if self.editor:
            self.editor.refresh_ui()

    def _open(self):
        self.sync()
        if not self.edit.isEnabled() or self.editor:
            return
        self.editor = _Editor(self)
        self.editor.finished.connect(self._finished)
        self.editor.open()

    def _finished(self):
        self.editor.deleteLater()
        self.editor = None

    def can_close(self):
        profiles = getattr(self.w, "_employees_dialog", None)
        if (profiles and isValid(profiles) and profiles.parentWidget() is self.parent_dialog
                and not profiles.close()):
            return False
        return self.editor is None or self.editor.close()

    def detach(self):
        if not self.closed:
            self.closed = True
            QObject.disconnect(self.connection)
            profiles = getattr(self.w, "_employees_dialog", None)
            if profiles and isValid(profiles) and profiles.parentWidget() is self.parent_dialog:
                profiles.done(QDialog.Rejected)
            if self.editor:
                self.editor.done(QDialog.Rejected)
            self.current = None
            self.refresh_ui()


class _Editor(QDialog):
    def __init__(self, owner):
        super().__init__(owner.parent_dialog)
        self.owner, self.s = owner, owner.s
        self.snapshot = owner.current
        self.pending = self.recheck_after = None
        self.conflict = False
        self.notice = ""
        self.setObjectName("agentNamesDialog")
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        bind(self, "windowTitle", "员工名单")
        area = self.screen().availableGeometry()
        self.setMinimumSize(min(380, area.width() - 36), min(324, area.height() - 70))
        self.resize(min(484, area.width() - 36), min(430, area.height() - 70))
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 19, 22, 18)
        root.setSpacing(12)
        header = QHBoxLayout()
        header.setSpacing(14)
        self.note = caption()
        header.addWidget(self.note, 1)
        self.count = _label("", muted=True)
        self.count.setWordWrap(False)
        header.addWidget(self.count, 0, Qt.AlignTop)
        root.addLayout(header)

        self.remote = QPlainTextEdit()
        self.remote.setReadOnly(True)
        self.remote.setTabChangesFocus(True)
        self.remote.setMinimumHeight(52)
        self.remote.setObjectName("serverAgentNames")
        bind(self.remote, "accessibleName", "其他设备保存的版本")
        bind(self.remote, "placeholderText", "自动命名")
        self.remote.hide()
        root.addWidget(self.remote, 1)
        self.field = TextOnlyEdit()
        self.field.setObjectName("agentNames")
        bind(self.field, "accessibleName", "员工名单")
        bind(self.field, "placeholderText", "自动命名")
        self.field.setTabChangesFocus(True)
        self.field.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.field.setMinimumHeight(76)
        self.field.setStyleSheet("QPlainTextEdit { padding: 9px 11px; border-radius: 10px; }")
        self.field.setPlainText("\n".join(self.snapshot["names"]))
        self.field.textChanged.connect(self._edited)
        self.field.compositionChanged.connect(self._render)
        root.addWidget(self.field, 2)
        self.feedback = caption(secondary=True)
        root.addWidget(self.feedback)
        actions = _ActionRow()
        self.clear = tool("trash", tr("清空"), lambda: self._replace(""))
        self.clear.setObjectName("clearAgentNames")
        self.restore = tool("restore", tr("还原"), self._restore)
        self.restore.setObjectName("restoreAgentNames")
        cancel = labeled(_button, "取消", self.reject)
        self.save = _button("", self._save, True)
        self.save.setMinimumWidth(74)
        self.save.setObjectName("saveAgentNames")
        for button in (cancel, self.save):
            button.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        for button in (self.clear, self.restore, self.save):
            NewChatGuard(button, lambda: (self.s.connection_epoch, self.snapshot, self.field.message_text()))
        actions.row.addWidget(self.clear)
        actions.row.addWidget(self.restore)
        actions.row.addStretch()
        actions.row.addWidget(cancel)
        actions.row.addWidget(self.save)
        root.addWidget(actions)
        self.refresh_ui()
        self.field.setFocus(Qt.OtherFocusReason)

    def showEvent(self, event):
        super().showEvent(event)
        _keep_visible(self)

    def _replace(self, text):
        # A clear or restore remains one undoable edit until Save is clicked.
        cursor = self.field.textCursor()
        cursor.select(QTextCursor.Document)
        cursor.insertText(text)
        cursor.movePosition(QTextCursor.Start)
        self.field.setTextCursor(cursor)
        self.field.setFocus()

    def _restore(self):
        if self.restore.isEnabled():
            self._replace("\n".join(self.snapshot["names"]))

    def _edited(self):
        self.notice = ""
        self._render()

    def sync(self):
        if self.pending and self.pending["epoch"] != self.s.connection_epoch:
            self.pending = None
            self.notice = "未能保存，请核对后重试"
        if self.recheck_after is not None and self.s.state_applied > self.recheck_after:
            self.recheck_after = None
        latest = self.owner.current
        if latest is not self.snapshot:
            # Even an empty line can be an in-progress edit. Do not replace
            # a live selection or a composition when another device saves.
            clean = (not self.field.composing and not self.pending
                     and self.field.message_text() == "\n".join(self.snapshot["names"]))
            self.snapshot = latest
            self.notice = ""
            self.recheck_after = None
            if clean:
                self.field.setPlainText("\n".join(latest["names"]))
            self.conflict = not clean
            self.remote.setPlainText("\n".join(latest["names"]) if self.conflict else "")
        self._render()

    def refresh_ui(self):
        self.clear.setIcon(icon("trash", 17, "muted"))
        self.restore.setIcon(icon("restore", 17, "muted"))
        self.remote.setStyleSheet("QPlainTextEdit { padding: 8px 10px; border-radius: 10px; background: "
                                  + color("code") + "; }")
        self._render()

    def _render(self):
        value = self.field.message_text()
        names, count, error = _parse(value)
        dirty = names != self.snapshot["names"]
        if not dirty and not self.field.composing:
            self.conflict = False
        conflict = self.conflict
        self.remote.setVisible(conflict)
        self.note.setText(tr("上方是服务器版本，下方是你的编辑。保存将替换服务器版本。") if conflict
                          else tr("每行一个名字。要改名并保留原档案，请在员工档案中修改。") if self.owner._profile_support()
                          else tr("每行一个名字。新员工按顺序使用空闲的名字，没有可用名字时自动命名。"))
        self.count.setText(f"{count} / {MAX_NAMES}")
        idle = not self.pending and not self.field.composing
        self.field.setReadOnly(bool(self.pending))
        self.clear.setEnabled(idle and bool(value))
        self.restore.setEnabled(idle and dirty and self.recheck_after is None)
        self.restore.setAccessibleName(tr("采用服务器版本") if conflict else tr("还原"))
        self.restore.setToolTip(tr("采用服务器版本") if conflict else tr("放弃本次修改"))
        self.save.setText(tr("保存我的版本") if conflict else tr("保存"))
        self.save.setEnabled(idle and dirty and not error and self.recheck_after is None
                             and self.owner.supported and self.s.online)
        tone = "muted"
        if error:
            message, tone = error, "error"
        elif not self.s.online:
            message = tr("等待服务器连接")
        elif not self.owner.supported:
            message = tr("请更新 Jarvis 服务器")
        elif self.pending:
            message = tr("正在保存…")
        elif self.recheck_after is not None:
            message = tr("正在确认上一次操作")
        elif self.notice:
            message, tone = tr(self.notice), "permission"
        else:
            message = _limits()
        self.feedback.setText(message)
        style = "font-size: 13px; color: " + color(tone) + ";"
        if self.feedback.styleSheet() != style:
            self.feedback.setStyleSheet(style)
        self.field.setAccessibleDescription(self.note.text() + "\n" + message)

    def reject(self):
        if self.field.composing:
            return
        if _parse(self.field.message_text())[0] != self.snapshot["names"]:
            checking = self.pending or self.recheck_after is not None
            note = tr("保存结果尚未确认，关闭后请重新打开核对。") if checking else tr("放弃并退出会丢失本次未保存的内容。")
            if not confirm_action(self, tr("员工名单"), note, tr("关闭") if checking else tr("放弃更改"),
                                  cancel=tr("继续编辑")):
                return
            if not isValid(self) or self.owner.editor is not self:
                return
        super().reject()

    def _save(self):
        previous = self.snapshot
        self.owner.sync()
        if self.owner.editor is not self or previous is not self.snapshot or not self.save.isEnabled():
            return
        names = _parse(self.field.message_text())[0]
        if self.owner._profile_support():
            kept = {name_key(name) for name in names}
            removed = sum(name_key(name) not in kept for name in previous["names"])
            if removed:
                epoch = self.s.connection_epoch
                if not confirm_action(self, tr("员工名单"), tr("继续保存将删除 {} 份员工档案。改名并保留档案请使用员工档案。", removed),
                                      tr("删除并保存"), cancel=tr("继续编辑")):
                    return
                if not isValid(self) or self.owner.editor is not self:
                    return
                self.owner.sync()
                if (self.owner.editor is not self or self.snapshot is not previous or not self.save.isEnabled()
                        or self.s.connection_epoch != epoch or _parse(self.field.message_text())[0] != names):
                    return
        body = {"revision": previous["revision"], "names": names}
        ticket = self.pending = {"epoch": self.s.connection_epoch}
        self.notice = ""
        self._render()

        def received(data, error=None):
            if not isValid(self) or self.owner.editor is not self or self.pending is not ticket:
                return
            self.pending = None
            if ticket["epoch"] != self.s.connection_epoch:
                self.notice = "未能保存，请核对后重试"
                return self.owner.sync()
            saved = _valid(data) and data["names"] == names and data["revision"] > body["revision"]
            if saved:
                self.owner.sync(data)
            elif self.snapshot["revision"] == body["revision"]:
                status = getattr(error, "status", None)
                if status == 409 or error is None or (not status and getattr(error, "sent", False)):
                    self.recheck_after = self.s.state_started
                self.notice = "未能保存，请核对后重试"
            if self.owner.editor is not self:
                return
            if self.snapshot["names"] == names:
                self.accept()
            else:
                self._render()
            self.s.refresh()

        self.owner.api.post("agents/names", body, received, lambda error: received(None, error))
