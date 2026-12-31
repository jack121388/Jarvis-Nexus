"""Lazy, session-bound native tool windows with a common tab strip."""

from PySide6.QtCore import QByteArray, QSettings, QSignalBlocker, QSize, Qt
from PySide6.QtWidgets import QDialog, QStackedWidget, QTabBar, QVBoxLayout

from ..design import color, icon
from ..i18n import tr
from ..remote.access import scope_of


def binding(session):
    scope = scope_of(session.data)
    if session.authorization_lost or not scope:
        return None
    return session.api, scope


class ToolWindow(QDialog):
    """Retain filters on close. Destroy each page when its device grant ends."""

    def __init__(self, owner, key, title, tabs, factory):
        super().__init__(owner, Qt.Window | Qt.WindowTitleHint | Qt.WindowSystemMenuHint
                         | Qt.WindowMinMaxButtonsHint | Qt.WindowCloseButtonHint)
        self.owner = owner
        self.binding = binding(owner.s)
        self.tabs, self.factory = tabs, factory
        self.key, self.title = key, title
        self.pages = {}
        self._closed = False
        self.setObjectName(key)
        self.setModal(False)
        self.setSizeGripEnabled(True)
        self.setMinimumSize(630, 400)
        self.resize(QSize(1080, 734).boundedTo(owner.screen().availableGeometry().size()))
        geometry = QSettings().value(key + "/geometry")
        if isinstance(geometry, (QByteArray, bytes)):
            self.restoreGeometry(geometry)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)
        self.bar = QTabBar()
        self.bar.setDocumentMode(True)
        self.bar.setDrawBase(False)
        self.bar.setExpanding(False)
        self.bar.setUsesScrollButtons(True)
        self.bar.setIconSize(QSize(16, 16))
        self.bar.setElideMode(Qt.ElideRight)
        for kind in tabs:
            self.bar.addTab("")
        self.stack = QStackedWidget()
        layout.addWidget(self.bar)
        layout.addWidget(self.stack, 1)
        self.bar.currentChanged.connect(self._select)
        self.refresh_language()
        self.refresh_theme()

    def _select(self, index):
        if self._closed or not 0 <= index < len(self.tabs):
            return
        kind = tuple(self.tabs)[index]
        if kind not in self.pages:
            page = self.factory(kind)(self.owner, self)
            self.pages[kind] = page
            self.stack.addWidget(page)
        self.stack.setCurrentWidget(self.pages[kind])

    def present(self, kind):
        if self._closed or kind not in self.tabs:
            return None
        index = tuple(self.tabs).index(kind)
        with QSignalBlocker(self.bar):
            self.bar.setCurrentIndex(index)
        self._select(index)
        self.showNormal() if self.isMinimized() else self.show()
        self.raise_()
        self.activateWindow()
        return self.pages[kind]

    def refresh_language(self):
        self.setWindowTitle(tr(self.title) + " · Jarvis")
        self.bar.setAccessibleName(tr(self.title))
        for i, (label, _) in enumerate(self.tabs.values()):
            self.bar.setTabText(i, tr(label).replace("&", "&&"))
            self.bar.setTabToolTip(i, tr(label))
        for page in self.pages.values():
            page.refresh_language()

    def refresh_theme(self):
        for i, (_, glyph) in enumerate(self.tabs.values()):
            self.bar.setTabIcon(i, icon(glyph, 16, "sideText"))
        self.bar.setStyleSheet(
            "QTabBar::tab { padding: 8px 10px; border-radius: 7px; margin: 0px 1px; }"
            "QTabBar::tab:hover { background: " + color("hover") + "; }"
            "QTabBar::tab:selected { background: " + color("active") + "; font-weight: 600; }"
            "QTabBar::tab:focus { color: " + color("accent") + "; }")
        for page in self.pages.values():
            page.refresh_theme()

    def hideEvent(self, event):
        QSettings().setValue(self.key + "/geometry", self.saveGeometry())
        super().hideEvent(event)

    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        self.hide()
        for page in self.pages.values():
            page.shutdown()
        self.deleteLater()
