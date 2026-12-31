"""Width-dependent reading layout. Keep Qt list levels and text offsets intact."""

import math

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QFontMetricsF, QTextCursor, QTextLength


class ListLayout:
    """Compress the painted indent where the native 40 px steps crowd out prose."""

    def __init__(self, doc, font):
        self.step = doc.indentWidth()
        self.reserve = max(72, 5 * QFontMetricsF(font).height())
        self.blocks = []
        self.peak = self.step
        self.limit = None

    def add(self, block, fmt, depth, extra, marker):
        natural = depth * self.step + extra
        self.peak = max(self.peak, natural)
        rtl = fmt.layoutDirection() == Qt.LayoutDirection.RightToLeft or (
            fmt.layoutDirection() == Qt.LayoutDirection.LayoutDirectionAuto
            and block.textDirection() == Qt.LayoutDirection.RightToLeft)
        base = fmt.rightMargin() if rtl else fmt.leftMargin()
        self.blocks.append((block, rtl, base, depth * self.step, natural, marker))

    def fit(self, width):
        # Negative margins cancel only the excess native indent. Rewriting
        # the QTextList itself would change numbering and quoted subtrees.
        limit = min(self.peak, max(20, width - min(self.reserve, width * .58)))
        if not self.blocks or limit == self.limit:
            return
        self.limit = limit
        origin = min(self.step, max(20, round(limit * .32)))
        scale = (limit - origin) / max(1, self.peak - self.step)
        parents = {}
        cursor = QTextCursor(self.blocks[0][0].document())
        cursor.beginEditBlock()
        try:
            for block, rtl, base, native, natural, marker in self.blocks:
                leading = natural
                if self.peak > limit:
                    # Long ordinal labels can exceed their scaled gutter.
                    # Keep children beyond the parent while space permits.
                    parent = parents.get(native - self.step, 0)
                    scaled = round(origin + (natural - self.step) * scale)
                    leading = max(marker, scaled, min(limit, parent + 4))
                    parents[native] = leading
                margin = base + leading - native
                fmt = block.blockFormat()
                if margin == (fmt.rightMargin() if rtl else fmt.leftMargin()):
                    continue
                if rtl:
                    fmt.setRightMargin(margin)
                else:
                    fmt.setLeftMargin(margin)
                cursor.setPosition(block.position())
                cursor.setBlockFormat(fmt)
        finally:
            cursor.endEditBlock()


def column_widths(table, font):
    """Estimate a useful compact width without shaping entire pasted data sets."""
    body = QFontMetricsF(font)
    caption = QFont(font)
    caption.setBold(True)
    bold = QFontMetricsF(caption)
    columns = table.columns()
    last = table.rows() - 1
    rows = [*range(min(12, last)), last]
    cap = math.ceil(9 * body.height())
    widths = [0] * columns
    for row in rows:
        metrics = body if row else bold
        for col in range(columns):
            if widths[col] == cap:
                continue
            # The first header may contain a phantom leading paragraph.
            block = table.cellAt(row, col).lastCursorPosition().block()
            # Cell padding is 6 px on each side. A long unbroken value
            # wraps within its column instead of widening the whole message.
            if block.length() > 40:
                width = cap
            else:
                width = min(cap, math.ceil(metrics.horizontalAdvance(block.text())) + 16)
            widths[col] = max(widths[col], width)
    return widths


def fit_columns(fmt, widths, width):
    # At comfortable widths leave space distribution to Qt. Below that
    # threshold use the existing per-table scrollbar, even for 2–6 columns.
    limit = max(64, round(width * .82))
    compact = [min(limit, w) for w in widths]
    if sum(compact) <= width or len(compact) < 2:
        compact = []
    if [col.rawValue() for col in fmt.columnWidthConstraints()] != compact:
        fmt.setColumnWidthConstraints([QTextLength(QTextLength.Type.FixedLength, w) for w in compact])
        return True
    return False
