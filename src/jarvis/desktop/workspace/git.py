"""Version-pinned Git actions, local commits and first-parent history."""
from __future__ import annotations

import re

from PySide6.QtCore import QDateTime, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QInputMethodEvent, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton, QSizePolicy,
    QSplitter, QVBoxLayout, QWidget,
)

from .._selection import bind_selection, selected_row
from ..i18n import bind, tr
from ..design import protect_ime, tool
from ..services import local_drafts as storage
from .commit_drafts import CommitDrafts
from .diff import DiffView


def _label(text="", muted=False):
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setProperty("muted", muted)
    label.setText(text)
    return label


def _button(text, callback, primary=False):
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.setProperty("primary", primary)
    button.clicked.connect(callback)
    return button


class _Preview(QWidget):
    """Keep paths, diff bodies and annotations tied to the same snapshot."""

    def __init__(self, w):
        super().__init__()
        self.items = QComboBox()
        bind(self.items, 'accessibleName', "选择改动文件")
        self.items.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.items.setMinimumContentsLength(10)
        self.items.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.diff = DiffView(w)
        self.note = _label(muted=True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.items)
        layout.addWidget(self.note)
        layout.addWidget(self.diff, 1)
        self.index = -1
        self.files = []
        self.items.activated.connect(self._select)
        self.reset()

    def can_leave(self):
        return self.index < 0 or self.diff.can_leave()

    def reset(self, files=(), commit="", note=""):
        if self.index >= 0:
            # Reset also retires a discarded annotation when the next read
            # returns the same commit and path.
            self.diff.clear()
        self.files = files
        self.commit = commit
        self.index = -1
        self.summary = note
        self.note.setText(note)
        self.note.setVisible(bool(note))
        self.items.clear()
        self.items.setVisible(bool(files))
        self.diff.setVisible(bool(files))
        for file in files:
            label = {"A": tr("新增"), "D": tr("删除"), "M": tr("修改")}.get(file["status"], tr("改动"))
            self.items.addItem(f"{label}   {file['path']}    +{file['additions']}  −{file['deletions']}")
        if files:
            self._select(0)

    def _select(self, index):
        if not 0 <= index < len(self.files) or index == self.index:
            return
        if not self.can_leave():
            self.items.setCurrentIndex(self.index)
            return
        self.index = index
        file = self.files[index]
        self.items.setToolTip(file["path"])
        # An EOL-only change has no line rows. Keep the server's explanation
        # visible in the commit and history dialogs, alongside any page warning.
        self.note.setText("\n".join(filter(None, (self.summary, file.get("note")))))
        self.note.setVisible(bool(self.note.text()))
        if self.commit:
            self.diff.set_file(dict(file, commit=self.commit), "commit")
        else:
            self.diff.set_file(file, "staged")


class _Dialog(QDialog):
    def __init__(self, tools, pid, title):
        super().__init__(tools.parent)
        self.tools, self.pid = tools, pid
        self.w = tools.w
        self.setWindowTitle(title)
        self.preview = _Preview(self.w)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(18, 16, 18, 16)
        self.body.setSpacing(10)
        self.feedback = _label()
        self.feedback.setObjectName("notice")
        self.feedback.hide()
        self.finished.connect(self._closed)

    def _closed(self):
        self.tools.dialog = None
        self.tools.parent.update_draft_button()
        self.deleteLater()

    def reject(self):
        if self.preview.can_leave():
            super().reject()

    def current(self):
        return self.tools.dialog is self and self.pid == self.w.s.pid

    def report(self, text):
        self.feedback.setText(text)
        self.feedback.setVisible(bool(text))


class _Message(QPlainTextEdit):
    compositionChanged = Signal()
    composing = False
    _selection = None

    def inputMethodEvent(self, event):
        if self.isReadOnly():
            event.ignore()
            return
        cursor, doc = self.textCursor(), self.document()
        saved = self._selection
        preedit = bool(event.preeditString())
        if event.commitString() or event.replacementStart() or event.replacementLength():
            saved = None
        elif not self.composing and preedit and cursor.hasSelection():
            saved = (cursor.anchor(), cursor.position(), cursor.selectedText(),
                     doc.characterCount() - abs(cursor.position() - cursor.anchor()))
        elif saved and (self._revision != doc.revision() or cursor.hasSelection()
                        or cursor.position() != min(saved[:2])):
            saved = None
        self._selection = None
        self.composing = True
        super().inputMethodEvent(event)
        # Qt temporarily removes the selection for candidate text. Until the
        # replacement is committed, the in-memory draft keeps its original.
        cursor = self.textCursor()
        if (saved and doc.characterCount() == saved[3] and not cursor.hasSelection()
                and cursor.position() == min(saved[:2])):
            if preedit:
                self._selection = saved
                self._revision = doc.revision()
            else:
                cursor.joinPreviousEditBlock()
                cursor.insertText(saved[2])
                cursor.endEditBlock()
                cursor.setPosition(saved[0])
                cursor.setPosition(saved[1], QTextCursor.MoveMode.KeepAnchor)
                self.setTextCursor(cursor)
        self.composing = preedit
        self.compositionChanged.emit()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        if self.composing:
            self.inputMethodEvent(QInputMethodEvent())


