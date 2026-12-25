"""Project views, editing and review."""

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QTextDocument
from PySide6.QtWidgets import (
    QApplication, QBoxLayout, QLineEdit, QPushButton, QSizePolicy, QStyle,
    QStyleOptionButton, QStylePainter, QToolTip, QWidget,
)

from ..design import protect_ime


class ActionButton(QPushButton):
    """Elide only the painted caption if one translation exceeds the entire row."""

    def paintEvent(self, event):
        if self.width() >= self.sizeHint().width():
            return super().paintEvent(event)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        room = self.style().subElementRect(QStyle.SE_PushButtonContents, option, self).width()
        option.text = self.fontMetrics().elidedText(option.text, Qt.ElideMiddle, max(0, room))
        with QStylePainter(self) as painter:
            painter.drawControl(QStyle.CE_PushButton, option)

    def event(self, event):
        if event.type() == QEvent.ToolTip and self.width() < self.sizeHint().width():
            text = "\n".join(filter(None, (self.text(), self.toolTip())))
            QToolTip.showText(event.globalPos(), text, self)
            return True
        return super().event(event)


class ActionBar(QWidget):
    """Wrap related controls as groups, without moving focus or rebuilding buttons."""

    def __init__(self, leading, trailing):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._box = QBoxLayout(QBoxLayout.LeftToRight, self)
        self._box.setContentsMargins(0, 0, 0, 0)
        self._box.setSpacing(4)
        self._groups = []
        for items in (leading, trailing):
            row = QBoxLayout(QBoxLayout.LeftToRight)
            row.setSpacing(4)
            for item in items:
                if item is None:
                    row.addStretch()
                else:
                    flexible = item.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored
                    row.addWidget(item, int(flexible))
            self._box.addLayout(row)
            self._groups.append(row)

    def _fit(self):
        # Use intrinsic control sizes even when the previous layout was stacked.
        def orient(layout, width):
            direction = QBoxLayout.TopToBottom if width > self.width() else QBoxLayout.LeftToRight
            if layout.direction() != direction:
                layout.setDirection(direction)

        needed = []
        for group in self._groups:
            items = (group.itemAt(i) for i in range(group.count()))
            widths = [item.sizeHint().width() for item in items if not item.isEmpty()]
            if widths:
                width = sum(widths) + group.spacing() * (len(widths) - 1)
                needed.append(width)
                orient(group, width)
        orient(self._box, sum(needed) + self._box.spacing() * (len(needed) - 1))

    def event(self, event):
        if event.type() in (QEvent.Resize, QEvent.LayoutRequest, QEvent.Show):
            self._fit()
        return super().event(event)


class SearchField(QLineEdit):
    """Keep search navigation local to the panel and respect IME composition."""

    step = Signal(int)

    def __init__(self, dismiss=None):
        super().__init__()
        self._dismiss = dismiss
        self.setClearButtonEnabled(True)
        protect_ime(self)
        self.returnPressed.connect(self._step)

    def _step(self):
        self.step.emit(-1 if QApplication.keyboardModifiers() & Qt.ShiftModifier else 1)

    def find_in(self, editor, backward):
        """Wrap once without moving the reader's cursor or viewport on a miss."""
        word = self.text()
        if not word:
            return True
        flags = QTextDocument.FindBackward if backward else QTextDocument.FindFlag(0)
        doc = editor.document()
        match = doc.find(word, editor.textCursor(), flags)
        if match.isNull():
            match = doc.find(word, doc.characterCount() - 1 if backward else 0, flags)
        if match.isNull():
            return False
        editor.setTextCursor(match)
        return True

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and event.modifiers() == Qt.NoModifier:
            if self._ime_guard.composing:
                return event.accept()
            if self._dismiss or self.text():
                if not event.isAutoRepeat():
                    (self._dismiss or self.clear)()
                return event.accept()
        super().keyPressEvent(event)
