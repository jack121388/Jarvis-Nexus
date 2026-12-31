"""Flat native item view for entries on any of the paired devices."""
from __future__ import annotations

from datetime import datetime
from functools import lru_cache
import json
import re

from PySide6.QtCore import (QAbstractTableModel, QItemSelection, QItemSelectionModel,
                            QMimeData, QModelIndex, QSize, Qt, QUrl)
from PySide6.QtGui import QContextMenuEvent, QDrag, QKeySequence, QPainter, QPen, QColor
from PySide6.QtWidgets import QAbstractItemView, QApplication, QHeaderView, QLabel, QMenu, QTableView
from shiboken6 import isValid

from ...resources.protocol import MAX_JSON
from ..design import color, icon
from ..i18n import tr
from .browser_data import MIME, display, parse_drop, same_path


_COLUMNS = ("名称", "大小", "修改时间", "类型", "创建时间")
_WIDTHS = (0, 94, 144, 96, 144)
_DIGITS = re.compile(r"([0-9]{1,20})")
_SUFFIXES = {
    "image": "png jpg jpeg jfif heic heif tif tiff bmp gif apng webp avif svg ico dng raw psd",
    "code": "py js jsx mjs ts tsx vue css html htm java c cc cpp h hpp go rs rb php swift kt sh ps1 "
            "bat lua sql yaml yml xml json jsonl toml ini cs dart scala r",
    "archive": "zip rar tar gz tgz bz2 7z xz zst jar war dmg iso",
    "play": "mp4 mov mkv avi m4v webm mpeg mpg wmv flv m2ts 3gp mp3 m4a wav flac aac ogg opus aif aiff wma",
}
_GLYPHS = {suffix: glyph for glyph, group in _SUFFIXES.items() for suffix in group.split()}
_SELECTABLE = Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemNeverHasChildren
_DRAGGABLE = _SELECTABLE | Qt.ItemIsDragEnabled | Qt.ItemIsDropEnabled


def size_text(value):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if value < 1024 or unit == "PiB":
            return f"{value} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


def date_text(value, detail=False):
    if value is not None:
        try:
            return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S" if detail else "%Y-%m-%d %H:%M")
        except (ValueError, OverflowError, OSError):
            pass
    return "—"


def _suffix(item):
    name = item["name"]
    return name.rpartition(".")[2].casefold() if "." in name[1:] else ""


def type_text(item):
    kind = item["kind"]
    if kind == "dir":
        return tr("文件夹")
    if kind == "link":
        return tr("链接")
    if kind == "file":
        suffix = _suffix(item)
        return display(suffix.upper()) if suffix and len(suffix) <= 12 else tr("文件")
    return tr("其他")


@lru_cache(maxsize=16)
def _glyph(name):
    return icon(name, 18, "accent" if name == "folder" else "muted")


def _keys(item):
    name = tuple(int(part) if index % 2 else part
                 for index, part in enumerate(_DIGITS.split(item["name"].casefold())))
    created = item.get("created")
    return (name, item["size"], item["mtime"], (item["kind"], _suffix(item)),
            created if created is not None else float("-inf"))


