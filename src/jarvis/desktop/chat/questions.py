"""Native input requests shared by direct and asynchronous Codex questions."""
from copy import deepcopy
import hashlib
import json

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QPainter, QTextCursor
from PySide6.QtWidgets import (
    QButtonGroup, QDialog, QHBoxLayout, QLabel, QPushButton,
    QRadioButton, QScrollArea, QStackedWidget, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ..i18n import bind, tr
from ..design import confirm_action
from ..services.local_drafts import DraftError
from .answer_text import PromptTextEdit


def question_signature(request):
    """The same request ID must still describe exactly the same ordered form."""
    questions = (request or {}).get("questions")
    if (not isinstance(questions, list) or not 1 <= len(questions) <= 3
            or any(not isinstance(q, dict) or q.get("isSecret", False) is not False
                   for q in questions)):
        return ""
    body = json.dumps(questions, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def draft_key(s, request):
    return s.pid, s.cid, s.chat().get("latestTurn"), request["id"], question_signature(request)


def _connection(s):
    return s.api, getattr(s.api, "base", ""), s.data.get("device"), s.data.get("initialProject")


def _device_hint(s, request, turn_id):
    # A branch can retain the original meaning of “here” across devices.
    # Never infer it from the sender, the preferred target or another turn.
    turn = next((t for t in reversed(s.data.get("turns") or ()) if t.get("id") == turn_id), {})
    names = {"windows": "Windows", "mac": "Mac"}
    origin = names.get(turn.get("originDevice"))
    current = names.get(s.data.get("device"))
    lines = []
    if origin and current and origin != current:
        lines.append(tr("原文“本机”指 {} · {} 回答", origin, current))
    elif not origin:
        lines.append(tr("原消息中的“本机”指向不明。"))
    if request.get("isBlocking", "collaboration" not in request) is False:
        lines.append(tr("回答将追加到任务，请写明设备名。"))
    return "\n".join(lines)


def _live_key(w):
    s = w.s
    request = s.data.get("question")
    chat = s.chat()
    waiting = _waiting(chat)
    binding = getattr(s, "_binding", None)
    if (not isinstance(request, dict) or not s.cid or not s.pid or not chat.get("latestTurn")
            or chat.get("project", s.pid) != s.pid or not waiting
            or waiting != request.get("id") or getattr(w, "_closed", False)
            or getattr(w, "_locked", False) or getattr(s, "authorization_lost", False)
            or getattr(s, "_closed", False) or getattr(s.api, "_closed", False)
            or (binding and binding != _connection(s)[1:])):
        return None
    key = draft_key(s, request)
    return key if key[-1] else None


def composing(w):
    return any(dialog.pages.widget(i).field.composing
               for dialog in getattr(w, "_question_dialogs", {}).values()
               for i in range(dialog.pages.count()))


def can_forget(w, key):
    dialog = getattr(w, "_question_dialogs", {}).get(key)
    return not dialog or not dialog.sending and not dialog.isVisible()


def forget_draft(w, key):
    if not can_forget(w, key):
        return False
    dialog = getattr(w, "_question_dialogs", {}).get(key)
    if dialog:
        dialog.retire()
    return True


def _waiting(chat):
    if (chat.get("status") == "running" and not chat.get("archived")
            and not chat.get("stopping") and not chat.get("saving")):
        return chat.get("waitingId")
    return None


def _label(text="", style=""):
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setText(text)
    if style:
        label.setProperty(style, True)
    return label


class _PageButton(QPushButton):
    def __init__(self, title, callback):
        super().__init__(title)
        self.setAutoDefault(False)
        self.clicked.connect(callback)

    def mouseDoubleClickEvent(self, event):
        # The same button can turn into Submit after the first click.
        event.accept()


class _Input(PromptTextEdit):
    advance = Signal()
    fileRejected = Signal()
    _rejected_revision = None

    def __init__(self, title):
        super().__init__()
        self.setAccessibleName(title)
        bind(self, 'placeholderText', "输入回答，Shift + Enter 换行")
        self.setTabChangesFocus(True)
        self.setFixedHeight(100)
        self.commit_guard = QTimer(self)
        self.commit_guard.setSingleShot(True)

    def resizeEvent(self, event):
        # Line wrapping can move the caret when the dialog narrows.
        keep = self.hasFocus() and QRect(QPoint(), event.oldSize()).intersects(self.cursorRect())
        super().resizeEvent(event)
        if keep:
            self.ensureCursorVisible()

    def text(self):
        return self.message_text()

    @staticmethod
    def _local_files(mime):
        return mime and mime.hasUrls() and any(url.isLocalFile() for url in mime.urls())

    def canInsertFromMimeData(self, mime):
        return not self._local_files(mime) and super().canInsertFromMimeData(mime)

    def rejected_file(self):
        return self._rejected_revision == self.document().revision()

    def _reject_file(self):
        self._rejected_revision = self.document().revision()
        self.fileRejected.emit()

    def viewportEvent(self, event):
        if event.type() in (event.Type.DragEnter, event.Type.Drop) and self._local_files(event.mimeData()):
            event.ignore()
            self._reject_file()
            return True
        return super().viewportEvent(event)

    def insertFromMimeData(self, mime):
        if self._local_files(mime):
            return self._reject_file()
        super().insertFromMimeData(mime)

    def inputMethodEvent(self, event):
        # Preedit and cancellation can advance Qt's revision without editing the answer.
        keep = self.rejected_file() and not (event.commitString() or event.replacementLength())
        if event.commitString():
            self.commit_guard.start(0)
        super().inputMethodEvent(event)
        if keep:
            self._reject_file()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.composing or self.commit_guard.isActive() or event.isAutoRepeat():
                event.accept()
                return
            if not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                # Enter after a refused file must not send the old answer.
                if self.rejected_file():
                    self._rejected_revision = None
                    event.accept()
                    return
                self.advance.emit()
                event.accept()
                return
        super().keyPressEvent(event)


class _Choice(QWidget):
    """Keep the native radio control and wrap long labels and descriptions."""

    def __init__(self, title, description):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 5, 8, 5)
        self.radio = QRadioButton()
        self.radio.setAccessibleName(title)
        self.radio.setAccessibleDescription(description)
        layout.addWidget(self.radio, 0, Qt.AlignmentFlag.AlignTop)
        lines = QVBoxLayout()
        lines.setSpacing(3)
        lines.addWidget(_label(title))
        if description:
            lines.addWidget(_label(description, "muted"))
        layout.addLayout(lines, 1)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.radio.setFocus()
            self.radio.click()
        else:
            super().mouseReleaseEvent(event)


class _LongTitle(QLabel):
    """Wrap even unbroken names inside the question's scroll area."""

    def minimumSizeHint(self):
        return QSize(1, self.fontMetrics().height())

    def heightForWidth(self, width):
        return self.fontMetrics().boundingRect(
            QRect(0, 0, max(1, width), 0), Qt.TextFlag.TextWrapAnywhere, self.text()).height()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(self.palette().windowText().color())
        painter.drawText(self.rect(), Qt.TextFlag.TextWrapAnywhere, self.text())


class _Page(QScrollArea):
    selectionChanged = Signal()

    def __init__(self, question, dialog):
        super().__init__()
        self.question = question
        self.choices = question.get("options") or []
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        panel = QWidget()
        self.setWidget(panel)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 8, 0)
        layout.setSpacing(6)
        self.long_title = _LongTitle(panel)
        self.long_title.setTextFormat(Qt.TextFormat.PlainText)
        self.long_title.setWordWrap(True)
        self.long_title.setProperty("heading", True)
        self.long_title.hide()
        title = question["question"]
        self.setAccessibleName(title)
        layout.addWidget(_label(title))
        self.group = QButtonGroup(self)
        rows = list(self.choices)
        self._other_label = tr("其他")
        if rows and question.get("isOther"):
            used = {row["label"].strip() for row in rows}
            title_other = self._other_label
            if title_other in used:
                title_other = tr("自行填写")
                suffix = 2
                while title_other in used:
                    title_other = tr("自行填写（{}）", suffix)
                    suffix += 1
            rows.append({"label": title_other})
        for i, option in enumerate(rows):
            choice = _Choice(option["label"], option.get("description", ""))
            self.group.addButton(choice.radio, i)
            choice.radio.installEventFilter(self)
            layout.addWidget(choice)
        self.field = _Input(title)
        layout.addWidget(self.field)
        self.field.setVisible(not rows)
        layout.addStretch()
        self._focus_timer = QTimer(self)
        self._focus_timer.setSingleShot(True)
        self._focus_timer.timeout.connect(self._focus_other)
        self.group.idToggled.connect(self._selected)
        self.group.idClicked.connect(self._choose)
        self.selectionChanged.connect(dialog.edited)
        self.field.textChanged.connect(dialog.edited)
        self.field.fileRejected.connect(dialog.input_changed)
        self.field.compositionChanged.connect(dialog.input_changed)
        self.field.advance.connect(dialog.advance)
        self.field.textChanged.connect(self._editing)
        self.field.compositionChanged.connect(self._preedit)

    def _preedit(self):
        if self.field.hasFocus() and (self.field.composing or self.field.commit_guard.isActive()):
            self._show_field()

    def _editing(self):
        # Qt also emits textChanged during preedit cancellation.
        if self.field.hasFocus() and not self.field.composing:
            self._show_field()

    def _show_field(self):
        self.field.ensureCursorVisible()
        bar = self.verticalScrollBar()
        bar.setValue(bar.maximum())
        # A long path can widen the page. A short window may show only part of the editor.
        self._show_caret()

    def _show_caret(self):
        caret = self.field.cursorRect()
        point = self.field.viewport().mapTo(self.widget(), caret.center())
        self.ensureVisible(point.x(), point.y(), 24, caret.height() // 2 + 2)

    def show_title(self, visible):
        bar = self.verticalScrollBar()
        field = self.field
        if (visible and self.long_title.isHidden() and field.isVisible()
                and bar.value() == bar.maximum() and (field.composing or not field.document().isEmpty())
                and field.viewport().rect().contains(field.cursorRect().center())):
            point = field.viewport().mapTo(self.viewport(), field.cursorRect().center())
            if self.viewport().rect().contains(point):
                # Inserting the title can grow the page after the first resize.
                old_end = bar.maximum()

                def follow(_minimum, maximum):
                    if (field.isVisible() and self.long_title.isVisible()
                            and bar.value() == old_end and maximum > old_end):
                        bar.setValue(maximum)
                        self._show_caret()

                bar.rangeChanged.connect(follow, Qt.ConnectionType.SingleShotConnection)
        self.long_title.setVisible(visible)

    def _show_choice(self, button):
        row = button.parentWidget()
        if row.height() <= self.viewport().height():
            self.ensureWidgetVisible(row, 0, 0)
        else:
            # A taller row should start at its label, not halfway through the description.
            self.verticalScrollBar().setValue(row.y())
            self.ensureWidgetVisible(button, 0, 0)

    def eventFilter(self, watched, event):
        if (isinstance(watched, QRadioButton) and event.type() == event.Type.FocusIn
                and event.reason() in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason)):
            self._show_choice(watched)
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        # Follow a visible answer across resizing, but leave a scrolled-away question alone.
        bar = self.verticalScrollBar()
        follow = (bar.value() == bar.maximum() and self.field.isVisible()
                  and (self.field.rejected_file() or not self.field.document().isEmpty()))
        selected = self.group.checkedButton()
        caret = self.field.viewport().mapTo(self.viewport(), self.field.cursorRect().center())
        keep = (selected and selected.hasFocus()
                and 0 <= selected.mapTo(self.viewport(), selected.rect().center()).y() < event.oldSize().height())
        super().resizeEvent(event)
        if follow:
            bar.setValue(bar.maximum())
            if QRect(QPoint(), event.oldSize()).contains(caret):
                self._show_caret()
        elif keep:
            self.ensureWidgetVisible(selected, 0, 12)

    def _selected(self, index, checked):
        # Native accessibility actions can change the selection without a click.
        if checked:
            other = index == len(self.choices)
            if not other and self.field.hasFocus():
                self.group.button(index).setFocus()
            self.field.setVisible(other)
            self.selectionChanged.emit()
            if self.isVisible():
                self._choose(index)

    def _choose(self, index):
        if index == len(self.choices):
            # Arrow keys can move focus back to the radio after the click.
            self._focus_timer.start(0)
        else:
            self._show_choice(self.group.button(index))

    def _focus_other(self):
        if self.field.isVisible():
            self.field.setFocus()
            self._show_field()

    def focus_answer(self):
        if self.field.isHidden():
            selected = self.group.checkedButton()
            (selected or self.group.button(0)).setFocus()
            if selected:
                self._show_choice(selected)
        else:
            self.field.setFocus()
            if not self.field.document().isEmpty():
                self._show_field()

    def answer(self):
        i = self.group.checkedId()
        if not self.field.isHidden():
            return self.field.text().strip()
        return self.choices[i]["label"].strip() if 0 <= i < len(self.choices) else ""

    def record(self):
        choice = self.group.checkedId()
        button = self.group.checkedButton()
        # Keep saved pages compatible. The option index identifies free input.
        label = button.accessibleName() if button else ""
        if button and choice == len(self.choices):
            label = self._other_label
        return dict(prompt=self.question["question"], choice=choice,
                    label=label, text=self.field.text())

    def restore(self, page):
        index = page["choice"]
        if index >= 0:
            button = self.group.button(index)
            if not button:
                raise ValueError
            if index == len(self.choices):
                # The extra option is generated locally. Keep its saved caption
                # across language changes without changing the draft on read.
                if not isinstance(page["label"], str) or not page["label"].strip():
                    raise ValueError
                self._other_label = page["label"]
            button.setChecked(True)
            self.field.setVisible(index == len(self.choices))
        self.field.setPlainText(page["text"])
        self.field.moveCursor(QTextCursor.MoveOperation.End)
        if self.record() != page:
            raise ValueError


