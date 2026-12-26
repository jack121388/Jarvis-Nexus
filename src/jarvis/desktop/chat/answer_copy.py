"""Continue the current question or inspect an earlier answer in this conversation."""

import time

from PySide6.QtCore import QEvent, QMimeData, QObject, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QPushButton, QTextEdit, QVBoxLayout,
)

from ..i18n import bind, labeled, tr
from ..design import icon
from .questions import _live_key


class _Button(QPushButton):
    """A drag back into a button may emit pressed() a second time."""

    def __init__(self, name, text, action):
        super().__init__(text)
        self.setObjectName(name)
        self.setAutoDefault(False)
        self.setCursor(Qt.PointingHandCursor)
        self.action = action
        self.key = self._ticket = self._held = self._armed = None
        self.installEventFilter(self)
        self.pressed.connect(self._press)
        self.clicked.connect(self._click)

    def bind(self, key):
        if key != self.key:
            self.key, self._ticket = key, object()
            self.setDown(False)
        self.setEnabled(key is not None)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.MouseButtonDblClick:
            return True
        if event.type() == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
            self._held = self._ticket
        elif event.type() in (QEvent.MouseButtonRelease, QEvent.KeyPress):
            self._held = None
        return False

    def _press(self):
        self._armed = self._held or self._ticket

    def _click(self):
        ticket, self._armed = self._armed, None
        if ticket and ticket is self._ticket and self.isEnabled() and self.isVisible():
            self.action(self.key)


def _origin(w):
    s = w.s
    if (not s.cid or not s.online or s.loading or s.switching_editor or s.authorization_lost
            or w._closed or w._locked or s._closed or s.api._closed):
        return None
    return s.api, s.connection_epoch, s.navigation, s.pid, s.cid


def _copies(owner):
    if owner is None or not owner.online():
        return []
    w = owner.w
    live = _live_key(w)
    return [k for k in owner.records if k[:2] == (w.s.pid, w.s.cid) and k not in owner.pending
            and (k != live or k in owner.conflicts)]


