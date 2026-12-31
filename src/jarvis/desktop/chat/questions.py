"""Native input requests shared by direct and asynchronous Codex questions."""
from copy import deepcopy
import unicodedata
import hashlib
import json
import re

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QTextCursor
from PySide6.QtWidgets import (
    QButtonGroup, QHBoxLayout, QLabel, QMessageBox, QPushButton, QRadioButton, QScrollArea,
    QSizePolicy, QStackedWidget, QToolButton, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ..i18n import bind, tr
from ..design import color, confirm_action, icon, motion_curve, motion_enabled, on_motion_disabled, tool
from ..overlay import Overlay
from ..services.local_drafts import DraftError
from .answer_text import TextOnlyEdit


def _valid_answer(value):
    return 0 < len(value) <= 8000 and not re.search(r"[\x00\ud800-\udfff]", value)


def question_signature(request):
    """The same request ID must still describe exactly the same ordered form."""
    def text(value):
        return isinstance(value, str) and not re.search(r"[\x00\ud800-\udfff]", value)

    if not isinstance(request, dict) or request.get("isSecret", False) is not False:
        return ""
    questions = request.get("questions")
    if not isinstance(questions, list) or not 1 <= len(questions) <= 3:
        return ""
    # Check the public shape before building widgets from a new snapshot.
    # Otherwise duplicate IDs can silently replace an earlier answer.
    seen = set()
    for q in questions:
        if (not isinstance(q, dict) or q.get("isSecret", False) is not False
                or not isinstance(q.get("isOther", False), bool)
                or not text(q.get("id")) or not q["id"].strip() or len(q["id"]) > 256
                or q["id"] in seen or not text(q.get("header", ""))
                or not text(q.get("question")) or not q["question"].strip()):
            return ""
        seen.add(q["id"])
        options = q.get("options")
        if options is not None and not isinstance(options, list):
            return ""
        for opt in options or ():
            if (not isinstance(opt, dict) or not text(opt.get("label"))
                    or not 1 <= len(opt["label"].strip()) <= 8000
                    or not text(opt.get("description", ""))):
                return ""
    body = json.dumps(questions, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def draft_key(s, request):
    return s.pid, s.cid, s.chat().get("latestTurn"), request["id"], question_signature(request)


def _connection(s):
    return s.api, getattr(s.api, "base", ""), s.data.get("device"), s.data.get("initialProject")


def _device_context(s, request, turn_id):
    # A branch can retain the original meaning of “here” across devices.
    # Never infer it from the sender, the preferred target or another turn.
    turn = next((t for t in reversed(s.data.get("turns") or ()) if t.get("id") == turn_id), {})
    names = {"windows": "Windows", "mac": "Mac"}
    origin = names.get(str(turn.get("originDevice")))
    current = names.get(s.data.get("device"))
    lines = []
    reference = ""
    if origin and current and origin != current:
        reference = origin
        lines.append(tr("原文“本机”指 {} · {} 回答", origin, current))
    elif not origin:
        lines.append(tr("原消息中的“本机”指向不明。"))
    if lines and request.get("isBlocking", "collaboration" not in request) is False:
        lines.append(tr("回答将追加到任务，请写明设备名。"))
    return reference, "\n".join(lines)


def _device_hint(s, request, turn_id):
    return _device_context(s, request, turn_id)[1]


def _live_key(w):
    s = w.s
    request = s.data.get("question")
    chat = s.chat()
    waiting = _waiting(chat)
    binding = getattr(s, "_binding", None)
    if (not isinstance(request, dict) or not s.cid or not s.pid or not chat.get("latestTurn")
            or chat.get("project", s.pid) != s.pid or not isinstance(waiting, str) or not waiting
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
        self.setMinimumHeight(34)
        self.setCursor(Qt.PointingHandCursor)
        self.clicked.connect(callback)

    def mouseDoubleClickEvent(self, event):
        # The same button can turn into Submit after the first click.
        event.accept()


class _Input(TextOnlyEdit):
    advance = Signal()

    def __init__(self, title):
        super().__init__()
        self.setAccessibleName(title)
        bind(self, 'placeholderText', "输入回答，Shift + Enter 换行")
        self.setTabChangesFocus(True)
        self.setFixedHeight(max(82, self.fontMetrics().lineSpacing() * 3 + 20))

    def resizeEvent(self, event):
        # Line wrapping can move the caret when the dialog narrows.
        keep = self.hasFocus() and QRect(QPoint(), event.oldSize()).intersects(self.cursorRect())
        super().resizeEvent(event)
        if keep:
            self.ensureCursorVisible()

    def text(self):
        return self.message_text()

    def consume_rejection(self):
        if not self.rejected_file():
            return False
        self._rejected_revision = None
        return True

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.editing_candidate() or event.isAutoRepeat():
                event.accept()
                return
            if not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.advance.emit()
                event.accept()
                return
        super().keyPressEvent(event)


class _Wrapped(QLabel):
    """Keep unbroken paths and identifiers inside the same vertical scroll area."""

    def __init__(self, text="", parent=None):
        super().__init__(parent)
        self.setTextFormat(Qt.PlainText)
        self.setWordWrap(True)
        self.setText(text)
        policy = QSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def minimumSizeHint(self):
        return QSize(1, self.fontMetrics().height())

    def _flags(self, width):
        wrap = Qt.TextWordWrap
        rect = QRect(0, 0, max(1, width), 0)
        if self.fontMetrics().boundingRect(rect, wrap, self.text()).width() > width:
            wrap = Qt.TextWrapAnywhere
        align = Qt.AlignRight if self.isRightToLeft() else Qt.AlignLeft
        return int(wrap) | int(align) | int(Qt.AlignAbsolute)

    def heightForWidth(self, width):
        return self.fontMetrics().boundingRect(
            QRect(0, 0, max(1, width), 0), self._flags(width), self.text()).height()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            # The interface can be RTL while the question is in another
            # language. Keep trailing punctuation with its own text.
            for ch in self.text():
                direction = unicodedata.bidirectional(ch)
                if direction in ("R", "AL", "L"):
                    painter.setLayoutDirection(Qt.LeftToRight if direction == "L" else Qt.RightToLeft)
                    break
            painter.setPen(self.palette().windowText().color())
            painter.drawText(self.rect(), self._flags(self.width()), self.text())


class _Choice(QWidget):
    """A whole-row hit target, with a native radio for keyboard and screen readers."""

    def __init__(self, title, description):
        super().__init__()
        self._pressed = False
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(11)
        self.radio = QRadioButton()
        self.radio.setAccessibleName(title)
        self.radio.setAccessibleDescription(description)
        marker = QVBoxLayout()
        marker.addSpacing(max(1, (self.fontMetrics().height() - 14) // 2))
        marker.addWidget(self.radio)
        marker.addStretch()
        layout.addLayout(marker)
        lines = QVBoxLayout()
        lines.setSpacing(3)
        name = _Wrapped(title)
        name.setStyleSheet("font-weight: 500;")
        name.setAttribute(Qt.WA_TransparentForMouseEvents)
        lines.addWidget(name)
        if description:
            detail = _Wrapped(description)
            detail.setProperty("muted", True)
            detail.setStyleSheet("font-size: 13px;")
            detail.setAttribute(Qt.WA_TransparentForMouseEvents)
            lines.addWidget(detail)
        layout.addLayout(lines, 1)
        self.setCursor(Qt.PointingHandCursor)
        self._highlight = QVariantAnimation(self)
        self._highlight.setDuration(110)
        self._highlight.setEasingCurve(motion_curve("ease"))
        self._highlight.valueChanged.connect(self._redraw)
        on_motion_disabled(self._highlight.stop)
        self.radio.toggled.connect(self._transition)
        self.radio.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.FocusIn, QEvent.FocusOut):
            self.update()
        return False

    def _redraw(self):
        self.update()

    def _transition(self, checked):
        start = self._highlight.currentValue() if self._highlight.state() == QVariantAnimation.State.Running else None
        self._highlight.stop()
        if self.isVisible() and motion_enabled():
            self._highlight.setStartValue(start if start is not None else float(not checked))
            self._highlight.setEndValue(float(checked))
            self._highlight.start()
        self.update()

    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            bounds = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
            painter.setPen(Qt.NoPen)
            if self.underMouse() and self.isEnabled():
                painter.setBrush(QColor(color("pressed" if self._pressed else "hover")))
                painter.drawRoundedRect(bounds, 10, 10)
            amount = (self._highlight.currentValue() if self._highlight.state() == QVariantAnimation.State.Running
                      else float(self.radio.isChecked()))
            if amount:
                painter.setOpacity(amount * .78)
                painter.setBrush(QColor(color("selection")))
                painter.drawRoundedRect(bounds, 10, 10)
            if self.radio.hasFocus():
                painter.setOpacity(1.)
                painter.setPen(QColor(color("focus")))
                painter.setBrush(Qt.NoBrush)
                painter.drawRoundedRect(bounds, 10, 10)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._pressed = True
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self._pressed and event.button() == Qt.LeftButton:
            self._pressed = False
            self.update()
            if self.rect().contains(event.position().toPoint()):
                self.radio.setFocus(Qt.MouseFocusReason)
                self.radio.click()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class _Page(QScrollArea):
    selectionChanged = Signal()
    advanceRequested = Signal()

    def __init__(self, question, dialog):
        super().__init__()
        self.question = question
        self.choices = question.get("options") or []
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        panel = QWidget()
        self.setWidget(panel)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)
        self.long_title = _Wrapped(parent=panel)
        self.long_title.setProperty("heading", True)
        self.long_title.hide()
        self.hint = _Wrapped()
        self.hint.setProperty("muted", True)
        self.hint.setStyleSheet("font-size: 13px;")
        self.hint.hide()
        layout.addWidget(self.hint)
        title = question["question"]
        self.setAccessibleName(title)
        self.prompt = _Wrapped(title)
        self.prompt.setStyleSheet("font-size: 18px; font-weight: 600;")
        layout.addWidget(self.prompt)
        layout.addSpacing(7)
        self.group = QButtonGroup(self)
        self._other_label = tr("其他")
        self._option_names = {item["label"].strip() for item in self.choices}
        for i, option in enumerate(self.choices):
            choice = _Choice(option["label"], option.get("description", ""))
            self.group.addButton(choice.radio, i)
            choice.radio.installEventFilter(self)
            layout.addWidget(choice)
        self.field = _Input(title)
        self.field.setObjectName("questionInput")
        self.field.installEventFilter(self)
        self.field.viewport().installEventFilter(self)
        self.other = None
        if self.choices and question.get("isOther"):
            # No need to choose "Other" to reveal the input. Its radio
            # distinguishes a retained draft from the answer being sent.
            self.other = QRadioButton()
            self.other.setCursor(Qt.PointingHandCursor)
            self.manual_label()
            self.other.installEventFilter(self)
            self.group.addButton(self.other, len(self.choices))
            custom = QHBoxLayout()
            custom.setContentsMargins(12, 4, 1, 0)
            custom.setSpacing(11)
            custom.addWidget(self.other)
            custom.addWidget(self.field, 1)
            layout.addLayout(custom)
        else:
            layout.addWidget(self.field)
            self.field.setVisible(not self.choices)
        layout.addStretch()
        self._focus_timer = QTimer(self)
        self._focus_timer.setSingleShot(True)
        self._focus_timer.timeout.connect(self._focus_other)
        self.group.idToggled.connect(self._selected)
        self.group.idClicked.connect(self._choose)
        self.selectionChanged.connect(dialog.edited)
        self.field.textChanged.connect(self._editing)
        self.field.textChanged.connect(dialog.edited)
        self.field.fileRejected.connect(dialog.input_changed)
        self.field.compositionChanged.connect(dialog.input_changed)
        self.field.advance.connect(self._enter)
        self.advanceRequested.connect(dialog.advance)
        self.field.compositionChanged.connect(self._preedit)

    def _enter(self):
        # Tab through the editor without changing a suggestion. Return in the
        # editor selects its retained text first, just like clicking into it.
        if not self.field.isVisible() or not self.field.isEnabled():
            return
        if self.other and not self.other.isChecked():
            self.other.setChecked(True)
            return
        self.advanceRequested.emit()

    def manual_label(self):
        # Choices come from the model and can themselves be called "Other"
        # or "Write your own". Keep the editor distinguishable on reopening
        # in another language, without changing the saved answer.
        label = tr("自行填写")
        suffix = 2
        while label in self._option_names:
            label = tr("自行填写（{}）", suffix)
            suffix += 1
        if self.other:
            self.other.setAccessibleName(label)
            self.other.setToolTip(label)
        return label

    def _preedit(self):
        if self.field.hasFocus() and (self.field.composing or self.field.commit_guard.isActive()):
            if self.field.commit_guard.isActive() and self.other:
                self.other.setChecked(True)
            self._show_field()

    def _editing(self):
        # Accessibility clients can replace the value without keyboard focus.
        # Ignore hidden draft restoration, disabled forms and IME preedit.
        if not self.field.isVisible() or not self.field.isEnabled() or self.field.composing:
            return
        if self.other:
            self.other.setChecked(True)
        if self.field.hasFocus():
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
        if button is self.other:
            self.ensureWidgetVisible(self.field, 0, 0)
            return
        row = button.parentWidget()
        if row.height() <= self.viewport().height():
            self.ensureWidgetVisible(row, 0, 0)
        else:
            # A taller row should start at its label, not halfway through the description.
            self.verticalScrollBar().setValue(row.y())
            self.ensureWidgetVisible(button, 0, 0)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.MouseButtonPress, QEvent.KeyPress) and watched in (
                self.field, self.field.viewport()):
            if event.type() == QEvent.MouseButtonPress and self.other and event.button() == Qt.LeftButton:
                self.other.setChecked(True)
            if (event.type() == QEvent.KeyPress and self.other and not self.field.composing
                    and self.field.document().isEmpty() and not event.modifiers()
                    and event.key() in (Qt.Key_Up, Qt.Key_Down)):
                option = self.group.button(0 if event.key() == Qt.Key_Down else len(self.choices) - 1)
                option.setFocus(Qt.TabFocusReason)
                option.setChecked(True)
                return True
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
            if not other:
                self.field.consume_rejection()
                self._focus_timer.stop()
                if self.field.hasFocus():
                    self.group.button(index).setFocus()
            self.selectionChanged.emit()
            if self.isVisible():
                self._choose(index)

    def _choose(self, index):
        if index == len(self.choices):
            # The editor may already own focus below a long question when
            # an accessibility action activates the write-in option.
            if self.field.hasFocus():
                self._show_field()
            else:
                # Arrow keys can move focus back to the radio after the click.
                self._focus_timer.start(0)
        else:
            self._show_choice(self.group.button(index))

    def _focus_other(self):
        if self.field.isVisible() and self.other and self.other.isChecked():
            self.field.setFocus()
            self._show_field()

    def focus_answer(self):
        selected = self.group.checkedButton()
        if self.field.isHidden() or selected and selected is not self.other:
            (selected or self.group.button(0)).setFocus()
            if selected:
                self._show_choice(selected)
        else:
            self.field.setFocus()
            if not self.field.document().isEmpty():
                self._show_field()
            else:
                self.verticalScrollBar().setValue(0)

    def answer(self):
        i = self.group.checkedId()
        if 0 <= i < len(self.choices):
            return self.choices[i]["label"].strip()
        if self.choices and (not self.other or not self.other.isChecked()):
            return ""
        return self.field.text().strip()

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
        self.field.setPlainText(page["text"])
        self.field.moveCursor(QTextCursor.MoveOperation.End)
        if self.record() != page:
            raise ValueError


class _Questions(Overlay):
    def __init__(self, w, key, request):
        super().__init__(w, "question", QSize(548, 460))
        self.covered = False
        self.w = w
        self.s = w.s
        self.key = key
        self._blocking = request.get("isBlocking", "collaboration" not in request)
        self.connection = _connection(self.s)
        self.drafts = getattr(getattr(w, "local_drafts", None), "answers", None)
        self.restoring = self.uncertain = False
        self.check_after = None
        self.sending = self.submitted = self.retired = False
        self.error = ""
        bind(self, 'windowTitle', "回答问题")
        layout = QVBoxLayout(self.panel)
        layout.setContentsMargins(24, 15, 24, 20)
        layout.setSpacing(12)
        head = QHBoxLayout()
        head.setSpacing(10)
        self.title = _label(style="muted")
        self.title.setWordWrap(False)
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.counter = _label(style="muted")
        self.counter.setLayoutDirection(Qt.LeftToRight)
        self.counter.setWordWrap(False)
        head.addWidget(self.title, 1)
        self.context = tool("right", "", self._toggle_context)
        self.context.setObjectName("questionContext")
        self.context.setCheckable(True)
        self.context.setFocusPolicy(Qt.TabFocus)
        self.context.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.context.setIconSize(QSize(15, 15))
        self.context.setStyleSheet("font-size: 13px; color: palette(dark);")
        self.context.hide()
        self._context_scroll = None
        head.addWidget(self.context)
        self.write = tool("edit", tr("自行填写"), self._write_answer)
        self.write.setObjectName("questionWrite")
        self.write.setFocusPolicy(Qt.TabFocus)
        self.write.setIconSize(QSize(15, 15))
        self.write.hide()
        head.addWidget(self.write)
        head.addWidget(self.counter)
        self.dismiss = tool("close", tr("关闭"), self.reject)
        self.dismiss.setObjectName("questionClose")
        head.addWidget(self.dismiss)
        layout.addLayout(head)
        self.pages = QStackedWidget()
        for question in deepcopy(request["questions"]):
            page = _Page(question, self)
            self.pages.addWidget(page)
            page.verticalScrollBar().rangeChanged.connect(self._write_link)
        layout.addWidget(self.pages, 1)
        self.status = _Wrapped()
        self.status.setProperty("muted", True)
        self.status.setStyleSheet("font-size: 13px;")
        layout.addWidget(self.status)
        row = self.actions = QHBoxLayout()
        row.setSpacing(8)
        self.defer = _PageButton(tr("稍后回答"), self.reject)
        bind(self.defer, "text", "稍后回答")
        self.defer.setProperty("flat", True)
        row.addWidget(self.defer)
        row.addStretch()
        self.previous = _PageButton(tr("上一题"), lambda: self.go(self.pages.currentIndex() - 1))
        bind(self.previous, "accessibleName", "上一题")
        self._revision = 0
        self._pressed = self._mouse_press = None
        self.next = _PageButton(tr("下一题"), self._confirm)
        self.next.setAccessibleName(self.next.text())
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
        # The write-in radio follows focus and has the index after the last
        # suggestion. Selecting an empty editor alone must not create a draft.
        if any(p["text"].strip() or 0 <= p["choice"] < len(self.pages.widget(i).choices)
               for i, p in enumerate(pages)):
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
        if self.retired:
            return
        self.retired = True
        if self.w._question_dialogs.get(self.key) is self:
            del self.w._question_dialogs[self.key]
        self.close()
        self.deleteLater()

    def hideEvent(self, event):
        # A retry confirmation runs a nested event loop and is a separate
        # window. Hiding its parent alone can leave the next form blocked.
        if not event.spontaneous():
            for box in self.findChildren(QMessageBox):
                if box.parentWidget() is self and box.isVisible():
                    box.reject()
        super().hideEvent(event)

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
            if (self.submitted or self._blocking) and _waiting(chat) != self.key[3]:
                self.retire()
                return
            # A direct request can temporarily cover a pending async question.
            if self.isVisible():
                self.covered = True
            self.hide()
            return
        if self.check_after is not None and self.s.state_applied > self.check_after:
            self.check_after = None
        self.update_actions()

    @property
    def device_hint(self):
        return self.pages.currentWidget().hint

    def can_quit(self):
        # Keep the active editor in place while it owns unsent preedit text.
        reason = self.drafts.blocking_reason() if self.drafts else ""
        if not reason:
            return True
        self.status.setText(reason)
        self.status.show()
        self._fit_overlay()
        return False

    def _display_context(self):
        expanded = self.context.isChecked()
        arrow = "down" if expanded else "left" if self.isRightToLeft() else "right"
        self.context.setIcon(icon(arrow, 15, "muted"))
        for i in range(self.pages.count()):
            label = self.pages.widget(i).hint
            # Always show a warning when the original device is unknown.
            label.setVisible(bool(label.text()) and (expanded or self.context.isHidden()))

    def _toggle_context(self):
        page = self.pages.currentWidget()
        bar = page.verticalScrollBar()
        if self.context.isChecked():
            self._context_scroll = page, bar.value()
            bar.setValue(0)
        elif bar.value():
            bar.setValue(bar.value() - page.hint.height() - page.widget().layout().spacing())
        elif self._context_scroll and self._context_scroll[0] is page:
            bar.setValue(self._context_scroll[1])
        self._revision += 1
        self._display_context()
        self._fit_overlay()

    def _fit_overlay(self):
        # Let the form scroll under a stable header and a reachable action
        # row, even when the window is short or the language is verbose.
        width = min(548, self._available().width())
        compact = self._available().height() < 420
        layout = self.panel.layout()
        if compact:
            layout.setContentsMargins(16, 8, 16, 12)
        else:
            layout.setContentsMargins(24, 15, 24, 20)
        layout.setSpacing(8 if compact else 12)
        margins = layout.contentsMargins()
        # Calculate wraps at the real content width, including the panel's
        # styled border and a possible native vertical scroll bar.
        inside = max(1, width - margins.left() - margins.right() - 2 * self.panel.frameWidth())
        self._heading(inside)
        self._fit_actions(inside)
        # Use the same footprint for each step so advancing does not move
        # the primary button onto another action under a held pointer.
        text_width = max(1, inside - self.pages.currentWidget().verticalScrollBar().sizeHint().width())
        want = max(self.pages.widget(i).widget().layout().heightForWidth(text_width)
                   for i in range(self.pages.count()))
        fixed = (margins.top() + margins.bottom() + layout.itemAt(0).sizeHint().height()
                 + self.actions.sizeHint().height() + 2 * layout.spacing())
        if not self.status.isHidden():
            fixed += self.status.heightForWidth(inside) + layout.spacing()
        self._panel_size = QSize(width, max(220, min(630, fixed + want + 10)))
        super()._fit_overlay()

    def _fit_actions(self, width):
        # "Answer later" and the close button perform the same action.
        # Keep the latter and the full submit label on a crowded row.
        self.previous.setText(tr("上一题"))
        self.previous.setIcon(QIcon())
        caption = self.next.accessibleName()
        self.next.setText(caption)
        multi = self.pages.count() > 1
        minimum = self.next.sizeHint().width()
        if multi:
            minimum += self.previous.sizeHint().width() + 8
        show_later = minimum + self.defer.sizeHint().width() + 10 <= width
        self.defer.setVisible(show_later)
        self.dismiss.setToolTip(tr("关闭") if show_later or self.sending else tr("稍后回答"))
        self.dismiss.setAccessibleName(self.dismiss.toolTip())
        if multi and minimum > width:
            self.previous.setText("")
            self.previous.setIcon(icon("right" if self.isRightToLeft() else "left", 16))
            self.previous.setToolTip(tr("上一题"))
        else:
            self.previous.setToolTip("")
        # Some translations of "Review and retry" can exceed the whole row
        # even beside an icon. Keep the full instruction for assistive tools.
        available = width - (self.previous.sizeHint().width() + 8 if multi else 0)
        if (self.uncertain and self.pages.currentIndex() == self.pages.count() - 1
                and self.next.sizeHint().width() > available):
            self.next.setText(tr("重试"))
        self.next.setToolTip(caption if self.next.text() != caption else "")

    def _heading(self, available=None):
        page = self.pages.currentWidget()
        title = page.question.get("header") or tr("请补充信息")
        request = self.s.data.get("question")
        if title == "补充信息" and isinstance(request, dict) and request.get("isBlocking") is False:
            title = tr("补充信息")
        if available is None:
            margins = self.panel.layout().contentsMargins()
            available = self.panel.contentsRect().width() - margins.left() - margins.right()
        width = max(1, available - 50 - self.counter.sizeHint().width())
        # Use the same measurement when allocating shortcuts and drawing the
        # heading. A wider window must not move a readable title into the body.
        # Fallback glyphs may be taller than the UI font without wrapping.
        font = self.title.fontMetrics()
        flags = Qt.TextFlag.TextSingleLine | Qt.TextFlag.TextExpandTabs
        extent = font.boundingRect(QRect(0, 0, width, 0), flags, title).width()
        multiline = bool(re.search(r"[\r\n\u0085\u2028\u2029]", title))
        reserve = 110 if multiline else max(110, extent)
        if not self.context.isHidden():
            text = self.context.accessibleName()
            metrics = self.context.fontMetrics()
            short = tr("原文") + " · " + self._reference
            # Prefer the short label if the title fits without the edit button
            # but might be pushed out by the full label and the 40px shortcut.
            full = metrics.horizontalAdvance(text) + 38
            budget = width - reserve - 10
            if full > width - 160 or metrics.horizontalAdvance(short) + 38 <= budget < full + 40:
                text = short
            # Even the translated short form may cover the edit shortcut and
            # counter. Keep the device name and the full accessible hint.
            space = width - 10 - (0 if self.write.isHidden() else 40)
            if metrics.horizontalAdvance(text) + 38 > space - min(110, font.horizontalAdvance(tr("回答")) + 12):
                text = self._reference
            self.context.setText(text)
            self.context.setFixedWidth(max(metrics.horizontalAdvance(text) + 38, self.context.sizeHint().width()))
            width = max(1, width - self.context.width() - 10)
        label = page.manual_label()
        if not self.write.isHidden():
            wanted = self.write.fontMetrics().horizontalAdvance(label) + 38
            wide = wanted <= min(available // 3, width - reserve - 10)
            self.write.setText(label if wide else "")
            self.write.setToolTip(label)
            self.write.setAccessibleName(label)
            self.write.setToolButtonStyle(Qt.ToolButtonTextBesideIcon if wide else Qt.ToolButtonIconOnly)
            self.write.setFixedWidth(max(wanted, self.write.sizeHint().width()) if wide else 30)
            width = max(1, width - self.write.width() - 10)
        long = extent > width or multiline
        if long and page.long_title.text() != title:
            if not page.long_title.text():
                page.widget().layout().insertWidget(1, page.long_title)
            page.long_title.setText(title)
            page.long_title.setAccessibleName(title)
        page.show_title(long)
        caption = tr("请补充信息") if long else title
        if long and font.elidedText(caption, Qt.ElideRight, width) != caption:
            caption = tr("回答")
        self.title.setText(font.elidedText(caption, Qt.ElideRight, width) if long else title)
        self.title.setAccessibleName(caption)
        self.title.setToolTip(caption if caption != self.title.text() else "")

    def _write_link(self):
        # A short window or a long option can push the free-form editor
        # below the fold. Keep a direct way to reach it even without typing.
        page = self.pages.currentWidget()
        show = bool(page and not page.field.isHidden() and page.verticalScrollBar().maximum())
        self.write.setVisible(show)
        if self.isVisible():
            self._heading()

    def _write_answer(self):
        page = self.pages.currentWidget()
        if self.sending or page.field.isHidden() or not self._current():
            return
        if page.other:
            page.other.setChecked(True)
        page.field.setFocus()
        page._show_field()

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
        self.update_actions()
        self._fit_overlay()
        self._write_link()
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
        reference, hint = _device_context(self.s, self.s.data.get("question") or {}, self.key[2])
        hint_changed = self.device_hint.text() != hint
        if hint_changed:
            self._revision += 1
            self._reference = reference
            self.context.setAccessibleName(tr("“本机”指 {}", reference) if reference else "")
            self.context.setAccessibleDescription(hint)
            self.context.setToolTip(hint)
            self.context.setChecked(False)
            self.context.setVisible(bool(reference))
            self._context_scroll = None
            for i in range(self.pages.count()):
                self.pages.widget(i).hint.setText(hint)
            self._display_context()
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
            reason = self.error or tr("提交结果未确认，正在核对问题…")
        elif not page.field.isHidden() and page.field.rejected_file():
            reason = tr("这里只能发文字。请在对话输入框添加附件。")
        elif answer and not _valid_answer(answer):
            reason = tr("每题最多 8,000 字，请检查回答内容。")
        elif self.uncertain and not reason:
            reason = tr("上次提交结果未确认，请核对后再重试。")
        elif not reason and self.drafts:
            if self.drafts.read_error:
                reason = tr("无法读取本机原稿。当前回答仅在此窗口保留。")
            elif self.key in self.drafts.conflicts:
                reason = tr("其他窗口已更改本机原稿。这里保留了本窗口的编辑，请核对后再提交。")
        relayout = hint_changed or self.status.text() != reason
        self.status.setText(reason)
        self.status.setVisible(bool(reason))
        self.pages.setEnabled(not self.sending)
        # Hiding a submitted form cannot defer or withdraw its request.
        self.defer.setText(tr("关闭") if self.sending else tr("稍后回答"))
        self.context.setEnabled(not self.sending and not page.field.composing)
        self.write.setEnabled(not self.sending and not page.field.composing)
        self.previous.setVisible(count > 1)
        self.previous.setEnabled(not self.sending and index > 0)
        caption = tr("下一题") if not final else tr("核对并重试") if self.uncertain else tr("提交回答")
        if caption != self.next.accessibleName():
            self.next.setAccessibleName(caption)
            self.next.setText(caption)
            relayout = True
        if relayout and self.isVisible():
            self._fit_overlay()
        self.next.setEnabled(not self.sending and not self.submitted and not page.field.composing
                             and _valid_answer(answer) and (not final or self._can_submit()))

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
        page = self.pages.currentWidget()
        field = page.field
        if field.composing or field.commit_guard.isActive():
            return
        # Enter and the primary button must both guard the pre-paste text.
        if not field.isHidden() and field.consume_rejection():
            self.input_changed()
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
            if not _valid_answer(value):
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
        self.error = ""
        self.sending = True
        self.update_actions()
        replied = False
        was_uncertain = self.uncertain

        def finish(success, error=None):
            nonlocal replied
            if replied:
                return
            replied = True
            s = self.s
            status = getattr(error, "status", 0)
            rejected = (getattr(error, "sent", None) is False
                        or (400 <= status < 500 and status not in (408, 499)))
            valid = (isValid(self.w) and not getattr(self.w, "_closed", False) and self.w.s is s
                     and self.connection == _connection(s))
            # Another device can end the question and retire its window first.
            # Settle the original draft exactly once, even after that window closes.
            clean = None
            if self.drafts:
                clean = self.drafts.finish(self.key, success and valid,
                                           rejected=valid and rejected and not was_uncertain)
            if not valid or self.retired or not isValid(self):
                return
            self.sending = False
            self.submitted = success
            if success:
                self.accept()
                if clean is not False and self._current():
                    self.w.notify(tr("Jarvis 已收到回答"))
            elif rejected:
                # A failed retry does not resolve the first attempt's delivery.
                self.error = str(error)
                if status in (400, 409):
                    # A competing reply or stop may have won. Do not enable
                    # another click against a snapshot started before the error.
                    self.check_after = getattr(s, "state_started", None)
                self.sync()
            else:
                self.uncertain = True
                self.check_after = getattr(s, "state_started", None)
                self.sync()
            s.refresh()

        _, cid, turn, group, _ = self.key
        self.s.api.post("answer", dict(chat=cid, expectedTurn=turn, id=group, answers=answers),
                        lambda reply: finish(isinstance(reply, dict) and reply.get("ok") is True),
                        lambda error: finish(False, error))

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not event.isAutoRepeat():
                focus = self.focusWidget()
                if isinstance(focus, (QPushButton, QToolButton)) or isinstance(focus, QRadioButton) and not focus.isChecked():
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
    dialog.covered = False
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    dialog.go(dialog.pages.currentIndex())
    return dialog