class _Questions(QDialog):
    def __init__(self, w, key, request):
        super().__init__(w)
        self.w = w
        self.s = w.s
        self.key = key
        self.connection = _connection(self.s)
        self.drafts = getattr(getattr(w, "local_drafts", None), "answers", None)
        self.restoring = self.uncertain = False
        self.check_after = None
        self.sending = self.submitted = self.retired = False
        self.error = ""
        bind(self, 'windowTitle', "回答问题")
        self.setWindowModality(Qt.WindowModality.WindowModal)
        has_other = any(q.get("isOther") and q.get("options") for q in request["questions"])
        available = w.screen().availableGeometry()
        self.resize(min(510, available.width() - 32), min(435 if has_other else 365, available.height() - 48))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        head = QHBoxLayout()
        self.title = _label(style="heading")
        self.title.setMinimumWidth(1)
        self.counter = _label(style="muted")
        head.addWidget(self.title, 1)
        head.addWidget(self.counter)
        layout.addLayout(head)
        self.device_hint = _label(style="muted")
        layout.addWidget(self.device_hint)
        self.pages = QStackedWidget()
        for question in deepcopy(request["questions"]):
            self.pages.addWidget(_Page(question, self))
        layout.addWidget(self.pages, 1)
        self.status = _label(style="muted")
        layout.addWidget(self.status)
        row = QHBoxLayout()
        row.addWidget(_PageButton(tr("稍后回答"), self.reject))
        row.addStretch()
        self.previous = _PageButton(tr("上一题"), lambda: self.go(self.pages.currentIndex() - 1))
        self._revision = 0
        self._pressed = self._mouse_press = None
        self.next = _PageButton(tr("下一题"), self._confirm)
        self.next.installEventFilter(self)
        self.next.pressed.connect(self._press)
        # A mouse press must not cancel preedit and submit the previous text.
        self.next.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.next.setProperty("primary", True)
        row.addWidget(self.previous)
        row.addWidget(self.next)
        layout.addLayout(row)
        self.s.changed.connect(self.sync)

    def restore(self):
        record = self.drafts.get(self.key) if self.drafts else None
        if not record:
            return
        self.restoring = True
        if len(record["pages"]) != self.pages.count() or not 0 <= record["index"] < self.pages.count():
            raise ValueError
        for i, page in enumerate(record["pages"]):
            self.pages.widget(i).restore(page)
        self.pages.setCurrentIndex(record["index"])
        self.uncertain = record["uncertain"]
        self.restoring = False

    def _record(self):
        pages = [self.pages.widget(i).record() for i in range(self.pages.count())]
        if any(p["choice"] >= 0 or p["text"] for p in pages):
            return dict(index=self.pages.currentIndex(), pages=pages, uncertain=self.uncertain)
        return None

    def _remember(self):
        if self.drafts and self._current() and not (self.sending or self.submitted or self.restoring):
            try:
                self.drafts.update(self.key, self._record())
            except ValueError as error:
                self.error = str(error)
                return False
        return True

    def _current(self):
        return (not self.retired and self.s is self.w.s
                and self.connection == _connection(self.s) and self.key == _live_key(self.w))

    def retire(self):
        self.retired = True
        self.w._question_dialogs.pop(self.key, None)
        self.close()
        self.deleteLater()

    def sync(self):
        if self.retired:
            return
        _, cid, turn, _, _ = self.key
        chat = next((c for c in self.s.data["chats"] if c["id"] == cid), {})
        if self.connection != _connection(self.s) or self.s is not self.w.s:
            self.retire()
            return
        if chat.get("latestTurn") != turn or not _waiting(chat):
            if self.isVisible() and not self.sending:
                self.w.notify(tr("问题已回答或已结束"))
            self.retire()
            return
        if not self._current():
            # A direct request can temporarily cover a pending async question.
            self.hide()
            return
        if self.check_after is not None and self.s.state_applied > self.check_after:
            self.check_after = None
        self.update_actions()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._heading()

    def _heading(self):
        page = self.pages.currentWidget()
        title = page.question.get("header") or tr("请补充信息")
        width = max(1, self.width() - 64 - self.counter.sizeHint().width())
        font = self.title.fontMetrics()
        box = font.boundingRect(QRect(0, 0, width, 0), Qt.TextFlag.TextWordWrap, title)
        long = box.width() > width or box.height() > 2 * font.height()
        if long and not page.long_title.text():
            page.long_title.setText(title)
            page.long_title.setAccessibleName(title)
            page.widget().layout().insertWidget(0, page.long_title)
        page.show_title(long)
        self.title.setText(tr("请补充信息") if long else title)
        self.title.setAccessibleName(self.title.text())

    def go(self, index):
        if self.sending or not 0 <= index < self.pages.count():
            return
        changed = self.pages.currentIndex() != index
        self.pages.setCurrentIndex(index)
        if changed:
            self._revision += 1
            self._remember()
        page = self.pages.currentWidget()
        self.counter.setText(f"{index + 1} / {self.pages.count()}" if self.pages.count() > 1 else "")
        self._heading()
        self.update_actions()
        page.focus_answer()

    def edited(self):
        if self.restoring:
            return
        self.error = ""
        self._remember()
        self.input_changed()

    def input_changed(self):
        self._revision += 1
        self.update_actions()

    def update_actions(self):
        hint = _device_hint(self.s, self.s.data.get("question") or {}, self.key[2])
        if self.device_hint.text() != hint:
            self._revision += 1
        self.device_hint.setText(hint)
        self.device_hint.setVisible(bool(hint))
        page = self.pages.currentWidget()
        index, count = self.pages.currentIndex(), self.pages.count()
        final = index == count - 1
        answer = page.answer()
        reason = self.error
        if self.sending:
            reason = tr("正在提交回答…")
        elif not self.s.online:
            reason = tr("等待重新连接，回答会留在此窗口。")
        elif self.check_after is not None:
            reason = tr("提交结果未确认，正在核对问题…")
        elif not page.field.isHidden() and page.field.rejected_file():
            reason = tr("这里只能发文字。请在对话输入框添加附件。")
        elif len(answer) > 8000 or "\x00" in answer:
            reason = tr("每题最多 8,000 字，请检查回答内容。")
        elif self.uncertain and not reason:
            reason = tr("上次提交结果未确认，请核对后再重试。")
        elif not reason and self.drafts:
            if self.drafts.read_error:
                reason = tr("无法读取本机原稿。当前回答仅在此窗口保留。")
            elif self.key in self.drafts.conflicts:
                reason = tr("其他窗口已更改本机原稿。这里保留了本窗口的编辑，请核对后再提交。")
        self.status.setText(reason)
        self.status.setVisible(bool(reason))
        self.pages.setEnabled(not self.sending)
        self.previous.setVisible(count > 1)
        self.previous.setEnabled(not self.sending and index > 0)
        self.next.setText(tr("下一题") if not final else tr("核对并重试") if self.uncertain else tr("提交回答"))
        self.next.setEnabled(not self.sending and not self.submitted and not page.field.composing
                             and 0 < len(answer) <= 8000
                             and "\x00" not in answer and (not final or self._can_submit()))

    def _can_submit(self):
        return (self.s.online and not self.s.loading and self.check_after is None
                and not getattr(self.s, "switching_editor", False) and self._current())

    def _gesture(self):
        s = self.s
        return (getattr(s, "connection_epoch", 0), getattr(s, "navigation", 0),
                s.online, s.loading, _live_key(self.w), self.pages.currentIndex(),
                self.uncertain, self._revision, _device_hint(s, s.data.get("question") or {}, self.key[2]))

    def eventFilter(self, watched, event):
        # A held pointer can leave and re-enter, making Qt emit pressed again.
        if watched is self.next:
            kind = event.type()
            if kind == event.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._mouse_press = self._gesture()
            elif kind == event.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                self._mouse_press = None
            elif kind in (event.Type.Hide, event.Type.UngrabMouse):
                self._mouse_press = None
                self._revision += 1
        return super().eventFilter(watched, event)

    def _press(self):
        self._pressed = self._mouse_press or self._gesture()

    def _confirm(self):
        pressed, self._pressed = self._pressed, None
        if pressed != self._gesture():
            self.error = tr("回答或连接已变化，请核对后再试。")
            self.update_actions()
            return
        self.advance()

    def advance(self):
        if self.retired or not self.isVisible() or not self._current() or not self.next.isEnabled():
            return
        field = self.pages.currentWidget().field
        if field.composing or field.commit_guard.isActive():
            return
        index = self.pages.currentIndex()
        if index + 1 < self.pages.count():
            self.go(index + 1)
            return
        if not self._can_submit():
            return
        answers = {}
        for i in range(self.pages.count()):
            page = self.pages.widget(i)
            value = page.answer()
            if not value or len(value) > 8000 or "\x00" in value:
                self.go(i)
                return
            answers[page.question["id"]] = {"answers": [value]}
        if not self.uncertain or self._confirm_retry():
            self._post(answers)

    def _confirm_retry(self):
        before = self._record(), self._gesture()
        confirmed = confirm_action(
            self, tr("重新提交回答"), tr("上次提交结果未确认。已核对当前问题和回答，确定重新提交吗？"), tr("重新提交"))
        return (confirmed and isValid(self) and self.isVisible()
                and self._can_submit() and not self.sending and not self.submitted
                and before == (self._record(), self._gesture()))

    def _post(self, answers):
        if self.drafts:
            try:
                if not self._remember():
                    self.update_actions()
                    return
                self.drafts.begin(self.key)
            except ValueError as error:
                self.error = str(error)
                self.update_actions()
                return
        self.sending = True
        self.update_actions()
        replied = False

        def finish(success):
            nonlocal replied
            if replied:
                return
            replied = True
            s = self.s
            valid = (isValid(self.w) and not getattr(self.w, "_closed", False) and self.w.s is s
                     and self.connection == _connection(s))
            # Another device can end the question and retire its window first.
            # Settle the original draft exactly once, even after that window closes.
            clean = self.drafts.finish(self.key, success and valid) if self.drafts else None
            if not valid or self.retired or not isValid(self):
                return
            self.sending = False
            self.submitted = success
            if success:
                self.accept()
                if clean is not False and self._current():
                    self.w.notify(tr("Jarvis 已收到回答"))
            else:
                self.uncertain = True
                self.check_after = getattr(s, "state_started", None)
                self.sync()
            s.refresh()

        _, cid, _, group, _ = self.key
        self.s.api.post("answer", dict(chat=cid, id=group, answers=answers),
                        lambda _: finish(True), lambda _: finish(False))

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not event.isAutoRepeat():
                focus = self.focusWidget()
                if isinstance(focus, QPushButton) or isinstance(focus, QRadioButton) and not focus.isChecked():
                    focus.click()
                else:
                    self.advance()
            return
        super().keyPressEvent(event)


