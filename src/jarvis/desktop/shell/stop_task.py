"""Confirm the exact turn selected from a conversation list."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout
from shiboken6 import isValid

from ..i18n import bind, labeled, project_name, tr
from ..services.changes import version


@dataclass(frozen=True)
class _Target:
    pid: str
    cid: str
    tid: str
    project: str
    title: str
    scope: tuple = field(repr=False)


def target(s, chat):
    if (not chat or chat.get("status") != "running" or chat.get("archived")
            or chat.get("saving") or (chat.get("compact") or {}).get("state") == "running"
            or not s.online or s.loading or s.authorization_lost or s.switching_editor
            or s._closed or not s._binding or s._binding != s._identity(s.data)
            or s.chat_state(chat).get("stopping")):
        return None
    pid, cid, tid = chat.get("project"), chat.get("id"), chat.get("latestTurn")
    if not all(isinstance(v, str) and v.strip() for v in (pid, cid, tid)):
        return None
    project = next((p for p in s.data["projects"] if p["id"] == pid), None)
    if not project:
        return None
    scope = (s.api, s._binding, s.connection_epoch, s.navigation, s.pid, s.cid,
             version(chat, "title"), version(chat, "archived"), project["name"])
    return _Target(pid, cid, tid, project_name(project, s), chat["title"], scope)


def _plain(name):
    return "".join(ch for ch in " ".join(name.split()) if ch.isprintable() or ch == "\u200d")


def duplicates(s):
    """Use the same numbering in the inbox and confirmation, independent of list order."""
    names = {p["id"]: _plain(project_name(p, s)) for p in s.data["projects"]}
    groups = defaultdict(list)
    for chat in s.data["chats"]:
        if not chat.get("archived"):
            groups[names.get(chat["project"]), _plain(chat["title"])].append(chat)
    result = {}
    for peers in groups.values():
        if len(peers) > 1:
            for i, chat in enumerate(sorted(peers, key=lambda c: c["id"]), 1):
                stamp = datetime.fromtimestamp(chat["updated"]).strftime("%m/%d %H:%M")
                result[chat["id"]] = f"#{i} · {stamp}"
    return result


def confirm(parent, s, expected, notify, *, valid=lambda: True):
    note = duplicates(s).get(expected.cid) if expected else None

    def current():
        if not isValid(parent) or not parent.isVisible() or not isValid(s):
            return False
        chat = next((c for c in s.data["chats"] if c["id"] == expected.cid), None)
        return target(s, chat) == expected and valid() and duplicates(s).get(expected.cid) == note

    if not expected or not current():
        notify(tr("任务状态已变化，请重新选择"))
        return
    _Confirm(parent, s, expected, note, current, notify).open()


class WrappedLabel(QLabel):
    # Ordinary word wrap can clip identifiers that contain no spaces.
    _flags = int(Qt.TextWordWrap) | int(Qt.TextWrapAnywhere)

    def heightForWidth(self, width):
        rect = QRect(0, 0, width - 6, 10000)
        return self.fontMetrics().boundingRect(rect, self._flags, self.text()).height()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setPen(self.palette().windowText().color())
            painter.drawText(self.rect().adjusted(0, 0, -6, 0), self._flags, self.text())


class _Confirm(QDialog):
    def __init__(self, parent, s, task, note, current, notify):
        super().__init__(parent)
        bind(self, 'windowTitle', "停止任务")
        self.setObjectName("confirmStopTask")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._session, self._task = s, task
        self._current, self._notify = current, notify
        box = QVBoxLayout(self)
        box.setContentsMargins(20, 18, 20, 18)
        box.setSpacing(10)

        project = _plain(task.project) or tr("未命名项目")
        title = _plain(task.title) or tr("未命名对话")
        metrics = self.fontMetrics()
        screen = self.screen().availableGeometry()
        width = max(364, metrics.height() * 17)
        if max(metrics.horizontalAdvance(project), metrics.horizontalAdvance(title)) > width - 6:
            width = max(width, metrics.height() * 24)
        width = min(width, screen.width() - 86)

        def label(text, role):
            item = WrappedLabel(self)
            item.setTextFormat(Qt.TextFormat.PlainText)
            item.setProperty(role, True)
            item.setFixedWidth(width)
            item.ensurePolished()
            item.setText(text)
            item.setFixedHeight(item.heightForWidth(width))
            box.addWidget(item)
            return item

        label(tr("停止这轮任务？"), "heading")
        if note:
            label(note, "muted")
        names = label(project, "muted"), label(title, "heading")
        label(tr("本轮将停止，排队消息会暂停。"), "muted")
        actions = QHBoxLayout()
        actions.addStretch()
        cancel = labeled(QPushButton, "取消")
        cancel.setObjectName("cancelStop")
        cancel.setDefault(True)
        cancel.clicked.connect(self.reject)
        stop = labeled(QPushButton, "停止任务")
        stop.setObjectName("confirmStop")
        stop.setProperty("primary", True)
        stop.setAutoDefault(False)
        stop.clicked.connect(self._submit)
        actions.addWidget(cancel)
        actions.addWidget(stop)
        box.addSpacing(4)
        box.addLayout(actions)
        # On a short screen, fit the names before they push the buttons offscreen.
        for size in range(self.fontInfo().pixelSize() - 1, 11, -1):
            if box.sizeHint().height() <= screen.height() - 48:
                break
            for item in names:
                font = item.font()
                font.setPixelSize(size)
                item.setFont(font)
                item.setFixedHeight(item.heightForWidth(width))
        cancel.setFocus()
        s.changed.connect(self._check)

    def _check(self):
        if not self.isVisible():
            return False
        if self._current():
            return True
        self.reject()
        self._notify(tr("任务状态已变化，请重新选择"))
        return False

    def _submit(self):
        if self._check():
            task, session, current, notify = self._task, self._session, self._current, self._notify
            self.accept()
            # Closing a modal dialog may itself synchronously navigate or reconnect.
            if current():
                session.request_stop(task.pid, task.cid, task.tid, failure=notify)
            elif isValid(session) and not session._closed:
                notify(tr("任务状态已变化，请重新选择"))
