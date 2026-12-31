"""Native message text, selection and project references."""
import math
import re
from collections import deque
from contextlib import contextmanager
from urllib.parse import unquote, urlsplit

from PySide6.QtCore import QEvent, QPropertyAnimation, QSignalBlocker, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import (
    QColor, QFont, QFontDatabase, QFontInfo, QFontMetricsF, QIcon, QImage, QKeySequence, QPainter, QPixmap,
    QTextBlockFormat, QTextCharFormat,
    QTextCursor, QTextDocument, QTextDocumentFragment, QTextFormat, QTextFrameFormat, QTextLength, QTextListFormat,
    QTextOption, QTextTable,
)
from PySide6.QtWidgets import (
    QApplication, QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QMenu, QScrollArea, QScrollBar, QSizePolicy,
    QTextEdit, QToolButton,
)

from ..i18n import tr
from ..design import color, icon, motion_curve, motion_enabled, on_motion_disabled, tool
from .code_color import highlight, resume
from ._reading_layout import ListLayout, column_widths, fit_columns
from ._reading_append import append_tail


_MD = QTextDocument.MarkdownFeature
_PROP = QTextFormat.Property
_ANCHOR = re.compile(r"(?:#L(\d+)(?:-L?(\d+))?|:(\d+)(?::\d+)?)$", re.I)
_ITEM = r"(?:[*+-]|[0-9]{1,9}[.)])(?=[ \t])"
_LIST_LINE = re.compile(rf"^[ \t>]*{_ITEM}", re.M)
_HARD_BREAK = re.compile(r"(?:(?<! ) {2,}|(?<!\\)\\)(?=\r?\n)")
_FENCE = re.compile(rf"^((?:[ \t]*(?:>|{_ITEM}))*[ \t]*)(`{{3,}}|~{{3,}})(.*)$")
_QUOTE = re.compile(r"[ \t]*>[ \t]?")
_COMPACT_CELL = re.compile(r"[0-9]{1,8}[年月日%]?")
_HEADER = 33
_BULLETS = {
    QTextListFormat.Style.ListDisc: "-",
    QTextListFormat.Style.ListCircle: "*",
    QTextListFormat.Style.ListSquare: "+",
}
_CHECKS = {
    QTextBlockFormat.MarkerType.Checked: "[x] ",
    QTextBlockFormat.MarkerType.Unchecked: "[ ] ",
}


class _TextDocument(QTextDocument):
    def loadResource(self, kind, url):
        # Never dispatch embedded URLs to a device's filesystem or network.
        if kind == QTextDocument.ResourceType.ImageResource.value:
            image = QImage(1, 1, QImage.Format.Format_ARGB32)
            image.fill(Qt.GlobalColor.transparent)
            return image
        return None


def _image_fragments(doc, text):
    doc.setMarkdown(text, _MD.MarkdownDialectGitHub | _MD.MarkdownNoHTML)
    if "!" not in text or doc.find("\ufffc").isNull():
        return
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            frag = it.fragment()
            it += 1
            fmt = frag.charFormat()
            if fmt.isImageFormat():
                yield frag, fmt
        block = block.next()


def _list_runs(doc):
    """Collect consecutive blocks in the same native list, excluding code and tables."""
    runs = []
    block = doc.begin()
    previous = None
    while block.isValid():
        group = block.textList()
        if (group and not block.blockFormat().hasProperty(_PROP.BlockCodeLanguage)
                and not QTextCursor(block).currentTable()):
            if group != previous:
                runs.append([])
            runs[-1].append(block)
            previous = group
        else:
            previous = None
        block = block.next()
    return runs


def _join_list_lines(doc, text):
    # Qt can turn a Markdown hard break into a second numbered paragraph.
    # Let the same parser identify the item boundaries with soft breaks.
    # Only replace extra separators when all visible text is identical.
    if not _HARD_BREAK.search(text) or not _LIST_LINE.search(text):
        return
    runs = _list_runs(doc)
    if not any(len(run) > 1 for run in runs):
        return
    probe = _TextDocument()
    probe.setUndoRedoEnabled(False)
    probe.setLayoutEnabled(False)
    probe.setMarkdown(_HARD_BREAK.sub("", text), _MD.MarkdownDialectGitHub | _MD.MarkdownNoHTML)
    soft = _list_runs(probe)
    if len(soft) != len(runs):
        return

    def boundaries(run):
        offset, positions, words = 0, {}, []
        for block in run:
            line = block.text().strip()
            positions[offset] = block.position()
            words.append(line)
            offset += len(line) + 1
        return " ".join(words), positions

    joins = []
    for raw, expected in zip(runs, soft):
        if len(raw) <= len(expected):
            continue
        actual, positions = boundaries(raw)
        reference, keep = boundaries(expected)
        if actual == reference and keep.keys() <= positions.keys():
            joins.extend(pos for key, pos in positions.items() if key not in keep)
    if joins:
        cursor = QTextCursor(doc)
        cursor.beginEditBlock()
        for pos in reversed(joins):
            cursor.setPosition(pos - 1)
            cursor.setPosition(pos, QTextCursor.MoveMode.KeepAnchor)
            cursor.insertText("\u2028", QTextCharFormat())
        cursor.endEditBlock()


def _markdown(doc, text, *, format_lists=False):
    # Batch replacements so image-heavy messages need only one layout update.
    images = [(frag.position(), frag.length(), fmt.stringProperty(_PROP.ImageAltText))
              for frag, fmt in _image_fragments(doc, text)]
    if format_lists:
        # Line and paragraph separators both occupy one UTF-16 unit.
        _join_list_lines(doc, text)
    if not images:
        return
    cur = QTextCursor(doc)
    cur.beginEditBlock()
    for pos, size, caption in reversed(images):
        cur.setPosition(pos)
        cur.setPosition(pos + size, QTextCursor.MoveMode.KeepAnchor)
        cur.insertText((caption or tr("图片")) * size, QTextCharFormat())
    cur.endEditBlock()


def _image_path(href, root):
    # Decode once, with no encoded separators, traversal or URL components.
    path = href.removeprefix("sandbox:")
    if re.search(r"%(?![0-9a-f]{2})|%(?:2f|5c|2e|25)", path, re.I):
        raise ValueError
    path = unquote(path, errors="strict")
    if not path.isprintable() or any(c in path for c in "\\:?#"):
        raise ValueError
    if path.startswith("/"):
        prefix = (root or "").rstrip("/") + "/"
        if prefix == "/" or not path.startswith(prefix) or path.startswith("//"):
            raise ValueError
        path = path[len(prefix):]
    return path.removeprefix("./")


def _pictures(text, root):
    from .media import artifact

    # An empty alt produces no Qt image fragment. Supply a placeholder only
    # in this metadata pass, never in the visible or searchable document.
    text = re.sub(r"!\[\](?=[(\[])", "![\u200b]", text)
    doc = _TextDocument()
    doc.setUndoRedoEnabled(False)
    doc.setLayoutEnabled(False)
    pictures = {}
    for _, fmt in _image_fragments(doc, text):
        try:
            path = _image_path(fmt.toImageFormat().name(), root)
            if path not in pictures:
                pictures[path] = artifact(path)
        except ValueError:
            continue
    return tuple(pictures.values())


def plain_text(text, *, plain=False):
    """Use the same visible text for search in mounted and older messages."""
    if plain:
        return re.sub(r"\r\n?|[\u2028\u2029\ufdd0\ufdd1]", "\n", text.replace("\xa0", " "))
    doc = _TextDocument()
    doc.setUndoRedoEnabled(False)
    doc.setLayoutEnabled(False)
    _markdown(doc, text)
    return doc.toPlainText()


