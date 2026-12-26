"""An in-window dialog with a centered surface and a dismissible backdrop."""

from PySide6.QtCore import QEvent, QSize, Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QFrame, QLayout, QVBoxLayout
from shiboken6 import isValid


class Overlay(QDialog):
    def __init__(self, window, name, size):
        super().__init__(window, Qt.Dialog | Qt.FramelessWindowHint)
        self.setObjectName(name + "Dialog")
        # An application-modal Cocoa session swallows the system Quit request.
        # Keep the parent blocked locally so the app can still protect drafts.
        quit_action = getattr(getattr(window, "keys", None), "_quit", None)
        self._local_block = QApplication.platformName() == "cocoa" and quit_action is not None
        if self._local_block:
            self.addAction(quit_action)
        else:
            self.setModal(True)
        self.setAttribute(Qt.WA_TranslucentBackground)
        # Zero-alpha pixels may pass clicks through a layered window.
        self.setAttribute(Qt.WA_NoSystemBackground, False)
        self.setAttribute(Qt.WA_StyledBackground)
        self.setStyleSheet(
            "QDialog#%sDialog { background: rgba(0, 0, 0, 46); }"
            "QFrame#%sPanel { background: palette(window); border: 1px solid palette(mid);"
            " border-radius: 16px; }" % (name, name))
        outer = QVBoxLayout(self)
        outer.setSizeConstraint(QLayout.SetNoConstraint)
        outer.setContentsMargins(16, 16, 16, 16)
        self.panel = QFrame()
        self.panel.setObjectName(name + "Panel")
        self._panel_size = size
        self.panel.setFixedSize(size.boundedTo(self._available()))
        outer.addWidget(self.panel, 0, Qt.AlignCenter)

    def _available(self):
        return (self.parentWidget().size() - QSize(32, 32)).expandedTo(QSize(1, 1))

    def _fit_overlay(self):
        self.setGeometry(self.parentWidget().geometry())
        self.panel.setFixedSize(self._panel_size.boundedTo(self._available()))

    def open(self):
        self.show()

    def can_quit(self):
        return True

    def resume_editing(self, focus):
        def restore():
            owner = self.parentWidget()
            if (not self.isVisible() or self.isMinimized() or owner.isMinimized()
                    or owner._closed or owner._locked or QApplication.activeModalWidget()
                    or QApplication.activePopupWidget() or QApplication.applicationState() != Qt.ApplicationActive
                    or QApplication.activeWindow() not in (None, owner, self)):
                return
            self.activateWindow()
            if focus and isValid(focus) and focus.isVisible() and focus.isEnabled():
                focus.setFocus(Qt.OtherFocusReason)
        QTimer.singleShot(0, self, restore)

    def setVisible(self, visible):
        # Some window managers leave the application active with no focus
        # window when a frameless dialog closes. Only return focus if it
        # belonged to this dialog, never across an app or window change.
        restore = not visible and QApplication.activeWindow() is self
        owner = self.parentWidget()
        if visible and self._local_block and getattr(owner, "_active_overlay", None) not in (None, self):
            return
        super().setVisible(visible)
        if (restore and QApplication.applicationState() == Qt.ApplicationActive
                and QApplication.activeWindow() is None and not QApplication.activeModalWidget()
                and owner.isVisible() and not owner.isMinimized() and not getattr(owner, "_closed", False)):
            owner.activateWindow()

    def showEvent(self, event):
        owner = self.parentWidget()
        if self._local_block and not event.spontaneous():
            owner._active_overlay = self
            self._owner_focus = owner.focusWidget()
            self._restore_enabled = owner.centralWidget().isEnabled()
            owner.centralWidget().setEnabled(False)
        self._fit_overlay()
        owner.installEventFilter(self)
        super().showEvent(event)

    def hideEvent(self, event):
        owner = self.parentWidget()
        owner.removeEventFilter(self)
        if self._local_block and not event.spontaneous() and owner._active_overlay is self:
            owner._active_overlay = None
            if self._restore_enabled:
                owner.centralWidget().setEnabled(True)
            focus, self._owner_focus = self._owner_focus, None
            if (not owner._closed and not owner._locked and focus and isValid(focus)
                    and focus.isVisible() and focus.isEnabled()):
                focus.setFocus(Qt.OtherFocusReason)
        super().hideEvent(event)

    def eventFilter(self, obj, event):
        if obj is self.parentWidget() and event.type() in (QEvent.Move, QEvent.Resize):
            self._fit_overlay()
        return super().eventFilter(obj, event)

    def mousePressEvent(self, event):
        if (event.button() == Qt.LeftButton
                and not self.panel.geometry().contains(event.position().toPoint())
                and not QApplication.activePopupWidget()):
            event.accept()
            self.reject()
            return
        super().mousePressEvent(event)
