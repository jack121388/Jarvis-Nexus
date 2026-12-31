"""Keep single-selection list and tree actions tied to the selected item."""

from PySide6.QtCore import QEvent, QItemSelectionModel, QObject, Qt, Slot
from PySide6.QtWidgets import QAbstractItemView, QTreeWidgetItem


def selected_item(view):
    """Return the sole usable selection. Keyboard focus alone has no action target."""
    items = view.selectedItems()
    if len(items) != 1:
        return None
    item = items[0]
    flags = item.flags()
    if item.isHidden() or not flags & Qt.ItemIsEnabled or not flags & Qt.ItemIsSelectable:
        return None
    if isinstance(item, QTreeWidgetItem):
        # A collapsed subtree can still contain a selected child.
        parent = item.parent()
        while parent is not None:
            if parent.isHidden() or not parent.isExpanded():
                return None
            parent = parent.parent()
    return item


def selected_row(view):
    """QListWidget row of the selection, or -1 if there is no unique target."""
    item = selected_item(view)
    return view.row(item) if item is not None else -1


class _Cursor(QObject):
    @Slot()
    def sync(self):
        view = self.parent()
        item = selected_item(view)
        # Accessibility clients can select without moving the keyboard cursor.
        # NoUpdate keeps that selection intact and avoids a second callback.
        if item is not None and view.currentItem() is not item:
            view.selectionModel().setCurrentIndex(view.indexFromItem(item), QItemSelectionModel.NoUpdate)


class _ClickGuard(QObject):
    """On a click-to-open view, a later selection cancels a held click."""

    _pressed = None

    def press(self, item):
        self._pressed = item

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick):
            self._pressed = None
        elif event.type() == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
            item, self._pressed = self._pressed, None
            view = self.parent()
            # Qt can postpone selecting an already highlighted row until
            # release. Do not let it undo a later choice. Leave drags to Qt.
            if item is not None and view.state() == QAbstractItemView.NoState and item is not selected_item(view):
                return True
        return False


def bind_selection(view, callback=None, *, guard_click=False):
    """Align the cursor, then notify once per selection change, including a clear."""
    if view.selectionMode() != QAbstractItemView.SingleSelection:
        raise ValueError("Expected a single-selection list or tree")
    view.itemSelectionChanged.connect(_Cursor(view).sync)
    if guard_click:
        guard = _ClickGuard(view)
        view.itemPressed.connect(guard.press)
        view.viewport().installEventFilter(guard)
    if callback is not None:
        view.itemSelectionChanged.connect(callback)