class _Commit(_Dialog):
    def __init__(self, tools, pid, changes):
        super().__init__(tools, pid, tr("提交暂存的改动"))
        room = self.w.screen().availableGeometry()
        self.resize(min(720, room.width() - 32), min(590, room.height() - 56))
        self.changes = changes
        self.details = _label()
        self.details.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.details.setProperty("heading", True)
        self.body.addWidget(self.details)
        hint = tr("仅在服务器的本地仓库中提交，未暂存的改动会保留。")
        compact = self.height() < 530
        if compact:
            self.body.setContentsMargins(14, 8, 14, 8)
            self.body.setSpacing(3)
        else:
            self.body.addWidget(_label(hint, True))
        self.body.addWidget(self.preview, 1)
        row = QHBoxLayout()
        row.addWidget(_label(tr("提交说明")))
        row.addStretch()
        self.suggest = _button(tr("根据文件名填写"), self._suggest)
        self.suggest.setProperty("flat", True)
        row.addWidget(self.suggest)
        self.body.addLayout(row)
        self.message = _Message()
        self.message.setObjectName("commitMessage")
        bind(self.message, 'accessibleName', "提交说明")
        bind(self.message, 'placeholderText', "简要描述这次改动")
        self.message.setMaximumHeight(min(96, max(56, self.height() - 390)))
        protect_ime(self.message)
        self.message.setPlainText(tools.drafts.get(pid, ""))
        self.body.addWidget(self.message)
        self.body.addWidget(self.feedback)
        controls = QHBoxLayout()
        self.count = _label(muted=True)
        controls.addWidget(self.count)
        controls.addStretch()
        self.check = _button(tr("重新核对"), self._reload)
        self.check.hide()
        controls.addWidget(self.check)
        controls.addWidget(_button(tr("取消"), self.reject))
        self.submit = _button(tr("提交"), self._submit, True)
        self.submit.setObjectName("commitSubmit")
        self.submit.setToolTip(tr("提交已暂存的改动（Ctrl / ⌘ + Enter）") + ("\n" + hint if compact else ""))
        controls.addWidget(self.submit)
        self.body.addLayout(controls)
        self.message.textChanged.connect(self._update)
        self.message.compositionChanged.connect(self._update)
        self.message.setFocus()
        self._show_snapshot(changes)

    def _show_snapshot(self, changes):
        self.changes = changes
        files = changes.get("staged", [])
        self.details.setText(tr("{}   ·   {} 个已暂存文件   ·   {} <{}>", changes['branch'], len(files), changes['name'], changes['email']))
        self.preview.reset(files)
        reason = changes.get("commitBlock") or changes.get("blocked")
        self.ready = bool(changes.get("canCommit") and files and not reason)
        self.check.setVisible(not self.ready)
        if not self.ready:
            self.report(reason or tr("没有可提交的文件"))
        elif self.pid in self.tools.uncertain:
            self.report(tr("上次提交的结果未确认。再次提交前，请先核对提交历史和暂存区。"))
        elif self.tools.read_error:
            self.report(tr("暂时无法核对本机提交说明，请先核对暂存区和提交历史。"))
        elif self.tools._saved().get(self.pid) == self.tools.drafts.get(self.pid, ""):
            self.report(tr("已载入本机提交说明，提交前请核对暂存区和提交历史。"))
        else:
            self.report("")
        self._update()

    def _update(self):
        if self.message.composing:
            self.suggest.setEnabled(False)
            self.submit.setEnabled(False)
            return
        text = self.message.document().toRawText().replace("\u2029", "\n")
        self.tools.drafts[self.pid] = text
        self.count.setText(f"{len(text)} / 8000")
        self.suggest.setEnabled(not text.strip() and self.ready)
        self.submit.setEnabled(bool(self.ready and text.strip() and len(text) <= 8000))

    def _suggest(self):
        files = self.changes["staged"]
        file = files[0]
        verb = {"A": tr("添加"), "D": tr("删除")}.get(file["status"], tr("更新"))
        suffix = tr(" 等 {} 个文件", len(files)) if len(files) > 1 else ""
        self.message.setPlainText(f"{verb if not suffix else tr('更新')} {file['path'].split('/')[-1]}{suffix}")
        self.message.selectAll()
        self.message.setFocus()

    def _reload(self):
        if not self.current() or not self.preview.can_leave():
            return
        self.check.setEnabled(False)
        # The response replaces this preview. Do not let the user add another
        # annotation after the discard check while the old snapshot is visible.
        self.preview.setEnabled(False)
        self.report(tr("正在读取最新暂存区…"))

        def ready(result):
            if self.current():
                self.check.setEnabled(True)
                self.preview.setEnabled(True)
                self._show_snapshot(result)

        def failed(message):
            if self.current():
                self.check.setEnabled(True)
                self.preview.setEnabled(True)
                self.report(message)

        self.w.s.api.get("git", {"project": self.pid}, ready, failed)

    def _submit(self):
        if (not self.submit.isEnabled() or self.message.composing
                or not self.current() or not self.tools.available(self.pid)):
            return
        if (not self.preview.can_leave() or not self.current() or not self.submit.isEnabled()
                or self.message.composing or not self.tools.available(self.pid)):
            return
        self.ready = False
        self.message.setReadOnly(True)
        self.preview.setEnabled(False)
        self._update()
        self.report(tr("正在提交…"))
        text = self.tools.drafts[self.pid]
        snapshot = self.tools.snapshot
        api = self.w.s.api

        def finished(error):
            if error:
                self.tools.uncertain.add(self.pid)
            else:
                self.tools.uncertain.discard(self.pid)
                notice = self.tools.committed(self.pid, text, snapshot, api)
                if self.current():
                    self.accept()
                return notice
            if not self.current():
                return
            self.message.setReadOnly(False)
            self.preview.setEnabled(True)
            self.check.show()
            self.report(error + tr("  请先核对提交历史和暂存区。"))

        self.tools.write(dict(project=self.pid, action="commit", version=self.changes["version"],
                              message=text.strip()), finished)

    def keyPressEvent(self, event):
        if (self.message.hasFocus() and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                and event.modifiers() == Qt.KeyboardModifier.ControlModifier):
            if not event.isAutoRepeat():
                self._submit()
            event.accept()
            return
        super().keyPressEvent(event)


