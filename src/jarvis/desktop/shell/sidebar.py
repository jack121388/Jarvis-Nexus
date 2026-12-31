"""Live project and conversation navigation for the desktop window."""
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime
import time

from PySide6.QtCore import (QAbstractListModel, QEvent, QItemSelectionModel, QModelIndex, QPoint, QRect,
                            QSettings, QSize, Qt, QTimer, QVariantAnimation)
from PySide6.QtGui import QAccessible, QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QListView, QMenu, QProgressBar, QPushButton, QSizePolicy, QStyle, QStyledItemDelegate,
    QStyleOptionButton, QStylePainter, QToolButton, QToolTip, QVBoxLayout, QWidget,
)

from .. import i18n
from ..i18n import bind, project_name, labeled, tr
from ..services import changes
from ..services.session import project_ids
from ..design import (ProjectLabels, color, icon, motion_curve, motion_enabled, on_motion_disabled,
                      project_text, protect_ime, tool)
from . import stop_task
from .actions import NewChatGuard, delete_project
from .chat_groups import busy as _busy, channel_name, chat_status, chat_title, group_view, project_chat


_ROW_HEIGHT = 31
_GROUPS = ("project", "pins", "chats", "phones")


def _age(timestamp):
    if not timestamp:
        return ""
    seconds = max(0, int(time.time() - timestamp))
    if seconds < 60:
        return tr("刚刚")
    for span, limit, unit, short in (
        (60, 3600, "分", "m"), (3600, 86400, "时", "h"), (86400, 604800, "天", "d"),
    ):
        if seconds < limit:
            suffix = short if i18n._active == "en-US" else tr(unit)
            return str(seconds // span) + suffix
    return datetime.fromtimestamp(timestamp).strftime("%m/%d")


@dataclass(frozen=True)
class _Row:
    kind: str
    key: str
    title: str
    subtitle: str = ""
    status: str = ""
    symbol: str = ""
    updated: float = 0
    unread: bool = False
    collapsed: bool = False
    pinned: bool = False
    active: bool = False
    attention: int = 0
    working: int = 0
    first_hidden: str = ""
    unsent: bool = False
    pending: bool = False
    queued: int = 0
    queue_paused: bool = False
    queue_review: bool = False
    steer: str = ""
    detail: str = ""
    group: str = ""

    @property
    def description(self):
        parts = [self.title, self.subtitle, self.detail or self.status]
        if self.kind in _GROUPS:
            parts.append(tr("已折叠") if self.collapsed else tr("已展开"))
        if self.attention:
            parts.append(tr("隐藏对话中 {} 个需关注（未读、待回答、已暂停或待核对）", self.attention))
        if self.working:
            parts.append(tr("隐藏对话中 {} 个任务进行中", self.working))
        if self.pinned:
            parts.append(tr("已置顶"))
        if self.unread:
            parts.append(tr("未读"))
        if self.unsent:
            parts.append(tr("有未发送的输入") if self.kind == "chat" else tr("新对话有未发送的输入"))
        if self.pending:
            parts.append(tr("发送结果待核对") if self.kind == "chat" else tr("新对话的发送结果待核对"))
        return " · ".join(p for p in parts if p)


class _Rows(QAbstractListModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.items = []
        self.positions = {}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.items)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.items):
            return None
        row = self.items[index.row()]
        if role == Qt.DisplayRole:
            return row.title
        if role == Qt.UserRole:
            return row.key
        if role in (Qt.AccessibleTextRole, Qt.ToolTipRole):
            return row.description
        return None

    def replace(self, rows, positions=None):
        # Streaming text is not part of a sidebar row. An unchanged index
        # must not disturb the user's active item, scroll position or menu.
        if len(rows) != len(self.items) or any(
            (a.key, a.pinned) != (b.key, b.pinned) for a, b in zip(rows, self.items)
        ):
            # A new chat may simultaneously displace the last preview row.
            # Preserve the other rows' persistent indexes and accessible IDs.
            if positions is None:
                positions = {row.key: i for i, row in enumerate(rows)}
            removed = [i for i, row in enumerate(self.items) if row.key not in positions]
            added = [i for i, row in enumerate(rows) if row.key not in self.positions]
            kept = [(row.key, row.pinned) for row in self.items if row.key in positions]
            if (len(positions) != len(rows) or len(self.positions) != len(self.items)
                    or kept != [(row.key, row.pinned) for row in rows if row.key in self.positions]
                    or any(span and span[-1] - span[0] + 1 != len(span) for span in (removed, added))):
                self.beginResetModel()
                self.items, self.positions = rows, positions
                self.endResetModel()
                return
            self.items = self.items.copy()
            if removed:
                self.beginRemoveRows(QModelIndex(), removed[0], removed[-1])
                del self.items[removed[0]:removed[-1] + 1]
                self.positions = {key: i for i, (key, _) in enumerate(kept)}
                self.endRemoveRows()
            if added:
                self.beginInsertRows(QModelIndex(), added[0], added[-1])
                self.items[added[0]:added[0]] = rows[added[0]:added[-1] + 1]
                self.positions = positions
                self.endInsertRows()
        before, self.items = self.items, rows
        for i, row in enumerate(rows):
            if row != before[i]:
                self.dataChanged.emit(self.index(i), self.index(i))

    def find(self, key):
        return self.index(self.positions.get(key, -1))


class _RowMotion(QVariantAnimation):
    """Repaint the affected rows without changing geometry or input targets."""

    def __init__(self, tree, duration):
        super().__init__(tree)
        self.keys = ()
        self.setDuration(duration)
        self.setEasingCurve(motion_curve("ease"))
        self.setStartValue(0.)
        self.setEndValue(1.)
        self.valueChanged.connect(self._redraw)
        self.finished.connect(self.finish)
        on_motion_disabled(self.finish)

    def play(self, *keys):
        self.finish()
        if self.parent().isVisible() and motion_enabled():
            self.keys = keys
            self.start()

    def _redraw(self):
        tree = self.parent()
        for key in self.keys:
            index = tree.model().find(key)
            if index.isValid():
                tree.update(index)

    def finish(self):
        self.stop()
        self._redraw()
        self.keys = ()


