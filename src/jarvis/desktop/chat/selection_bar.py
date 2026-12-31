"""Inline actions for a user selection, anchored in the conversation viewport."""

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QAbstractButton, QApplication, QGraphicsDropShadowEffect, QWidget

from ..i18n import bind, tr
from ..design import color, icon, tool
from .attachments import _Click


def _selection(message, offset):
    cursor = message.textCursor()
    end = message.cursorRect(cursor).translated(offset)
    end.setWidth(max(1, end.width()))
    forward = cursor.position() > cursor.anchor()
    table = cursor.currentTable()
    if table:
        # An unselected cell can set the height of either boundary row.
        if cursor.hasComplexSelection():
            row, rows, _, _ = cursor.selectedTableCells()
        else:
            cell = table.cellAt(cursor)
            row, rows = cell.row(), cell.rowSpan()
        columns = range(table.columns())
        first = (table.cellAt(row, j).firstCursorPosition() for j in columns)
        last = (table.cellAt(row + rows - 1, j).lastCursorPosition() for j in columns)
        top = min(message.cursorRect(c).top() for c in first) + offset.y()
        bottom = max(message.cursorRect(c).bottom() for c in last) + offset.y()
    else:
        cursor.setPosition(cursor.anchor())
        start = message.cursorRect(cursor).translated(offset)
        top, bottom = min(start.top(), end.top()), max(start.bottom(), end.bottom())
    return end, top, bottom, forward


def _occupied(message, offset, y, height):
    # Only inspect lines alongside a candidate, not the entire document.
    text = message.viewport().rect().translated(offset)
    strip = QRect(text.left(), y, text.width(), height)
    if not text.intersects(strip):
        return QRect()
    if message.horizontalScrollBar().isVisible():
        return text
    doc = message.document().documentLayout()
    active = message.textCursor().currentTable()
    probe = message.cursorRect(active.cellAt(0, 0).firstCursorPosition()).x() if active else 0
    lines = QRect()
    columns = {}
    for row in range(y, y + height + 6, 6):
        local_y = row - offset.y()
        cursor = message.cursorForPosition(QPoint(probe, local_y))
        table = cursor.currentTable()
        if table:
            # Probe just the visible lines in each cell, even for very tall rows.
            index = table.cellAt(cursor).row()
            if (table, index) not in columns:
                cells = (table.cellAt(index, j) for j in range(table.columns()))
                columns[table, index] = [message.cursorRect(c.firstCursorPosition()).x() for c in cells]
            probes = (message.cursorForPosition(QPoint(x, local_y)) for x in columns[table, index])
        else:
            probes = (cursor,)
        for point in probes:
            block = point.block()
            line = block.layout().lineForTextPosition(point.positionInBlock())
            if line.isValid():
                origin = doc.blockBoundingRect(block).topLeft()
                rect = line.naturalTextRect().translated(origin).toAlignedRect().translated(offset)
                if strip.intersects(rect):
                    lines |= rect
    return lines


def _obstacles(view, message, offset):
    viewport = view.scroll.viewport()
    if view.bottom.isVisible():
        yield view.bottom.geometry()
    for scroll in (message.horizontalScrollBar(), *message.table_bars.values()):
        if scroll.isVisible():
            yield scroll.rect().translated(scroll.mapTo(viewport, QPoint()))
    # Include the turn's controls, such as the actions above a follow-up
    # prompt and the copy button in a code header.
    turn = message
    while turn.parentWidget() not in (view.scroll.widget(), viewport):
        turn = turn.parentWidget()
    for button in turn.findChildren(QAbstractButton):
        if button.isVisible():
            yield button.rect().translated(button.mapTo(viewport, QPoint()))
    cursor = message.textCursor()
    for start, end in message.anchor_ranges:
        cursor.setPosition(start)
        first = message.cursorRect(cursor)
        cursor.setPosition(end)
        last = message.cursorRect(cursor)
        rect = first.united(last)
        if first.top() != last.top():
            rect.setLeft(0)
            rect.setRight(message.viewport().width())
        yield rect.translated(offset)