class _History(_Dialog):
    def __init__(self, tools, pid):
        super().__init__(tools, pid, tr("提交历史"))
        self.resize(930, 600)
        self.heading = _label(tr("正在读取提交历史…"), True)
        top = QHBoxLayout()
        top.addWidget(self.heading, 1)
        top.addWidget(tool("refresh", tr("刷新历史"), self.reload))
        self.body.addLayout(top)
        self.body.addWidget(self.feedback)
        self.entries = QListWidget()
        bind(self.entries, 'accessibleName', "最近的提交")
        self.entries.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.entries.setMinimumWidth(175)
        split = QSplitter()
        split.setChildrenCollapsible(False)
        split.addWidget(self.entries)
        right = QWidget()
        layout = QVBoxLayout(right)
        layout.setContentsMargins(12, 0, 0, 0)
        self.subject = _label()
        self.subject.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.subject.setProperty("heading", True)
        layout.addWidget(self.subject)
        self.meta = _label(muted=True)
        self.meta.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.meta)
        layout.addWidget(self.preview, 1)
        split.addWidget(right)
        split.setSizes([260, 620])
        self.body.addWidget(split, 1)
        buttons = QHBoxLayout()
        self.copy = _button(tr("复制提交编号"), self._copy)
        self.copy.setEnabled(False)
        buttons.addWidget(self.copy)
        buttons.addStretch()
        buttons.addWidget(_button(tr("关闭"), self.reject))
        self.body.addLayout(buttons)
        bind_selection(self.entries, self._select)
        self.ticket = None
        self._changing = False
        self.index = -1
        self.rows = []

    def _copy(self):
        if 0 <= self.index < len(self.rows) and selected_row(self.entries) == self.index:
            QApplication.clipboard().setText(self.rows[self.index]["id"])
            bind(self.copy, 'text', "已复制")

    def _request(self, params, receive):
        ticket = self.ticket = object()

        def done(value):
            if self.current() and self.ticket is ticket:
                receive(value)

        def failed(message):
            if self.current() and self.ticket is ticket:
                self.report(message)
                bind(self.heading, 'text', "提交历史")

        self.report(tr("正在读取改动…") if params else "")
        self.w.s.api.get("history", dict(project=self.pid, **params), done, failed)

    def reload(self):
        if not self.current() or self._changing or not self.preview.can_leave():
            return
        index = selected_row(self.entries)
        previous = self.rows[index]["id"] if 0 <= index < len(self.rows) else None
        self.index = -1
        self.rows = []
        with QSignalBlocker(self.entries):
            self.entries.clear()
        self.copy.setEnabled(False)
        bind(self.heading, 'text', "正在读取提交历史…")
        self.subject.clear()
        self.meta.clear()
        self.preview.reset()

        def show(result):
            self.rows = result["commits"]
            for row in self.rows:
                item = QListWidgetItem(f"{row['subject']}\n{row['id'][:8]}   {row['author']}")
                item.setToolTip(row["subject"])
                self.entries.addItem(item)
            self.heading.setText(tr("当前分支最近 30 次提交") if result.get("truncated") else
                                 tr("当前分支 · {} 次提交", len(self.rows)) if self.rows else tr("尚无提交"))
            if self.rows:
                self.entries.setCurrentRow(next((i for i, row in enumerate(self.rows) if row["id"] == previous), 0))

        self._request({}, show)

    def _select(self):
        # An accessible Select can clear the old row before selecting its
        # replacement. Prompt only once about an unfinished annotation.
        if selected_row(self.entries) < 0 and self.index >= 0 and self.preview.diff.has_draft():
            self.copy.setEnabled(False)
            QTimer.singleShot(0, self, self._switch)
        else:
            self._switch()

    def _switch(self):
        if self._changing or not self.current():
            return
        index = selected_row(self.entries)
        if index == self.index or index >= len(self.rows):
            self.copy.setEnabled(0 <= index < len(self.rows))
            return
        self.copy.setDown(False)
        ticket = self.ticket
        self._changing = True
        try:
            leave = self.preview.can_leave()
        finally:
            self._changing = False
        if not self.current() or self.ticket is not ticket:
            return
        if not leave or index != selected_row(self.entries):
            with QSignalBlocker(self.entries):
                self.entries.setCurrentRow(self.index)
            self.copy.setEnabled(self.index >= 0)
            return
        self.index = index
        if index < 0:
            self.ticket = None
            self.copy.setEnabled(False)
            self.subject.clear()
            self.meta.clear()
            self.preview.reset()
            self.report("")
            return
        entry = self.rows[index]
        oid = entry["id"]
        self.copy.setEnabled(True)
        bind(self.copy, 'text', "复制提交编号")
        self.subject.setText(entry["subject"])
        date = QDateTime.fromSecsSinceEpoch(entry["time"]).toString("yyyy-MM-dd HH:mm") if entry["time"] else ""
        self.meta.setText(f"{oid[:8]}   ·   {entry['author']}   {date}")
        self.preview.reset()

        def show(result):
            if result["commit"]["id"] != oid:
                self.report(tr("历史记录已发生变化，请刷新后重试。"))
                return
            files = result["files"]
            message = tr("部分改动未显示") if result["truncated"] else "" if files else tr("此次提交没有文件改动")
            self.preview.reset(files, oid, message)
            self.report("")

        self._request({"commit": oid}, show)