class AnswerActions(QObject):
    def __init__(self, view):
        super().__init__(view)
        self.w = view.w
        self.question = _Button("answerQuestion", tr("回答问题"), self._answer)
        self.copy = _Button("answerCopyOpen", tr("查看本机回答"), self._open)
        for button, glyph in ((self.question, "chat"), (self.copy, "draft")):
            button.setIcon(icon(glyph, 15))
            button.setProperty("flat", True)
            button.setFocusPolicy(Qt.TabFocus)
        self.dialog = None
        self._auto = QTimer(self, singleShot=True)
        self._auto.timeout.connect(self._present)
        self._attempt = None
        self._typing_until = 0
        self.w.installEventFilter(self)
        self.question.installEventFilter(self)
        self.w.compose.input.installEventFilter(self)
        self.w.compose.input.textChanged.connect(self._schedule)
        self.w.compose.attachments.changed.connect(self._schedule)
        QApplication.instance().focusChanged.connect(self._focus_changed)

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.WindowActivate, QEvent.Show, QEvent.WindowStateChange):
            self._schedule()
        elif obj is self.w.compose.input and event.type() in (QEvent.KeyPress, QEvent.InputMethod):
            # Typing can begin before the question arrives. Keep the end of
            # the draft and the IME confirmation in the original editor.
            self._typing_until = time.monotonic() + .8
            if self._auto.isActive():
                self._auto.start(800)
        return False

    def _focus_changed(self, previous, current):
        if current is not None and current.window() is self.w:
            self._schedule()

    def _schedule(self):
        if self.question.key and self._attempt != self.question.key and not self._auto.isActive():
            self._auto.start(100)

    def _present(self):
        w, target = self.w, self.question.key
        if (not target or target == self._attempt or target != (_origin(w), _live_key(w))
                or not self.question.isVisible() or w.isMinimized()
                or QApplication.activeWindow() is not w or QApplication.activeModalWidget()
                or w._active_overlay or w.local_drafts.closing):
            return
        existing = getattr(w, "_question_dialogs", {}).get(target[1])
        if existing and not existing.covered:
            # An explicit dismissal is local to this question, even across
            # a reconnect, tab change or a later server refresh.
            self._attempt = target
            return
        focus = QApplication.focusWidget()
        if (isinstance(focus, (QPlainTextEdit, QTextEdit, QLineEdit))
                and focus is not w.compose.input and not focus.isReadOnly()):
            return
        if focus is w.compose.input:
            # An idle pause is not a signal to redirect the next keystroke.
            # The inline action remains available for an explicit answer.
            # Reconsider after the draft clears or focus leaves this editor.
            if w.compose._has_input():
                return
            delay = self._typing_until - time.monotonic()
            if delay > 0:
                self._auto.start(max(30, int(delay * 1000)))
                return
        if (QApplication.activePopupWidget() or QApplication.mouseButtons()
                or QApplication.keyboardModifiers() or w.compose.input.composing
                or w.compose.suggestions.isVisible()):
            self._auto.start(250)
            return
        self._attempt = target
        self._answer(target)

    def refresh(self):
        w = self.w
        owner = getattr(w.local_drafts, "answers", None)
        origin, key = _origin(w), _live_key(w)
        if origin and key and self._attempt and self._attempt[0] == origin and self._attempt[1] != key:
            # A higher-priority question can arrive and be answered elsewhere
            # while this window is inactive. Reconsider the covered form on
            # return. _present still respects an explicit local dismissal.
            self._attempt = None
        count = len(w.s.data["question"]["questions"]) if key else 0
        saved = owner and key in owner.records
        title = tr("继续回答") if saved else tr("回答问题")
        self.question.setText(f"{title}  ·  {count}")
        self.question.setVisible(bool(key))
        busy = owner and key in owner.pending
        self.question.bind((origin, key) if origin and key and not busy else None)
        self._schedule()
        copies = _copies(owner) if origin else []
        self.copy.setVisible(bool(copies))
        self.copy.bind((origin, tuple(copies)) if copies and not owner.pending else None)
        if self.dialog:
            self.dialog.refresh()
        return bool(key or copies)

    def _answer(self, target):
        self.refresh()
        if target == self.question.key and not QApplication.activeModalWidget():
            self._attempt = target
            self.w.run("question", self.w.s.data["question"])

    def _open(self, target):
        self.refresh()
        if self.dialog or target != self.copy.key or QApplication.activeModalWidget():
            return
        owner = self.w.local_drafts.answers
        try:
            owner.reload()
        except ValueError as error:
            self.w.notify(str(error))
        if not _copies(owner) or _origin(self.w) != target[0]:
            return
        self.dialog = _AnswerCopy(owner)
        self.dialog.finished.connect(self._closed)
        self.dialog.open()

    def _closed(self):
        self.dialog = None


def _body(record, counts=()):
    sections = []
    known = len(counts) == len(record["pages"])
    for index, page in enumerate(record["pages"], 1):
        lines = [f"{index}. {page['prompt']}"]
        typed = known and page["choice"] == counts[index - 1]
        if typed:
            lines.append(tr("手写回答"))
        elif page["label"]:
            lines.append(tr("已选　") + page["label"])
        if page["text"]:
            if page["label"] and not known:
                # A saved caption may be a fixed choice or the free-input option
                # in another language. Only the original option count can tell.
                lines.append(tr("保留的输入（选中状态未知）"))
            elif page["label"] and not typed:
                lines.append(tr("未选中的手写内容") if page["label"] == tr("其他") else tr("其他（未选中）"))
            lines.append(page["text"])
        if len(lines) == 1:
            lines.append(tr("未回答"))
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


class _AnswerText(QPlainTextEdit):
    def createMimeDataFromSelection(self):
        # The default plain-text export converts non-breaking spaces to spaces.
        data = QMimeData()
        data.setText(self.textCursor().selectedText().replace("\u2029", "\n"))
        return data


