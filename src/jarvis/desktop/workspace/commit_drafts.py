"""Inspect local Git messages even when the original project has no staged changes."""

from collections import Counter

from PySide6.QtCore import QEvent, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QGridLayout, QHBoxLayout, QLabel, QMessageBox,
    QPlainTextEdit, QPushButton, QVBoxLayout,
)


from ..i18n import bind, labeled, tr
def _projects(session, messages):
    names = {p["id"]: p["name"] for p in session.data["projects"]}
    titles = {pid: names.get(pid, tr("原项目不可用")) for pid in messages}
    counts = Counter(titles.values())
    for pid in sorted(titles, key=lambda key: key != session.pid):
        title = titles[pid]
        if pid not in names or counts[title] > 1:
            # Some imported projects share a name. Keep the ID visible even
            # when the end of a long name is clipped in the selector.
            length = 6
            while length < len(pid) and sum(key.endswith(pid[-length:]) for key in titles) > 1:
                length += 1
            title = f"{pid[-length:]} · {title}"
        yield pid, title


class _Project(QComboBox):
    def initStyleOption(self, option):
        super().initStyleOption(option)
        option.currentText = self.fontMetrics().elidedText(
            option.currentText, Qt.ElideMiddle, max(0, self.width() - 34))


class CommitDrafts(QDialog):
    def __init__(self, tools):
        super().__init__(tools.w)
        self.owner = tools
        self._selected = self._ticket = self._confirm = None
        self._held = None
        self._projects = []
        self._notices = []
        self.setObjectName("gitDraftManager")
        bind(self, 'windowTitle', "Git 提交说明")
        if tools.conflicts:
            area = tools.w.screen().availableGeometry()
            self.resize(min(720, area.width() - 32), min(405, area.height() - 56))
        else:
            self.resize(550, 330)
        body = QVBoxLayout(self)
        body.setContentsMargins(16, 16, 16, 16)
        body.setSpacing(12)
        top = QHBoxLayout()
        top.addWidget(labeled(QLabel, "项目"))
        self.project = _Project()
        bind(self.project, 'accessibleName', "选择项目")
        self.project.setObjectName("gitDraftProject")
        self.project.view().setTextElideMode(Qt.ElideMiddle)
        self.project.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.project.setMinimumContentsLength(6)
        top.addWidget(self.project, 1)
        self.status = QLabel()
        self.status.setObjectName("gitDraftStatus")
        self.status.setProperty("muted", True)
        top.addWidget(self.status)
        body.addLayout(top)
        self._panes = QGridLayout()
        self._panes.setVerticalSpacing(5)
        self._panes.setColumnStretch(0, 1)
        body.addLayout(self._panes, 1)

        def pane(column, label, name):
            header = QHBoxLayout()
            title = QLabel(label)
            header.addWidget(title)
            header.addStretch()
            self._panes.addLayout(header, 0, column)
            editor = QPlainTextEdit()
            editor.setReadOnly(True)
            editor.setMinimumHeight(104)
            editor.setAccessibleName(label)
            editor.setObjectName(name)
            self._panes.addWidget(editor, 1, column)
            return header, title, editor

        self._left, self._edit_title, self.text = pane(0, tr("本次编辑"), "gitDraftText")
        right, self._saved_title, self.saved = pane(1, tr("本机版本"), "gitDraftSavedText")
        self.notice = QLabel()
        self.notice.setObjectName("notice")
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setWordWrap(True)
        body.addWidget(self.notice)
        row = self._actions = QHBoxLayout()
        body.addLayout(row)

        def button(name, text, layout=row):
            control = QPushButton(text)
            control.setObjectName(name)
            control.setAutoDefault(False)
            layout.addWidget(control)
            return control

        self.remove = button("gitDraftDelete", tr("删除说明"))
        self.remove.setProperty("flat", True)
        self._bind(self.remove, self._delete)
        row.addStretch()
        self.retry = button("gitDraftRetry", tr("重新读取"))
        self._bind(self.retry, self._recheck)
        self.copy = button("gitDraftCopy", tr("复制说明"))
        self._bind(self.copy, lambda: self._copy(0))
        self.saved_copy = button("gitDraftSavedCopy", tr("复制"), right)
        bind(self.saved_copy, 'accessibleName', "复制本机版本")
        self._bind(self.saved_copy, lambda: self._copy(1))
        button("gitDraftClose", tr("关闭")).clicked.connect(self.reject)
        self.project.currentIndexChanged.connect(self.refresh)
        self.finished.connect(self._dismiss)
        self.refresh()
        self._focus_text()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.MouseButtonDblClick and event.button() == Qt.LeftButton:
            return True
        if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.LeftButton:
            # Dragging back over the button emits pressed again.
            self._held = self._target()
        elif event.type() == QEvent.Type.MouseButtonRelease:
            self._held = None
        return False

    def _bind(self, button, action):
        ticket = None

        def arm():
            nonlocal ticket
            ticket = self._held or self._target()

        def fire():
            nonlocal ticket
            pressed, ticket = ticket, None
            if (pressed and pressed is self._target() and self.isVisible()
                    and button.isVisible() and button.isEnabled() and not self._confirm):
                action()

        button.installEventFilter(self)
        button.pressed.connect(arm)
        button.clicked.connect(fire)

    def _dismiss(self):
        self._ticket = None
        if self._confirm:
            self._confirm.reject()

    def _context(self, messages):
        tools, pid = self.owner, self.project.currentData()
        if pid in messages:
            s = tools.w.s
            saved = tools.snapshot.records.get(pid) if tools.snapshot else None
            return (pid, messages[pid], saved, tools.drafts.get(pid), pid in tools.uncertain,
                    pid in tools.conflicts, tools.read_error,
                    id(tools.snapshot), s.api, s.pid, s.cid, s.navigation, self.project.currentText())

    def _target(self):
        if (self.owner.dialog is self and self.owner._draft_access()
                and self._selected == self._context(self.owner.messages())):
            return self._ticket

    @staticmethod
    def _texts(selected):
        _, text, saved, edit, _, conflict = selected[:6]
        if conflict:
            return (edit if edit and edit.strip() else ""), saved or ""
        return text, ""

    def _focus_text(self):
        (self.saved if self.text.document().isEmpty() else self.text).setFocus()

    def _display(self, selected):
        pid, _, _, _, _, conflict, read_error = selected[:7]
        previous = self._selected
        if not previous or previous[5] != conflict:
            for widget in (self._edit_title, self._saved_title, self.saved, self.saved_copy):
                widget.setVisible(conflict)
            self._panes.setColumnStretch(1, int(conflict))
            if conflict:
                self._left.addWidget(self.copy)
            elif previous:
                self._actions.insertWidget(self._actions.count() - 1, self.copy)
        self._saved_title.setText(tr("上次读取") if read_error else tr("本机版本"))
        self.saved.setPlaceholderText(tr("上次读取时无记录") if read_error else tr("本机说明已删除"))
        self.text.setPlaceholderText(tr("本次编辑已清空") if conflict else "")
        self.text.setAccessibleName(tr("本次编辑") if conflict else tr("Git 提交说明"))
        self.saved.setAccessibleName(tr("上次读取的本机版本") if read_error else tr("本机版本"))
        self.copy.setAccessibleName(tr("复制本次编辑") if conflict else tr("复制说明"))
        self.saved_copy.setAccessibleName(tr("复制上次读取的本机版本") if read_error else tr("复制本机版本"))
        before = self._texts(previous) if previous and previous[0] == pid else (None, None)
        current = self._texts(selected)
        for i, (editor, button) in enumerate(((self.text, self.copy), (self.saved, self.saved_copy))):
            text = current[i]
            if text != before[i]:
                editor.setPlainText(text)
            button.setEnabled(bool(text))
            button.setText(tr("复制") if conflict else tr("复制说明"))
            # Reserve the extra character so feedback fits even before relayout.
            button.setMinimumWidth(
                button.sizeHint().width() + button.fontMetrics().horizontalAdvance(tr("已"))
                if conflict else 0)
        self.retry.setVisible(bool(read_error))
        self.remove.setEnabled(not read_error)
        self.remove.setText(tr("放弃本次修改") if conflict else tr("删除说明"))

    def refresh(self):
        if not self.owner._draft_access() or not (messages := self.owner.messages()):
            self.text.clear()
            self.saved.clear()
            self.project.setToolTip("")
            self.reject()
            return
        items = list(_projects(self.owner.w.s, messages))
        if items != self._projects:
            self._projects = items
            last, pos = self.project.currentData(), self.project.currentIndex()
            with QSignalBlocker(self.project):
                self.project.clear()
                for pid, name in items:
                    self.project.addItem(name, pid)
                    self.project.setItemData(self.project.count() - 1, name, Qt.ToolTipRole)
                index = self.project.findData(last)
                self.project.setCurrentIndex(index if index >= 0 else max(0, min(pos, len(items) - 1)))
        selected = self._context(messages)
        if self._selected == selected:
            return
        self._dismiss()
        self._display(selected)
        self._selected, self._ticket = selected, object()
        self.project.setToolTip(self.project.currentText())
        _, text, saved, edit, uncertain, conflict, read_error = selected[:7]
        cleared = saved is not None and edit is not None and not edit.strip()
        notices = self._notices = []
        if read_error:
            bind(self.status, 'text', "未能核对")
            notices.append(tr("本机说明读取失败，当前内容可能已过期。"))
        elif conflict:
            bind(self.status, 'text', "编辑有冲突")
            if not cleared:
                notices.append(tr("要保留本次编辑，请先复制。"))
        elif cleared:
            bind(self.status, 'text', "上次保留的版本")
            notices.append(tr("本次编辑已清空，正在显示上次保留的说明。"))
        else:
            self.status.setText(tr("已保留在本机") if saved == text else tr("本次编辑，未保存"))
        if uncertain:
            notices.append(tr("上次提交结果未确认，请先核对提交历史。"))
        self._notice()

    def _notice(self, message=""):
        self.notice.setText("\n".join(filter(None, [message, *self._notices])))
        self.notice.setVisible(bool(self.notice.text()))

    def _copy(self, side):
        text = self._texts(self._selected)[side]
        if text:
            QApplication.clipboard().setText(text)
            buttons = (self.copy, self.saved_copy)
            bind(buttons[1 - side], 'text', "复制")
            bind(buttons[side], 'text', "已复制")

    def _recheck(self, error=""):
        pid, snapshot = self._selected[0], self.owner.snapshot
        self.owner.recheck_drafts(self)
        self.refresh()
        if self.owner.dialog is not self or not self.isVisible():
            return
        if error and not self.owner.read_error:
            if snapshot != self.owner.snapshot:
                error = (tr("其他窗口已更新，操作已取消。") if pid == self._selected[0]
                         else tr("原说明已移除，已显示其他项目。"))
            self._notice(error)
        self._focus_text()

    def _delete(self):
        if self._confirm or self.owner.read_error:
            return
        ticket = self._ticket
        _, _, saved, edit, _, conflict = self._selected[:6]
        box = self._confirm = QMessageBox(self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        name = self.fontMetrics().elidedText(self.project.currentText(), Qt.ElideMiddle, 270)
        if conflict:
            bind(box, 'windowTitle', "放弃本次修改")
            box.setText(tr("放弃「{}」的本次修改？", name))
            if saved is None:
                box.setInformativeText(tr("本机说明已删除，放弃后无法找回本次修改。要保留请先取消并复制。"))
            elif edit is not None and not edit.strip():
                box.setInformativeText(tr("将撤销本次清空，保留最新的本机说明。"))
            else:
                box.setInformativeText(tr("将保留最新的本机说明。要保留本次修改，请先取消并复制。"))
        else:
            bind(box, 'windowTitle', "删除提交说明")
            box.setText(tr("删除「{}」的 Git 提交说明？", name))
            box.setInformativeText(tr("同时移除本次编辑和本机副本。提交记录和暂存区不变。"))
        apply = box.addButton(self.remove.text(), QMessageBox.ButtonRole.DestructiveRole)
        apply.setObjectName("gitDraftConfirm")
        cancel = box.addButton(tr("取消"), QMessageBox.ButtonRole.RejectRole)
        cancel.setObjectName("gitDraftCancel")
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)

        def finish():
            if self._confirm is not box:
                return
            self._confirm = None
            box.deleteLater()
            if box.clickedButton() is not apply or self._target() is not ticket:
                return
            try:
                action = self.owner.use_saved if conflict else self.owner.remove_message
                action(*self._selected[:2])
            except ValueError as error:
                if self._target() is ticket:
                    self._recheck(str(error))
            else:
                self.refresh()
                self.text.setFocus()

        box.finished.connect(finish)
        box.open()