def read_only_fragment(text):
    """Format a result using chat Markdown without any interactive content."""
    doc = _TextDocument()
    doc.setUndoRedoEnabled(False)
    doc.setLayoutEnabled(False)
    _markdown(doc, text, format_lists=True)
    if doc.isEmpty():
        return QTextDocumentFragment.fromPlainText(text)
    # Keep emphasis, lists and code. A detail panel cannot open even a link
    # to an otherwise valid project file, or dispatch an embedded resource.
    fmt = QTextCharFormat()
    fmt.setAnchor(False)
    fmt.setAnchorHref("")
    fmt.setAnchorNames([])
    fmt.setToolTip("")
    fmt.setForeground(QColor(color("fg")))
    fmt.setFontUnderline(False)
    cursor = QTextCursor(doc)
    cursor.select(QTextCursor.SelectionType.Document)
    cursor.mergeCharFormat(fmt)
    return QTextDocumentFragment(doc)


def _visible_span(source, text, query, plain):
    """Map the server's first raw hit, never a later visible lookalike."""
    hit = re.search(re.escape(query), source, re.I)
    if not hit:
        return None
    if source == text:
        return hit.span()
    word = plain_text(hit[0], plain=True)
    if word not in text:
        return None
    if plain:
        end = len(plain_text(source[:hit.end()], plain=True))
    else:
        # Qt provides no Markdown source offsets. Probe only the chosen
        # message, requiring the marker to survive without changing its text.
        marker = "\ue000"
        while marker in source or marker in text:
            marker += marker
        marker += "\ue001"
        probe = plain_text(source[:hit.end()] + marker + source[hit.end():])
        end = probe.find(marker)
        if end < 0 or probe[:end] + probe[end + len(marker):] != text:
            return None
    if text.endswith(word, 0, end):
        return end - len(word), end
    return None


def _range(doc, text, start, end, *, reverse=False):
    # Qt cursor positions count UTF-16 code units, not code points.
    offset = len(text[:start].encode("utf-16-le")) // 2
    stop = offset + len(text[start:end].encode("utf-16-le")) // 2
    cursor = QTextCursor(doc)
    cursor.setPosition(stop if reverse else offset)
    cursor.setPosition(offset if reverse else stop, QTextCursor.MoveMode.KeepAnchor)
    return cursor


def file_link(href, root):
    """Resolve a server path within the active project, never against the client."""
    path = href.removeprefix("sandbox:")
    anchor = _ANCHOR.search(path)
    start = end = None
    if anchor:
        path = path[:anchor.start()]
        start = int(anchor[1] or anchor[3])
        end = int(anchor[2]) if anchor[2] else None
        if not 1 <= start <= (end or start) <= 2**31 - 1 or end == 0:
            raise ValueError
    path = unquote(path, errors="strict")
    if root and path.startswith(root.rstrip("/") + "/"):
        path = path[len(root.rstrip("/")) + 1:]
    if (path.startswith("/") or any(ord(c) < 32 for c in path)
            or any(c in path for c in "\\:?#")):
        raise ValueError
    parts = []
    for part in path.split("/"):
        if part == "..":
            if not parts:
                raise ValueError
            parts.pop()
        elif part and part != ".":
            parts.append(part)
    if not parts:
        raise ValueError
    return "/".join(parts), start, end


def _fences(source, doc):
    # Qt merges adjacent code blocks of the same language and expands
    # indentation tabs. Keep the source of each candidate, including open
    # fences in streaming replies. Only the renderer can confirm a match.
    groups = {}
    if "```" not in source and "~~~" not in source:
        return groups
    starts_with_code = doc.begin().blockFormat().stringProperty(_PROP.BlockCodeFence)
    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines[-1]:
        lines.pop()
    i, in_list = 0, False
    while i < len(lines):
        opening = lines[i]
        match = _FENCE.match(opening)
        i += 1
        if opening.strip() and not opening.startswith((" ", "\t")):
            in_list = bool(re.match(_ITEM, opening))
        if not in_list and opening.startswith(("    ", "\t")):
            continue
        if not match or (match[2][0] == "`" and "`" in match[3]):
            continue
        prefix, marker, _ = match.groups()
        depth = prefix.count(">")
        tail = prefix.rsplit(">", 1)[-1]
        if depth and tail.startswith((" ", "\t")):
            tail = tail[1:]
        indent = len(tail.expandtabs(4))
        nested = in_list or re.search(_ITEM, tail) is not None
        raw, visible, closed = [], [], False
        while i < len(lines):
            line, pos = lines[i], 0
            for _ in range(depth):
                quote = _QUOTE.match(line, pos)
                if not quote:
                    break
                pos = quote.end()
            else:
                if nested and indent and re.match(_ITEM, line[pos:]):
                    break  # A new list item implicitly ends the previous one.
                i += 1
                pos += min(indent, len(line) - pos - len(line[pos:].lstrip(" ")))
                content = line[pos:]
                rest = content.lstrip(" \t")
                # Qt expands leading tabs to four-column stops, including
                # any Markdown container prefix in its starting column.
                width = len(line[:len(line)-len(rest)].expandtabs(4)) - len(line[:pos].expandtabs(4))
                closing_indent = width if depth or nested else width + pos
                if closing_indent < 4 and rest.startswith(marker) and not rest.rstrip(" \t").strip(marker[0]):
                    closed = True
                    break
                raw.append(content)
                visible.append(" " * width + rest)
                continue
            break
        if not groups and starts_with_code:
            # Qt drops empty paragraphs at the very start of a document.
            visible = visible[next((i for i, line in enumerate(visible) if line), len(visible)):]
        if visible:
            key = marker[0], visible[0]
            groups.setdefault(key, deque()).append((visible, "\n".join(raw), closed))
    return groups


def _snippet(groups, block, fence, lang):
    """Match every line against Qt before copying source indentation."""
    candidates = groups.get((fence, block.text()))
    while candidates:
        lines, raw, closed = candidates.popleft()
        current = block
        for line in lines:
            if (not current.isValid() or current.text() != line
                    or current.blockFormat().stringProperty(_PROP.BlockCodeFence) != fence
                    or current.blockFormat().stringProperty(_PROP.BlockCodeLanguage) != lang):
                break
            current = current.next()
        else:
            return len(lines), raw, closed


def _style_table(table, message, width):
    fmt = table.format()
    # Qt rounds individual columns. At 100% a short four-column table can
    # overflow by one pixel and give the whole message a scrollbar.
    fmt.setWidth(QTextLength(QTextLength.Type.PercentageLength, 99))
    fmt.setCellPadding(6)
    fmt.setCellSpacing(0)
    table.reading_widths = column_widths(table, message.font())
    fit_columns(fmt, table.reading_widths, width)
    fmt.setBorder(0)
    # Fixed columns predict their own overflow. Reserve it before enabling
    # layout so a large report doesn't need a second pass through every cell.
    extent = sum(c.rawValue() for c in fmt.columnWidthConstraints())
    if extent > width:
        key = table.firstPosition()
        pan = message.table_bars.get(key) or _TableScroll(message)
        message.table_bars[key] = pan
        pan.table = table
        with QSignalBlocker(pan):
            pan.setRange(0, math.ceil(extent - width))
            pan.setPageStep(width)
        _table_margins(fmt, pan)
    table.setFormat(fmt)
    rows, columns = table.rows(), table.columns()
    for col in range(columns):
        header = table.cellAt(0, col)
        start = header.firstCursorPosition()
        # Some Qt versions leave a phantom paragraph in the first header cell.
        if start.block().length() == 1 and start.block() != header.lastCursorPosition().block():
            start.deleteChar()
        start.setPosition(header.lastCursorPosition().position(), QTextCursor.MoveMode.KeepAnchor)
        style = QTextCharFormat()
        style.setFontWeight(QFont.Weight.DemiBold)
        start.mergeCharFormat(style)
        if rows > 1 or columns > 6:
            block = start.blockFormat()
            if rows > 1:
                block.setAlignment(table.cellAt(1, col).firstCursorPosition().blockFormat().alignment())
            if columns > 6 and len(start.block().text()) <= 12:
                block.setNonBreakableLines(True)
            start.setBlockFormat(block)
    formats = {}
    for row in range(rows):
        for col in range(columns):
            cell = table.cellAt(row, col)
            index = cell.tableCellFormatIndex()
            fmt = formats.get(index)
            if fmt is None:
                fmt = cell.format().toTableCellFormat()
                fmt.setBottomBorder(1)
                fmt.setBottomBorderBrush(QColor(color("line")))
                fmt.setBottomBorderStyle(QTextFrameFormat.BorderStyle.BorderStyle_Solid)
                formats[index] = fmt
            cell.setFormat(fmt)