class _AnswerCopy(QDialog):
    def __init__(self, owner):
        super().__init__(owner.w)
        self.owner = owner
        self.origin = _origin(owner.w)
        self.key = self._stamp = self._confirm = None
        bind(self, 'windowTitle', "本机回答")
        self.setObjectName("answerCopy")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(520, 350)
        body = QVBoxLayout(self)
        body.setContentsMargins(16, 16, 16, 16)
        body.setSpacing(10)
        nav = QHBoxLayout()
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setProperty("muted", True)
        nav.addWidget(self.status, 1)
        self.previous = _Button("answerCopyPrevious", tr("上一份"), lambda k: self._move(k, -1))
        self.next = _Button("answerCopyNext", tr("下一份"), lambda k: self._move(k, 1))
        self.counter = QLabel()
        for control in (self.previous, self.counter, self.next):
            nav.addWidget(control)
        body.addLayout(nav)
        self.text = _AnswerText()
        self.text.setObjectName("answerCopyText")
        self.text.setReadOnly(True)
        self.text.setTextInteractionFlags(self.text.textInteractionFlags() | Qt.TextSelectableByKeyboard)
        bind(self.text, 'accessibleName', "本机回答原文")
        body.addWidget(self.text, 1)
        row = QHBoxLayout()
        self.remove = _Button("answerCopyDelete", tr("删除本机原稿"), self._delete)
        self.remove.setProperty("flat", True)
        row.addWidget(self.remove)
        row.addStretch()
        close = labeled(QPushButton, "关闭")
        close.setObjectName("answerCopyClose")
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        row.addWidget(close)
        self.copy = _Button("answerCopyCopy", tr("复制回答"), self._copy)
        self.copy.setProperty("primary", True)
        row.addWidget(self.copy)
        body.addLayout(row)
        self.finished.connect(self._clear)
        owner.w.s.changed.connect(self.refresh)
        self.refresh()
        self.text.setFocus()

    def _clear(self):
        self._stamp = None
        if self._confirm:
            self._confirm.reject()
        self.text.clear()

    def _current(self, stamp):
        return (self.isVisible() and self._stamp == stamp and _origin(self.owner.w) == self.origin
                and self.owner.revision == stamp[1] and tuple(_copies(self.owner)) == stamp[2])

    def refresh(self):
        owner = self.owner
        keys = _copies(owner)
        if self.origin != _origin(owner.w) or not keys:
            self.reject()
            return
        if self.key not in keys:
            self.key = keys[0]
        # The active request can change the visible set without a local edit.
        stamp = self.key, owner.revision, tuple(keys)
        if self._stamp == stamp:
            return
        self._stamp = stamp
        if self._confirm:
            self._confirm.reject()
        index = keys.index(self.key)
        for control in (self.previous, self.counter, self.next):
            control.setVisible(len(keys) > 1)
        self.counter.setText(f"{index + 1} / {len(keys)}")
        self.previous.bind(stamp if index else None)
        self.next.bind(stamp if index + 1 < len(keys) else None)
        record = owner.get(self.key)
        conflict = self.key in owner.conflicts
        self.text.setPlainText(_body(record, owner.option_counts.get(self.key, ())))
        self.status.setText(owner.read_error or (
            tr("另一窗口已更新回答，当前显示本次编辑。") if conflict else
            tr("上次提交结果未确认，请先核对对话。") if record["uncertain"] else
            tr("仅供查看，无法从这里提交。")))
        self.remove.setText(tr("放弃本次编辑") if conflict else tr("删除本机原稿"))
        self.remove.bind(stamp if not owner.read_error and not owner.pending else None)
        bind(self.copy, 'text', "复制回答")
        self.copy.bind(stamp)

    def _move(self, stamp, step):
        if self._current(stamp):
            keys = _copies(self.owner)
            self.key = keys[keys.index(self.key) + step]
            self.refresh()

    def _copy(self, stamp):
        if self._current(stamp):
            QApplication.clipboard().setText(_body(
                self.owner.get(self.key), self.owner.option_counts.get(self.key, ())))
            bind(self.copy, 'text', "已复制")

    def _delete(self, stamp):
        if self._confirm or not self._current(stamp):
            return
        box = self._confirm = QMessageBox(self)
        box.setObjectName("answerDeleteDialog")
        box.setWindowTitle(self.remove.text())
        box.setTextFormat(Qt.PlainText)
        conflict = self.key in self.owner.conflicts
        box.setText(tr("放弃这份回答的本次编辑？") if conflict else tr("删除这份回答的本机原稿？"))
        box.setInformativeText(tr("保留另一窗口保存的版本。") if conflict else tr("只删除本机原稿，不会影响原对话和已提交的回答。"))
        apply = box.addButton(self.remove.text(), QMessageBox.DestructiveRole)
        apply.setObjectName("answerDeleteConfirm")
        cancel = box.addButton(tr("取消"), QMessageBox.RejectRole)
        cancel.setObjectName("answerDeleteCancel")
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)

        def finish():
            self._confirm = None
            box.deleteLater()
            if box.clickedButton() is apply and self._current(stamp):
                try:
                    self.owner.remove(self.key)
                except ValueError as error:
                    self.status.setText(str(error))
                else:
                    self.refresh()

        box.finished.connect(finish)
        box.open()
