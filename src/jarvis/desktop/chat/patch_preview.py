"""A small, selectable excerpt of a captured file change."""

from math import ceil

from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QFontDatabase, QPainter, QTextCursor, QTextFormat
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QSizePolicy, QTextEdit,
    QVBoxLayout, QWidget,
)

from ..i18n import bind, labeled, tr
from ..design import color
from .attachments import _Click


_INK = {"add": "ok", "del": "error"}
_ROWS = 8
_COLUMNS = 512
_SEPARATORS = str.maketrans("\u2028\u2029\r\ufdd0\ufdd1", "↵¶␍��")


def _vertical(event):
    delta = event.pixelDelta() or event.angleDelta()
    return abs(delta.y()) >= abs(delta.x())


def _excerpt(file):
    rows = file.get("rows", ())
    if file.get("binary"):
        return (), tr("二进制文件")
    first = next((i for i, row in enumerate(rows) if row.kind in _INK), None)
    if first is None:
        if file.get("truncated"):
            return (), tr("差异不完整")
        if file.get("status") in ("R", "C"):
            return (), tr("原路径  ") + file.get("oldPath", "")
        return (), tr("没有可预览的文本改动")

    # Keep line numbers continuous. Never splice two hunks together.
    start = first
    while start and rows[start - 1].kind == "context":
        start -= 1
    end = first
    while end < len(rows) and rows[end].kind != "hunk":
        end += 1
    # A missing-newline marker may separate a deletion from its replacement.
    chunk = [r for r in rows[start:end] if r.kind != "meta"]
    offset = max(0, min(first - start - 2, len(chunk) - _ROWS))
    shown = chunk[offset:offset + _ROWS]
    while shown[0].kind == "context" and not shown[0].text.strip():
        shown.pop(0)
    while shown[-1].kind == "context" and not shown[-1].text.strip():
        shown.pop()
    if file.get("truncated") or any(r.incomplete for r in shown):
        hint = tr("差异不完整")
    elif any(len(r.text) > _COLUMNS for r in shown):
        hint = tr("长行已省略")
    elif end < len(rows) or start > 1 or len(chunk) > _ROWS:
        hint = tr("仅显示部分行")
    elif end - start > len(chunk):
        sides = {rows[i - 1].kind for i in range(first + 1, end) if rows[i].kind == "meta"}
        hint = (tr("原文件末尾无换行") if sides == {"del"} else
                tr("新文件末尾无换行") if sides == {"add"} else tr("新旧文件末尾均无换行"))
    else:
        hint = ""
    return shown, hint


class _Gutter(QWidget):
    def paintEvent(self, event):
        editor = self.parent()
        align = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        with QPainter(self) as p:
            p.fillRect(event.rect(), editor.palette().alternateBase())
            for i, (kind, number) in enumerate(editor.lines):
                block = editor.document().findBlockByNumber(i)
                rect = editor.blockBoundingGeometry(block).translated(editor.contentOffset())
                top, h = round(rect.top()), round(rect.height())
                if kind in _INK:
                    shade = QColor(color(_INK[kind]))
                    shade.setAlpha(28)
                    p.fillRect(0, top, self.width(), h, shade)
                    p.setPen(QColor(color(_INK[kind])))
                    p.drawText(0, top, self.width() - 7, h, align, "+" if kind == "add" else "−")
                p.setPen(QColor(color("muted")))
                p.drawText(0, top, self.width() - 26, h, align, str(number))