def _table_margins(fmt, bar):
    # The table remains inside its original QTextDocument for hit testing,
    # selection, TSV copying and quotes. Its intrinsic width extends past
    # the left/right margins, leaving the surrounding paragraphs stationary.
    span = bar.maximum()
    x = span - bar.value() if bar.isRightToLeft() else bar.value()
    fmt.setWidth(QTextLength(QTextLength.Type.FixedLength, 1))
    fmt.setLeftMargin(-x)
    fmt.setRightMargin(x - span)
    fmt.setBottomMargin(bar.sizeHint().height() + 4)


class _TableScroll(QScrollBar):
    def __init__(self, message):
        super().__init__(Qt.Orientation.Horizontal, message.viewport())
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSingleStep(36)
        self.valueChanged.connect(message._pan_table)
        self.valueChanged.connect(message._panned)
        actions = getattr(message, "quote_actions", None)
        if actions:
            self.actionTriggered.connect(actions.view._pan_message)
        self.show()

    def wheelEvent(self, event):
        # Native sliders consume angle deltas. A trackpad can send only
        # pixels, and diagonal vertical gestures belong to the conversation.
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        pixels, angles = event.pixelDelta(), event.angleDelta()
        delta = pixels if not pixels.isNull() else angles
        if not shift and abs(delta.x()) <= abs(delta.y()):
            event.ignore()
            return
        if pixels.isNull() and not shift:
            super().wheelEvent(event)
            return
        distance = delta.x() if abs(delta.x()) >= abs(delta.y()) else delta.y()
        if pixels.isNull():
            distance = round(distance * self.singleStep() * QApplication.wheelScrollLines() / 120)
        self.setSliderPosition(self.value() + (distance if self.isRightToLeft() else -distance))
        event.accept()


def _selected_cells(table, row, height, col, width):
    rows = []
    for y in range(row, row + height):
        values = []
        for x in range(col, col + width):
            cell = table.cellAt(y, x)
            c = cell.firstCursorPosition()
            c.setPosition(cell.lastCursorPosition().position(), QTextCursor.MoveMode.KeepAnchor)
            values.append(c.selectedText())
        rows.append("\t".join(values))
    return "\n".join(rows)


def _number_gutter(group, style, indent):
    # Qt draws numbers before the block. Allow for a carry in the last row.
    font = QFontMetricsF(group.item(0).charFormat().font())
    digits = len(str(style.start() + group.count() - 1))
    width = digits * max(font.horizontalAdvance(str(n)) for n in range(10))
    width += font.horizontalAdvance(style.numberSuffix() + " ")
    return max(0, math.ceil(width + 2 - indent))


def _list_markers(doc, start, end, ends_item):
    # Qt paints list labels outside the text. Restore them only for entire
    # items, without changing the document positions used to revisit quotes.
    block = doc.findBlock(start)
    items = []
    while block.isValid() and block.position() < end:
        group = block.textList()
        if group:
            items.append((block, group.format().indent()))
        block = block.next()
    if not items:
        return

    # Rebase to the shallowest selected level. A selection beginning inside
    # a subtree still needs the widths of its omitted parents (9. vs 10.).
    root = min(depth for _, depth in items)
    block, level = items[0]
    parents = []
    while level > root and block.isValid():
        block = block.previous()
        group = block.textList() if block.isValid() else None
        if group and group.format().indent() < level:
            level = group.format().indent()
            parents.append((block, level))
    items[:0] = reversed(parents)
    margins = {}
    for block, depth in items:
        group = block.textList()
        layout = group.format()
        label = _BULLETS.get(layout.style())
        if not label:
            # itemText() reverses punctuation in right-to-left blocks.
            label = str(layout.start() + group.itemNumber(block)) + layout.numberSuffix()
        margin = margins.get(depth, 0)
        margins[depth + 1] = margin + len(label) + 1
        pos = block.position()
        if pos < start or (not ends_item and pos + block.length() - 1 > end):
            continue
        fmt = block.blockFormat()
        if not fmt.hasProperty(_PROP.BlockCodeLanguage) and not QTextCursor(block).currentTable():
            yield pos, pos, " " * margin + label + " " + _CHECKS.get(fmt.marker(), "")
            # A hard break is part of this item. Preserve its hanging
            # indent on plain-text copy, including a preceding emoji.
            value = block.text()
            if "\u2028" in value:
                offset = pos
                for line in value.split("\u2028")[:-1]:
                    offset += len(line.encode("utf-16-le")) // 2 + 1
                    if offset < end:
                        yield offset, offset, " " * margins[depth + 1]


def _selection(cursor, indents, ends_item=False):
    if cursor.hasComplexSelection() and cursor.currentTable():
        return _selected_cells(cursor.currentTable(), *cursor.selectedTableCells())
    text = cursor.selectedText()
    if not text:
        return text

    # Replace only fully selected ranges, keeping UTF-16 cursor positions
    # independent of Python string offsets (including non-BMP characters).
    start, end = cursor.selectionStart(), cursor.selectionEnd()
    doc = cursor.document()
    ranges = [(a, b, raw) for a, b, raw in indents if start <= a and b <= end]
    ranges.extend(_list_markers(doc, start, end, ends_item))
    if "\ufdd0" in text:
        # A selection across prose and cells contains frame markers, not TSV.
        for table in doc.rootFrame().childFrames():
            if not isinstance(table, QTextTable):
                continue
            first, last = table.firstPosition() - 1, table.lastPosition() + 1
            if start <= first and last <= end:
                cells = _selected_cells(table, 0, table.rows(), 0, table.columns())
                if first > start and doc.characterAt(first - 1) != "\u2029":
                    cells = "\n" + cells
                if last < end and doc.characterAt(last) not in ("\u2029", "\ufdd0"):
                    cells += "\n"
                ranges.append((first, last, cells))
    if not ranges:
        return text
    part = QTextCursor(doc)
    pieces = []
    for first, last, replacement in sorted(ranges):
        if first > start:
            part.setPosition(start)
            part.setPosition(first, QTextCursor.MoveMode.KeepAnchor)
            pieces.append(part.selectedText())
        pieces.append(replacement)
        start = last
    if start < end:
        part.setPosition(start)
        part.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        pieces.append(part.selectedText())
    return "".join(pieces)


def prose_height(widget):
    # A minimum gives larger fallback glyphs and inline code room to grow.
    return round(widget.fontInfo().pixelSize() * 22 / 14)