class GitTools:
    """Serialize writes and never retry a possibly accepted operation."""

    def __init__(self, w, parent, changed):
        self.w, self.parent, self.changed = w, parent, changed
        self.busy = False
        self.dialog = None
        self.drafts = {}
        self.scope = self.snapshot = self._api = None
        self.read_error = ""
        self.conflicts = set()
        self.uncertain = set()

    def _bound(self):
        return (self.scope is not None and self.w.s.api is self._api
                and self.w.local_drafts.scope == self.scope
                and self.w.local_drafts._identity() == self.scope)

    def _draft_access(self):
        return (self._bound() and self.w.s.online and not self.w.s.loading
                and not getattr(self.w.s, "switching_editor", False))

    def load_drafts(self, scope):
        """Bind once to the verified workspace, never to a pending connection."""
        if self.scope is not None or scope is None:
            return
        self.scope, self._api = scope, self.w.s.api
        if self._bound() and self.w.s.online:
            self._read_drafts()

    def _read_drafts(self):
        try:
            latest = storage.load_git(self.scope)
        except storage.DraftError as error:
            self.read_error = str(error)
            self.w.notify(self.read_error)
            return
        self.read_error = ""
        # Rebase only locally edited messages onto the fresh snapshot. A
        # conflicting edit stays unresolved across repeated explicit reads.
        before = self._saved()
        edits = self.changed_drafts()
        for pid in self.uncertain:
            if self.drafts.get(pid, "").strip():
                edits[pid] = self.drafts[pid]
        self.conflicts = {
            pid for pid, text in edits.items() if text != latest.records.get(pid, "")
            and (pid in self.conflicts or before.get(pid) != latest.records.get(pid))
        }
        self.drafts = {**latest.records, **{pid: self.drafts[pid] for pid in edits}}
        self.snapshot = latest
        self.parent.update_draft_button()

    def can_review_drafts(self):
        return self.dialog is None and not self.busy and self._draft_access()

    def sync_drafts(self):
        if self.can_review_drafts():
            self._read_drafts()

    def recheck_drafts(self, dialog):
        """Refresh the active manager after a rejected change or explicit retry."""
        if self.dialog is not dialog or self.busy or not self._draft_access():
            return
        self._read_drafts()
        if not self.read_error and self._draft_access() and not self.messages():
            self.w.notify(tr("本机提交说明已移除"))

    def _saved(self):
        return self.snapshot.records if self.snapshot else {}

    def changed_drafts(self):
        saved = self._saved()
        return {pid: text if text.strip() else "" for pid, text in self.drafts.items()
                if (text if text.strip() else "") != saved.get(pid, "")}

    def blocking_reason(self):
        if self.busy and (self._saved() or any(text.strip() for text in self.drafts.values())):
            return tr("请等待当前 Git 操作结束后再退出")
        if isinstance(self.dialog, _Commit) and self.dialog.message.composing:
            return tr("请先完成提交说明的输入法选字")
        return ""

    def save_issue(self):
        if not self._bound():
            return tr("请先重新连接原工作区")
        if self.read_error or self.snapshot is None:
            return tr("无法读取本机提交说明，请在“审阅 → Git 提交说明”中重试。")
        if self.conflicts:
            return tr("其他窗口也更改了提交说明，请先在“审阅 → Git 提交说明”中核对。")
        return ""

    def save_drafts(self):
        reason = self.blocking_reason() or self.save_issue()
        if reason:
            raise ValueError(reason)
        records = {pid: text for pid, text in self.drafts.items() if text.strip()}
        self.snapshot = storage.save_git(self.scope, self.snapshot, records)
        self.parent.update_draft_button()

    def messages(self):
        if not self._draft_access():
            return {}
        # A cleared edit only replaces its saved copy on explicit confirmation.
        return {**self._saved(), **{pid: text for pid, text in self.drafts.items() if text.strip()}}

    def drafts_available(self):
        return self._draft_access() and (self.snapshot is None or bool(self.messages()))

    def show_drafts(self):
        if not self.can_review_drafts():
            return
        self._read_drafts()
        self._open_drafts()

    def _open_drafts(self):
        if not self.messages():
            if not self.read_error:
                self.w.notify(tr("本机没有 Git 提交说明"))
            return
        self.dialog = dialog = CommitDrafts(self)

        def closed():
            self.dialog = None
            dialog.deleteLater()
            self.parent.update_draft_button()

        dialog.finished.connect(closed)
        dialog.open()

    def refresh_dialog(self):
        if isinstance(self.dialog, CommitDrafts):
            self.dialog.refresh()

    def _check_message(self, pid, expected, conflict):
        if (self.busy or self.read_error or self.snapshot is None
                or (pid in self.conflicts) != conflict or not expected
                or self.messages().get(pid) != expected):
            raise ValueError(tr("提交说明或连接已变化，请重新打开后核对。"))
        if conflict or pid not in self._saved():
            # Discarding only an in-memory edit still needs the writer lock.
            # An unchanged record map checks the generation without writing.
            storage.save_git(self.scope, self.snapshot, self.snapshot.records)

    def remove_message(self, pid, expected):
        self._check_message(pid, expected, False)
        self._forget(pid)

    def use_saved(self, pid, expected):
        # Only discard the explicitly selected in-memory edit. Never write
        # another window's version back to disk, even if it was removed.
        self._check_message(pid, expected, True)
        if pid in self._saved():
            self.drafts[pid] = self._saved()[pid]
        else:
            self.drafts.pop(pid, None)
        self.conflicts.remove(pid)
        self.parent.update_draft_button()

    def _forget(self, pid):
        # Removing one saved message must not persist other unsaved changes.
        if pid in self._saved():
            records = dict(self.snapshot.records)
            del records[pid]
            self.snapshot = storage.save_git(self.scope, self.snapshot, records)
        self.drafts.pop(pid, None)
        self.uncertain.discard(pid)
        self.parent.update_draft_button()

    def committed(self, pid, text, snapshot, api):
        if (self.w.s.api is not api or self.drafts.get(pid) != text or snapshot is not self.snapshot
                or pid in self.conflicts or self.read_error
                or (self.scope is not None and not self._bound())):
            return tr("已提交，原说明已变化，请核对本机提交说明。")
        try:
            self._forget(pid)
        except storage.DraftError:
            return tr("已提交，但未能移除本机提交说明。请核对历史，避免重复提交。")

    def available(self, pid):
        if self.busy:
            self.w.notify(tr("请等待当前 Git 操作结束"))
        elif not pid or self.w.s.pid != pid or self.w.s.loading:
            self.w.notify(tr("当前项目已变化，请刷新后核对"))
        elif not self.w.s.online or self.scope is not None and not self._draft_access():
            self.w.notify(tr("连接中断，请重新连接后再操作"))
        else:
            return True
        return False

    def write(self, body, finished=None):
        pid, action = body["project"], body["action"]
        ticket = self._writing = object()
        self.busy = True

        def finish(result, error=""):
            if self._writing is not ticket:
                return
            self._writing = None
            self.busy = False
            notice = finished(error) if finished else ""
            if self.w.s.pid != pid:
                self.changed()
                return
            if error or notice:
                self.w.notify(error or notice)
            else:
                message = {"init": tr("已初始化仓库"), "stage": tr("已暂存"), "unstage": tr("已取消暂存"),
                           "commit": tr("已提交 ") + str(result.get("commit", ""))[:8]}
                self.w.notify(message[action])
            self.changed()

        def received(result):
            if (not isinstance(result, dict) or result.get("ok") is not True
                    or (action == "commit" and (not isinstance(result.get("commit"), str)
                        or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", result["commit"])))):
                finish({}, tr("操作结果未确认，请刷新后核对"))
            else:
                finish(result)

        self.w.s.api.post("git", body, received,
                          lambda error: finish({}, error or tr("操作结果未确认，请刷新后核对")))

    def stage(self, pid, changes, file, action, hunk=None):
        if not self.available(pid):
            return
        group = {"stage": "unstaged", "unstage": "staged"}.get(action)
        if (not group or not changes.get("available") or not changes.get("version")
                or file not in changes.get(group, ()) or not file.get("allowed")
                or not file.get("version") or file.get("truncated") or changes.get("blocked")):
            self.w.notify(changes.get("blocked") or file.get("reason") or tr("请刷新后检查这项改动"))
            return
        entry = dict(path=file["path"], version=file["version"])
        if hunk is not None:
            if file.get("binary") or type(hunk) is not int or not 0 <= hunk < file.get("hunks", 0):
                self.w.notify(tr("此改动块不可单独操作"))
                return
            entry["hunk"] = hunk
        self.write(dict(action=action, project=pid, version=changes["version"], files=[entry]))

    def init(self, pid):
        if not self.available(pid):
            return
        name = self.w.s.project().get("name", "")
        box = QMessageBox(self.parent)
        bind(box, 'windowTitle', "初始化仓库")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(tr("在「{}」中创建 Git 仓库？", name))
        box.setInformativeText(tr("初始分支为 main。现有文件不会自动加入暂存区。"))
        apply = box.addButton(tr("初始化"), QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton(tr("取消"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        if box.clickedButton() == apply and self.available(pid):
            self.write(dict(action="init", project=pid))

    def commit(self, pid, changes):
        if self.dialog or not self.available(pid):
            return
        if not changes.get("canCommit") or not changes.get("staged"):
            self.w.notify(changes.get("commitBlock") or changes.get("blocked") or tr("没有可提交的文件"))
            return
        self.sync_drafts()
        if pid in self.conflicts:
            self._open_drafts()
            return
        self.dialog = _Commit(self, pid, changes)
        self.dialog.open()

    def history(self, pid):
        if self.dialog or not self.available(pid):
            return
        self.dialog = _History(self, pid)
        self.dialog.open()
        self.dialog.reload()