class SelectionBar(QWidget):
    """One child shared by all messages, forwarding focus to its source."""

    def __init__(self, view):
        super().__init__(view.scroll.viewport())
        self.setObjectName("selectionBar")
        self.setFocusPolicy(Qt.ClickFocus)
        self._view = view
        self._source = None
        self._connections = []
        self._generation = 0
        self._layout = QTimer(self, singleShot=True)
        self._layout.timeout.connect(self._place)
        self.quote = tool("quote", tr("引用追问"), None)
        bind(self.quote, 'text', "引用追问")
        self.quote.setStyleSheet("padding-left: 5px")
        self.quote.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.copy = tool("copy", tr("复制选中文字"), None)
        for button, name in ((self.quote, "selectionQuote"), (self.copy, "selectionCopy")):
            button.setParent(self)
            button.setObjectName(name)
            button.setIcon(icon("quote" if button is self.quote else "copy", 16))
            button.setIconSize(QSize(16, 16))
            button.setFocusPolicy(Qt.NoFocus)
            _Click(button, lambda: self._generation, lambda b=button: self._invoke(b))
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(12)
        shadow.setOffset(0, 2)
        shadow.setColor(QColor(0, 0, 0, 45))
        self.setGraphicsEffect(shadow)
        self.hide()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(QColor(color("border")))
            p.setBrush(QColor(color("bg")))
            p.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 11, 11)
            x = self.copy.geometry().right() + 4 if self.isRightToLeft() else self.copy.x() - 4
            p.drawLine(x, 10, x, self.height() - 10)

    def _invoke(self, button):
        action = self._actions[button]
        self.hide()
        action()

    def show_for(self, widget, ticket, quote, copy):
        self.hide()
        if not widget.isVisible() or not self.parentWidget().isAncestorOf(widget):
            return
        self._source = widget
        # Otherwise NoFocus buttons send mouse focus to the scroll area,
        # clearing the active selection before the button receives the press.
        # Assistive technology may focus a child before invoking it.
        for control in (self, self.quote, self.copy):
            control.setFocusProxy(widget)
        self._ticket = ticket
        self._actions = {self.quote: quote, self.copy: copy}
        self._generation += 1
        self._connections = [
            widget.selectionChanged.connect(self._selection_changed),
            widget.textChanged.connect(self._updated),
            widget.horizontalScrollBar().valueChanged.connect(self._reposition),
            widget.destroyed.connect(self.hide),
        ]
        self._connections.extend(bar.valueChanged.connect(self._reposition)
                                 for bar in widget.table_bars.values())
        self._check = False
        QApplication.instance().installEventFilter(self)
        self._place()

    def hide(self):
        if self._source is not None:
            self._generation += 1
            self._layout.stop()
            QApplication.instance().removeEventFilter(self)
            for control in (self, self.quote, self.copy):
                control.setFocusProxy(None)
            for connection in self._connections:
                QObject.disconnect(connection)
            self._connections.clear()
            self._source = self._ticket = self._actions = None
        super().hide()

    def _selection_changed(self):
        if self._check or self._source._updating:
            self._updated()
        else:
            self.hide()

    def _updated(self):
        # A streaming append may temporarily clear and then restore the cursor.
        self._check = True
        self._reposition()

    def _reposition(self):
        if self.quote.isDown() or self.copy.isDown():
            self.hide()
        else:
            self._layout.start(0)

    def eventFilter(self, obj, event):
        if not isinstance(obj, QWidget) or obj.window() != self.window():
            return False
        kind = event.type()
        if kind in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick):
            if obj not in (self, self.copy, self.quote) or event.button() != Qt.LeftButton:
                self.hide()
        elif kind == QEvent.ContextMenu:
            self.hide()
        elif kind in (QEvent.FocusOut, QEvent.WindowDeactivate, QEvent.Hide):
            if obj in (self._source, self.parentWidget(), self.window()):
                self.hide()
        elif kind in (QEvent.Resize, QEvent.Move):
            if obj == self._source or obj.isAncestorOf(self._source):
                self._reposition()
        return False

    def _place(self):
        # The toolbar can run before Qt applies the pending text layout.
        # Settle the reading position before deciding a selection scrolled away.
        if self._source is not None and (self._source._relayout.isActive() or self._view._jump.isActive()):
            self._view._before_paint()
        message = self._source
        if message is None:
            return
        if (not message.isVisible() or not message.textCursor().hasSelection()
                or self._check and not message.quote_actions.valid(self._ticket)):
            self.hide()
            return
        self._check = False
        viewport = self.parentWidget()
        bounds = viewport.rect().adjusted(max(5, self._view._gutter), 5, -5, -5)
        # The view switch occupies the leading edge, including in RTL.
        bounds = viewport.style().visualRect(viewport.layoutDirection(), viewport.rect(), bounds)
        metrics = self.quote.fontMetrics()
        h = max(30, metrics.height() + 9)
        w = metrics.horizontalAdvance(self.quote.text()) + 38
        compact = w + h + 14 > bounds.width()
        self.quote.setToolButtonStyle(Qt.ToolButtonIconOnly if compact else Qt.ToolButtonTextBesideIcon)
        if compact:
            w = h
        self.quote.setFixedSize(w, h)
        self.copy.setFixedSize(h, h)
        self.setFixedSize(w + h + 14, h + 6)
        # Mirror both actions and their separator when switching languages.
        if self.isRightToLeft():
            self.quote.move(h + 11, 3)
            self.copy.move(3, 3)
        else:
            self.quote.move(3, 3)
            self.copy.move(w + 11, 3)
        text = message.viewport()
        offset = text.mapTo(viewport, QPoint())
        end, top, bottom, forward = _selection(message, offset)
        visible = text.rect().translated(offset).intersected(viewport.rect())
        if not visible.intersects(end):
            self.hide()
            return
        obstacles = tuple(_obstacles(self._view, message, offset))
        for point in self._candidates(bounds, end, top, bottom, forward, offset):
            rect = QRect(point, self.size())
            if bounds.contains(rect) and not any(rect.intersects(r) for r in obstacles):
                self.move(point)
                self.show()
                self.raise_()
                return
        self.hide()

    def _candidates(self, bounds, end, top, bottom, forward, offset):
        # Prefer the free side of the active endpoint. If it is near an
        # edge, try the opposite endpoint, then the unused part of this line.
        above = top - self.height() - 6
        below = bottom + 7
        levels = (below, above) if forward and top < end.top() else (above, below)
        cursor = self._source.textCursor()
        table = cursor.currentTable()
        fallback = []
        x = end.center().x()
        limit = bounds.bottom() - self.height() + 1
        if table and not cursor.hasComplexSelection() and above < bounds.top() and below > limit:
            # A single cell may be taller than the viewport.
            cursor.setPosition(cursor.anchor())
            start = self._source.cursorRect(cursor).translated(offset)
            levels = (min(start.top(), end.top()) - self.height() - 6, max(start.bottom(), end.bottom()) + 7)
        for y in levels:
            if not bounds.top() <= y <= limit:
                continue
            occupied = _occupied(self._source, offset, y, self.height())
            center = max(bounds.left(), min(x - self.width() // 2, bounds.right() - self.width() + 1))
            if occupied.intersects(QRect(QPoint(center, y), self.size())):
                for left in (occupied.right() + 8, occupied.left() - self.width() - 8):
                    if table or abs(left - center) <= self.width():
                        yield QPoint(left, y)
            for left in (center, x + 8, x - self.width() - 8):
                left = max(bounds.left(), min(left, bounds.right() - self.width() + 1))
                point = QPoint(left, y)
                if table and occupied.intersects(QRect(point, self.size())):
                    fallback.append(point)
                else:
                    yield point
        y = min(end.center().y() - self.height() // 2, bounds.bottom() - self.height() + 1)
        y = max(y, bounds.top())
        if table and cursor.hasComplexSelection():
            layout = self._source.document().documentLayout()
            occupied = layout.frameBoundingRect(table).toAlignedRect().translated(offset)
        else:
            occupied = _occupied(self._source, offset, y, self.height())
        if not occupied.isEmpty():
            for left in (occupied.right() + 8, occupied.left() - self.width() - 8):
                yield QPoint(left, y)
        yield from fallback