class _Delegate(QStyledItemDelegate):
    """Paint the visible rows only, including the trailing inline actions."""

    def sizeHint(self, option, index):
        row = index.model().items[index.row()]
        return QSize(0, 48 if row.subtitle else _ROW_HEIGHT)

    @staticmethod
    def actions(row, rect, direction=Qt.LeftToRight):
        # Painting, pointer feedback and hit testing share the same bounds.
        tail = QRect(rect.right() - 31, rect.top(), 32, rect.height())
        if row.kind in ("project", "chats"):
            yield "new", QStyle.visualRect(direction, rect, tail)
            if row.kind == "project":
                yield "menu", QStyle.visualRect(direction, rect, tail.translated(-30, 0).adjusted(0, 0, -2, 0))
        elif row.kind == "chat":
            yield "menu", QStyle.visualRect(direction, rect, tail)

    @classmethod
    def action_at(cls, row, rect, x, direction=Qt.LeftToRight):
        for name, bounds in cls.actions(row, rect, direction):
            if bounds.left() <= x <= bounds.right():
                return name
        return "open"

    def helpEvent(self, event, view, option, index):
        if event.type() == QEvent.ToolTip and index.isValid():
            row = index.model().items[index.row()]
            for name, bounds in self.actions(row, view.visualRect(index), view.layoutDirection()):
                if bounds.contains(event.pos()):
                    tip = tr("新建无项目对话") if row.kind == "chats" else (
                        tr("在此项目中新建对话") if name == "new" else tr("更多操作"))
                    QToolTip.showText(event.globalPos(), tip, view.viewport(), bounds)
                    return True
        return super().helpEvent(event, view, option, index)

    def paint(self, painter, option, index):
        row = index.model().items[index.row()]
        rect = option.rect.adjusted(1, 1, -1, -1)
        is_chat = row.kind == "chat"
        hover = bool(option.state & QStyle.State_MouseOver)
        tree = self.parent()
        rtl = tree.isRightToLeft()
        focused = bool(option.state & QStyle.State_HasFocus) and tree.keyboard_focus
        actions = hover or focused
        pressed = tree.pressed_key == row.key and tree._pressed and option.rect.contains(tree.pointer)
        center, left, right = rect.center().y(), rect.left(), rect.right()
        indent = 31
        painter.save()
        folding = tree.fold.keys
        rotating = folding and row.key == folding[0]
        if folding and not rotating and row.key in folding:
            progress = tree.fold.currentValue()
            painter.setClipRect(option.rect, Qt.IntersectClip)
            painter.setOpacity(.55 + .45 * progress)
            painter.translate(0, round(tree.shift * (1 - progress)))
        painter.setRenderHint(painter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(color("focus")), 1) if focused else Qt.NoPen)
        fill = QColor(color("active" if row.active else "hover"))
        if pressed and tree._pressed[1] == "open":
            fill = QColor(color("pressed"))
        elif row.key in tree.selection.keys and not hover:
            value = tree.selection.currentValue()
            fill = QColor(color("active"))
            fill.setAlphaF(value if row.active else 1 - value)
        elif not row.active and not hover:
            fill.setAlphaF(1 - tree.fade.currentValue() if row.key in tree.fade.keys else 0.)
        painter.setBrush(fill)
        painter.drawRoundedRect(rect, 7, 7)

        def position(x):
            return rect.left() + rect.right() - x if rtl else x

        def symbol(name, x, size=16, tone="muted", angle=0):
            x = position(x)
            if angle:
                painter.save()
                painter.translate(x, center)
                painter.rotate(angle)
                icon(name, size, tone).paint(painter, -size // 2, -size // 2, size, size)
                painter.restore()
                return
            icon(name, size, tone).paint(painter, x - size // 2, center - size // 2, size, size)

        font = QFont(option.font)
        font.setPixelSize(14)
        if row.unread:
            font.setWeight(QFont.Weight.DemiBold)
        small = QFont(option.font)
        small.setPixelSize(12)

        def label(text, x, y, end, face, tone="sideText", *, project=False):
            painter.setFont(face)
            painter.setPen(QColor(color(tone)))
            metrics = QFontMetrics(face)
            width = max(0, end - x)
            if project and metrics.horizontalAdvance(text) > width:
                # Share the disambiguation layout across small splitter movements.
                clipped = project_text(text, tree.sidebar.project_labels, metrics, width // 4 * 4)
            else:
                clipped = metrics.elidedText(text, Qt.ElideRight, width)
            bounds = QStyle.visualRect(option.direction, option.rect, QRect(x, y - 11, width, 23))
            align = Qt.AlignRight if rtl else Qt.AlignLeft
            painter.drawText(bounds, Qt.AlignAbsolute | align | Qt.AlignVCenter | Qt.TextSingleLine, clipped)
            return x + metrics.horizontalAdvance(clipped)

        if actions:
            for action, bounds in self.actions(row, option.rect, option.direction):
                x = bounds.center().x()
                hot = hover and bounds.contains(tree.pointer)
                if hot:
                    shade = QColor(color("fg"))
                    shade.setAlpha(42 if pressed and tree._pressed[1] == action else 23)
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(shade)
                    painter.drawRoundedRect(QRect(x - 13, center - 13, 26, 26), 6, 6)
                x = position(x)
                if action == "new" and (row.pending or row.unsent):
                    symbol("history" if row.pending else "draft", x, 16, "accent")
                else:
                    symbol("more" if action == "menu" else "write", x, 17, "fg" if hot else "muted")
                right -= bounds.width()

        if row.kind == "more":
            turn = (1 - tree.fold.currentValue()) * 180 if rotating else 0
            symbol("down" if row.collapsed else "chevronUp", left + indent - 16, 14, angle=turn)
            end = right - 6
            if row.working:
                symbol("refresh", end - 7, 14, "accent")
                end -= 18
            if row.attention:
                count = str(row.attention) if row.attention < 100 else "99+"
                x = end - QFontMetrics(small).horizontalAdvance(count)
                label(count, x, center, end, small, "accent")
                symbol("dot", x - 7, 13, "accent")
                end = x - 15
            face = font if QFontMetrics(font).horizontalAdvance(row.title) <= end - left - indent else small
            label(row.title, left + indent, center, end, face, "muted")
        elif is_chat:
            if row.symbol and (not row.unread or row.status):
                tone = "error" if row.symbol == "alert" else "accent" if row.status else "muted"
                symbol(row.symbol, left + indent - 16, 14, tone)
            elif row.unread:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(color("accent")))
                painter.drawEllipse(QPoint(position(left + indent - 16), center), 4, 4)
            end = right - (2 if actions else 7)
            # The task icon and the queue marker remain independent, even
            # when a narrow sidebar or the inline menu hides the status text.
            metrics = QFontMetrics(small)
            queued = row.queued or row.queue_paused or row.queue_review
            min_end = left + indent + (19 if row.pending or row.unsent else 0)
            min_end += min(56, QFontMetrics(font).horizontalAdvance(row.title))
            note = row.status if not actions or queued or row.steer else ""
            if queued:
                if row.queue_review:
                    word, glyph, tone = tr("待核对"), "alert", "accent"
                elif row.queue_paused:
                    word, glyph, tone = tr("已暂停"), "pause", "accent"
                else:
                    word, glyph, tone = tr("待发"), "queue", "muted"
                count = ("99+" if row.queued >= 100 else str(row.queued)) if row.queued else ""
                text = f"{word} {count}".strip()
                space = min_end + (metrics.horizontalAdvance(note) + 10 if note else 0)
                if row.queue_paused or row.queue_review:
                    state = tr("队列待核对") if row.queue_review else tr("队列已暂停")
                    full = f"{state} · {count}" if count else state
                    if end - metrics.horizontalAdvance(full) - 8 >= space:
                        text = full
                x = end - metrics.horizontalAdvance(text)
                if x - 8 >= space:
                    label(text, x, center, end, small, tone)
                    end = x - 8
                else:
                    x = end - metrics.horizontalAdvance(count)
                    label(count, x, center, end, small, tone)
                    symbol(glyph, x - 11, 14, tone)
                    end = x - 23
            elif row.steer and note:
                text = note + " · " + row.steer
                if end - 10 - metrics.horizontalAdvance(text) >= min_end:
                    note = text
            elif not actions and not (note or row.pending or row.unsent):
                note = _age(row.updated)
            if note:
                x = end - 2 - metrics.horizontalAdvance(note)
                if x - 8 >= min_end:
                    label(note, x, center, end, small, "muted" if row.status else "subtle")
                    end = x - 8
            if row.pending or row.unsent:
                symbol("history" if row.pending else "draft", end - 8, 14, "accent")
                end -= 19
            label(row.title, left + indent, center - (8 if row.subtitle else 0), end, font,
                  "fg" if row.active else "sideText")
            if row.subtitle:
                label(row.subtitle, left + indent, center + 10, end, small, "muted", project=True)
        else:
            forward = "left" if rtl else "right"
            if actions or rotating:
                turn = (1 - tree.fold.currentValue()) * 90 if rotating else 0
                if rtl == row.collapsed:
                    turn = -turn
                symbol(forward if row.collapsed else "down", left + 15, 14, "sideText", turn)
            elif row.kind == "project":
                symbol("folder" if row.collapsed else "folderOpen", left + 15, 16, "sideText")
            else:
                glyph = {"chats": "chat", "phones": "devices", "pins": "pin"}[row.kind]
                symbol(forward if row.collapsed else glyph, left + 15, 16, "sideText")
            if not actions and (row.pending or row.unsent):
                symbol("history" if row.pending else "draft", right - 13, 15, "accent")
                right -= 22
            status = "99+" if row.attention >= 100 else row.status
            width = QFontMetrics(small).horizontalAdvance(status)
            compact = actions or right - width < left + indent + 66 + (16 if row.pinned else 0)
            if row.working and (row.attention or compact):
                symbol("refresh", right - 12, 14, "accent")
                right -= 17
            if status and (row.attention or not compact):
                x = right - 7 - width
                label(status, x, center, right, small, "accent")
                right = x - 3
            show_pin = row.pinned and right - left - indent >= 56
            end = right - (16 if show_pin else 0) - 5
            x = label(row.title, left + indent, center, end, font, "fg" if row.active else "sideText",
                      project=row.kind == "project")
            if show_pin:
                symbol("pin", x + 10, 12)
        painter.restore()


class _Tree(QListView):
    def __init__(self, sidebar):
        super().__init__(sidebar)
        self.sidebar = sidebar
        self.setObjectName("projectTree")
        bind(self, 'accessibleName', "项目和对话")
        self.keyboard_focus = False
        self.pointer = QPoint(-1, -1)
        self.pressed_key = None
        self.fade = _RowMotion(self, 120)
        self.selection = _RowMotion(self, 145)
        self.fold = _RowMotion(self, 170)
        self.shift = 0
        self.setMouseTracking(True)
        self.setSelectionMode(QAbstractItemView.NoSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.NoFrame)
        self.setStyleSheet("QListView#projectTree { border: none; background: transparent; padding: 0; }")
        self.setItemDelegate(_Delegate(self))
        self.setModel(_Rows(self))
        self.model().modelAboutToBeReset.connect(self._rows_changing)
        self.model().rowsAboutToBeRemoved.connect(self._rows_changing)
        self.model().rowsAboutToBeInserted.connect(self._rows_changing)
        self._pressed = None
        self._compose_on_open = None
        self._last_open = None
        self._repeat_open = False
        self._modified_click = False
        self._early_input = False
        self._keyboard_navigation = None
        self._context = None
        self._auto_bottom = False
        self.verticalScrollBar().valueChanged.connect(self._scrolled)

    def _target(self, pos, *, context=False):
        index = self.indexAt(pos)
        if index.isValid():
            row = self.model().items[index.row()]
            action = "menu" if context else _Delegate.action_at(row, self.visualRect(index), pos.x(),
                                                                self.layoutDirection())
            key = row if row.kind == "more" or action == "new" else row.key
            if row.kind == "chat" and action == "open":
                s = self.sidebar.s
                if s._closed or s.authorization_lost or not s._binding or s._binding != s._identity(s.data):
                    return None
                # A previously requested chat can finish opening between press
                # and release. Match that arrival, but never a newer navigation.
                pid, cid, opened = s.pid, s.cid, s.opened_chat_navigation
                if s.online and s.loading and s._destination and s._destination[0]:
                    pid, cid, opened = s.new_chat_project, s._destination[0], s.navigation
                scope = (s, s.api, s._binding, s.connection_epoch, s.navigation, pid, cid, opened)
                return (row.kind, self.sidebar.chats[key]["project"], key), action, scope
            if row.kind == "chat" and action == "menu":
                key = row.key, stop_task.target(self.sidebar.s, self.sidebar.chats.get(row.key))
            return key, action, self.sidebar.location()

    def _rows_changing(self):
        # Qt skips table change events while its accessibility bridge is
        # inactive. A previously queried list then retains stale row cells
        # even after reactivation. Retire only this list's cached interface.
        if not QAccessible.isActive() and self.model().persistentIndexList():
            interface = QAccessible.queryAccessibleInterface(self)
            if interface:
                QAccessible.deleteAccessibleInterface(QAccessible.uniqueId(interface))
        self._settle()
        if self._pressed:
            self._cancel_open()
        self._pressed = None
        self.pressed_key = None
        self._auto_bottom = False

    def sync_selection(self, key):
        # The current index is a keyboard cursor. The selected item reflects
        # the open conversation even when the user browses other rows.
        selection = self.selectionModel()
        active = self.model().find(key)
        if not active.isValid():
            selection.clearSelection()
        elif selection.selectedIndexes() != [active]:
            selection.select(active, QItemSelectionModel.ClearAndSelect)

    def _settle(self):
        self.fade.finish()
        self.selection.finish()
        self.fold.finish()

    def hideEvent(self, event):
        self._settle()
        self.pointer = QPoint(-1, -1)
        super().hideEvent(event)

    def animate_fold(self, row, previous_count):
        # The model has already settled. Only the visible rows displaced
        # below the toggle move a few pixels, within their own clip.
        if not self.isVisible() or not motion_enabled():
            return
        model = self.model()
        first = model.find(row.key)
        if not first.isValid():
            return
        self.shift = -5 if row.collapsed else 5
        keys = [row.key]
        if model.rowCount() != previous_count:
            top = self.indexAt(QPoint(1, 1)).row()
            for i in range(max(first.row() + 1, top), model.rowCount()):
                if self.visualRect(model.index(i)).top() >= self.viewport().height():
                    break
                keys.append(model.items[i].key)
        self.fold.play(*keys)

    def _scrolled(self):
        self._settle()
        self._auto_bottom = False
        self.sidebar.update_locator()

    def resizeEvent(self, event):
        self._settle()
        # A short initial window may only fit the last few project rows.
        # Give extra height to earlier rows until the user scrolls away.
        extra = event.size().height() - event.oldSize().height()
        restore = self._auto_bottom and extra > 0
        if extra < 0:
            self._auto_bottom = False
        bar = self.verticalScrollBar()
        previous = bar.value()
        super().resizeEvent(event)
        if restore:
            bar.setValue(previous - extra)
            self._auto_bottom = bar.value() > 0
        self.sidebar.update_locator()

    def reveal(self, index):
        self.scrollTo(index)
        rect = self.visualRect(index)
        height = self.viewport().height()
        if rect.bottom() + self.verticalScrollBar().value() < height:
            self.scrollToTop()
        else:
            row = self.model().items[index.row()]
            group = self.model().find(row.group or self.sidebar.s.pid)
            if group.isValid() and rect.bottom() - self.visualRect(group).top() < height:
                self.scrollTo(group)
        self._auto_bottom = self.visualRect(index).bottom() == height - 1

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        # Qt repaints when the hovered row changes, not between its actions.
        previous, self.pointer = self.pointer, event.position().toPoint()
        index = self.indexAt(self.pointer)
        old = self.indexAt(previous)
        if old.isValid() and old != index:
            self.fade.play(old.data(Qt.UserRole))
        if index.isValid():
            row = self.model().items[index.row()]
            for _, bounds in _Delegate.actions(row, self.visualRect(index), self.layoutDirection()):
                if bounds.contains(previous) != bounds.contains(self.pointer):
                    self.viewport().update(bounds)

    def leaveEvent(self, event):
        old = self.indexAt(self.pointer)
        self.pointer = QPoint(-1, -1)
        if old.isValid():
            self.fade.play(old.data(Qt.UserRole))
        super().leaveEvent(event)

    def focusInEvent(self, event):
        self.keyboard_focus = event.reason() != Qt.MouseFocusReason
        super().focusInEvent(event)

    def mousePressEvent(self, event):
        if self.keyboard_focus:
            self.keyboard_focus = False
            self.update(self.currentIndex())
        self._cancel_open()
        self._auto_bottom = False
        self.pointer = pos = event.position().toPoint()
        self._pressed = self._target(pos) if event.button() == Qt.LeftButton else None
        self.pressed_key = self.indexAt(pos).data(Qt.UserRole) if self._pressed else None
        self.update(self.indexAt(pos))
        if self._pressed and self._pressed[1] == "open" and not event.modifiers() and self.hasFocus():
            row = self.model().items[self.indexAt(pos).row()]
            if row.kind == "chat":
                # Observe input from press onward. Never re-arm on release after
                # a key, an IME update, focus loss, or a cancelled mouse gesture.
                s = self.sidebar.s
                self._compose_on_open = (s.api, s._binding, s.connection_epoch, s.navigation + 1,
                                         self.sidebar.chats[row.key]["project"], row.key)
        # Some platforms open the context menu on release, after a possible reorder.
        self._context = (self._target(pos, context=True) or ()) if event.button() == Qt.RightButton else None
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        # Qt replaces the second press with a double click. Keep the original
        # navigation, whether it has already completed or is still in flight.
        target = self._compose_on_open or self._last_open
        if target and event.button() == Qt.LeftButton and not event.modifiers() and self.hasFocus():
            hit = self._target(event.position().toPoint())
            if hit and hit[1] == "open" and hit[0] == ("chat", *target[-2:]):
                self._pressed = hit
                self._repeat_open = True
                self._compose_on_open = target
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def mouseReleaseEvent(self, event):
        pos = event.position().toPoint()
        super().mouseReleaseEvent(event)
        pressed, self._pressed = self._pressed, None
        if self.pressed_key:
            self.update(self.model().find(self.pressed_key))
            self.pressed_key = None
        repeat, self._repeat_open = self._repeat_open, False
        if event.button() == Qt.LeftButton and pressed and self._target(pos) == pressed:
            row = self.model().items[self.indexAt(pos).row()]
            if event.modifiers():
                self._cancel_open()
            if repeat:
                self.finish_open()
            else:
                self.sidebar.activate(row, pressed[1], self.viewport().mapToGlobal(pos))
        elif pressed:
            self._cancel_open()

    def cancel_input_focus(self):
        if self._compose_on_open:
            self._pressed = None
        self._compose_on_open = None
        self._last_open = None
        self._repeat_open = False
        self._modified_click = False

    def _cancel_open(self):
        self.cancel_input_focus()
        self._early_input = False
        self._keyboard_navigation = None

    def _mark_early_input(self):
        if not self._early_input:
            self.sidebar.w.notify(tr("对话正在打开，刚才的输入未保存"))
        elif not self._compose_on_open:
            self.sidebar.w.notify(tr("点击输入框重输，或按方向键浏览"))
        self._early_input = True

    def inputMethodEvent(self, event):
        # Some IMEs deliver text without a preceding key press.
        if self._compose_on_open and (event.preeditString() or event.commitString()):
            self._mark_early_input()
        super().inputMethodEvent(event)

    def focusOutEvent(self, event):
        self._cancel_open()
        super().focusOutEvent(event)

    def finish_open(self):
        target = self._compose_on_open
        if not target or self._pressed:
            return
        s = self.sidebar.s
        current = s.api, s._binding, s.connection_epoch, s.navigation
        if target[:4] == current and s.loading:
            return
        self._compose_on_open = None
        if (target != current + (s.pid, s.cid) or s.opened_chat_navigation != s.navigation
                or not s.online or s._closed or s.authorization_lost or s.switching_editor
                or not self.hasFocus() or QApplication.activePopupWidget() or QApplication.activeModalWidget()):
            return
        if self._early_input:
            self.sidebar.w.notify(tr("对话已打开，请点击输入框重新输入"))
            return
        if self._modified_click:
            return
        composer = self.sidebar.w.compose
        if (composer._key == (s.pid, s.cid) and composer.input.isVisible()
                and composer.input.isEnabled() and not composer.input.isReadOnly()):
            composer.focus_input()
            self._last_open = target

    def contextMenuEvent(self, event):
        pressed, self._context = self._context, None
        if event.reason() == event.Reason.Keyboard:
            self.menu_for_current()
        else:
            if pressed is not None and pressed != self._target(event.pos(), context=True):
                return
            index = self.indexAt(event.pos())
            if index.isValid():
                self.sidebar.activate(self.model().items[index.row()], "menu", event.globalPos())

    def menu_for_current(self):
        index = self.currentIndex()
        if index.isValid():
            pos = self.viewport().mapToGlobal(self.visualRect(index).center())
            self.sidebar.activate(self.model().items[index.row()], "menu", pos)

    def keyPressEvent(self, event):
        if not self.keyboard_focus:
            self.keyboard_focus = True
            self.update(self.currentIndex())
        self._auto_bottom = False
        index = self.currentIndex()
        key = event.key()
        if self._compose_on_open or self._early_input:
            # Never turn a partial sentence into a list search or send its
            # tail after the reply arrives. Explicit navigation releases this guard.
            plain = not event.modifiers() & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)
            edit = key in (Qt.Key_Space, Qt.Key_Enter, Qt.Key_Return, Qt.Key_Backspace, Qt.Key_Delete)
            if plain and (edit or (event.text() and event.text().isprintable())):
                self._mark_early_input()
                event.accept()
                return
            if key in (Qt.Key_Shift, Qt.Key_Control, Qt.Key_Alt, Qt.Key_Meta, Qt.Key_AltGr):
                # Releasing a modifier before mouse-up does not undo the gesture.
                # Still observe text in case this is the start of a shifted word.
                self._modified_click = True
            else:
                self._cancel_open()
        if index.isValid() and key == Qt.Key_F10 and event.modifiers() == Qt.ShiftModifier:
            self.menu_for_current()
            return
        if index.isValid() and not event.modifiers():
            row = self.model().items[index.row()]
            if key in (Qt.Key_Space, Qt.Key_Enter, Qt.Key_Return):
                if not event.isAutoRepeat():
                    self.sidebar.activate(row)
                return
            if key in (Qt.Key_Left, Qt.Key_Right):
                forward = key == (Qt.Key_Left if self.isRightToLeft() else Qt.Key_Right)
                if self.sidebar.s.loading:
                    s = self.sidebar.s
                    self._keyboard_navigation = s.connection_epoch, s.navigation
                if row.kind in _GROUPS or row.kind == "more":
                    if row.collapsed == forward:
                        self.sidebar.activate(row)
                    elif forward and index.row() + 1 < self.model().rowCount():
                        child = self.model().items[index.row() + 1]
                        if child.kind == "chat" and child.group == (row.group or row.key):
                            self.setCurrentIndex(self.model().index(index.row() + 1))
                elif not forward and row.group:
                    self.setCurrentIndex(self.model().find(row.group))
                return
            if key == Qt.Key_F2 and row.kind == "chat":
                self.sidebar.rename(self.sidebar.chats[row.key])
                return
        s = self.sidebar.s
        if s.loading and key in (Qt.Key_Up, Qt.Key_Down, Qt.Key_Home, Qt.Key_End, Qt.Key_PageUp, Qt.Key_PageDown):
            self._keyboard_navigation = s.connection_epoch, s.navigation
        super().keyPressEvent(event)

    def browsing(self):
        s = self.sidebar.s
        return self._keyboard_navigation and self.hasFocus() and self._keyboard_navigation == (
            s.connection_epoch, s.navigation)


class _Rename(QInputDialog):
    removed = False

    def project_removed(self):
        # Keep the user's text available to copy until they dismiss the dialog.
        self.removed = True
        self.setLabelText(tr("对话已归档或已移除"))
        self.findChild(QLineEdit).setReadOnly(True)
        buttons = self.findChild(QDialogButtonBox)
        if buttons and buttons.button(QDialogButtonBox.Ok):
            buttons.button(QDialogButtonBox.Ok).setEnabled(False)

    def show_current(self, title):
        # An unbroken file name or identifier must remain fully visible.
        label = self.findChild(QLabel)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setMinimumWidth(330)
        metrics = label.fontMetrics()
        lines = [""]
        for char in title:
            if metrics.horizontalAdvance(lines[-1] + char) > 316:
                lines.append("")
            lines[-1] += char
        self._current = tr("服务器上的名称\n") + "\n".join(lines) + "\n\n"
        self.setLabelText(self._current + tr("请核对上次保留的输入。"))

    def done(self, result):
        if result == QDialog.DialogCode.Accepted:
            if self.removed:
                return
            text = self.textValue().strip()
            if not text or len(text) > 96 or "\x00" in text:
                self.setLabelText(getattr(self, "_current", "") + tr("请输入 1 到 96 个有效字符"))
                field = self.findChild(QLineEdit)
                field.setFocus()
                field.selectAll()
                return
        super().done(result)


def _weekly_quota(s):
    if not s.online or getattr(s, "authorization_lost", False):
        return None, tr("重新连接后更新")
    if getattr(s, "profile_unavailable", False):
        return None, tr("暂时无法读取账号")
    account = getattr(s, "profile", {}).get("account") or {}
    if account.get("loggedIn") is not True:
        return None, tr("登录后可查看周额度") if account.get("loggedIn") is False else tr("正在读取账号…")
    # Short windows can be primary. Only a seven-day window describes weekly limits.
    for item in getattr(s, "quota_windows", ()):
        if item.get("windowDurationMins") != 7 * 24 * 60:
            continue
        reset = item.get("resetsAt")
        note = tr("下次重置时间未知")
        if reset is not None:
            if reset <= time.time():
                continue
            try:
                local = datetime.fromtimestamp(reset)
                note = tr("下次重置 {}月{}日 {}", local.month, local.day, f'{local:%H:%M}')
            except (OSError, OverflowError, ValueError):
                pass
        return 100 - item["usedPercent"], note
    if getattr(s, "quota_loading", False):
        return None, tr("正在读取周额度…")
    return None, tr(getattr(s, "quota_error", "")) or tr("暂未提供周额度")


class _Caption(QLabel):
    """Let neighbouring controls keep their width, retaining the full text for Qt."""

    def __init__(self, text=""):
        super().__init__(text)
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def paintEvent(self, event):
        area = self.contentsRect()
        text = self.fontMetrics().elidedText(self.text(), Qt.ElideRight, area.width())
        with QPainter(self) as painter:
            painter.setPen(self.palette().color(self.foregroundRole()))
            align = Qt.AlignRight if self.isRightToLeft() else Qt.AlignLeft
            painter.drawText(area, Qt.AlignAbsolute | align | Qt.AlignVCenter, text)


class _NavButton(QPushButton):
    """Keep each footer action reachable even with long translated captions."""

    def minimumSizeHint(self):
        return QSize(40, _ROW_HEIGHT)

    def paintEvent(self, event):
        option = QStyleOptionButton()
        self.initStyleOption(option)
        # Elide only the painted caption. Language changes and assistive
        # technology still see the entire original button text.
        shortage = self.sizeHint().width() - self.width()
        if shortage > 0:
            room = self.fontMetrics().horizontalAdvance(option.text) - shortage
            option.text = self.fontMetrics().elidedText(option.text, Qt.ElideRight, max(0, room))
        with QStylePainter(self) as painter:
            painter.drawControl(QStyle.CE_PushButton, option)


class _WeeklyQuota(QToolButton):
    def __init__(self, w):
        super().__init__()
        self.s = w.s
        self.remaining = None
        self.setObjectName("weeklyQuota")
        self.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFixedHeight(62)
        self.clicked.connect(lambda: w.run("limits"))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(4)
        header = QHBoxLayout()
        title = labeled(_Caption, "周额度剩余")
        self.percent = QLabel()
        for label in (title, self.percent):
            label.setStyleSheet("font-size: 13px;")
            header.addWidget(label, 1 if label is title else 0)
        self.percent.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        layout.addLayout(header)
        self.bar = QProgressBar()
        bind(self.bar, "accessibleName", "周额度剩余")
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(4)
        self.bar.setStyleSheet(
            "QProgressBar { border: none; border-radius: 2px; background: palette(mid); }"
            "QProgressBar::chunk { border-radius: 2px; background: palette(text); }")
        layout.addWidget(self.bar)
        self.reset = _Caption()
        self.reset.setProperty("muted", True)
        self.reset.setStyleSheet("font-size: 12px;")
        layout.addWidget(self.reset)
        for child in (title, self.percent, self.bar, self.reset):
            child.setAttribute(Qt.WA_TransparentForMouseEvents)
        changed = getattr(self.s, "quotaChanged", None)
        if changed is not None:
            changed.connect(self.refresh)

    def refresh(self):
        remaining, note = _weekly_quota(self.s)
        if note == self.reset.text() and remaining == self.remaining:
            return
        self.remaining = remaining
        self.percent.setText("—" if remaining is None else f"{remaining}%")
        self.reset.setText(note)
        if remaining is None:
            self.bar.reset()
        else:
            self.bar.setValue(remaining)
        name = tr("周额度剩余 {} · {}", self.percent.text(), note)
        self.setAccessibleName(name)
        self.setToolTip(name + tr("\n查看账号额度"))


class Sidebar(QWidget):
    def __init__(self, w):
        super().__init__(w)
        self.w, self.s = w, w.s
        self.setObjectName("sidebar")
        self.setAttribute(Qt.WA_StyledBackground)
        self.setMinimumWidth(202)
        self.setMaximumWidth(410)
        self.chats, self.projects = {}, {}
        self.project_labels = ProjectLabels()
        self._ordered = []
        self._current = ""
        self._opened = None
        self._expanded = set()
        self._reveal_pending = False
        self._marking = set()
        self._renaming = None
        self._name_drafts = {}
        self._cancel_notice = None
        self._checking_names = set()
        self._chat_rows = None
        self._watching_drafts = False
        self._draft_badges = {}
        self._settings = QSettings()
        self._folded = set(self._settings.value("sidebar/folded", "", type=str).split(",")) - {""}
        if hasattr(self.s, "projects_removed"):
            self.s.projects_removed.connect(self._projects_removed)
        self._tips = {}
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 0, 8, 8)
        root.setSpacing(0)
        brand = QHBoxLayout()
        brand.setContentsMargins(8, 7, 9, 7)
        brand.setSpacing(4)
        self.wordmark = QLabel("Jarvis")
        brand.addWidget(self.wordmark)
        self.notice_slot = QWidget()
        brand.addWidget(self.notice_slot, 1)

        def action(layout, name, glyph, label, callback):
            button = tool(glyph, label, callback)
            button.setIcon(icon(glyph, 16, "muted"))
            button.setIconSize(QSize(16, 16))
            self._tips[name] = button
            layout.addWidget(button)
            return button

        action(brand, "sidebar", "panel", tr("收起侧栏"), w.toggle_sidebar).setFocusPolicy(Qt.TabFocus)
        root.addLayout(brand)
        root.addSpacing(9)

        def nav(name, glyph, title):
            button = _NavButton()
            button.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
            bind(button, "text", " " + title)
            bind(button, "accessibleName", title)
            button.setProperty("nav", True)
            button.setObjectName("nav" + name.capitalize())
            # Use the full hit area when stacking rows, including on macOS.
            button.setAttribute(Qt.WA_LayoutUsesWidgetRect)
            button.setFixedHeight(_ROW_HEIGHT)
            button.setCursor(Qt.PointingHandCursor)
            button.setIcon(icon(glyph, 16, "sideText"))
            button.setIconSize(QSize(16, 16))
            button.clicked.connect(lambda: w.run(name))
            self._tips[name] = button
            return button

        def trailing(button):
            label = QLabel(button)
            label.setProperty("muted", True)
            label.setAttribute(Qt.WA_TransparentForMouseEvents)
            label.setStyleSheet("font-size: 12px; background: transparent;")
            line = QHBoxLayout(button)
            line.setContentsMargins(10, 0, 10, 0)
            line.addStretch()
            line.addWidget(label)
            label.hide()
            return label

        new = nav("new", "write", "新对话")
        root.addWidget(new)
        self.new_hint = trailing(new)
        root.addWidget(nav("resources", "devices", "设备资源"))
        root.addWidget(nav("taskCenter", "tasks", "任务中心"))
        root.addWidget(nav("workflows", "branch", "工作流"))
        root.addWidget(nav("extensions", "auto", "扩展"))
        new.installEventFilter(self)
        NewChatGuard(new, lambda: self.s.new_chat_project)
        if hasattr(w, "new_chat"):
            NewChatGuard(w.new_chat, lambda: self.s.new_chat_project)
        if hasattr(w, "title"):
            NewChatGuard(w.title, lambda: (self.location(), stop_task.target(self.s, self.s.chat())))

        projects = QHBoxLayout()
        projects.setContentsMargins(8, 16, 9, 3)
        projects.setSpacing(4)
        self.heading = labeled(_Caption, "项目")
        projects.addWidget(self.heading, 1)
        self.locate = tool("up", tr("定位当前对话"), self._reveal_current)
        self.locate.setObjectName("locateCurrent")
        self.locate.setFocusPolicy(Qt.TabFocus)
        self.locate.hide()
        NewChatGuard(self.locate, self.location)
        self._locator_direction = "up"
        projects.addWidget(self.locate)
        action(projects, "project", "folderPlus", tr("新建项目"), lambda: w.run("project"))
        root.addLayout(projects)
        self.tree = _Tree(self)
        root.addWidget(self.tree, 1)
        self.weekly_quota = _WeeklyQuota(w)
        root.addWidget(self.weekly_quota)
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 6, 0, 0)
        footer.setSpacing(4)
        footer.addWidget(nav("settings", "gear", "设置"))
        footer.addStretch()
        footer.addWidget(nav("archive", "archive", "已归档"))
        root.addLayout(footer)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.tree.viewport().update)
        self._timer.start(60000)
        self.refresh_theme()
        self.refresh_shortcuts()
        self.refresh()

    def eventFilter(self, button, event):
        if button is self._tips["new"] and event.type() in (
                QEvent.Enter, QEvent.Leave, QEvent.FocusIn, QEvent.FocusOut, QEvent.Resize):
            self._show_shortcut()
        return super().eventFilter(button, event)

    def _show_shortcut(self):
        button = self._tips["new"]
        room = button.width() - button.fontMetrics().horizontalAdvance(button.text()) - 48
        self.new_hint.setVisible((button.underMouse() or button.hasFocus())
                                 and self.new_hint.sizeHint().width() <= room)

    def _shortcut(self, name):
        keys = getattr(self.w, "keys", None)
        return keys.display(name) if keys else ""

    def refresh_shortcuts(self):
        for name, button in self._tips.items():
            key = self._shortcut(name)
            button.setToolTip(button.accessibleName() + ("   " + key if key else ""))
            if name == "new":
                self.new_hint.setText(key)
                self._show_shortcut()

    def refresh_theme(self):
        self.wordmark.setStyleSheet("font-size: 19px; font-weight: 700; color: " + color("sideText"))
        self.heading.setStyleSheet("font-size: 13px; color: " + color("subtle"))
        self.tree.viewport().update()

    def order(self):
        return self._ordered

    def location(self):
        return self.s.pid, self.s.cid, getattr(self.s, "navigation", 0)

    def _hide_locator(self):
        self.locate.setDown(False)
        if self.locate.hasFocus():
            self.tree.setFocus()
        self.locate.hide()

    def update_locator(self):
        tree = self.tree
        target = tree.model().find(self.s.cid or self.s.pid)
        if not target.isValid():
            self._hide_locator()
            return
        rect = tree.visualRect(target)
        row = tree.model().items[target.row()]
        # A clipped edge or the second line of a pinned chat may remain
        # visible even when the title has already scrolled out of view.
        center = rect.center().y()
        if row.subtitle:
            center -= 8
        if rect.isEmpty() or 0 <= center < tree.viewport().height():
            self._hide_locator()
            return
        direction = "up" if center < 0 else "sendDown"
        if self._locator_direction != direction:
            self._locator_direction = direction
            self.locate.setIcon(icon(direction))
        name = tr("定位当前对话") if row.kind != "project" else tr("定位当前项目")
        self.locate.setAccessibleName(name)
        self.locate.setToolTip(name)
        self.locate.show()

    def select_relative(self, step):
        if self._ordered:
            keys = [c["id"] for c in self._ordered]
            origin = keys.index(self.s.cid) if self.s.cid in keys else (-1 if step > 0 else 0)
            self.open_chat(self._ordered[(origin + step) % len(keys)])

    def _saved_keys(self):
        local = getattr(self.w, "local_drafts", None)
        return local.saved_keys() if local else frozenset()

    def _projects_removed(self, projects, chats):
        # A partial state or a remote archive can also hide a row. Only the
        # session's confirmed deletion retires a failed rename and fold state.
        if self._renaming and self._renaming.cid in chats:
            self._renaming.project_removed()
        for cid in chats:
            self._name_drafts.pop(cid, None)
        self._checking_names.difference_update(chats)
        if not self._folded.isdisjoint(projects):
            self._folded.difference_update(projects)
            saved = self._settings.value("sidebar/folded", "", type=str).split(",")
            self._settings.setValue("sidebar/folded", ",".join(key for key in saved if key not in projects))

    def _badges(self, positions=None):
        # Only the original chat or its project's new-chat action shows the
        # local input marker. Pending receipts take precedence over edits.
        compose = getattr(self.w, "compose", None)
        if not hasattr(compose, "drafts_changed"):
            return {}
        if not self._watching_drafts:
            compose.drafts_changed.connect(self._drafts_changed)
            self._watching_drafts = True
        pending = compose.pending_draft_keys()
        badges = {}
        for pid, cid in self._saved_keys() | compose.local_draft_keys() | pending:
            if pid not in self.projects or (cid and self.chats.get(cid, {}).get("project") != pid):
                continue
            if positions is None or (cid or pid) in positions:
                check = (pid, cid) in pending
                badges[cid or pid] = dict(unsent=not check, pending=check)
        return badges

    def _drafts_changed(self):
        # Text edits must never reset the model, disturb the keyboard target
        # or move the scroll bar. Only update the affected status indicators.
        model = self.tree.model()
        old = self._draft_badges
        self._draft_badges = self._badges(model.positions)
        for key in old.keys() | self._draft_badges.keys():
            if old.get(key) != self._draft_badges.get(key):
                i = model.positions[key]
                badge = self._draft_badges.get(key, dict(unsent=False, pending=False))
                model.items[i] = replace(model.items[i], **badge)
                model.dataChanged.emit(model.index(i), model.index(i))

    def refresh(self):
        s = self.s
        self.weekly_quota.refresh()
        self.projects = {p["id"]: p for p in s.data.get("projects", [])}
        unscoped = next((pid for pid, p in self.projects.items() if p.get("unscoped")), None)
        names = {pid: project_name(p, s) for pid, p in self.projects.items() if pid != unscoped}
        self.project_labels.update({"name": name} for name in names.values())
        rows = s.data.get("chats", [])
        if rows is not self._chat_rows:
            # Only a fresh state response replaces the chat list. A presence
            # update or local theme change cannot confirm a lost rename.
            self._chat_rows = rows
            self._checking_names.clear()
            if self._name_drafts:
                for chat in rows:
                    if self._name_drafts.get(chat["id"]) == chat["title"]:
                        self._name_drafts.pop(chat["id"], None)
        self.chats = {c["id"]: c for c in rows if not c.get("archived")}
        groups = defaultdict(list)
        for c in self.chats.values():
            chat = project_chat(s, c)
            # The server tracks the active phone thread even after a desktop
            # reply. Older threads stay searchable in their original project.
            key = chat["project"]
            if chat.get("pinned"):
                key = "pins"
            elif chat.get("channelCurrent") is True and channel_name(chat):
                key = "phones"
            groups[key].append(chat)
        groups["phones"].sort(key=lambda chat: chat["channel"])
        self._ordered = []
        rows = []
        self._expanded.intersection_update(self.projects)
        badges = self._badges()
        keys = [key for key in ("pins", "phones") if groups[key]]
        keys.extend(pid for pid in self.projects if pid != unscoped)
        if unscoped and (groups[unscoped] or s.pid == unscoped or unscoped in badges):
            keys.append(unscoped)
        for key in keys:
            project = self.projects.get(key)
            group = groups[key]
            self._ordered.extend(self.chats[c["id"]] for c in group)
            folded = key in self._folded
            view = group_view(group, s.cid, folded=folded, expanded=key in self._expanded, pins=not project)
            count = view.hidden_attention if folded else 0
            working = view.hidden_busy if folded else 0
            suffix = (str(count) if count else tr("运行中") if working else
                      view.hidden_status if folded else "")
            if key == unscoped:
                kind, title = "chats", tr("对话")
            elif key == "phones":
                kind, title = "phones", tr("手机对话")
            elif project:
                kind, title = "project", names[key]
            else:
                kind, title = "pins", tr("置顶")
            rows.append(_Row(kind, key, title, status=suffix,
                             active=bool(project and not s.cid and key == s.pid),
                             pinned=bool(kind == "project" and project.get("pinned")), collapsed=folded,
                             attention=count, working=working))
            start = len(rows)
            for chat in view.visible:
                active = chat["id"] == s.cid
                status = chat_status(chat)
                glyph = status.icon if status.short else "branch" if chat.get("parent") else ""
                steer = tr("引导 {}", status.steering) if status.steering else tr("引导中") if status.steer else ""
                subtitle = ""
                if kind == "pins":
                    source = self.projects.get(chat["project"], {})
                    if chat.get("channelCurrent") is True and channel_name(chat):
                        subtitle = tr("手机对话")
                    else:
                        subtitle = tr("无项目") if source.get("unscoped") else names.get(chat["project"], "")
                rows.append(_Row("chat", chat["id"], chat_title(chat), subtitle, status.short, glyph,
                                 chat.get("updated"), bool((chat.get("activity") or {}).get("unread")),
                                 active=active, queued=status.queued, queue_paused=status.paused,
                                 queue_review=status.review, steer=steer, detail=status.long, group=key))
            if view.toggle_at is not None:
                title = tr("再显示 {} 条", view.hidden_count) if view.hidden_count else tr("收起较早对话")
                rows.insert(start + view.toggle_at, _Row(
                    "more", "more:" + key, title, collapsed=bool(view.hidden_count),
                    attention=view.hidden_attention, working=view.hidden_busy, detail=view.hidden_status,
                    first_hidden=view.first_hidden,
                    group=key))
        tree = self.tree
        model = tree.model()
        tree.finish_open()
        positions = {row.key: i for i, row in enumerate(rows)}
        self._draft_badges = {key: badge for key, badge in badges.items() if key in positions}
        for key, badge in self._draft_badges.items():
            i = positions[key]
            rows[i] = replace(rows[i], **badge)
        selected = s.cid or s.pid
        # A search result can reopen the current chat without changing its ID.
        opened = getattr(s, "opened_chat_navigation", 0)
        reopened = self._opened != opened
        self._opened = opened
        if model.items == rows and self._current == selected and not reopened:
            tree.sync_selection(selected)
            return
        current = tree.currentIndex().data(Qt.UserRole)
        focused = tree.hasFocus() and tree.viewport().rect().intersects(tree.visualRect(tree.currentIndex()))
        top = tree.indexAt(QPoint(1, 1))
        anchor = top.data(Qt.UserRole)
        offset = tree.visualRect(top).top() if top.isValid() else 0
        scroll = tree.verticalScrollBar().value()
        navigated = reopened or self._current != selected or not model.find(selected).isValid()
        # A late open may change the active conversation, but not a keyboard
        # selection made after the navigation started.
        if navigated and current in positions and tree.browsing():
            navigated = False
        model.replace(rows, positions)
        tree.sync_selection(selected)
        # Keep a stable visible anchor when a live update promotes another row.
        focus = selected if navigated or current not in positions else current
        if self._current and self._current != selected:
            tree.selection.play(self._current, selected)
        self._current = selected
        target = model.find(focus)
        if navigated and not tree.isVisible():
            self._reveal_pending = target.isValid()
            return
        reveal = navigated and target.isValid() and not tree.viewport().rect().contains(tree.visualRect(target))
        if target.isValid() and tree.currentIndex() != target:
            tree.setCurrentIndex(target)
        if reveal:
            tree.reveal(target)
        elif navigated and target.isValid():
            tree.scrollTo(target)
        elif model.find(anchor).isValid():
            location = tree.visualRect(model.find(anchor)).top()
            tree.verticalScrollBar().setValue(tree.verticalScrollBar().value() + location - offset)
        else:
            tree.verticalScrollBar().setValue(scroll)
        # Keep a moved keyboard target reachable unless the user scrolled away.
        if focused and target.isValid() and not tree.viewport().rect().intersects(tree.visualRect(target)):
            tree.scrollTo(target)
        self.update_locator()

    def showEvent(self, event):
        super().showEvent(event)
        if self._reveal_pending:
            QTimer.singleShot(0, self, self._reveal_current)
        else:
            self.update_locator()

    def _reveal_current(self):
        if not self.isVisible():
            return
        self._reveal_pending = False
        item = self.tree.model().find(self.s.cid or self.s.pid)
        if item.isValid():
            self.tree.setCurrentIndex(item)
            self.tree.reveal(item)
        self.update_locator()

    def open_chat(self, chat):
        if self.s.cid == chat["id"]:
            self.w.conversation.opened()
        self.s.select(chat["id"], chat["project"])

    def activate(self, row, action="open", pos=None):
        if row.kind == "more":
            if action == "open":
                self._toggle_older(row)
        elif row.kind == "chat":
            chat = self.chats.get(row.key)
            if chat:
                if action == "menu":
                    self.show_chat_menu(chat, pos)
                else:
                    self.open_chat(chat)
        elif action == "new":
            self.w.run("new", row.key)
        elif action == "menu":
            project = self.projects.get(row.key)
            if project and not project.get("unscoped"):
                self._project_menu(project, pos)
        else:
            count = self.tree.model().rowCount()
            self._expanded.discard(row.key)
            self._folded.symmetric_difference_update({row.key})
            self._settings.setValue("sidebar/folded", ",".join(sorted(self._folded)))
            self.refresh()
            self.tree.animate_fold(row, count)

    def _toggle_older(self, row):
        tree = self.tree
        model = tree.model()
        index = model.find(row.key)
        if not index.isValid() or model.items[index.row()] != row:
            return
        count = model.rowCount()
        self._expanded.symmetric_difference_update({row.key.partition(":")[2]})
        self.refresh()
        # Keep the toggle reachable for undoing this local expansion. The
        # first newly revealed item may follow an already visible active chat.
        tree.setCurrentIndex(model.find(row.key))
        target = model.find(row.first_hidden if row.collapsed else row.key)
        if target.isValid():
            tree.scrollTo(target)
        self.update_locator()
        tree.animate_fold(row, count)

    def _mark(self, body):
        key = body["chat"]
        self._marking.add(key)

        def done(reply):
            self._marking.discard(key)
            if not reply.get("ok"):
                self.w.notify(tr("对话状态已改变，请查看最新内容"))
            self.s.refresh()

        def failed(message):
            self._marking.discard(key)
            if getattr(message, "sent", False) and not getattr(message, "status", 0):
                self.w.notify(tr("未能确认操作结果，请先核对最新状态"))
            else:
                self.w.notify(str(message))
            self.s.refresh()

        self.s.api.post("read", body, done, failed)

    def _keep_name(self, cid, title, message):
        # A rename dialog or failed write can outlive its project.
        if (not any(c["id"] == cid for c in self.s.data["chats"])
                and project_ids(self.s.data) is not None):
            self._checking_names.discard(cid)
            return self.w.notify(tr("对话已归档或已移除"))
        self._name_drafts[cid] = title
        return self.w.notify(tr("{} 已保留本次输入，重新打开“重命名”可核对。", message))

    def _cancel_pin(self, key, pinned, *, project=False):
        token = self.w.notify(tr("连接或对话已变化，未更改置顶状态，请重新选择"))
        if token is not None:
            self._cancel_notice = (project, key, "pinned", pinned), token

    def _change(self, record, field, value, *, project=False):
        key = record["id"]
        operation = project, key, field, value if field == "pinned" else None
        notice = self._cancel_notice

        def done(reply):
            # Only this retry's cancellation can be retired by its receipt.
            if notice and self._cancel_notice is notice and notice[0] == operation:
                self._cancel_notice = None
                self.w.dismiss_notice(notice[1])
            if field == "title":
                self._name_drafts.pop(key, None)
            elif field == "archived" and key != self.s.cid and reply.get("version"):
                # Undo exactly this archival. A newer archive must not be undone
                # by clicking an older notification, even for the same chat.
                after = dict(record, archived=True, versions={"archived": reply["version"]})
                self.w.show_action(("已归档“{}”", record['title']), "撤销",
                                   lambda: self.w.restore_archived(after))
            self.s.refresh()

        def failed(message):
            if field == "title":
                self._checking_names.add(key)
                self._keep_name(key, value, message)
            else:
                self.w.notify(str(message))
            self.s.refresh()

        self.w.submit_change(record, field, value, done, failed, project=project)

    def _unavailable(self):
        if (not self.s.online or getattr(self.s, "authorization_lost", False)
                or getattr(self.w, "_locked", False)):
            return tr("请等待服务器重新连接")
        if getattr(self.s, "loading", False):
            return tr("正在切换对话，请稍后再试")
        return ""

    def _action_context(self):
        # A reconnect or an A-B-A navigation can restore the very same row.
        s = self.s
        return self.location(), s.api, getattr(s, "_binding", None), getattr(s, "connection_epoch", 0)

    def _project_menu(self, project, pos):
        context = self._action_context()
        project = dict(project)
        pid, pin = project["id"], not project.get("pinned")
        menu = QMenu(self)
        new = menu.addAction(icon("write"), tr("新对话"))
        toggle = menu.addAction(icon("pin"), tr("置顶项目") if pin else tr("取消置顶项目"))
        toggle.setEnabled(not self._unavailable() and not self.w.changes.busy(pid))
        menu.addSeparator()
        remove = menu.addAction(icon("trash", 16, "error"), tr("删除项目…"))
        remove.setObjectName("deleteProject")
        remove.setEnabled(toggle.isEnabled() and getattr(self.w, "_project_request", None) is None)

        def selected(item):
            current = self.projects.get(pid)
            if not current or (item == toggle and (
                    bool(current.get("pinned")) == pin
                    or changes.version(current, "pinned", project=True) != changes.version(project, "pinned", project=True))):
                self.w.notify(tr("项目已变化，请重新核对"))
            elif item == new:
                self.w.run("new", pid)
            elif item == remove:
                if context != self._action_context():
                    self.w.notify(tr("对话或连接已变化，请重新选择项目"))
                else:
                    delete_project(self.w, project)
            elif item == toggle:
                reason = self._unavailable()
                if reason:
                    self.w.notify(reason)
                elif context != self._action_context():
                    self._cancel_pin(pid, pin, project=True)
                else:
                    self._change(project, "pinned", pin, project=True)

        menu.triggered.connect(selected)
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(pos)

    def _reason(self, action, chat):
        connection = self._unavailable()
        if connection:
            return connection
        if not chat:
            return tr("请先打开一个已有的对话")
        cid = chat["id"]
        current = self.chats.get(cid)
        if not current or current.get("archived") or current["project"] != chat["project"]:
            return tr("对话已归档或已移除")
        if cid in self._marking or self.w.changes.busy(cid):
            return tr("正在确认上一次操作")
        # A menu or rename editor can remain open across a remote update.
        if action == "rename":
            if cid in self._checking_names:
                return tr("正在核对对话名称，请稍后重试")
            if current["title"] != chat["title"] or changes.version(current, "title") != changes.version(chat, "title"):
                return tr("对话名称已变化，请核对后重试")
        if action == "pin" and (bool(current.get("pinned")) != bool(chat.get("pinned"))
                                or changes.version(current, "pinned") != changes.version(chat, "pinned")):
            return tr("对话置顶状态已变化，请核对后重试")
        if action == "archive_chat":
            if (current.get("latestTurn") != chat.get("latestTurn") or current["title"] != chat["title"]
                    or changes.version(current, "archived") != changes.version(chat, "archived")):
                return tr("对话已更新，请核对后再归档")
            if _busy(current) or current.get("waiting"):
                return tr("请等任务结束后再归档")
            if current.get("queued") or current.get("paused"):
                return tr("请先处理待发消息，再归档对话")
            if cid in getattr(self.w, "_branch_tasks", {}):
                return tr("请先核对分支创建结果")
            editor = getattr(self.w, "compose", None)
            key = chat["project"], cid
            if key in self._saved_keys() or (editor and not editor.can_archive(*key)):
                return tr("请先处理这段对话中未发送的内容或核对发送结果，再归档")
        if action in ("unread", "read"):
            activity = current.get("activity") or {}
            if (activity.get("stamp") != (chat.get("activity") or {}).get("stamp")
                    or current.get("latestTurn") != chat.get("latestTurn")):
                return tr("对话已更新，请重新核对未读状态")
            if action == "unread":
                if not current.get("latestTurn") or _busy(current):
                    return tr("有已完成的回复后才能标为未读")
                if activity.get("manual") and activity.get("unread"):
                    return tr("对话已标为未读")
            elif not activity.get("turn") or not activity.get("unread"):
                return tr("对话已读")
        return ""

    def show_chat_menu(self, chat, pos):
        if not chat:
            return
        origin = self.s.pid, self.s.cid
        context = self._action_context()
        snapshot = deepcopy(chat)
        menu = QMenu(self)

        def choose(action):
            if origin != (self.s.pid, self.s.cid):
                self.w.notify(tr("对话已切换，请重新选择操作"))
                return
            if action == "pin" and context != self._action_context():
                self._cancel_pin(snapshot["id"], not snapshot.get("pinned"))
                return
            self.chat_action(action, snapshot)

        def add(action, glyph, text):
            hint = self._shortcut(action) if action != "read" and chat["id"] == self.s.cid else ""
            item = menu.addAction(icon(glyph), text + ("\t" + hint if hint else ""))
            item.setEnabled(not self._reason(action, snapshot))
            item.triggered.connect(lambda: choose(action))

        add("rename", "write", tr("重命名"))
        add("pin", "pin", tr("取消置顶") if chat.get("pinned") else tr("置顶"))
        if (snapshot.get("activity") or {}).get("unread"):
            add("read", "read", tr("标为已读"))
        else:
            add("unread", "unread", tr("标为未读"))
        menu.addSeparator()
        task = stop_task.target(self.s, snapshot)
        if task and not self._unavailable():
            stop = menu.addAction(icon("stop"), tr("停止任务…"))
            stop.triggered.connect(lambda: stop_task.confirm(
                self.w, self.s, task, self.w.notify,
                valid=lambda: not self._unavailable() and not self.w._closed))
        add("archive_chat", "archive", tr("归档"))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(pos)

    def chat_action(self, action, chat=None):
        """Shortcuts act on the current chat. A menu acts on its captured row."""
        if chat is None:
            chat = self.chats.get(self.s.cid)
        reason = self._reason(action, chat)
        if reason:
            self.w.notify(reason)
            return
        chat = deepcopy(chat)
        cid = chat["id"]
        if action == "rename":
            self._rename(chat)
        elif action == "pin":
            self._change(chat, "pinned", not chat.get("pinned"))
        elif action in ("read", "unread"):
            activity = chat.get("activity") or {}
            unread = action == "unread"
            turn = chat.get("latestTurn") if unread else activity.get("turn")
            self._mark({"chat": cid, "turn": turn, "stamp": activity.get("stamp", ""), "unread": unread})
        elif action == "archive_chat":
            self._change(chat, "archived", True)

    def rename(self, chat):
        self.chat_action("rename", chat)

    def _rename(self, chat):
        if self._renaming is not None:
            self._renaming.raise_()
            self._renaming.activateWindow()
            return
        origin = self._action_context()
        dialog = self._renaming = _Rename(self)
        bind(dialog, 'windowTitle', "重命名对话")
        dialog.setLabelText(tr("对话名称"))
        cid = dialog.cid = chat["id"]
        saved = self._name_drafts.get(cid)
        if saved:
            dialog.show_current(chat["title"])
        dialog.setTextValue(saved or chat["title"])
        protect_ime(dialog.findChild(QLineEdit))
        dialog.setOkButtonText(tr("确认保存") if saved else tr("保存"))
        dialog.setCancelButtonText(tr("取消"))
        dialog.setMinimumWidth(340)

        def finish(result):
            self._renaming = None
            text = dialog.textValue().strip()
            dialog.deleteLater()
            if result != QDialog.DialogCode.Accepted or text == chat["title"]:
                self._name_drafts.pop(cid, None)
                return
            reason = self._reason("rename", chat)
            if reason:
                self._keep_name(cid, text, reason)
            elif origin != self._action_context():
                token = self._keep_name(cid, text, tr("连接或对话已变化，未保存。"))
                if token is not None:
                    self._cancel_notice = (False, cid, "title", None), token
            else:
                self._change(chat, "title", text)

        dialog.finished.connect(finish)
        dialog.open()
