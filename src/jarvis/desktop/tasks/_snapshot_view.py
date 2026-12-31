"""Native snapshot review, retention and confirmation controls."""
from bisect import bisect_right
from html import escape

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import (
    QColor, QFont, QFontDatabase, QPainter, QSyntaxHighlighter, QTextCharFormat,
    QTextCursor, QTextOption,
)
from PySide6.QtWidgets import (
    QDialog, QFormLayout, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPlainTextEdit,
    QPushButton, QSizePolicy, QSpinBox, QVBoxLayout,
)
from shiboken6 import isValid

from ..design import color
from ..i18n import bind, labeled, tr


STATUS = {"A": "新增", "D": "删除", "M": "修改"}
_ACTIONS = {"A": "删除新增文件", "D": "恢复已删文件", "M": "恢复原内容"}
STATES = {
    "active": "任务执行中，结束后可查看文件改动",
    "empty": "本次任务没有记录到可回退的文件改动",
    "busy": "有并发任务或其他项目写入，无法安全区分改动",
    "failed": "未能读取项目，无法生成可用快照",
    "hidden": "含敏感信息，已隐藏",
    "interrupted": "服务中断，无法核对任务结束时的文件",
    "applying": "回退结果待核对，请先检查项目文件",
    "uncertain": "回退结果待核对，请先检查项目文件",
}


def tip(text):
    return "<qt>" + escape(text) + "</qt>"


def _note(text):
    label = QLabel()
    label.setTextFormat(Qt.PlainText)
    label.setText(text)
    label.setWordWrap(True)
    label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    return label


class _Colors(QSyntaxHighlighter):
    def __init__(self, document):
        super().__init__(document)
        self.rows = {}
        self.rehighlight()

    def rehighlight(self):
        light = QColor(color("bg")).lightness() > 128
        self.formats, self.bands = {}, {}
        for role in ("ok", "error", "accent", "sideText"):
            ink = QColor(color(role))
            fmt = self.formats[role] = QTextCharFormat()
            fmt.setForeground(ink.darker(125) if light and role != "sideText" else ink)
            if role == "accent":
                fmt.setFontWeight(QFont.DemiBold)
            if role != "sideText":
                ink.setAlpha(25 if light else 36)
                self.bands[role] = ink
        super().rehighlight()

    def highlightBlock(self, text):
        block = self.currentBlock()
        role = self.rows.get(block.blockNumber())
        if role:
            self.setFormat(0, block.length() - 1, self.formats[role])


