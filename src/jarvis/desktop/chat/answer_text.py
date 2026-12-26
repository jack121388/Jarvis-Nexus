"""Retain draft text and selection when input method composition is cancelled."""

import time

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QInputMethodEvent
from PySide6.QtWidgets import QBoxLayout, QHBoxLayout, QPlainTextEdit, QSizePolicy, QWidget


class DraftTextEdit(QPlainTextEdit):
    composing = False
    compositionChanged = Signal()
    _selection = None

    def inputMethodEvent(self, event):
        if self.isReadOnly():
            event.ignore()
            return
        self.composing = True
        # Keep selected text in the document until the IME commits. Letting
        # Qt remove it on preedit would turn cancellation into a deletion.
        cursor = self.textCursor()
        saved = None
        if self._selection:
            revision, selection = self._selection
            if (revision == self.document().revision() and not cursor.hasSelection()
                    and cursor.position() == selection.selectionStart()):
                saved = selection
        self._selection = None
        if event.commitString() or event.replacementStart() or event.replacementLength():
            if saved:
                self.setTextCursor(saved)
                saved = None
        elif event.preeditString() and cursor.hasSelection():
            saved = self.textCursor()
            cursor.setPosition(cursor.selectionStart())
            self.setTextCursor(cursor)
        super().inputMethodEvent(event)
        self.composing = bool(event.preeditString())
        if saved:
            if self.composing:
                self._selection = self.document().revision(), saved
            elif not event.attributes():
                self.setTextCursor(saved)
        self.compositionChanged.emit()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        if self.composing:
            self.inputMethodEvent(QInputMethodEvent())


def preserves_prompt_text(snapshot):
    version = snapshot.get("promptTextVersion")
    return type(version) is int and version == 1


class PromptTextEdit(DraftTextEdit):
    """Read edited prompts with the same line breaks as the composer."""

    _ime_until = 0

    def inputMethodEvent(self, event):
        if self.composing and event.commitString() and not event.preeditString() and not self.isReadOnly():
            # Some IMEs forward the confirmation key after the commit event.
            self._ime_until = time.monotonic() + .05
        super().inputMethodEvent(event)

    def event(self, event):
        if event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress):
            key = event.key()
            if self.composing and key == Qt.Key.Key_Escape:
                if event.type() == QEvent.Type.KeyPress:
                    QGuiApplication.inputMethod().reset()
                    if self.composing:
                        self.inputMethodEvent(QInputMethodEvent())
                event.accept()
                return True
            if ((key in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                 and (self.composing or time.monotonic() < self._ime_until))
                    or self.composing and key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab)):
                event.accept()
                return True
        return super().event(event)

    def message_text(self):
        # Qt's toPlainText converts non-breaking spaces into regular spaces.
        return self.document().toRawText().replace("\u2029", "\n").replace("\u2028", "\n")

    def createMimeDataFromSelection(self):
        data = super().createMimeDataFromSelection()
        text = self.textCursor().selectedText()
        if data and "\u00a0" in text:
            text = text.replace("\u2029", "\n").replace("\u2028", "\n")
            if data.text() == text.replace("\u00a0", " "):
                data.setText(text)
        return data


class TextOnlyEdit(PromptTextEdit):
    """Never replace selected text with the URI of a pasted or dropped file."""

    fileRejected = Signal()
    _rejected_revision = None

    def __init__(self):
        super().__init__()
        self.commit_guard = QTimer(self, singleShot=True)

    def editing_candidate(self):
        return self.composing or self.commit_guard.isActive()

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
        if event.type() in (QEvent.DragEnter, QEvent.Drop) and self._local_files(event.mimeData()):
            event.ignore()
            if not self.isReadOnly():
                self._reject_file()
            return True
        return super().viewportEvent(event)

    def insertFromMimeData(self, mime):
        if self._local_files(mime):
            if not self.isReadOnly():
                self._reject_file()
            return
        super().insertFromMimeData(mime)

    def inputMethodEvent(self, event):
        # Preedit and cancellation can advance Qt's revision without editing the text.
        keep = self.rejected_file() and not (event.commitString() or event.replacementLength())
        if not self.isReadOnly() and event.commitString():
            # A direct commit may also forward Return in the same event loop.
            self.commit_guard.start(0)
        super().inputMethodEvent(event)
        if keep:
            self._reject_file()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and self.editing_candidate():
            event.accept()
            return
        super().keyPressEvent(event)


class EditorActions(QWidget):
    """Keep every action legible even when labels change after a receipt."""

    def __init__(self, *buttons):
        super().__init__()
        self.buttons = buttons
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.setSizeConstraint(QHBoxLayout.SetNoConstraint)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        # Keep the final pair together and at the trailing edge. If space
        # runs out, move the other actions up instead of moving Send.
        self.first = QHBoxLayout()
        self.first.addWidget(buttons[0])
        self.first.addStretch()
        for button in buttons[1:-2]:
            self.first.addWidget(button)
        self.last = QHBoxLayout()
        for button in buttons[-2:]:
            self.last.addWidget(button)
        row.addLayout(self.first, 1)
        row.addLayout(self.last)

    def event(self, event):
        if event.type() in (QEvent.Resize, QEvent.LayoutRequest):
            row = self.layout()
            for group, buttons in ((self.first, self.buttons[:-2]), (self.last, self.buttons[-2:]),
                                   (row, self.buttons)):
                widths = [max(b.sizeHint().width(), b.minimumWidth()) for b in buttons if not b.isHidden()]
                needed = sum(widths) + max(0, len(widths) - 1) * row.spacing()
                wrap = needed > self.width()
                direction = QBoxLayout.TopToBottom if wrap else QBoxLayout.LeftToRight
                if group.direction() != direction:
                    group.setDirection(direction)
                    if group is row:
                        row.setAlignment(self.last, Qt.AlignTrailing if wrap else Qt.Alignment())
                    self.updateGeometry()
        return super().event(event)
