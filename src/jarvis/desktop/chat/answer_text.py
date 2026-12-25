"""Retain draft text and selection when input method composition is cancelled."""

import time

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QGuiApplication, QInputMethodEvent
from PySide6.QtWidgets import QPlainTextEdit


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