class _CopyFeedback(QVariantAnimation):
    """One lazily allocated transition per clicked button, including code blocks."""

    def __init__(self, button, *, reply):
        super().__init__(button)
        self._reply = reply
        self.original = button.icon()
        self.check = icon("check", button.iconSize().width(), "ok")
        self.alpha = 0.
        self.setDuration(150)
        self.setEasingCurve(motion_curve())
        self.setStartValue(0.)
        self.setEndValue(1.)
        self.valueChanged.connect(self._frame)
        self.hold = QTimer(self, singleShot=True)
        self.hold.setTimerType(Qt.TimerType.PreciseTimer)
        self.hold.timeout.connect(self._transition)
        button.installEventFilter(self)
        on_motion_disabled(self._settle)

    def confirm(self):
        repeating = self.hold.isActive()
        if self._reply:
            self.hold.start(2000)
        else:
            self.hold.start(1500 - self.duration() if motion_enabled() else 1500)
        if not repeating:
            self._transition()

    def clear(self):
        self.hold.stop()
        self._settle()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Hide:
            self.clear()
        elif event.type() in (QEvent.Type.PaletteChange, QEvent.Type.StyleChange):
            self._settle()
        return False

    def _settle(self):
        self.stop()
        self._paint(float(self.hold.isActive()))

    def _transition(self):
        if self._reply or not motion_enabled() or not self.parent().isVisible():
            self._settle()
            return
        self.stop()
        self._origin = self.alpha
        self._target = float(self.hold.isActive())
        self.start()

    def _frame(self, progress):
        self._paint(self._origin * (1 - progress) + self._target * progress)

    def _paint(self, alpha):
        if self.alpha == alpha:
            return
        self.alpha = alpha
        button = self.parent()
        if alpha in (0., 1.):
            button.setIcon(self.check if alpha else self.original)
            return
        size = button.iconSize()
        scale = button.devicePixelRatioF()
        frame = QPixmap(size * scale)
        frame.setDevicePixelRatio(scale)
        frame.fill(Qt.GlobalColor.transparent)
        with QPainter(frame) as painter:
            for glyph, opacity in ((self.original, 1 - alpha), (self.check, alpha)):
                painter.setOpacity(opacity)
                glyph.paint(painter, 0, 0, size.width(), size.height())
        button.setIcon(QIcon(frame))


def _copied(button, *, reply=False):
    if not hasattr(button, "_copy_feedback"):
        button._copy_feedback = _CopyFeedback(button, reply=reply)
    button._copy_feedback.confirm()


class _FirstFragment(QPropertyAnimation):
    """An incoming prefix is new only until the next edit or interaction."""

    def __init__(self, text):
        viewport = text.viewport()
        effect = QGraphicsOpacityEffect(viewport)
        super().__init__(effect, b"opacity", text)
        viewport.setGraphicsEffect(effect)
        self.setStartValue(0.)
        self.setEndValue(1.)
        self.setDuration(150)
        self.setEasingCurve(motion_curve("text"))
        self.finished.connect(self.finish)
        viewport.installEventFilter(self)
        text.installEventFilter(self)
        text.selectionChanged.connect(self.finish)
        text.textChanged.connect(self.finish)
        on_motion_disabled(self.finish)
        self.start()

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.Hide, QEvent.Type.WindowDeactivate, QEvent.Type.MouseButtonPress,
                            QEvent.Type.FocusIn, QEvent.Type.PaletteChange, QEvent.Type.StyleChange):
            self.finish()
        return False

    def finish(self):
        if self.targetObject() is None:
            return
        self.stop()
        self.setTargetObject(None)
        self.parent().viewport().setGraphicsEffect(None)
        self.deleteLater()