class _Code(QPlainTextEdit):
    """Keep the line numbers out of selections and the horizontal scroll area."""

    def __init__(self):
        super().__init__()
        self.lines = []
        bind(self, 'accessibleName', "本轮代码改动")
        self.setReadOnly(True)
        self.setAcceptDrops(False)
        self.setCursorWidth(0)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        face = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        face.setFamilies(["Cascadia Mono", "Consolas", "Menlo", face.family(), "Microsoft YaHei UI"])
        face.setPixelSize(14)
        self.setFont(face)
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(" ") * 4)
        self.document().setDocumentMargin(0)
        self.setStyleSheet("QPlainTextEdit { border: 0; border-radius: 0; padding: 0;"
                           " background: palette(alternate-base); }")
        self.gutter = _Gutter(self)
        self.gutter.setFont(face)
        self.horizontalScrollBar().rangeChanged.connect(self._fit)
        self.horizontalScrollBar().installEventFilter(self)

    def show_rows(self, rows):
        self.lines = [(r.kind, r.new or r.old) for r in rows]
        # Unicode paragraph separators must not create unnumbered visual lines.
        self.setPlainText("\n".join(
            r.text[:_COLUMNS].translate(_SEPARATORS)
            + ("…" if len(r.text) > _COLUMNS else "") for r in rows))
        width = max((self.fontMetrics().horizontalAdvance(str(n)) for _, n in self.lines), default=0)
        self.setViewportMargins(max(16, width) + 37, 0, 0, 0)
        self._highlight()
        self.horizontalScrollBar().setValue(0)
        self._fit()

    def _highlight(self):
        highlights = []
        for i, (kind, _) in enumerate(self.lines):
            if kind in _INK:
                shade = QColor(color(_INK[kind]))
                shade.setAlpha(28)
                selection = QTextEdit.ExtraSelection()
                selection.cursor = QTextCursor(self.document().findBlockByNumber(i))
                selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
                selection.format.setBackground(shade)
                highlights.append(selection)
        self.setExtraSelections(highlights)
        self.gutter.update()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.PaletteChange and self.lines:
            self._highlight()

    def _fit(self):
        doc = self.document()
        height = sum(self.blockBoundingRect(doc.findBlockByNumber(i)).height()
                     for i in range(doc.blockCount()))
        bar = self.horizontalScrollBar()
        self.setFixedHeight(ceil(height) + 2 + (bar.sizeHint().height() if bar.maximum() else 0))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.gutter.setGeometry(0, self.viewport().y(), self.viewport().x(), self.viewport().height())

    def wheelEvent(self, event):
        if _vertical(event):
            event.ignore()
        else:
            super().wheelEvent(event)

    def eventFilter(self, obj, event):
        # A horizontal scrollbar normally turns vertical wheel motion into panning.
        if event.type() == QEvent.Type.Wheel and obj is self.horizontalScrollBar() and _vertical(event):
            event.ignore()
            return True
        return super().eventFilter(obj, event)

    def createMimeDataFromSelection(self):
        # Let Qt own the payload across shutdown. Materialize its lazy formats
        # before replacing them with plain code, preserving non-breaking spaces.
        mime = super().createMimeDataFromSelection()
        mime.text()
        mime.clear()
        selected = self.textCursor().selection().toRawText()
        mime.setText(selected.replace("\u2029", "\n"))
        return mime


class _Hint(QLabel):
    def set_hint(self, text):
        self.setAccessibleName(text)
        self._fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        self.setText(self.fontMetrics().elidedText(
            self.accessibleName(), Qt.TextElideMode.ElideMiddle, self.width()))


class PatchPreview(QWidget):
    def __init__(self, w, open_review):
        super().__init__()
        self.w = w
        self._version = 0
        self.code = _Code()
        self.footer = QWidget()
        self.hint = _Hint()
        self.hint.setProperty("muted", True)
        self.hint.setTextFormat(Qt.TextFormat.PlainText)
        self.hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.review = labeled(QPushButton, "审阅文件")
        self.review.setFlat(True)
        self.review.setCursor(Qt.CursorShape.PointingHandCursor)
        _Click(self.review, self._target, open_review)
        bar = QHBoxLayout(self.footer)
        bar.setContentsMargins(11, 1, 4, 1)
        bar.addWidget(self.hint, 1)
        bar.addWidget(self.review)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.code)
        layout.addWidget(self.footer)

    def _target(self):
        session = getattr(self.w, "s", None)
        if getattr(session, "loading", False):
            return None
        return (self._version, getattr(session, "navigation", None),
                getattr(session, "pid", None), getattr(session, "cid", None),
                self.review.mapToGlobal(QPoint()))

    def show_file(self, file):
        self._version += 1
        rows, hint = _excerpt(file)
        self.code.show_rows(rows)
        self.code.setVisible(bool(rows))
        self.hint.set_hint(hint.replace("\n", "↵").translate(_SEPARATORS))
        self.footer.setVisible(bool(hint))
