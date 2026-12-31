"""Modeless native resource window. Panels keep selection while hidden."""
from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import QSettings, QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel,
                               QSizePolicy, QStackedWidget, QTabBar, QVBoxLayout)

from ..design import color, icon
from ..i18n import tr
from .labels import role_name


_TABS = {
    "files": ("文件", "folder"), "transfers": ("传输", "transfer"), "index": ("搜索", "search"),
    "clipboard": ("剪贴板", "copy"), "stats": ("监控", "activity"), "power": ("电源", "lightning"),
}
_ROUTE = {"direct": "直连", "relay": "中继", "connected": "已连接", "server": "经服务器",
          "offline": "离线", "denied": "未授权", "unsupported": "不可用"}


def _page(kind):
    if kind == "files":
        from .browser import Page
    elif kind == "transfers":
        from .transfers import Page
    elif kind == "stats":
        from .stats import Page
    elif kind == "power":
        from .power import Page
    elif kind == "clipboard":
        from .clipboard import Page
    elif kind == "index":
        from .index import Page
    else:
        raise ValueError("Unknown resource tool")
    return Page


class Shell(QDialog):
    def __init__(self, hub):
        super().__init__(hub.window, Qt.Window | Qt.WindowTitleHint | Qt.WindowSystemMenuHint
                         | Qt.WindowMinMaxButtonsHint | Qt.WindowCloseButtonHint)
        self.hub = hub
        self.setObjectName("deviceResources")
        self.setModal(False)
        self.setSizeGripEnabled(True)
        self.setMinimumSize(670, 550)
        self.resize(QSize(1120, 770).boundedTo(hub.window.screen().availableGeometry().size()))
        rect = QSettings().value("resources/geometry")
        if rect:
            self.restoreGeometry(rect)
        self.pages = {}
        self.kind, self.role = "", hub.role
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)
        bar = QHBoxLayout()
        self.tabs = QTabBar()
        self.tabs.setDocumentMode(True)
        self.tabs.setDrawBase(False)
        self.tabs.setExpanding(False)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setIconSize(QSize(16, 16))
        self.tabs.setElideMode(Qt.ElideRight)
        self.tabs.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        for key in _TABS:
            self.tabs.addTab("")
        self.tabs.currentChanged.connect(self._tab)
        bar.addWidget(self.tabs, 1)
        self.devices = QComboBox()
        self.devices.setMinimumWidth(126)
        self.devices.setMaximumWidth(225)
        self.devices.activated.connect(self._pick)
        bar.addWidget(self.devices)
        layout.addLayout(bar)
        self.warning = QLabel()
        self.warning.setWordWrap(True)
        self.warning.setTextFormat(Qt.PlainText)
        layout.addWidget(self.warning)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)
        self.info = QLabel()
        self.info.setTextFormat(Qt.PlainText)
        self.info.setWordWrap(True)
        self.info.setMaximumHeight(65)
        self.info.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        layout.addWidget(self.info)
        self._timer = QTimer(self, singleShot=True, interval=4500)
        self._timer.timeout.connect(self._status)
        self.hub.changed.connect(self._update)
        self.refresh_language()
        self.refresh_theme()

    def _tab(self, i):
        self.activate(list(_TABS)[i])

    def _pick(self, i):
        self.activate(self.kind, self.devices.itemData(i))

    def activate(self, kind, role=""):
        if kind not in _TABS:
            return
        explicit = role in self.hub.roles()
        first = kind not in self.pages
        if explicit:
            self.role = role
        if first:
            page = _page(kind)(self.hub, self)
            self.pages[kind] = page
            self.stack.addWidget(page)
        self.kind = kind
        page = self.pages[kind]
        with QSignalBlocker(self.tabs):
            self.tabs.setCurrentIndex(list(_TABS).index(kind))
        self._timer.stop()
        self._update()
        # These pages probe on show. Set the intended device before the
        # hidden page becomes visible, so it never probes a previous device.
        if kind in ("stats", "power"):
            page.select(self.role)
        self.stack.setCurrentWidget(page)
        # Re-entering a tab must preserve the chosen transfer and clipboard
        # recipient. Only a deliberate device request overrides them.
        if kind == "index" or (kind in ("files", "transfers", "clipboard") and (explicit or first)):
            page.select(self.role)
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def _update(self):
        roles = self.hub.roles()
        previous = self.role
        if self.role not in roles:
            self.role = self.hub.role
        with QSignalBlocker(self.devices):
            self.devices.clear()
            for role, online in roles.items():
                glyph = {"mac": "laptop", "windows": "desktop", "server": "server"}[role]
                self.devices.addItem(icon(glyph, 16, "ok" if online else "subtle"), role_name(role), role)
            self.devices.setCurrentIndex(self.devices.findData(self.role))
        self.devices.setVisible(self.kind in ("stats", "power", "index"))
        if self.role != previous and self.kind in ("stats", "power", "index"):
            self.pages[self.kind].select(self.role)
        self.warning.setVisible(not self.hub.host.enabled)
        if not self._timer.isActive():
            self._status()

    def _status(self):
        rows = []
        for role, available in self.hub.roles().items():
            route = self.hub.route(role)
            note = tr(_ROUTE.get(route, "不可用"))
            if available and role == self.hub.role:
                note = tr("本机")
            elif available and role == "server":
                note = tr("已连接")
            elif not available and self.hub.last_seen(role):
                when = datetime.fromtimestamp(self.hub.last_seen(role))
                note += " " + tr("上次在线 {}", when.strftime("%m-%d %H:%M"))
            rows.append(role_name(role) + " · " + note)
        self.info.setText("     ".join(rows))
        self.info.setToolTip(self.info.text())

    def notify(self, text):
        self.info.setText(text)
        self.info.setToolTip(text)
        self._timer.start()

    def refresh_language(self):
        self.setWindowTitle(tr("设备资源") + " · Jarvis")
        self.devices.setAccessibleName(tr("选择设备"))
        self.tabs.setAccessibleName(tr("设备资源"))
        self.warning.setText(tr("请在“设置 → 设备与权限”中允许共享，然后返回此窗口。"))
        for i, (label, _) in enumerate(_TABS.values()):
            self.tabs.setTabText(i, tr(label))
            self.tabs.setTabToolTip(i, tr(label))
        for page in self.pages.values():
            page.refresh_language()
        self._timer.stop()
        self._update()

    def refresh_theme(self):
        for i, (_, glyph) in enumerate(_TABS.values()):
            self.tabs.setTabIcon(i, icon(glyph, 16, "sideText"))
        self.tabs.setStyleSheet(
            "QTabBar::tab { padding: 8px 10px; border-radius: 7px; margin: 0px 1px; }"
            "QTabBar::tab:hover { background: " + color("hover") + "; }"
            "QTabBar::tab:selected { background: " + color("active") + "; font-weight: 600; }"
            "QTabBar::tab:focus { color: " + color("accent") + "; }")
        self.info.setStyleSheet("color:" + color("muted") + "; font-size:12px;")
        self.warning.setStyleSheet("color:" + color("permission") + ";")
        self._update()
        for page in self.pages.values():
            if hasattr(page, "refresh_theme"):
                page.refresh_theme()
            else:
                page.update()

    def hideEvent(self, event):
        QSettings().setValue("resources/geometry", self.saveGeometry())
        super().hideEvent(event)

    def shutdown(self):
        self._timer.stop()
        for page in self.pages.values():
            if hasattr(page, "shutdown"):
                page.shutdown()
        self.close()
        self.deleteLater()