class MessageText(QTextEdit):
    """Read-only message with selectable native text and no nested vertical scroll."""

    def __init__(self, w, text, parent=None):
        super().__init__(parent)
        self.w = w
        self._headers = []
        self._code_colors = {}
        self._code_tail = None
        self._tables = []
        self._reading_width = None
        self._lists = None
        self.table_bars = {}
        self._indents = []
        self.anchor_ranges = []
        self._links = {}
        self._keyboard_link = None
        self._source = None
        self._mark = None
        self._mark_x = self._mark_bar = None
        self._find_x = {}
        self._pressed = None
        self._drag_selection = None
        self._item_selection = None
        self._updating = False
        self._revealed = False
        self.setObjectName("messageText")
        self.setReadOnly(True)
        self.setCursorWidth(0)
        self.setAcceptDrops(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.horizontalScrollBar().valueChanged.connect(self._panned)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse |
                                     Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.setMouseTracking(True)
        self.setTabChangesFocus(True)
        doc = _TextDocument(self)
        doc.setUndoRedoEnabled(False)
        doc.setDocumentMargin(0)
        self.setDocument(doc)
        self._relayout = QTimer(self, singleShot=True)
        self._relayout.timeout.connect(self._fit)
        doc.documentLayout().documentSizeChanged.connect(self._schedule_fit)
        self.selectionChanged.connect(self._selection_cleared)
        self.set_text(text)

    def _render(self, doc, text):
        self._image_cache = None
        _markdown(doc, text, format_lists=True)
        changes = QTextCursor(doc)
        changes.beginEditBlock()
        try:
            # Qt shows Markdown titles in a separate rich-text tooltip, outside
            # _TextDocument's resource guard. Clear markup-bearing titles across
            # the message, including paragraph separators and table cells.
            if "[" in text and any(re.search(r"[<&]", fmt.stringProperty(_PROP.TextToolTip))
                                   for fmt in doc.allFormats()):
                plain = QTextCharFormat()
                plain.setToolTip("")
                changes.select(QTextCursor.SelectionType.Document)
                changes.mergeCharFormat(plain)
            self._style(text)
        finally:
            changes.endEditBlock()

    def reveal_first(self):
        if self._revealed:
            return
        self._revealed = True
        if (self.isVisible() and self.isActiveWindow() and not self.window().isMinimized()
                and not self._headers and not self._pressed and not self._mark and not self.textCursor().hasSelection()
                and len(self._source) <= 320 and self.height() <= 180
                and self.viewport().graphicsEffect() is None and motion_enabled()):
            _FirstFragment(self)

    def project_images(self, root):
        """Return project references without loading any file or URL."""
        if not hasattr(self, "_image_cache") or "![" not in self._source:
            return ()
        if self._image_cache is None or self._image_cache[0] != root:
            self._image_cache = root, _pictures(self._source, root)
        return self._image_cache[1]

    def set_text(self, text):
        text = text or ""
        if text == self._source:
            return
        cursor = self.textCursor()
        a, b, selected = cursor.anchor(), cursor.position(), cursor.selectedText()
        ends_item = (selected and (self._source is None or text.startswith(self._source))
                     and self.ends_list_item(cursor))
        self._item_selection = None
        doc = self.document()
        if self._source is None or not text.startswith(self._source) or doc.revision() != self._render_revision:
            self._code_history = object()
        old_source, self._source = self._source, text
        unique, prefix = False, ""
        if (selected or self._pressed) and not cursor.hasComplexSelection():
            # An edit above a repeated phrase must not move the selection
            # to another occurrence, even if one now shares its old offset.
            if selected:
                previous = doc.toRawText()
                unique = previous.find(selected) == previous.rfind(selected) != -1
            cursor.setPosition(0)
            cursor.setPosition(min(a, b), QTextCursor.MoveMode.KeepAnchor)
            prefix = cursor.selectedText()
        self._updating = True
        try:
            if not append_tail(self, old_source, text):
                doc.setLayoutEnabled(False)
                try:
                    doc.setDefaultFont(self.font())
                    self._render(doc, text)
                    doc.setTextWidth(max(1, self.viewport().width()))
                finally:
                    doc.setLayoutEnabled(True)
        finally:
            self._updating = False
        self._render_revision = doc.revision()
        if selected or self._pressed:
            cur = QTextCursor(doc)
            if max(a, b) < doc.characterCount() and (not prefix or doc.toRawText().startswith(prefix)):
                cur.setPosition(a)
                cur.setPosition(b, QTextCursor.MoveMode.KeepAnchor)
            if cur.selectedText() != selected and unique:
                raw = doc.toRawText()
                start = raw.find(selected)
                if start >= 0 and start == raw.rfind(selected):
                    cur = _range(doc, raw, start, start + len(selected), reverse=a > b)
            if cur.selectedText() == selected and (selected or cur.position() == b):
                self.restore_selection(cur, keep_pan=True,
                                       ends_item=ends_item and (a, b) == (cur.anchor(), cur.position()))
            else:
                self.cancel_press()
                self._selection_cleared()
        self._fit()
        self._refresh_match()
        if self._keyboard_link and not self._link_selected():
            self._release_link()

    def _style(self, text):
        doc = self.document()
        self.anchor_ranges.clear()
        self._links.clear()
        groups = _fences(text, doc)
        blocks = []
        mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        if not QFontInfo(mono).fixedPitch():
            mono.setFamilies(["Consolas", "Menlo", mono.family()])
        mono.setPixelSize(max(12, self.fontMetrics().height() - 5))
        inline = QTextCharFormat()
        inline.setBackground(QColor(color("code")))
        inline.setFont(mono)
        code = QTextCharFormat()
        code.setFont(mono)
        self._code_format = code
        link = QTextCharFormat()
        link.setForeground(QColor(color("accent")))
        link.setFontUnderline(True)
        previous = None
        remaining = 0
        gutters, offsets = {}, {}
        self._lists = ListLayout(doc, self.font())
        line_height = prose_height(self)
        block = doc.begin()
        while block.isValid():
            fmt = block.blockFormat()
            cur = QTextCursor(block)
            is_code = fmt.hasProperty(_PROP.BlockCodeLanguage)
            table = None if is_code else cur.currentTable()
            # Avoid one digit per line in a wide report, but let prose wrap.
            fmt.setNonBreakableLines(table is not None and table.columns() > 6
                                     and bool(_COMPACT_CELL.fullmatch(block.text())))
            # Qt lays out tables against adjacent empty blocks as well.
            if is_code or table is not None or fmt.headingLevel() or block.length() == 1:
                fmt.setLineHeight(135, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
            else:
                fmt.setLineHeight(line_height, QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
            if is_code:
                # Keep indentation and delimiters aligned on Arabic and Hebrew
                # comment lines. Qt still shapes the RTL text within each run.
                fmt.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
                lang = fmt.stringProperty(_PROP.BlockCodeLanguage)
                fence = fmt.stringProperty(_PROP.BlockCodeFence)
                snippet = _snippet(groups, block, fence, lang) if fence and remaining <= 0 else None
                if previous != (lang, fence) or remaining == 0 or snippet:
                    # A guessed range may copy a different snippet as well.
                    remaining, original, closed = snippet or (-1, "" if fence else None, False)
                    blocks.append((block, lang, [], original, closed))
                    fmt.setTopMargin(_HEADER + 12)
                else:
                    fmt.setTopMargin(0)
                remaining -= 1
                previous = lang, fence
                blocks[-1][2].append(block.text())
                fmt.setBottomMargin(0)
                fmt.setLeftMargin(12)
                fmt.setRightMargin(12)
            else:
                previous = None
                if table is not None:
                    fmt.setTopMargin(0)
                    fmt.setBottomMargin(0)
                elif fmt.headingLevel():
                    fmt.setTopMargin(14)
                    fmt.setBottomMargin(8)
                elif fmt.intProperty(_PROP.BlockQuoteLevel):
                    rtl = block.textDirection() == Qt.LayoutDirection.RightToLeft
                    fmt.setLeftMargin(0 if rtl else 15)
                    fmt.setRightMargin(15 if rtl else 0)
                    fmt.setBackground(QColor(color("side")))
                else:
                    spacing = 4 if block.textList() else 6 if block.length() == 1 else 13
                    fmt.setTopMargin(spacing)
                    fmt.setBottomMargin(spacing)
                it = block.begin()
                while not it.atEnd():
                    frag = it.fragment()
                    it += 1
                    cf = frag.charFormat()
                    if cf.isAnchor() or cf.fontFixedPitch():
                        if cf.isAnchor():
                            start, href = frag.position(), cf.anchorHref()
                            # Bold or italic text can split a single link into several runs.
                            if (self.anchor_ranges and self.anchor_ranges[-1][1] == start
                                    and self._links[self.anchor_ranges[-1][0]] == href):
                                start = self.anchor_ranges.pop()[0]
                            self.anchor_ranges.append((start, frag.position() + frag.length()))
                            self._links[start] = href
                        piece = QTextCursor(doc)
                        piece.setPosition(frag.position())
                        piece.setPosition(frag.position() + frag.length(), QTextCursor.MoveMode.KeepAnchor)
                        piece.mergeCharFormat(link if cf.isAnchor() else inline)
            group = block.textList() if not is_code and table is None else None
            if group:
                style = group.format()
                depth = style.indent()
                margin = offsets.get(depth - 1, 0)
                marker = 20
                if style.style() == QTextListFormat.Style.ListDecimal:
                    key = group.objectIndex()
                    if key not in gutters:
                        gutters[key] = _number_gutter(group, style, 0)
                    marker = gutters[key]
                    margin += max(0, marker - doc.indentWidth())
                offsets[depth] = margin
                self._lists.add(block, fmt, depth, margin, marker)
            elif table is None and fmt.indent() > 0:
                # Secondary paragraphs and code inside list items inherit
                # the list's visual gutter without gaining a painted marker.
                depth = fmt.indent()
                self._lists.add(block, fmt, depth, offsets.get(depth, 0), 0)
            cur.setBlockFormat(fmt)
            block = block.next()
        self._tables = [frame for frame in doc.rootFrame().childFrames() if isinstance(frame, QTextTable)]
        self._reading_width = max(1, self.viewport().width())
        self._lists.fit(self._reading_width)
        for table in self._tables:
            _style_table(table, self, self._reading_width)
        blocks = [group for group in blocks if any(line.strip() for line in group[2])]
        root = doc.rootFrame()
        fmt = root.frameFormat()
        fmt.setTopMargin(_HEADER + 6 if blocks and blocks[0][0].position() == 0 else 0)
        root.setFrameFormat(fmt)
        while len(self._headers) > len(blocks):
            header = self._headers.pop()[0]
            header.hide()
            header.deleteLater()
        self._indents.clear()
        for i, (first, lang, lines, original, closed) in enumerate(blocks):
            # One format change per fence, including very long pasted blocks.
            last = doc.findBlockByNumber(first.blockNumber() + len(lines) - 1)
            span = QTextCursor(first)
            span.setPosition(last.position() + last.length() - 1, QTextCursor.MoveMode.KeepAnchor)
            span.mergeCharFormat(code)
            # _snippet already matched every rendered line. Restore source
            # tabs only when the complete expanded indentation is selected.
            if original and "\t" in original:
                raw = original.split("\n")[-len(lines):]
                for j, (line, visible) in enumerate(zip(raw, lines)):
                    indent = line[:len(line) - len(line.lstrip(" \t"))]
                    if "\t" in indent:
                        pos = doc.findBlockByNumber(first.blockNumber() + j).position()
                        self._indents.append((pos, pos + len(visible) - len(line) + len(indent), indent))
            if i >= len(self._headers):
                header = QFrame(self.viewport())
                row = QHBoxLayout(header)
                row.setContentsMargins(11, 0, 5, 0)
                label = QLabel()
                label.setTextFormat(Qt.TextFormat.PlainText)
                label.setProperty("muted", True)
                label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                row.addWidget(label, 1)
                header.copy = tool("copy", tr("复制代码"), None)
                header.copy.installEventFilter(self)
                header.copy.pressed.connect(self._press_copy)
                header.copy.clicked.connect(self._click_copy)
                row.addWidget(header.copy)
                self._headers.append((header, label, first, ""))
                header.show()
            header, label = self._headers[i][:2]
            label.setText(lang or tr("代码"))
            header.closed = closed
            header.last_block = first.blockNumber() + len(lines) - 1
            content = original if original is not None else "\n".join(lines)
            self._headers[i] = (header, label, first, content)
            target = (i, lang, content)
            if hasattr(header.copy, "_copy_feedback") and header.copy.target != target:
                header.copy._copy_feedback.clear()
            header.copy.target = target
            header.copy.setEnabled(bool(content.strip()))
            header.copy.setToolTip(tr("复制代码") if content else tr("无法确认代码范围，请选中文字复制"))

        self._code_colors, self._code_tail = highlight(blocks, self._code_colors)

    def refresh_labels(self):
        for header, label, _, content in self._headers:
            if not header.copy.target[1]:
                label.setText(tr("代码"))
            header.copy.setAccessibleName(tr("复制代码"))
            header.copy.setToolTip(tr("复制代码") if content else tr("无法确认代码范围，请选中文字复制"))

    def eventFilter(self, obj, event):
        if isinstance(obj, QToolButton):
            # A held pointer can re-enter and emit pressed() a second time.
            if (event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                    and event.button() == Qt.MouseButton.LeftButton):
                obj.held = obj.target
            elif event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                obj.held = None
            elif (event.type() == QEvent.Type.KeyPress and obj.hasFocus()
                    and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                    and not event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier):
                if not event.isAutoRepeat() and not obj.isDown():
                    obj.click()
                event.accept()
                return True
        return super().eventFilter(obj, event)

    def _press_copy(self):
        button = self.sender()
        button.request = getattr(button, "held", None) or button.target

    def _click_copy(self):
        self._copy_code(self.sender().request)

    def _copy_code(self, target, *, changed=False):
        index, _, code = target
        if changed or index >= len(self._headers) or self._headers[index][0].copy.target != target:
            if self.w.can_show_feedback:
                self._copy_notice = self.w.notify(tr("代码已更新，请重新复制"))
        elif code:
            if getattr(self, "_copy_notice", None) is not None:
                self.w.dismiss_notice(self._copy_notice)
                self._copy_notice = None
            QApplication.clipboard().setText(code)
            if index < len(self._headers) and self._headers[index][0].copy.target == target:
                _copied(self._headers[index][0].copy)
            self.w.notify(tr("代码已复制"))

    def _schedule_fit(self, *_args):
        if not self._updating:
            self._relayout.start(0)

    def _pan_table(self):
        bar = self.sender()
        if self._updating or bar not in self.table_bars.values():
            return
        fmt = bar.table.format()
        _table_margins(fmt, bar)
        with QSignalBlocker(self):
            bar.table.setFormat(fmt)
        self._render_revision = self.document().revision()

    def _fit_tables(self, width):
        doc = self.document()
        layout = doc.documentLayout()
        keep = {}
        for table in self._tables:
            rect = layout.frameBoundingRect(table)
            fmt = table.format()
            extent = math.ceil(rect.width() - fmt.leftMargin() - fmt.rightMargin())
            key = table.firstPosition()
            if extent > width:
                bar = self.table_bars.get(key) or _TableScroll(self)
                keep[key] = bar
                bar.table = table
                with QSignalBlocker(bar):
                    bar.setRange(0, extent - width)
                    bar.setPageStep(width)
                first = table.cellAt(0, 0).firstCursorPosition().block().text()
                last = table.cellAt(0, table.columns() - 1).firstCursorPosition().block().text()
                bar.setAccessibleName(f"{first} … {last}")
                _table_margins(fmt, bar)
            elif fmt.leftMargin() or fmt.rightMargin():
                fmt.setWidth(QTextLength(QTextLength.Type.PercentageLength, 99))
                fmt.setLeftMargin(0)
                fmt.setRightMargin(0)
                fmt.setBottomMargin(0)
            else:
                continue
            if fmt != table.format():
                with QSignalBlocker(self):
                    table.setFormat(fmt)
                self._render_revision = doc.revision()
        for key in self.table_bars.keys() - keep.keys():
            bar = self.table_bars[key]
            self._find_x.pop(bar, None)
            if self._mark_bar is bar:
                self._mark_bar = None
            bar.hide()
            bar.deleteLater()
        self.table_bars = keep
        for bar in keep.values():
            rect = layout.frameBoundingRect(bar.table)
            height = bar.sizeHint().height()
            bar.top = round(rect.top())
            bar.bottom = round(rect.bottom()) - height - 7
            bar.setGeometry(0, bar.bottom, width, height)

    def _scroll_for(self, cursor):
        table = cursor.currentTable()
        return (self.table_bars.get(table.firstPosition()) if table else None) or self.horizontalScrollBar()

    def _reveal_cell(self, cursor):
        bar = self._scroll_for(cursor)
        if isinstance(bar, _TableScroll):
            x = self.cursorRect(cursor).x()
            delta = x - max(12, min(x, self.viewport().width() - 12))
            bar.setValue(bar.value() + (-delta if bar.isRightToLeft() else delta))

    def wheelEvent(self, event):
        if self.table_bars:
            bar = self._scroll_for(self.cursorForPosition(event.position().toPoint()))
            if isinstance(bar, _TableScroll):
                bar.wheelEvent(event)
                if event.isAccepted():
                    return
        super().wheelEvent(event)

    def _fit(self):
        if self._updating:
            return
        doc = self.document()
        width = max(1, self.viewport().width())
        if abs(doc.textWidth() - width) > 1:
            doc.setTextWidth(width)
        if self._reading_width != width and self._lists is not None:
            with QSignalBlocker(self):
                self._lists.fit(width)
                for table in self._tables:
                    fmt = table.format()
                    if fit_columns(fmt, table.reading_widths, width):
                        table.setFormat(fmt)
            self._reading_width = width
            self._render_revision = doc.revision()
        if self.table_bars or (self._tables and doc.size().width() > width + .5):
            self._fit_tables(width)
        size = doc.size()
        height = math.ceil(size.height()) + 2
        if size.width() > width + 0.5:
            height += self.horizontalScrollBar().sizeHint().height()
        if self.height() != height or self.minimumHeight() != height:
            self.setFixedHeight(height)
        for header, _, block, _ in self._headers:
            y = int(doc.documentLayout().blockBoundingRect(block).top())
            header.setGeometry(0, max(0, y - _HEADER), width, _HEADER)

    @contextmanager
    def _keep_pan(self):
        # Qt pans to the trailing cursor on first show and when setting a
        # selection. In a wide table that can hide the first columns.
        bar = self.horizontalScrollBar()
        x = bar.value()
        with QSignalBlocker(bar):
            try:
                yield
            finally:
                bar.setValue(x)

    def showEvent(self, event):
        with self._keep_pan():
            super().showEvent(event)
        if event.spontaneous() and self._code_tail is not None:
            resume(self)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_relayout"):
            self._schedule_fit()

    def paintEvent(self, event):
        if self.table_bars:
            # Keep the handle available even when the table spans several screens.
            visible = self.visibleRegion().boundingRect()
            for bar in self.table_bars.values():
                y = visible.bottom() - bar.height() - 2
                sticky = bar.top < visible.top() and visible.top() + 50 < y < bar.bottom
                if sticky != bar.autoFillBackground():
                    bar.setAutoFillBackground(sticky)
                bar.move(0, y if sticky else bar.bottom)
        if self._headers:
            painter = QPainter(self.viewport())
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setBrush(QColor(color("code")))
            painter.setPen(Qt.PenStyle.NoPen)
            layout = self.document().documentLayout()
            for header, _, first, code in self._headers:
                last = self.document().findBlockByNumber(header.last_block)
                bottom = int(layout.blockBoundingRect(last).bottom()) + 6
                painter.drawRoundedRect(0, header.y(), header.width(), bottom - header.y(), 8, 8)
            painter.end()
        super().paintEvent(event)
        if self._code_tail is not None:
            resume(self)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.LayoutDirectionChange and getattr(self, "table_bars", None):
            self._schedule_fit()
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.FontChange) and getattr(self, "_source", None):
            source, self._source = self._source, None
            # Rebuilding the same text briefly clears the cursor. Only real
            # selection changes should release the active search result.
            with QSignalBlocker(self):
                self.set_text(source)

    def ends_list_item(self, cursor):
        # Streaming may turn a complete last item into a partial line. Keep
        # its label only while this exact selection survives, or on reveal.
        if self._item_selection == (cursor.anchor(), cursor.position()):
            return True
        doc = cursor.document()
        last = doc.lastBlock()
        return (cursor.selectionEnd() == doc.characterCount() - 1
                and cursor.selectionStart() <= last.position() and bool(last.textList()))

    def restore_selection(self, cursor, *, ends_item=False, keep_pan=False):
        self._item_selection = (cursor.anchor(), cursor.position()) if ends_item else None
        if not keep_pan:
            self.setTextCursor(cursor)
            return
        with self._keep_pan():
            self.setTextCursor(cursor)

    def selected_text(self, cursor=None, *, ends_item=None):
        # toPlainText() replaces non-breaking spaces, even in code.
        cursor = cursor if cursor is not None else self.textCursor()
        if ends_item is None:
            ends_item = self.ends_list_item(cursor)
        text = _selection(cursor, self._indents, ends_item)
        return text.replace("\u2029", "\n").replace("\u2028", "\n")

    def quote_selection(self):
        actions = getattr(self, "quote_actions", None)
        if actions is not None:
            return actions.apply(actions.capture(self))
        if hasattr(self, "quote_actions"):
            return False
        selected = self.selected_text()
        if selected.strip():
            if self.w.compose.append_text("> " + selected.replace("\n", "\n> ") + "\n\n") is not False:
                self.w.compose.focus_input()
                return True
        return False

    def match_count(self, query):
        return sum(1 for _ in re.finditer(re.escape(query), self.toPlainText(), re.I)) if query else 0

    def find_text(self, query, index=0, *, reveal=True):
        if not query or index < 0:
            return False
        text = self.toPlainText()
        for i, match in enumerate(re.finditer(re.escape(query), text, re.I)):
            if i == index:
                cursor = _range(self.document(), text, *match.span())
                self.restore_selection(cursor, keep_pan=True)
                if reveal:
                    self._mark_bar = self._scroll_for(cursor)
                    self._mark_x = self._mark_bar.value()
                return True
        return False

    def mark_match(self, query, *, plain=False):
        """Highlight a history result without disturbing selection or focus."""
        self._mark = (query, plain) if query else None
        self._mark_bar = None
        self._mark_x = 0 if query else None
        self.setExtraSelections([])
        return self._refresh_match()

    def _refresh_match(self):
        if not self._mark:
            return False
        text = self.toPlainText()
        span = _visible_span(self._source, text, *self._mark)
        if not span:
            self._mark = None
            self.setExtraSelections([])
            return False
        hit = QTextEdit.ExtraSelection()
        hit.cursor = _range(self.document(), text, *span)
        if self._mark_x is not None:
            self._mark_bar = self._scroll_for(hit.cursor)
            self._mark_x = self._mark_bar.value()
        hit.format.setForeground(QColor(color("bg")))
        hit.format.setBackground(QColor(color("accent")))
        self.setExtraSelections([hit])
        return True

    def _panned(self, x):
        # A manual pan cancels auto-reveal until the next search. A smaller
        # scroll range after a resize can also clamp x without user input.
        bar = self.sender()
        if not self._updating:
            if self._mark_bar is bar and self._mark_x is not None:
                if x == min(self._mark_x, bar.maximum()):
                    return
                self._mark_x = self._mark_bar = None
            self._find_x.pop(bar, None)

    def finish_find(self, *, restore=True):
        previous, self._find_x = self._find_x, {}
        if not self._mark:
            self._mark_x = self._mark_bar = None
        if restore:
            for bar, x in previous.items():
                bar.setValue(x)

    def match_y(self, cursor=None):
        """Return the first highlighted line after any reflow."""
        if cursor is None:
            selections = self.extraSelections()
            if not selections:
                return None
            cursor = selections[0].cursor
        else:
            cursor = QTextCursor(cursor)
        end = self.cursorRect(cursor)
        cursor.setPosition(cursor.selectionStart())
        start = self.cursorRect(cursor)
        width = self.viewport().width()
        left, right = sorted((start.x(), end.x()))
        if right - left >= width:
            left = right = start.x()
        if self._mark_x is not None and (left < 0 or right >= width):
            bar = self._mark_bar = self._scroll_for(cursor)
            shift = (left + right - width) // 2
            x = bar.value() - shift if self.isRightToLeft() else bar.value() + shift
            self._mark_x = max(0, min(x, bar.maximum()))
            if not self._mark and self._mark_x != bar.value():
                self._find_x.setdefault(bar, bar.value())
            bar.setValue(self._mark_x)
        return self.viewport().y() + start.y()

    def createMimeDataFromSelection(self):
        # Keep the native Qt payload alive when the source window closes.
        mime = super().createMimeDataFromSelection()
        mime.text()
        mime.clear()
        mime.setText(self.selected_text())
        return mime

    def _menu_target(self):
        session = getattr(self.w, "s", None)
        cursor = self.textCursor()
        return (getattr(session, "navigation", None), self.document().revision(),
                cursor.anchor(), cursor.position(), getattr(self, "quote_actions", None))

    def _code_owner(self):
        s = getattr(self.w, "s", None)
        if (self._updating or not self.isVisible() or getattr(s, "authorization_lost", False)
                or getattr(s, "_closed", False) or getattr(self.w, "_closed", False) or getattr(self.w, "_locked", False)):
            return None
        actions = getattr(self, "quote_actions", None)
        origin = getattr(self, "_quote_source", None)
        scope = (self.window(), self.document(), actions, origin, s, getattr(s, "online", None),
                 getattr(s, "connection_epoch", None))
        if not actions or not origin or origin[-1] or origin[3] not in ("answer", "proposal"):
            # Standalone views keep the original whole-document menu guard.
            return scope, self._menu_target(), getattr(s, "api", None), getattr(s, "_binding", None)
        pid, cid, tid, source, part, _ = origin
        if (self.window() is not self.w or s is not actions.view.s or not s._binding
                or s._binding != s._identity(s.data) or not actions._active(pid, cid)
                or getattr(actions.view.rows.get(tid), source, None) is not self
                or actions._message(tid, source, part)[0] != self._source):
            return None
        return scope, actions._session()

    def _code_action(self, menu, header, first):
        owner = self._code_owner()
        target, closed, position = header.copy.target, header.closed, first.position()
        history, revision = self._code_history, self.document().revision()
        selection = self._selection_position()

        def invoke():
            if (not owner or self._context is not menu or self._code_owner() != owner
                    or QApplication.activeWindow() not in (None, self.window())
                    or QApplication.activePopupWidget() not in (None, menu)):
                return
            # Only an already closed block in the unchanged prefix of a reply
            # survives a streamed append. Verify the original slot and bytes too.
            index = target[0]
            current = self.document().revision()
            changed = (current != self._render_revision or self._code_history is not history
                       or selection != self._selection_position() or index >= len(self._headers)
                       or self._headers[index][0] is not header or self._headers[index][2].position() != position
                       or current != revision and (not closed or not header.closed or not self.w.s.online
                                                  or self._quote_source[3] != "answer"))
            self._copy_code(target, changed=changed)
        return invoke

    def contextMenuEvent(self, event):
        self._context = menu = QMenu(self)
        actions = getattr(self, "quote_actions", None)
        if actions is not None:
            actions.hide()
        target = self._menu_target()

        def guarded(callback):
            def invoke():
                if self.isVisible() and self._menu_target() == target:
                    callback()
            return invoke

        if self.textCursor().hasSelection():
            ticket = actions.capture(self) if actions is not None else None
            if ticket is not None:
                menu.addAction(tr("复制"), lambda: actions.copy(ticket))
                menu.addAction(tr("引用追问"), lambda: actions.apply(ticket))
            else:
                menu.addAction(tr("复制"), guarded(self.copy))
                if not hasattr(self, "quote_actions"):
                    menu.addAction(tr("引用追问"), guarded(self.quote_selection))
        block = self.cursorForPosition(event.pos()).block()
        for header, _, first, code in self._headers:
            if code and first.blockNumber() <= block.blockNumber() <= header.last_block:
                menu.addAction(tr("复制代码"), self._code_action(menu, header, first))
                break
        menu.addAction(tr("全选"), guarded(self.selectAll))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(event.globalPos())

    def _selection_position(self):
        cursor = self.textCursor()
        return (cursor.anchor(), cursor.position()) if cursor.hasSelection() else None

    def _present_selection(self):
        actions = getattr(self, "quote_actions", None)
        if actions is not None and self.textCursor().hasSelection():
            actions.present(self)

    def _selection_cleared(self):
        if self._item_selection and self._item_selection != self._selection_position():
            self._item_selection = None
        if not self._pressed and not self._updating and not self.textCursor().hasSelection():
            self._finish_selection()

    def _finish_selection(self):
        actions = getattr(self, "quote_actions", None)
        if actions is not None:
            actions.view.finish_selection(self)

    def cancel_press(self):
        if self._pressed:
            self._pressed = self._drag_selection = None
            cursor = self.textCursor()
            cursor.clearSelection()
            self.setTextCursor(cursor)
            self._finish_selection()

    def viewportEvent(self, event):
        if event.type() == QEvent.Type.UngrabMouse:
            self.cancel_press()
        elif event.type() == QEvent.Type.Hide:
            self._finish_selection()
        return super().viewportEvent(event)

    def _link_selected(self):
        if self._keyboard_link is None:
            return False
        start, end, href = self._keyboard_link
        return (self._selection_position() == (start, end) and self._links.get(start) == href
                and (start, end) in self.anchor_ranges)

    def _release_link(self):
        if self._keyboard_link is not None:
            selected = self._link_selected()
            self._keyboard_link = None
            self.setAccessibleDescription("")
            if selected:
                cursor = self.textCursor()
                cursor.clearSelection()
                self.restore_selection(cursor, keep_pan=True)

    def focusNextPrevChild(self, forward):
        if (self.hasFocus() and self.anchor_ranges and not self._pressed
                and (not self.textCursor().hasSelection() or self._link_selected())):
            index = 0 if forward else len(self.anchor_ranges) - 1
            if self._link_selected():
                index = self.anchor_ranges.index(self._keyboard_link[:2]) + (1 if forward else -1)
            if 0 <= index < len(self.anchor_ranges):
                start, end = self.anchor_ranges[index]
                href = self._links[start]
                self._keyboard_link = start, end, href
                cursor = QTextCursor(self.document())
                cursor.setPosition(start)
                cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
                self.setTextCursor(cursor)
                self._show_cursor(cursor)
                self.setAccessibleDescription(f"{cursor.selectedText()} · {href}")
                return True
        self._release_link()
        return super().focusNextPrevChild(forward)

    def _show_cursor(self, cursor):
        self._reveal_cell(cursor)
        parent = self.parentWidget()
        while parent and not isinstance(parent, QScrollArea):
            parent = parent.parentWidget()
        if parent and parent.widget() and parent.widget().isAncestorOf(self):
            point = self.viewport().mapTo(parent.widget(), self.cursorRect(cursor).center())
            parent.ensureVisible(point.x(), point.y(), 0, 32)

    def focusOutEvent(self, event):
        self.setCursorWidth(0)
        self._release_link()
        super().focusOutEvent(event)

    def keyPressEvent(self, event):
        if self._keyboard_link:
            if self._link_selected() and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if (not event.isAutoRepeat()
                        and not event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier):
                    self._open(self._keyboard_link[2])
                event.accept()
                return
            if event.key() == Qt.Key.Key_Escape:
                self._release_link()
                event.accept()
                return
        if self._pressed and event.key() == Qt.Key.Key_Escape:
            self.cancel_press()
            event.accept()
            return
        before = self._selection_position()
        position = self.textCursor().position()
        super().keyPressEvent(event)
        if (event.isAccepted() and not event.matches(QKeySequence.StandardKey.SelectAll)
                and self.textCursor().position() != position):
            # The outer conversation owns vertical scrolling. A native edit
            # can move the keyboard selection outside its visible slice.
            self.setCursorWidth(1)
            self._show_cursor(self.textCursor())
        if before and event.isAccepted() and event.matches(QKeySequence.StandardKey.Copy):
            self._finish_selection()
        if self._selection_position() != before:
            self._release_link()
            self._present_selection()

    def _track_selection(self, handler, event):
        # A programmatic search can also change selection while pressed.
        before = self._selection_position()
        handler(event)
        after = self._selection_position()
        if before != after:
            # A send receipt can arrive before release or after focus moves.
            if self._pressed and after and self._drag_selection is None:
                actions = getattr(self, "quote_actions", None)
                if actions is not None:
                    actions.remember_selection(self)
            self._drag_selection = after

    def mouseMoveEvent(self, event):
        if self._pressed and event.buttons() & Qt.MouseButton.LeftButton:
            # Qt re-emits selectionChanged even if a drag stays inside the
            # double-clicked word. Remember the original range, not a later search.
            if self._drag_selection is None:
                self._drag_selection = self._pressed[2]
            self._track_selection(super().mouseMoveEvent, event)
        elif not event.buttons() & Qt.MouseButton.LeftButton:
            super().mouseMoveEvent(event)
        anchor = self.anchorAt(event.position().toPoint())
        self.viewport().setCursor(Qt.CursorShape.PointingHandCursor if anchor else Qt.CursorShape.IBeamCursor)

    def mousePressEvent(self, event):
        self.setCursorWidth(0)
        self._release_link()
        pos = event.position().toPoint()
        self._pressed = (pos, self.anchorAt(pos), None) if event.button() == Qt.MouseButton.LeftButton else None
        self._drag_selection = None
        self._track_selection(super().mousePressEvent, event)
        actions = getattr(self, "quote_actions", None)
        if self._pressed and actions is not None and not self.textCursor().hasSelection():
            actions.remember_selection(self)

    def mouseDoubleClickEvent(self, event):
        self._drag_selection = None
        self._pressed = None
        super().mouseDoubleClickEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            # Qt sends a double-click instead of the second press. A user
            # may keep dragging the word selection before releasing.
            self._pressed = (event.position().toPoint(), "", self._selection_position())
            self._present_selection()

    def mouseReleaseEvent(self, event):
        click, self._pressed = self._pressed, None
        self._track_selection(super().mouseReleaseEvent, event)
        self._selection_cleared()
        pos = event.position().toPoint()
        if not click or event.button() != Qt.MouseButton.LeftButton:
            return
        if self.textCursor().hasSelection():
            if self._drag_selection == self._selection_position():
                self._present_selection()
            elif click[2] != self._selection_position():
                self._finish_selection()
        elif (click[1] and click[1] == self.anchorAt(pos)
              and (pos - click[0]).manhattanLength() < QApplication.startDragDistance()):
            self._open(click[1])

    def _open(self, href):
        try:
            target = urlsplit(href)
            if target.scheme == "https":
                if not target.hostname or target.username is not None or "\\" in href:
                    raise ValueError
                from ..services.browser import open_chrome
                if not open_chrome(href):
                    self.w.notify(tr("请安装或启用 Chrome 后重试"))
                return
            path = file_link(href, self.w.s.project().get("path", ""))
        except ValueError:
            self.w.notify(tr("只支持当前工作区的文件和安全链接"))
            return
        self.w.run("files", *path)
