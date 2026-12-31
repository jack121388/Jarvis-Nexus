"""Display verified Markdown as selectable text, with no navigation or resources."""
import re

from PySide6.QtCore import QByteArray, QMimeData, Qt
from PySide6.QtGui import (QBrush, QColor, QTextBlockFormat, QTextCharFormat, QTextCursor,
                           QTextDocument, QTextDocumentFragment, QTextFormat, QTextOption)
from PySide6.QtWidgets import QTextEdit

from ..chat.markdown import read_only_fragment


_LIST_MARKER = re.compile(r"(?:^|[ \t>])(?:[-+*]|[0-9]{1,9}[.)])(?=[ \t])")


class _Document(QTextDocument):
    def loadResource(self, kind, url):
        # A non-null reply also prevents fallback to the global resource provider.
        return QByteArray(b"")


def _bounded(text):
    # The byte preview already has its own limits. Bound rich layout separately,
    # including rectangular tables with many omitted cells in the body.
    if not text or len(text) > 65536 or text.count("\n") >= 1024 or text.count("[") > 512:
        return False
    if any(mark in text for mark in ("\ufdd0", "\ufdd1", "\ufffc")):
        return False
    if sum(text.count(mark) for mark in "*_~`") > 4096:
        return False
    columns = cells = items = 0
    for line in text.split("\n"):
        if len(line) > 4096:
            return False
        markers = len(_LIST_MARKER.findall(line))
        if markers >= 16:
            return False
        items += markers
        if not line.strip(" \t"):
            columns = 0
        elif "|" in line:
            columns = max(columns, line.count("|") + 1)
        cells += columns
    return cells <= 1024 and items <= 1024


def _fragment(text):
    document = _Document()
    document.setUndoRedoEnabled(False)
    document.setLayoutEnabled(False)
    cursor = QTextCursor(document)
    cursor.insertFragment(read_only_fragment(text))
    if document.isEmpty() or any(fmt.isImageFormat() for fmt in document.allFormats()):
        return None
    # Chat strips destinations, but Qt also stores link titles as rich tooltips.
    # Remove them before the fragment reaches a widget. Inherit its live palette.
    neutral = QTextCharFormat()
    neutral.setToolTip("")
    neutral.setForeground(QBrush())
    cursor.select(QTextCursor.Document)
    cursor.mergeCharFormat(neutral)
    block = document.begin()
    while block.isValid():
        cursor = QTextCursor(block)
        fmt = block.blockFormat()
        fmt.setLineHeight(130, QTextBlockFormat.ProportionalHeight.value)
        fmt.setNonBreakableLines(False)
        if level := fmt.headingLevel():
            fmt.setTopMargin(14 if block.position() else 0)
            fmt.setBottomMargin(6)
            heading = QTextCharFormat()
            heading.setProperty(QTextFormat.FontSizeAdjustment, max(0, 3 - level))
            cursor.movePosition(QTextCursor.EndOfBlock, QTextCursor.KeepAnchor)
            cursor.mergeCharFormat(heading)
        elif fmt.hasProperty(QTextFormat.BlockCodeLanguage) or fmt.intProperty(QTextFormat.BlockQuoteLevel):
            fmt.setLeftMargin(12)
            fmt.setRightMargin(12)
            fmt.setBackground(QColor(128, 128, 128, 24))
        elif block.textList():
            fmt.setTopMargin(2)
            fmt.setBottomMargin(2)
        cursor.setBlockFormat(fmt)
        block = block.next()
    return QTextDocumentFragment(document)


class MarkdownReader(QTextEdit):
    def __init__(self):
        super().__init__()
        self.setObjectName("deliveryReader")
        self.setDocument(_Document(self))
        self.document().setDocumentMargin(9)
        self.document().setIndentWidth(24)
        self.setReadOnly(True)
        self.setAcceptRichText(False)
        self.setAcceptDrops(False)
        self.setTabChangesFocus(True)
        self.setUndoRedoEnabled(False)
        self.setTextInteractionFlags(Qt.TextSelectableByKeyboard | Qt.TextSelectableByMouse)
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)

    def present(self, text):
        self.clear()
        if not _bounded(text):
            return False
        try:
            fragment = _fragment(text)
        except (RuntimeError, ValueError, OverflowError):
            return False
        if fragment is None:
            return False
        QTextCursor(self.document()).insertFragment(fragment)
        self.moveCursor(QTextCursor.Start)
        return True

    def createMimeDataFromSelection(self):
        data = QMimeData()
        data.setText(self.textCursor().selection().toPlainText())
        return data
