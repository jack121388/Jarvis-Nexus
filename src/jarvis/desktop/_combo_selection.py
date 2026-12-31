"""Keep the provisional selection in a native combo popup aligned with Return."""

from PySide6.QtCore import QEvent, QItemSelectionModel, QObject, QPersistentModelIndex, Qt, Slot
from PySide6.QtGui import QStandardItemModel
from PySide6.QtWidgets import QAbstractItemView, QComboBox, QListView


def _selected(view):
    if not view.isEnabled() or view.selectionMode() != QAbstractItemView.SingleSelection:
        return None
    indexes = view.selectionModel().selectedIndexes()
    if len(indexes) != 1:
        return None
    index = indexes[0]
    flags = index.flags()
    if flags & Qt.ItemIsEnabled and flags & Qt.ItemIsSelectable and not view.isRowHidden(index.row()):
        return index


class _Popup(QObject):
    def __init__(self, view):
        super().__init__(view)
        self._connections = ()
        view.installEventFilter(self)
        view.viewport().installEventFilter(self)

    def begin(self):
        if self._connections:
            return
        view = self.parent()
        self._pressed = self._preview = None
        selection = self._selection = view.selectionModel()
        # Reopen on the committed choice. Escape and selections made while the
        # popup was closed can both leave the previous highlight behind.
        current = view.model().index(view.window().parentWidget().currentIndex(), 0)
        if current != selection.currentIndex() or current != _selected(view):
            selection.setCurrentIndex(current, QItemSelectionModel.ClearAndSelect)
        self._connections = (selection.selectionChanged.connect(self._sync),
                             view.model().dataChanged.connect(self._changed))

    def _active(self):
        view = self.parent()
        combo = view.window().parentWidget()
        return (view.isVisible() and self._selection is view.selectionModel()
                and isinstance(combo, QComboBox) and not combo.isEditable())

    @Slot()
    def _sync(self):
        view = self.parent()
        if not self._active() or view.window().parentWidget().signalsBlocked():
            return
        index = _selected(view)
        if index is None:
            # A fresh accessibility Select clears the selection first. A
            # model reset also clears it, but has already removed the cursor.
            if view.currentIndex().isValid() and not self._selection.hasSelection():
                self._preview = None
            return
        if self._preview is None or index != view.currentIndex():
            self._preview = QPersistentModelIndex(index)
        if index != view.currentIndex():
            # Leave commitment, cancellation and activation signals to Qt.
            self._selection.setCurrentIndex(index, QItemSelectionModel.NoUpdate)

    def _changed(self, first, last, roles):
        # A refreshed model may reuse a row for a different destination.
        def replaced(target):
            return (target is not None and first.row() <= target.row() <= last.row()
                    and (not roles or Qt.UserRole in roles
                         or Qt.DisplayRole in roles and target.data(Qt.UserRole) is None))

        if replaced(self._preview):
            self._preview = QPersistentModelIndex()
        if replaced(self._pressed):
            self._pressed = QPersistentModelIndex()

    def eventFilter(self, obj, event):
        kind = event.type()
        if not self._connections:
            # A queued Return can arrive after hiding or disabling the owner.
            if kind in (QEvent.ShortcutOverride, QEvent.KeyPress) and event.key() in (Qt.Key_Return, Qt.Key_Enter):
                view = self.parent()
                combo = view.window().parentWidget()
                if not view.isVisible() and isinstance(combo, QComboBox) and not combo.isEditable():
                    event.accept()
                    return True
            return False
        view = self.parent()
        if obj is view and kind == QEvent.Hide:
            for connection in self._connections:
                self.disconnect(connection)
            self._connections = ()
            self._selection = self._pressed = self._preview = None
        elif kind in (QEvent.ShortcutOverride, QEvent.KeyPress) and self._active():
            # Qt can handle Return at ShortcutOverride, before KeyPress.
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                index = _selected(view)
                if (index is None or index != view.currentIndex()
                        or self._preview is not None and self._preview != index):
                    event.accept()
                    return True
            elif kind == QEvent.KeyPress and (event.text() or event.key() in (
                    Qt.Key_Up, Qt.Key_Down, Qt.Key_Home, Qt.Key_End, Qt.Key_PageUp, Qt.Key_PageDown)):
                self._preview = None
        elif obj is view.viewport():
            if kind in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick) and event.button() == Qt.LeftButton:
                self._pressed = QPersistentModelIndex(view.indexAt(event.position().toPoint()))
                self._preview = None
            elif kind == QEvent.MouseMove and view.indexAt(event.position().toPoint()) != view.currentIndex():
                self._preview = None
            elif kind == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
                pressed, self._pressed = self._pressed, None
                if (pressed is not None and self._active()
                        and (not pressed.isValid() or _selected(view) != view.indexAt(event.position().toPoint()))):
                    return True
        return False


def bind_combo_popup(view):
    """Called on Show. Only touch the flat, non-editable popup owned by a combo."""
    if type(view) is not QListView or view.selectionMode() != QAbstractItemView.SingleSelection:
        return
    popup = view.parentWidget()
    if not popup or popup.windowType() != Qt.Popup:
        return
    combo = popup.parentWidget()
    if (not isinstance(combo, QComboBox) or combo.isEditable() or type(combo).hidePopup is not QComboBox.hidePopup
            or combo.view() is not view or not isinstance(view.model(), QStandardItemModel)
            or view.model().columnCount() != 1 or view.rootIndex().isValid()):
        return
    if not hasattr(view, "_jarvis_combo"):
        view._jarvis_combo = _Popup(view)
    view._jarvis_combo.begin()
