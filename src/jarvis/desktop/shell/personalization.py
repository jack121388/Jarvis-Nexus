"""Shared instructions for every Jarvis conversation."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QPlainTextEdit, QVBoxLayout
from shiboken6 import isValid

from ..i18n import bind, labeled, tr
from ..chat.answer_text import DraftTextEdit
from ..design import color, confirm_action, protect_ime, tool
from .actions import _ActionRow, _button, _keep_visible, _label


_LIMIT = 5000


def _valid(data):
    return (isinstance(data, dict) and type(data.get("revision")) is int and 0 <= data["revision"] < 2**53
            and isinstance(data.get("instructions"), str) and len(data["instructions"]) <= _LIMIT
            and "\0" not in data["instructions"])


class Personalization(QDialog):
    def __init__(self, w):
        super().__init__(w, Qt.Dialog | Qt.CustomizeWindowHint | Qt.WindowTitleHint)
        self.w, self.s = w, w.s
        self.scope = self._scope()
        self.epoch = self.s.connection_epoch
        self.snapshot = self.pending = None
        self.stale = self.closed = False
        self.message = self.busy = ""
        bind(self, 'windowTitle', "个性化")
        self.setObjectName("personalizationDialog")
        available = w.screen().availableGeometry()
        width, height = available.width() - 32, available.height() - 56
        self.setMinimumSize(min(width, 400), min(height, 350))
        self.resize(min(width, 600), min(height, 400))
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)
        header = QHBoxLayout()
        self.heading = labeled(_label, "自定义指令", heading=True)
        self.heading.setStyleSheet("font-size: 16px;")
        header.addWidget(self.heading, 1)
        self.dismiss = tool("close", tr("关闭个性化"), self.reject)
        self.dismiss.setObjectName("closePersonalization")
        header.addWidget(self.dismiss)
        root.addLayout(header)

        self.remote = QPlainTextEdit()
        self.remote.setMinimumHeight(40)
        self.remote.setReadOnly(True)
        self.remote.setTabChangesFocus(True)
        bind(self.remote, 'accessibleName', "其他设备保存的版本")
        bind(self.remote, 'placeholderText', "服务器上的指令已清空")
        self.remote.hide()
        root.addWidget(self.remote, 1)
        self.text = DraftTextEdit()
        self.text.setMinimumHeight(48)
        self.text.setObjectName("instructionText")
        bind(self.text, 'accessibleName', "自定义指令")
        bind(self.text, 'placeholderText', "告诉 Jarvis 你希望它如何回复，或执行任务时应遵循哪些要求…")
        self.text.setTabChangesFocus(True)
        protect_ime(self.text)
        self.text.textChanged.connect(self._render)
        self.text.compositionChanged.connect(self._render)
        root.addWidget(self.text, 2)
        controls = _ActionRow()
        counter = QHBoxLayout()
        counter.setSpacing(10)
        self.count = _label("", muted=True)
        self.count.setWordWrap(False)
        counter.addWidget(self.count)
        self.clear = labeled(_button, "清空", self.text.clear)
        self.clear.clicked.connect(self.text.setFocus)
        self.clear.setObjectName("clearInstruction")
        counter.addWidget(self.clear)
        counter.addStretch()
        controls.row.addLayout(counter)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addStretch()
        self.cancel = labeled(_button, "取消", self.reject)
        self.cancel.setObjectName("cancelInstruction")
        self.save = labeled(_button, "保存", self._save, True)
        self.save.setObjectName("saveInstruction")
        actions.addWidget(self.cancel)
        actions.addWidget(self.save)
        controls.row.addLayout(actions)
        root.addWidget(controls)

        status = QHBoxLayout()
        self.note = _label("", muted=True)
        status.addWidget(self.note, 1)
        self.reload = labeled(_button, "重新载入", self._load)
        status.addWidget(self.reload)
        root.addLayout(status)
        self.s.changed.connect(self._sync)
        self._load()
        self.text.setFocus()

    def showEvent(self, event):
        super().showEvent(event)
        _keep_visible(self)

    def _scope(self):
        s = self.w.s
        return s, s.api, s.api.base, s.data.get("device"), s.data.get("initialProject")

    def _online(self):
        return self.s.online and not self.s.authorization_lost and self._scope() == self.scope

    def _outdated(self, data):
        version = self.s.data.get("personalizationRevision")
        return type(version) is int and version > data["revision"]

    def _sync(self):
        if self.closed:
            return
        if self.scope != self._scope():
            self.closed = True
            return super().reject()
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
        idle = not self.pending and not self.text.composing
        invalid = len(value) > _LIMIT or "\0" in value
        self.dismiss.setEnabled(not self.text.composing)
        self.reload.setEnabled(not self.text.composing)
        self.count.setText(f"{len(value):,} / {_LIMIT:,}")
        if bool(self.count.property("invalid")) != invalid:
            self.count.setProperty("invalid", invalid)
            self.count.setStyleSheet("color: " + color("error") + ";" if invalid else "")
        self.save.setEnabled(online and idle and not self.stale and self._dirty() and not invalid)
        self.text.setReadOnly(bool(self.pending) or self.snapshot is None)
        self.clear.setEnabled(bool(value and idle))
        self.cancel.setEnabled(idle)
        status = tr("Windows 和 Mac 共用这份指令，保存后从下一轮对话生效。")
        if not self._dirty() and self.message:
            status = self.message
        if not self.remote.isHidden():
            status = tr("上方是服务器版本，下方是你的编辑。保存将替换服务器版本。")
        if invalid:
            status = tr("指令请限制在 5,000 字以内。") if len(value) > _LIMIT else tr("请删除空字符。")
        if self.stale:
            status = self.message or tr("指令已更新，请重新载入后核对。当前编辑内容会保留。")
        if not online:
            status = tr("已断开连接，重新连接后可载入指令。")
        self.note.setText(self.busy or status)
        self.text.setAccessibleDescription(self.note.text())
        self.reload.setVisible(online and not self.pending and (self.stale or not self.snapshot))

    def _discard(self):
        if self.text.composing:
            return False
        if not self._dirty():
            return True
        note = tr("保存结果尚未确认，关闭后请重新打开核对。") if self.pending else tr("当前编辑的指令尚未保存。")
        return confirm_action(self, tr("自定义指令"), note, tr("关闭") if self.pending else tr("放弃更改"),
                              cancel=tr("继续编辑"))

    def reject(self):
        if not self.closed and self._discard():
            self.closed = True
            super().reject()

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
        self.busy = tr("正在保存…") if body else tr("正在读取…")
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
                    self.message = tr("其他设备已更新指令。请重新载入后核对，当前编辑内容会保留。")
                elif body:
                    self.message = tr("未确认保存结果，请重新载入后核对。")
                else:
                    self.message = str(error or tr("无法读取指令，请检查 Jarvis 服务器版本。"))
                return self._render()
            if not body and (self._outdated(data) or self.snapshot and (
                    data["revision"] < self.snapshot["revision"]
                    or (data["revision"] == self.snapshot["revision"]
                        and data["instructions"] != self.snapshot["instructions"]))):
                self.stale = True
                self.message = tr("已收到更新的指令版本，请重新载入。")
                return self._render()
            current = data["instructions"]
            dirty = self._dirty()
            conflict = (dirty and current != self._value()
                        and (current != self.snapshot["instructions"] or not self.remote.isHidden()))
            self.snapshot = data
            self.stale = False
            if not dirty and current != self._value():
                self.text.setPlainText(current)
            self.remote.setVisible(conflict)
            self.remote.setPlainText(current if conflict else "")
            self.save.setText(tr("保存我的版本") if conflict else tr("保存"))
            if body:
                self.message = tr("已保存，下一轮对话生效。")
                self._sync()
                self.s.refresh()
            else:
                self._render()

        fail = lambda error: received(None, error)
        if body:
            self.s.api.post("personalization", body, received, fail)
        else:
            self.s.api.get("personalization", {}, received, fail)