class _Items(QAbstractTableModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []
        self.keys = []
        self.visible = []
        self.column = 0
        self.reverse = False
        self.query = ""

    def replace(self, entries):
        self.beginResetModel()
        self.rows = list(entries)
        self.keys = [_keys(item) for item in self.rows]
        self.visible = self._matching(0)
        self._sort()
        self.endResetModel()

    def extend(self, entries):
        if entries:
            self._refresh(append=entries)

    def _matching(self, start):
        rows = range(start, len(self.rows))
        if not self.query:
            return list(rows)
        return [i for i in rows if self.query in display(self.rows[i]["name"]).casefold()]

    def filter(self, text):
        query = text.casefold()
        if query != self.query:
            self.query = query
            self._refresh(filtering=True)

    def sort(self, column, order):
        self.column, self.reverse = column, order == Qt.DescendingOrder
        if self.visible:
            self._refresh()

    def _sort(self):
        # Sort an index in one pass through Python. A Qt proxy would call
        # Python for every comparison and every row insertion of every page.
        if self.column:
            self.visible.sort(key=lambda i: (self.keys[i][self.column], self.keys[i][0]), reverse=self.reverse)
        else:
            self.visible.sort(key=lambda i: self.keys[i][0], reverse=self.reverse)
        self.visible.sort(key=lambda i: self.rows[i]["kind"] != "dir")

    def _refresh(self, *, append=(), filtering=False):
        view = self.parent()
        selected, current = view.selection_paths()
        scroll = view.verticalScrollBar().value() if append else 0
        self.beginResetModel()
        if append:
            start = len(self.rows)
            self.rows.extend(append)
            self.keys.extend(_keys(item) for item in append)
            self.visible.extend(self._matching(start))
        elif filtering:
            self.visible = self._matching(0)
        self._sort()
        self.endResetModel()
        if selected:
            view.focus_paths(selected, current=current, scroll=not append and not filtering)
        if scroll:
            view.verticalScrollBar().setValue(scroll)

    def entry(self, row):
        return self.rows[self.visible[row]]

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.visible)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(_COLUMNS)

    def headerData(self, section, orientation, role):
        if orientation == Qt.Horizontal and 0 <= section < len(_COLUMNS) and role in (Qt.DisplayRole, Qt.ToolTipRole):
            return tr(_COLUMNS[section])
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.ItemIsDropEnabled
        return _DRAGGABLE if self.entry(index.row())["kind"] in ("dir", "file") else _SELECTABLE

    def data(self, index, role):
        if not index.isValid():
            return None
        item = self.entry(index.row())
        col, kind = index.column(), item["kind"]
        if role == Qt.DecorationRole and col == 0:
            if kind == "dir":
                return _glyph("folder")
            if kind == "link":
                return _glyph("link")
            return _glyph(_GLYPHS.get(_suffix(item), "file"))
        if role == Qt.ToolTipRole:
            return display(item["path"])
        if role == Qt.TextAlignmentRole and col == 1:
            return Qt.AlignRight | Qt.AlignVCenter
        if role == Qt.ForegroundRole and (col or kind in ("link", "other")):
            return QColor(color("muted"))
        if role in (Qt.DisplayRole, Qt.AccessibleTextRole):
            if col == 0:
                return display(item["name"] or item["path"])
            if col == 1:
                return size_text(item["size"]) if kind == "file" else "—"
            if col == 3:
                return type_text(item)
            return date_text(item.get("mtime" if col == 2 else "created"))
        return None


class _FileSelection(QItemSelectionModel):
    def select(self, selection, command):
        # Re-selecting an already highlighted row via the accessibility
        # interface is an explicit choice too. Qt emits no change for it.
        repeated = (isinstance(selection, QModelIndex) and selection.isValid()
                    and command & QItemSelectionModel.Select and self.isSelected(selection))
        # Removing a row explicitly is different from clearing a model
        # during refresh. The latter must leave the active pane alone.
        removing = command & QItemSelectionModel.Deselect and command & QItemSelectionModel.Rows
        view = self.parent()
        revision = view.selection_revision if removing else None
        super().select(selection, command)
        if repeated and self.isSelected(selection):
            view._selection_target(selection)
        elif removing and revision != view.selection_revision and not view.hasFocus():
            remaining = self.selection()
            view._selection_target(remaining[0].topLeft() if remaining else QModelIndex())