def show_questions(w, question=None):
    """Reopen only the matching local draft. Never retarget a stale button."""
    current = w.s.data.get("question")
    expected = question.get("id") if isinstance(question, dict) else question
    key = _live_key(w)
    if (not key or question is not None and expected != current["id"]
            or isinstance(question, dict) and "questions" in question and question_signature(question) != key[-1]):
        w.notify(tr("问题已回答或已结束"))
        return None
    if not hasattr(w, "_question_dialogs"):
        w._question_dialogs = {}
    dialog = w._question_dialogs.get(key)
    if dialog and not dialog._current():
        dialog.retire()
        dialog = None
    if dialog and dialog.submitted:
        w.notify(tr("Jarvis 已收到回答"))
        return None
    drafts = getattr(getattr(w, "local_drafts", None), "answers", None)
    if drafts and can_forget(w, key):
        # A different window may have saved or cleared the same answer since
        # startup. Reload can retire an unchanged, hidden copy of the form.
        try:
            drafts.reload()
        except DraftError as error:
            # A damaged file must not resurface a cached, possibly deleted
            # answer. New replies and this window's own edits remain usable.
            saved = drafts.snapshot and drafts.snapshot.records.get(key)
            local = drafts.get(key)
            if saved and local and local == dict(saved, index=local["index"]):
                w.notify(str(error))
                return None
        except ValueError as error:
            w.notify(str(error))
            return None
        if key != _live_key(w):
            return None
        dialog = w._question_dialogs.get(key)
    if dialog is None:
        dialog = w._question_dialogs[key] = _Questions(w, key, current)
        try:
            dialog.restore()
        except (KeyError, IndexError, TypeError, ValueError):
            dialog.retire()
            w.notify(tr("无法核对回答草稿，请先检查原问题"))
            return None
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    dialog.go(dialog.pages.currentIndex())
    return dialog