class Preview(QPlainTextEdit):
    _SIZE = 16
    _SEPARATORS = str.maketrans("\r\u2028\u2029\ufdd0\ufdd1", "␍↵¶��")

    def __init__(self):
        super().__init__()
        self._source = ""
        self.hunks = []
        self._wheel = 0
        self._resize_anchor = None
        self.setReadOnly(True)
        self.setAcceptDrops(False)
        self.setTabChangesFocus(True)
        self.setUndoRedoEnabled(False)
        self.setLayoutDirection(Qt.LeftToRight)
        # Avoid repeatedly searching a whole minified line for word boundaries.
        self.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.setWordWrapMode(QTextOption.WrapAnywhere)
        face = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        face.setFamilies(["Cascadia Mono", "Consolas", "Menlo", face.family(),
                          "Microsoft YaHei UI", "PingFang SC", "Noto Sans CJK SC"])
        face.setHintingPreference(QFont.PreferVerticalHinting)
        self.setFont(face)
        self._scale(self._SIZE)
        self.colors = _Colors(self.document())
        bind(self, "accessibleName", "任务前后差异")

    def setPlainText(self, text):
        if text == self._source:
            return
        self._resize_anchor = None
        self._source = text
        self.hunks.clear()
        rows = self.colors.rows = {}
        # Qt treats these characters as layout commands. Keep one UTF-16
        # unit per symbol so selections still index the untouched patch.
        visible = text.translate(self._SEPARATORS)
        for i, line in enumerate(visible.split("\n")):
            if line.startswith("@@ "):
                self.hunks.append(i)
                rows[i] = "accent"
            elif line.startswith(("\\ ", "diff --git ", "old mode ", "new mode ",
                                  "new file mode ", "deleted file mode ")):
                rows[i] = "sideText"
            elif not self.hunks and line.startswith(("--- ", "+++ ")):
                rows[i] = "sideText"
            elif line.startswith(("+", "-")):
                rows[i] = "ok" if line[0] == "+" else "error"
        super().setPlainText(visible)

    def clear(self):
        self.setPlainText("")

    def createMimeDataFromSelection(self):
        # Qt's default conversion loses non-breaking spaces. Soft wraps,
        # markers and syntax colors must never become part of the clipboard.
        mime = super().createMimeDataFromSelection()
        mime.text()
        mime.clear()
        cursor = self.textCursor()
        raw = self._source.encode("utf-16-le", "surrogatepass")
        selected = raw[2 * cursor.selectionStart():2 * cursor.selectionEnd()]
        mime.setText(selected.decode("utf-16-le", "replace"))
        return mime

    def paintEvent(self, event):
        # Only paint visible blocks. A wrapped line gets one continuous
        # background and Qt still paints selections and text on top.
        block = self.firstVisibleBlock()
        active = self.hunks[self.current_hunk()] if len(self.hunks) > 1 else -1
        with QPainter(self.viewport()) as painter:
            while block.isValid():
                rect = self.blockBoundingGeometry(block).translated(self.contentOffset())
                if rect.top() > event.rect().bottom():
                    break
                band = self.colors.bands.get(self.colors.rows.get(block.blockNumber()))
                if band and rect.bottom() >= event.rect().top():
                    rect.setLeft(0)
                    rect.setWidth(self.viewport().width())
                    painter.fillRect(rect, band)
                    if block.blockNumber() == active:
                        rect.setWidth(3)
                        painter.fillRect(rect, QColor(color("accent")))
                block = block.next()
        super().paintEvent(event)

    def current_hunk(self):
        visible = 0 <= self.cursorRect().center().y() < self.viewport().height()
        block = self.textCursor().block() if visible else self.firstVisibleBlock()
        return max(0, bisect_right(self.hunks, block.blockNumber()) - 1)

    def jump(self, step):
        if not self.hunks:
            return
        index = (self.current_hunk() + step) % len(self.hunks)
        self.setTextCursor(QTextCursor(self.document().findBlockByNumber(self.hunks[index])))
        self.horizontalScrollBar().setValue(0)
        self.centerCursor()

    def _anchor(self):
        if not self._source or not self.isVisible():
            return None
        # When panned right, short lines above the long line can be blank.
        height = max(1, self.fontMetrics().height())
        cursor = self.cursorForPosition(QPoint(0, height // 2))
        if self.horizontalScrollBar().value():
            for y in range(height // 2, self.viewport().height(), height):
                candidate = self.cursorForPosition(QPoint(0, y))
                if not candidate.atBlockEnd():
                    return candidate
        return cursor

    def _restore_anchor(self, cursor):
        if cursor is None:
            return
        block = cursor.block()
        self.blockBoundingRect(block)  # Lay out the block at the new width.
        line = block.layout().lineForTextPosition(cursor.positionInBlock())
        if line.isValid():
            self.verticalScrollBar().setValue(block.firstLineNumber() + line.lineNumber())
            if self.lineWrapMode() == QPlainTextEdit.NoWrap:
                x, _ = line.cursorToX(cursor.positionInBlock())
                self.horizontalScrollBar().setValue(round(x - self.document().documentMargin()))

    def wrap(self, enabled):
        cursor = self._anchor()
        self.setLineWrapMode(QPlainTextEdit.WidgetWidth if enabled else QPlainTextEdit.NoWrap)
        self._restore_anchor(cursor)
        # Qt applies scrollbar geometry in a subsequent viewport resize.
        bar = self.verticalScrollBar()
        self._resize_anchor = cursor if bar.isVisible() != bool(bar.maximum()) else None

    def resizeEvent(self, event):
        cursor = self._resize_anchor or self._anchor()
        self._resize_anchor = None
        super().resizeEvent(event)
        self._restore_anchor(cursor)

    def _scale(self, pixels):
        cursor = self._anchor()
        face = self.font()
        face.setPixelSize(max(12, min(pixels, 32)))
        self.setFont(face)
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance("    "))
        self._restore_anchor(cursor)

    def keyPressEvent(self, event):
        mods = event.modifiers() & ~Qt.KeypadModifier
        key = event.key()
        if mods == Qt.ControlModifier or (mods == (Qt.ControlModifier | Qt.ShiftModifier) and key == Qt.Key_Plus):
            if key == Qt.Key_0:
                return self._scale(self._SIZE)
            if key in (Qt.Key_Plus, Qt.Key_Equal, Qt.Key_Minus):
                return self._scale(self.font().pixelSize() + (-1 if key == Qt.Key_Minus else 1))
        super().keyPressEvent(event)

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        bar = self.horizontalScrollBar()
        if event.modifiers() == Qt.ShiftModifier and bar.maximum() and (delta or event.pixelDelta().y()):
            distance = event.pixelDelta().y() or round(delta * self.fontMetrics().horizontalAdvance(" ") / 15)
            bar.setValue(bar.value() - distance)
            event.accept()
            return
        if event.modifiers() == Qt.ControlModifier and delta:
            self._wheel += delta
            steps = int(self._wheel / 120)
            if steps:
                self._wheel -= steps * 120
                self._scale(self.font().pixelSize() + steps)
            event.accept()
            return
        super().wheelEvent(event)


def _buttons(layout, dialog, label):
    row = QHBoxLayout()
    row.addStretch()
    cancel = labeled(QPushButton, "取消")
    cancel.setDefault(True)
    cancel.clicked.connect(dialog.reject)
    row.addWidget(cancel)
    action = labeled(QPushButton, label)
    action.setAutoDefault(False)
    action.clicked.connect(dialog.accept)
    row.addWidget(action)
    layout.addLayout(row)


def configure(parent, options):
    dialog = QDialog(parent)
    bind(dialog, "windowTitle", "快照保留设置")
    form = QFormLayout(dialog)
    form.setRowWrapPolicy(QFormLayout.WrapLongRows)
    form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
    form.setContentsMargins(18, 16, 18, 16)
    form.setSpacing(12)
    fields = {}
    for key, caption, low, high in (("days", "保留天数", 1, 365), ("mib", "空间上限（MiB）", 16, 4096)):
        box = fields[key] = QSpinBox()
        box.setRange(low, high)
        box.setValue(options[key])
        box.setAccessibleName(tr(caption))
        form.addRow(tr(caption), box)
    form.addRow(_note(tr("设置适用于服务器上的所有项目。保存后会立即清理过期或超出容量的旧快照，项目文件不受影响。")))
    form.addRow(_note(tr("快照仅记录项目内不超过 1 MiB 的可见文本和部分媒体文件。隐藏、忽略、链接及检测到敏感信息的文件会跳过。")))
    row = QVBoxLayout()
    _buttons(row, dialog, "保存设置")
    form.addRow(row)
    dialog.resize(440, dialog.sizeHint().height())
    accepted = dialog.exec()
    if not isValid(dialog):
        return None
    values = {key: box.value() for key, box in fields.items()}
    dialog.deleteLater()
    if accepted and any(values[key] != options[key] for key in fields):
        return dict(values, revision=options["revision"], confirm=True)


def confirm(parent, task_label, rows, single, limited):
    dialog = QDialog(parent)
    dialog.setObjectName("snapshotRestoreConfirmation")
    bind(dialog, "windowTitle", "回退文件" if single else "回退任务")
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(10)
    title = _note(tr("将以下 {} 个文件恢复到任务开始前的状态", len(rows)))
    title.setProperty("heading", True)
    layout.addWidget(title)
    layout.addWidget(_note(task_label))
    targets = QListWidget()
    targets.setTextElideMode(Qt.ElideMiddle)
    targets.setMinimumHeight(56)
    bind(targets, "accessibleName", "要回退的文件")
    for row in rows:
        text = tr(_ACTIONS[row["status"]]) + "  ·  " + row["path"]
        item = QListWidgetItem(text)
        item.setToolTip(tip(text))
        targets.addItem(item)
    layout.addWidget(targets, 1)
    warnings = []
    if limited and not single:
        warnings.append(tr("仅回退快照中已记录的文件。"))
    if any(not row["reported"] for row in rows):
        warnings.append(tr("部分改动只能确认发生在任务期间，可能包含外部编辑。请核对文件和差异。"))
    warnings.append(tr("请先保存编辑器中的内容。任务结束后有新改动的文件会阻止本次回退。"))
    layout.addWidget(_note("\n".join(warnings)))
    _buttons(layout, dialog, "确认回退")
    dialog.resize(490, 350)
    accepted = dialog.exec()
    if not isValid(dialog):
        return False
    dialog.deleteLater()
    return bool(accepted)
