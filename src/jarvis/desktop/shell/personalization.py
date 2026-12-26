"""Shared instructions, edited in place in the settings window."""

from PySide6.QtCore import QObject, Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QPlainTextEdit, QSizePolicy, QVBoxLayout, QWidget
from shiboken6 import isValid

from ..chat.answer_text import DraftTextEdit
from ..design import color, confirm_action, icon, protect_ime, tool
from ..i18n import bind, labeled, tr
from .actions import _button, _label


_LIMIT = 5000


def _valid(data):
    return (isinstance(data, dict) and type(data.get("revision")) is int and 0 <= data["revision"] < 2**53
            and isinstance(data.get("instructions"), str) and len(data["instructions"]) <= _LIMIT
            and "\0" not in data["instructions"])


class Personalization(QWidget):
    def __init__(self, w):
        super().__init__(w)
        self.w, self.s = w, w.s
        self.scope = self._scope()
        self.epoch = self.s.connection_epoch
        self.snapshot = self.pending = None
        self.closed = self.conflict = False
        self.stale = True
        self.message = self.busy = ""
        self.setObjectName("personalizationPage")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)
        description = QVBoxLayout()
        description.setSpacing(4)
        header = QHBoxLayout()
        self.heading = labeled(_label, "自定义指令", heading=True)
        self.heading.setStyleSheet("font-size: 15px;")
        header.addWidget(self.heading, 1)
        self.count = _label("", muted=True)
        self.count.setWordWrap(False)
        header.addWidget(self.count)
        description.addLayout(header)
        self.note = _label("", muted=True)
        description.addWidget(self.note)
        root.addLayout(description)

        self.remote = QPlainTextEdit()
        self.remote.setMinimumHeight(48)
        self.remote.setReadOnly(True)
        self.remote.setTabChangesFocus(True)
        bind(self.remote, 'accessibleName', "其他设备保存的版本")
        bind(self.remote, 'placeholderText', "服务器上的指令已清空")
        self.remote.hide()
        root.addWidget(self.remote, 1)
        self.text = DraftTextEdit()
        self.text.setMinimumHeight(62)
        self.text.setObjectName("instructionText")
        bind(self.text, 'accessibleName', "自定义指令")
        bind(self.text, 'placeholderText', "告诉 Jarvis 你希望它如何回复，或执行任务时应遵循哪些要求…")
        self.text.setTabChangesFocus(True)
        self.text.setStyleSheet("QPlainTextEdit { padding: 8px 10px; border-radius: 10px; }")
        protect_ime(self.text)
        self.text.textChanged.connect(self._render)
        self.text.compositionChanged.connect(self._render)
        root.addWidget(self.text, 2)
        self.setFocusProxy(self.text)

        self.controls = QGridLayout()
        self.controls.setSpacing(6)
        self.controls.setColumnStretch(1, 1)
        self.clear = _button("", lambda: self._replace(""))
        bind(self.clear, "accessibleName", "清空")
        bind(self.clear, "toolTip", "清空")
        self.clear.setIcon(icon("trash", 16, "muted"))
        self.clear.setFlat(True)
        self.clear.setProperty("muted", True)
        self.clear.setObjectName("clearInstruction")
        self.controls.addWidget(self.clear, 0, 0)
        self.feedback = _label("", muted=True)
        self.feedback.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.feedback.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.controls.addWidget(self.feedback, 0, 1)
        self.restore = tool("restore", tr("还原"), self._restore)
        self.restore.setObjectName("restoreInstruction")
        bind(self.restore, "accessibleName", "还原")
        bind(self.restore, "toolTip", "放弃本次修改")
        self.controls.addWidget(self.restore, 0, 2)
        self.reload = labeled(_button, "重新载入", self._load, True)
        self.save = _button("", self._save, True)
        self.save.setMinimumWidth(76)
        self.save.setObjectName("saveInstruction")
        self._stacked = None
        root.addLayout(self.controls)
        self._connection = self.s.changed.connect(self._sync)
        self.refresh_ui()
        self._sync()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange()

    def _arrange(self):
        # Long translations of “Save my version” need the full action row.
        compact = self.width() < self._required_width
        self.clear.setText("" if compact else tr("清空"))
        if self._stacked == compact:
            return
        self._stacked = compact
        self.clear.setStyleSheet("padding: 5px 6px;" if compact else "")
        for button in (self.reload, self.save):
            self.controls.removeWidget(button)
            self.controls.addWidget(button, *(1, 0, 1, 3) if compact else (0, 3, 1, 1))

    def refresh_ui(self):
        # Reserve space for the longest state before typing to keep the buttons steady.
        self.clear.setStyleSheet("")
        self.clear.setText(tr("清空"))
        self.save.setText(tr("保存我的版本"))
        self._required_width = (self.clear.sizeHint().width() + self.restore.width()
                                + max(self.save.sizeHint().width(), self.reload.sizeHint().width())
                                + self.feedback.fontMetrics().horizontalAdvance(tr("本次编辑，未保存"))
                                + 3 * self.controls.spacing())
        self._stacked = None
        self._arrange()
        self.remote.setStyleSheet("QPlainTextEdit { padding: 7px 10px; border-radius: 10px; background: "
                                  + color("code") + "; }")
        self._render()

    def detach(self):
        if self.closed:
            return
        self.closed = True
        QObject.disconnect(self._connection)
        self.pending = self.snapshot = None
        self.conflict = False
        self.message = self.busy = ""
        # Clear the undo buffers too. No old instructions may survive a change of identity.
        self.text.clear()
        self.remote.clear()
        self._render()

    def _replace(self, value):
        # Clear and restore are local edits. Either can be undone before saving.
        cursor = self.text.textCursor()
        cursor.select(QTextCursor.Document)
        cursor.insertText(value)
        cursor.movePosition(QTextCursor.Start)
        self.text.setTextCursor(cursor)
        self.text.setFocus()

    def _restore(self):
        if self.snapshot and self.restore.isEnabled():
            self.conflict = False
            self.remote.clear()
            self.message = ""
            self._replace(self.snapshot["instructions"])

    def _scope(self):
        s = self.w.s
        return s, s.api, s.api.base, s.data.get("device"), s.data.get("initialProject")

    def _online(self):
        return not self.closed and self.s.online and not self.s.authorization_lost and self._scope() == self.scope

    def _outdated(self, data):
        version = self.s.data.get("personalizationRevision")
        return type(version) is int and version > data["revision"]

    def _sync(self):
        if self.closed:
            return
        scope = self._scope()
        if self.scope != scope:
            # Opening settings before the first state arrives is a normal cold start.
            if self.snapshot is None and not self.pending and self.scope[:3] == scope[:3] and not self.scope[3]:
                self.scope = scope
            else:
                return self.detach()
        disconnected = self.epoch != self.s.connection_epoch or not self._online()
        if disconnected:
            self.epoch = self.s.connection_epoch
            self.pending = None
            self.busy = ""
        if not self.stale and (disconnected or self.snapshot and self._outdated(self.snapshot)):
            self.message = ""
            self.stale = True
        if (self.stale and self._online() and not self.pending and not self.message
                and not self._dirty() and not self.text.composing):
            return self._load()
        self._render()

    def _value(self):
        return self.text.document().toRawText().replace("\u2029", "\n")

    def _dirty(self):
        return self.snapshot is not None and self._value() != self.snapshot["instructions"]

    def _render(self):
        online = self._online()
        value = self._value()
        dirty = self._dirty()
        locked = self.closed or self.s.authorization_lost
        conflict = self.conflict and not locked
        idle = not locked and not self.pending and not self.text.composing
        invalid = len(value) > _LIMIT or "\0" in value
        retry = online and not self.pending and (self.stale or not self.snapshot)
        self.count.setText("" if locked else f"{len(value):,} / {_LIMIT:,}")
        self.count.setProperty("invalid", invalid)
        self.reload.setVisible(retry)
        self.reload.setEnabled(idle)
        self.save.setVisible(not retry)
        self.save.setText(tr("保存我的版本") if conflict else tr("保存"))
        self.save.setEnabled(online and idle and not self.stale and dirty and not invalid)
        self.text.setReadOnly(locked or bool(self.pending) or self.snapshot is None)
        self.text.setVisible(not locked)
        self.remote.setVisible(conflict)
        self.clear.setEnabled(bool(value and idle))
        self.restore.setVisible(dirty and not locked)
        self.restore.setEnabled(dirty and idle)

        if self.closed:
            status = tr("连接已变更")
        elif self.s.authorization_lost:
            status = tr("设备授权已失效，请重新验证")
        elif not online:
            status = tr("已断开连接，重新连接后可载入指令。")
        elif self.stale and not self.pending:
            status = tr(self.message or "指令已更新，请重新载入后核对。当前编辑内容会保留。")
        elif invalid:
            status = tr("指令请限制在 5,000 字以内。") if len(value) > _LIMIT else tr("请删除空字符。")
        elif conflict:
            status = tr("上方是服务器版本，下方是你的编辑。保存将替换服务器版本。")
        else:
            status = tr("Windows 和 Mac 共用这份指令，保存后从下一轮对话生效。")
        self.note.setText(status)
        self.text.setAccessibleDescription(status)
        feedback = self.busy
        if not feedback and not locked:
            if dirty:
                feedback = "本次编辑，未保存"
            elif not self.stale:
                feedback = self.message
        self.feedback.setText(tr(feedback))
        problem = not online or invalid or retry
        saved = bool(feedback and not self.busy and not dirty)
        for label, tone in ((self.note, "error" if problem else "permission" if conflict else "muted"),
                            (self.count, "error" if invalid else "muted"),
                            (self.feedback, "ok" if saved else "muted")):
            style = "font-size: 13px; color: " + color(tone) + ";"
            if label.styleSheet() != style:
                label.setStyleSheet(style)

    def can_close(self):
        if self.closed:
            return True
        if self.text.composing:
            return False
        if not self._dirty():
            return True
        note = tr("保存结果尚未确认，关闭后请重新打开核对。") if self.pending else tr("当前编辑的指令尚未保存。")
        return confirm_action(self.window(), tr("自定义指令"), note, tr("关闭") if self.pending else tr("放弃更改"),
                              cancel=tr("继续编辑"))

    def _load(self):
        self._request(None)

    def _save(self):
        self._sync()
        if not self.closed and self.save.isEnabled():
            self._request({"revision": self.snapshot["revision"], "instructions": self._value()})

    def _request(self, body):
        if not self._online() or self.pending:
            return self._render()
        ticket = self.pending = object()
        self.busy = "正在保存…" if body else "正在读取…"
        self.message = ""
        self._render()

        def received(data, error=None):
            if not isValid(self) or self.closed or self.pending is not ticket:
                return
            self.pending = None
            self.busy = ""
            if self.epoch != self.s.connection_epoch or not self._online():
                return self._sync()
            if (not _valid(data) or body and (data["instructions"] != body["instructions"]
                                             or data["revision"] <= body["revision"])):
                self.stale = True
                if getattr(error, "status", None) == 409:
                    self.message = "其他设备已更新指令。请重新载入后核对，当前编辑内容会保留。"
                elif body:
                    self.message = "未确认保存结果，请重新载入后核对。"
                else:
                    self.message = "无法读取指令，请检查 Jarvis 服务器版本。"
                return self._render()
            if not body and (self._outdated(data) or self.snapshot and (
                    data["revision"] < self.snapshot["revision"]
                    or (data["revision"] == self.snapshot["revision"]
                        and data["instructions"] != self.snapshot["instructions"]))):
                self.stale = True
                self.message = "已收到更新的指令版本，请重新载入。"
                return self._render()
            current = data["instructions"]
            dirty = self._dirty()
            self.conflict = (dirty and current != self._value()
                             and (current != self.snapshot["instructions"] or self.conflict))
            self.snapshot = data
            self.stale = False
            if not dirty and current != self._value():
                self.text.setPlainText(current)
            self.remote.setPlainText(current if self.conflict else "")
            if body:
                self.message = "已保存，下一轮对话生效。"
                self._sync()
                self.s.refresh()
            else:
                self._render()

        fail = lambda error: received(None, error)
        if body:
            self.s.api.post("personalization", body, received, fail)
        else:
            self.s.api.get("personalization", {}, received, fail)
