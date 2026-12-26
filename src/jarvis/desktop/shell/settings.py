"""A single native settings window with persistent pages and live status."""

import sys

from PySide6.QtCore import QEvent, QSize, Qt, QTimer
from PySide6.QtWidgets import (
    QButtonGroup, QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy,
    QStackedWidget, QVBoxLayout, QWidget,
)

from ..design import color, icon
from ..i18n import bind, labeled, tr
from .actions import NewChatGuard, _keep_visible
from .connections import Account, Devices, Mobile
from .devices import device_status
from .preferences import General
from .setting_controls import RefreshButton, rule


_SECTIONS = {
    "general": ("常规", "gear"),
    "personalization": ("个性化", "write"),
    "shortcuts": ("快捷键", "keyboard"),
    "account": ("账号与额度", "account"),
    "devices": ("设备与权限", "devices"),
    "mobile": ("手机对话", "mobile"),
}


class Settings(QDialog):
    def __init__(self, w, initial="general"):
        super().__init__(w)
        self.w, self.pages = w, {}
        self.setObjectName("settingsDialog")
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        bind(self, "windowTitle", "设置")
        area = self.screen().availableGeometry()
        self.setMinimumSize(min(480, area.width() - 30), min(420, area.height() - 64))
        self.resize(min(884, area.width() - 36), min(580, area.height() - 70))
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.nav = QFrame()
        self.nav.setObjectName("settingsNav")
        side = QVBoxLayout(self.nav)
        side.setContentsMargins(13, 23, 13, 18)
        side.setSpacing(4)
        brand = QHBoxLayout()
        brand.setContentsMargins(7, 1, 0, 15)
        brand.setSpacing(9)
        self.mark = QLabel()
        self.mark.setFixedSize(26, 26)
        brand.addWidget(self.mark)
        self.brand = QLabel("Jarvis")
        self.brand.setAlignment(Qt.AlignLeading | Qt.AlignVCenter)
        self.brand.setStyleSheet("font-size: 19px; font-weight: 700;")
        brand.addWidget(self.brand)
        brand.addStretch()
        side.addLayout(brand)
        self.group = QButtonGroup(self)
        self.buttons = {}
        for key, (source, symbol) in _SECTIONS.items():
            if key == "account":
                side.addSpacing(15)
                self.group_title = labeled(QLabel, "账号与设备")
                self.group_title.setProperty("muted", True)
                self.group_title.setWordWrap(True)
                self.group_title.setContentsMargins(11, 0, 6, 6)
                self.group_title.setStyleSheet("font-size: 12px; font-weight: 500;")
                side.addWidget(self.group_title)
            button = QPushButton()
            button.setObjectName("settings_" + key)
            button.setIconSize(QSize(18, 18))
            button.setCheckable(True)
            button.setAutoDefault(False)
            button.setCursor(Qt.PointingHandCursor)
            # The whole painted row is clickable. Native button insets on
            # macOS otherwise overlap adjacent rows until the first restyle.
            button.setAttribute(Qt.WA_LayoutUsesWidgetRect)
            button.setMinimumHeight(39)
            button.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            button.installEventFilter(self)
            button.clicked.connect(lambda checked=False, key=key: self.select(key))
            self.group.addButton(button)
            self.buttons[key] = button
            side.addWidget(button)
        side.addStretch(1)
        self.status = QPushButton()
        self.status.setObjectName("serverIndicator")
        self.status.setAutoDefault(False)
        self.status.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        self.status.setMinimumHeight(34)
        self.status.setCursor(Qt.PointingHandCursor)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.status.clicked.connect(lambda: self.select("devices"))
        side.addWidget(self.status)
        root.addWidget(self.nav)
        root.addWidget(rule(vertical=True))
        content = QWidget()
        self.body = QVBoxLayout(content)
        self.body.setContentsMargins(33, 24, 32, 23)
        self.body.setSpacing(21)
        header = QHBoxLayout()
        self.title = QLabel()
        self.title.setWordWrap(True)
        self.title.setTextFormat(Qt.PlainText)
        self.title.setStyleSheet("font-weight: 700; font-size: 22px;")
        header.addWidget(self.title, 1)
        self._refreshes = {}
        self._settle = QTimer(self, singleShot=True)
        self._settle.timeout.connect(self._refresh_state)
        self.reload = RefreshButton()
        self.reload.clicked.connect(self._refresh)
        NewChatGuard(self.reload, lambda: (self.current, self._refreshes.get(self.current), w.s.connection_epoch))
        header.addWidget(self.reload)
        self.body.addLayout(header)
        self.stack = QStackedWidget()
        self.stack.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.body.addWidget(self.stack, 1)
        root.addWidget(content, 1)
        self.current = initial
        self.refresh_theme()
        self.select(initial)
        if initial == "shortcuts":
            self.pages[initial].query.setFocus(Qt.OtherFocusReason)
        elif initial == "personalization":
            self.pages[initial].text.setFocus(Qt.OtherFocusReason)
        else:
            self.buttons[initial].setFocus(Qt.OtherFocusReason)
        w.s.changed.connect(self._status)
        for signal in (w.s.changed, w.s.profileRefreshChanged, w.s.quotaChanged):
            signal.connect(self._queue_refresh_check)
        self.finished.connect(self._detach)

    def open(self):
        if sys.platform != "darwin":
            return super().open()
        # AppKit holds system quit requests while a native sheet is attached.
        self.show()

    def _make_page(self, key):
        # Loading Settings should neither fetch personal data nor start an enrollment.
        if key == "personalization":
            from .personalization import Personalization
            return Personalization(self.w)
        if key == "shortcuts":
            from .shortcut_editor import ShortcutPage
            return ShortcutPage(self.w)
        return {"general": General, "account": Account, "devices": Devices, "mobile": Mobile}[key](self)

    def select(self, key):
        if key not in self.pages:
            page = self._make_page(key)
            self.pages[key] = page
            self.stack.addWidget(page)
        self.current = key
        self.buttons[key].setChecked(True)
        self._navigation()
        self.reload.setVisible(key in ("account", "devices", "mobile"))
        self.reload.set_busy(key in self._refreshes)
        self.stack.setCurrentWidget(self.pages[key])
        if key == "account":
            self.w.s.refresh_quota()

    def _refresh(self):
        page = self.pages[self.current]
        if self.current not in self._refreshes and hasattr(page, "refresh"):
            s = self.w.s
            self._refreshes[self.current] = (s.connection_epoch, s.state_started)
            self.reload.set_busy(True)
            page.refresh()
            self._queue_refresh_check()

    def _queue_refresh_check(self):
        # A completed profile read can start a usage request in the same event.
        if self._refreshes:
            self._settle.start()

    def _refresh_state(self):
        s = self.w.s
        for key, (epoch, start) in tuple(self._refreshes.items()):
            pending = key == "account" and (s.profile_refreshing or s.quota_loading)
            if epoch != s.connection_epoch or (s.state_applied > start and not pending):
                del self._refreshes[key]
        self.reload.set_busy(self.current in self._refreshes)

    def _status(self):
        online, detail = device_status(self.w.s, "server")
        state = (online, detail, self.compact, self.nav.width(), color("fg"))
        if getattr(self, "_last_status", None) == state:
            return
        self._last_status = state
        self.status.setIcon(icon("dot", 17, "ok" if online else "error"))
        self.status.setAccessibleName(detail)
        self.status.setToolTip(detail)
        short = self.status.fontMetrics().elidedText(detail, Qt.ElideRight, self.nav.width() - 73)
        self.status.setText("" if self.compact else " " + short)

    def _navigation(self):
        self.title.setText(tr(_SECTIONS[self.current][0]))
        self.reload.setAccessibleDescription(self.title.text())
        for key, (source, symbol) in _SECTIONS.items():
            button = self.buttons[key]
            label = tr(source)
            button.setAccessibleName(label)
            button.setToolTip(label if self.compact else "")
            button.setIcon(icon(symbol, 18, "accent" if key == self.current else "sideText"))
            button.setText("" if self.compact else "  " + label.replace("&", "&&"))
        self._status()

    def _fit(self):
        width = max(206, max(b.fontMetrics().horizontalAdvance(tr(_SECTIONS[k][0]))
                             for k, b in self.buttons.items()) + 90)
        compact = self.width() < width + 464
        narrow = self.width() < 720
        self.compact = compact
        self.nav.setFixedWidth(68 if compact else width)
        self.nav.setProperty("compact", compact)
        self.brand.setVisible(not compact)
        self.group_title.setVisible(not compact)
        self.body.setContentsMargins(*((17, 15, 16, 15) if narrow else (33, 24, 32, 23)))
        self.body.setSpacing(15 if narrow else 21)
        self._navigation()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "stack"):
            before = self.compact
            self._fit()
            if self.compact != before:
                self._style()

    def showEvent(self, event):
        super().showEvent(event)
        _keep_visible(self)

    def eventFilter(self, widget, event):
        if event.type() == QEvent.KeyPress and not event.modifiers() and widget in self.buttons.values():
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                widget.click()
                return True
            if event.key() in (Qt.Key_Up, Qt.Key_Down):
                keys = list(self.buttons.values())
                delta = 1 if event.key() == Qt.Key_Down else -1
                target = keys[(keys.index(widget) + delta) % len(keys)]
                target.setFocus(Qt.TabFocusReason)
                target.click()
                return True
        return super().eventFilter(widget, event)

    def refresh_language(self):
        from ..chat.gallery import Gallery

        self.w.scene_sign.index = -1
        self.w.refresh()
        self.w.refresh_theme()
        self.w.compose.attachments.refresh_language()
        for gallery in self.w.conversation.findChildren(Gallery):
            gallery.refresh_language()
        self.w._refresh_shortcuts()
        self.w.sidebar.refresh_shortcuts()
        self.refresh_theme()

    def refresh_theme(self):
        self._fit()
        self._style()
        self.mark.setPixmap(icon("mark", 25).pixmap(25))
        for page in self.pages.values():
            page.refresh_ui()
        for glyph in self.findChildren(QLabel, "settingsGlyph"):
            name = glyph.property("symbol")
            glyph.setPixmap(icon(name, 20, "#ffffff" if name in ("dingtalk", "weixin") else "fg").pixmap(20))

    def _style(self):
        align = "center" if self.compact else "left"
        padding = 0 if self.compact else 10
        self.setStyleSheet(f"""
            QFrame#settingsNav {{ background: {color("side")}; }}
            QFrame#settingsRule {{ background: {color("line")}; border: none; }}
            QFrame#settingsNav QPushButton {{
                background: transparent; color: {color("sideText")}; border-radius: 9px;
                text-align: {align}; padding: 0 {padding}px; font-size: 14px;
            }}
            QFrame#settingsNav QPushButton#serverIndicator {{ font-size: 12px; color: {color("muted")}; }}
            QFrame#settingsNav QPushButton:hover {{ background: {color("hover")}; }}
            QFrame#settingsNav QPushButton:pressed {{ background: {color("pressed")}; }}
            QFrame#settingsNav QPushButton:checked {{
                color: {color("accent")}; background: {color("selection")}; font-weight: 600;
            }}
            QFrame#settingsNav QPushButton[focusVisible=true]:focus {{ border: 1px solid {color("focus")}; }}
            QLabel[note=true] {{ font-size: 13px; color: {color("muted")}; }}
            QLabel#settingsGlyph {{ background: {color("soft")}; border-radius: 10px; }}
            QLabel#settingsGlyph[symbol="dingtalk"] {{ background: #197ced; }}
            QLabel#settingsGlyph[symbol="weixin"] {{ background: #08b76a; }}
            QFrame#addressBar {{ background: {color("code")}; border-radius: 9px; }}
            QFrame#follow {{ background: {color("soft")}; border-radius: 10px; }}
            QFrame#follow QPushButton {{ font-size: 13px; padding: 5px 12px; background: transparent; }}
            QFrame#follow QPushButton:hover {{ background: {color("active")}; }}
            QFrame#follow QPushButton:checked {{
                background: {color("bg")}; border: 1px solid {color("fieldEdge")}; font-weight: 600;
            }}
            QFrame#follow QPushButton[focusVisible=true]:focus {{ border: 1px solid {color("focus")}; }}
            QFrame#limitStepper {{ border: 1px solid {color("fieldEdge")}; border-radius: 9px; }}
            QLineEdit#agentLimit {{ border: none; padding: 0; background: transparent; }}
            QLineEdit#agentLimit:focus {{ background: {color("soft")}; }}
            QFrame#limitStepper[invalid=true] {{ border-color: {color("error")}; }}
            QFrame#limitStepper QToolButton {{ border-radius: 6px; }}
        """)

    def reject(self):
        for key, page in tuple(self.pages.items()):
            if hasattr(page, "can_close") and not page.can_close():
                self.select(key)
                target = page.focusProxy()
                if key == "general":
                    page.ensureWidgetVisible(page.limit, 0, 12)
                    target = page.limit.field
                if target is None or not target.isEnabled() or not target.isVisible():
                    target = self.buttons[key]
                if sys.platform == "darwin" and self.isVisible():
                    if self.isMinimized():
                        self.showNormal()
                    self.raise_()
                    self.activateWindow()
                target.setFocus(Qt.OtherFocusReason)
                if key == "general" and target is page.limit.field:
                    # Switching pages can settle the scroll range on the next turn.
                    def reveal_limit():
                        if page.isVisible() and self.focusWidget() is target:
                            page.ensureWidgetVisible(target, 0, 12)
                    QTimer.singleShot(0, page, reveal_limit)
                return
        super().reject()

    def _detach(self):
        self.w.s.changed.disconnect(self._status)
        self._settle.stop()
        s = self.w.s
        for signal in (s.changed, s.profileRefreshChanged, s.quotaChanged):
            signal.disconnect(self._queue_refresh_check)
        for page in self.pages.values():
            if hasattr(page, "detach"):
                page.detach()