class FileView(QTableView):
    def __init__(self, pane):
        super().__init__(pane)
        self.pane = pane
        self.items = _Items(self)
        self.setModel(self.items)
        self._restoring = False
        self.selection_revision = 0
        original = self.selectionModel()
        self.setSelectionModel(_FileSelection(self.items, self))
        original.deleteLater()
        self.verticalHeader().hide()
        self.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.verticalHeader().setDefaultSectionSize(max(30, self.fontMetrics().height() + 10))
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setStyleSheet("QTableView::item { padding: 0 3px; }"
                           "QTableView::item:hover:!selected { background: palette(alternate-base); }"
                           "QTableView::item:selected { color: palette(highlighted-text); background: palette(highlight); }")
        self.setIconSize(QSize(18, 18))
        self.setTextElideMode(Qt.ElideMiddle)
        self.setProperty("wrapItemTips", True)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setDefaultDropAction(Qt.CopyAction)
        self.setDropIndicatorShown(False)
        self.setMouseTracking(True)
        self.setSortingEnabled(True)
        self.sortByColumn(0, Qt.AscendingOrder)
        header = self.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        header.setMinimumSectionSize(64)
        header.setContextMenuPolicy(Qt.CustomContextMenu)
        header.customContextMenuRequested.connect(self._column_menu)
        self._shown = None
        for col in range(1, len(_COLUMNS)):
            self.setColumnWidth(col, _WIDTHS[col])
        self.note = QLabel(self.viewport())
        self.note.setTextFormat(Qt.PlainText)
        self.note.setProperty("muted", True)
        self.note.setAlignment(Qt.AlignCenter)
        self.note.setWordWrap(True)
        self.note.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.note.hide()
        self._drop = None
        self._hover = None
        self.items.modelAboutToBeReset.connect(self._clear_hover)
        self.dragging = None
        self.selectionModel().selectionChanged.connect(self._selection_changed)
        self.doubleClicked.connect(lambda index: pane.open_item(self.item(index)))

    def _selection_changed(self, selected, deselected):
        self.selection_revision += 1
        if not selected.isEmpty():
            self._selection_target(selected[0].topLeft())

    def _selection_target(self, index):
        # An accessibility selection can arrive without a click or FocusIn.
        # The toolbar and keyboard must address the same side of the browser.
        pane = self.pane
        if (self._restoring or self.hasFocus()
                or not self.isVisible() or not self.isEnabled() or self.window().isMinimized()
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()
                or not pane.loaded or pane.loading or not pane.current(pane.context())):
            return
        model = self.selectionModel()
        if not model.isSelected(self.currentIndex()):
            model.setCurrentIndex(index, QItemSelectionModel.NoUpdate)
        pane.page.activate(pane)
        self.setFocus(Qt.OtherFocusReason)

    def _columns(self):
        room = self.viewport().width() - 148
        for col in range(1, len(_COLUMNS)):
            show = (col in self._shown if self._shown is not None
                    else col != 4 and room >= _WIDTHS[col])
            self.setColumnHidden(col, not show)
            if show:
                room -= _WIDTHS[col]

    def _column_menu(self, point):
        menu = QMenu(self)
        automatic = menu.addAction(tr("按宽度自动显示"))
        automatic.setCheckable(True)
        automatic.setChecked(self._shown is None)
        menu.addSeparator()
        actions = {}
        for col in range(1, len(_COLUMNS)):
            action = menu.addAction(tr(_COLUMNS[col]))
            action.setCheckable(True)
            action.setChecked(not self.isColumnHidden(col))
            actions[action] = col
        choice = menu.exec(self.horizontalHeader().mapToGlobal(point))
        if isValid(self) and choice:
            self._shown = None if choice is automatic else {col for a, col in actions.items() if a.isChecked()}
            self._columns()
        if isValid(menu):
            menu.deleteLater()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "note"):
            self._columns()
            self.note.setGeometry(self.viewport().rect().adjusted(10, 0, -10, 0))

    def selected(self):
        # Selection is always by whole row. Read compact ranges directly,
        # rather than asking Qt to materialise every selected model index.
        return [self.items.entry(row) for span in self.selectionModel().selection()
                for row in range(span.top(), span.bottom() + 1)]

    def item(self, index):
        return self.items.entry(index.row()) if index.isValid() else None

    def selection_paths(self):
        current = self.item(self.currentIndex())
        return {item["path"] for item in self.selected()}, current["path"] if current else ""

    def focus_paths(self, paths, *, current="", scroll=True):
        if not paths:
            return False
        if len(paths) == 1:
            path = next(iter(paths))
            if not path.startswith("/") and not any(item["path"] == path for item in self.items.rows):
                paths = {item["path"] for item in self.items.rows if same_path(path, item["path"])}
                if len(paths) != 1:
                    return False
        ranges = QItemSelection()
        start = focus = None
        last_col = self.items.columnCount() - 1
        for row in range(self.items.rowCount() + 1):
            path = self.items.entry(row)["path"] if row < len(self.items.visible) else None
            if path is not None and path in paths:
                if start is None:
                    start = row
                if focus is None or path == current:
                    focus = self.items.index(row, 0)
            elif start is not None:
                ranges.select(self.items.index(start, 0), self.items.index(row - 1, last_col))
                start = None
        if focus is not None:
            model = self.selectionModel()
            # Sorting, filtering, paging and asynchronous refreshes restore
            # rows even in the inactive pane. Never let them switch targets.
            self._restoring = True
            try:
                model.setCurrentIndex(focus, QItemSelectionModel.NoUpdate)
                model.select(ranges, QItemSelectionModel.ClearAndSelect)
            finally:
                self._restoring = False
            if scroll:
                self.scrollTo(focus, QAbstractItemView.PositionAtCenter)
        return focus is not None

    def contextMenuEvent(self, event):
        pos = event.pos()
        if event.reason() == QContextMenuEvent.Keyboard:
            pos = self.visualRect(self.currentIndex()).center()
        else:
            index = self.indexAt(pos)
            if index.isValid() and not self.selectionModel().isSelected(index):
                self.selectionModel().setCurrentIndex(index, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
            elif not index.isValid():
                self.clearSelection()
        self.pane.menu(self.viewport().mapToGlobal(pos))
        event.accept()

    def keyPressEvent(self, event):
        key, mod = event.key(), event.modifiers() & ~Qt.KeypadModifier
        command = None
        if not mod:
            command = {
                Qt.Key_Return: "open", Qt.Key_Enter: "open", Qt.Key_Space: "open",
                Qt.Key_F2: "rename", Qt.Key_Delete: "delete", Qt.Key_Backspace: "up",
                Qt.Key_F5: "refresh", Qt.Key_F6: "switch", Qt.Key_Escape: "escape",
            }.get(key)
        elif mod == Qt.AltModifier:
            command = {Qt.Key_Up: "up", Qt.Key_Left: "back", Qt.Key_Right: "forward",
                       Qt.Key_Return: "properties", Qt.Key_Enter: "properties"}.get(key)
        elif mod == Qt.ControlModifier:
            command = {
                Qt.Key_L: "address", Qt.Key_F: "filter", Qt.Key_R: "refresh",
                Qt.Key_D: "pin", Qt.Key_C: "copy", Qt.Key_X: "cut", Qt.Key_V: "paste",
                Qt.Key_I: "properties",
            }.get(key)
        elif mod == (Qt.ControlModifier | Qt.ShiftModifier):
            command = {Qt.Key_N: "mkdir", Qt.Key_C: "copy_path", Qt.Key_V: "paste_peer"}.get(key)
        if not command:
            for sequence, name in ((QKeySequence.Copy, "copy"), (QKeySequence.Cut, "cut"),
                                   (QKeySequence.Paste, "paste"), (QKeySequence.Back, "back"),
                                   (QKeySequence.Forward, "forward")):
                if event.matches(sequence):
                    command = name
                    break
        if command:
            if not event.isAutoRepeat() or command in ("up", "back", "forward"):
                self.pane.command(command)
            event.accept()
        else:
            super().keyPressEvent(event)

    def startDrag(self, actions):
        if not self.pane.can_transfer():
            return
        entries = self.selected()
        paths = [item["path"] for item in entries]
        if not self.pane.check_batch(paths):
            return
        role = self.pane.role
        raw = json.dumps(dict(role=role, paths=paths), ensure_ascii=False, separators=(",", ":")).encode()
        if len(raw) > MAX_JSON:
            self.pane.hub.notify(tr("选择的项目过多，请分批操作"))
            return
        drag, mime = QDrag(self), QMimeData()
        mime.setData(MIME, raw)
        if role == self.pane.hub.role:
            mime.setUrls([QUrl.fromLocalFile(path) for path in paths])
        drag.setMimeData(mime)
        self.dragging = self.pane.context(), {item["path"]: item["version"] for item in entries}
        try:
            drag.exec(Qt.CopyAction, Qt.CopyAction)
        finally:
            self.dragging = None
        if isValid(drag):
            drag.deleteLater()

    def drag_active(self):
        return self.dragging is not None or self._drop is not None

    def _clear_hover(self):
        # Sorting or appending a page can put another folder under a still
        # pointer. Wait for a new drag move before accepting that target.
        self._hover = None

    def dragEnterEvent(self, event):
        self._destination = self.pane.context()
        self._drop = parse_drop(event.mimeData(), self.pane.hub.role)
        if self._drop and self.pane.ready() and event.possibleActions() & Qt.CopyAction:
            self._source_id = self.pane.hub.binding(self._drop[0])
            self._hover = self._folder(event)
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            self._drop = None
            event.ignore()

    def _folder(self, event):
        index = self.indexAt(event.position().toPoint())
        item = self.item(index)
        if item and item["kind"] == "dir":
            return index.row(), item["path"], item.get("identity", "")
        return -1, self.pane.path, self.pane.identity

    def dragMoveEvent(self, event):
        if (self._drop and self.pane.ready() and self.pane.current(self._destination)
                and event.possibleActions() & Qt.CopyAction):
            self._hover = self._folder(event)
            self.viewport().update()
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            self._clear_hover()
            self.viewport().update()
            event.ignore()

    def dragLeaveEvent(self, event):
        self._drop = None
        self.viewport().update()
        event.accept()

    def dropEvent(self, event):
        payload = parse_drop(event.mimeData(), self.pane.hub.role)
        valid = (payload and payload == self._drop and self.pane.ready()
                 and self.pane.current(self._destination) and self._hover == self._folder(event))
        self._drop = None
        self.viewport().update()
        if not valid or not event.possibleActions() & Qt.CopyAction:
            event.ignore()
            return
        _, folder, parent_id = self._hover
        source, paths = payload
        internal = next((pane for pane in self.pane.page.panes if event.source() is pane.view), None)
        versions = None
        if internal is not None:
            state = internal.view.dragging
            if (not state or not internal.current(state[0]) or source != internal.role
                    or self._source_id != internal.binding or list(state[1]) != paths):
                event.ignore()
                return
            versions = state[1]
        # The platform's MIME is untrusted. Only our live file views can
        # initiate a remote-to-remote copy without a separate confirmation.
        untrusted = internal is None and event.mimeData().hasFormat(MIME)
        if self.pane.drop(source, paths, folder, versions, untrusted,
                          source_id=self._source_id, parent_id=parent_id):
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            event.ignore()

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._drop and self._hover is not None:
            rect = self.viewport().rect()
            index = self._hover[0]
            if index >= 0:
                row = self.visualRect(self.items.index(index, 0))
                rect.setTop(row.top())
                rect.setBottom(row.bottom())
            with QPainter(self.viewport()) as painter:
                painter.setRenderHint(QPainter.Antialiasing)
                painter.setPen(QPen(QColor(color("accent")), 2))
                painter.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 6, 6)
