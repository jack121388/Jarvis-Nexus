"""Project tools and individual agent details in the workspace."""

from PySide6.QtCore import QSignalBlocker, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout, QSizePolicy, QStackedWidget, QTabBar, QVBoxLayout, QWidget,
)

from ..i18n import bind, tr
from ..design import icon, tool
from .files import Files
from .review import Review, _has_comment
from .tasks import Tasks


class Workspace(QWidget):
    mode_changed = Signal(str)
    _modes = ("files", "review", "tasks")

    def __init__(self, w):
        super().__init__(w)
        self.setObjectName("workspace")
        self.setMinimumWidth(350)
        bind(self, 'accessibleName', "项目工作区")
        self.w = w
        self.mode = "files"
        self._return_tool = None
        self.tabs = QTabBar()
        bind(self.tabs, 'accessibleName', "工作区视图")
        self.tabs.setDocumentMode(True)
        self.tabs.setDrawBase(False)
        self.tabs.setExpanding(False)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.ElideNone)
        self.tabs.setStyleSheet("QTabBar::tab { min-width: 24px; padding: 7px 2px; }")
        self.tabs.setIconSize(QSize(16, 16))
        self.tabs.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.tabs.setCursor(Qt.CursorShape.PointingHandCursor)
        for glyph in ("files", "diff", "terminal"):
            self.tabs.addTab(icon(glyph, 16), "")
        self._set_mode_labels()
        self.setFocusProxy(self.tabs)

        top = self._top = QHBoxLayout()
        top.setContentsMargins(10, 8, 10, 8)
        top.setSpacing(4)
        top.addWidget(self.tabs)
        self.notice_slot = QWidget()
        top.addWidget(self.notice_slot, 1)
        self._close = tool("x", "", w.close_panel)
        bind(self._close, "toolTip", "关闭项目工作区")
        bind(self._close, "accessibleName", "关闭项目工作区")
        top.addWidget(self._close)

        # Keep each page alive while hidden so switching views preserves drafts.
        self.stack = QStackedWidget()
        self.stack.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.files, self.review, self.tasks = Files(w), Review(w), Tasks(w)
        for page in (self.files, self.review, self.tasks):
            self.stack.addWidget(page)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addLayout(top)
        layout.addWidget(self.stack, 1)
        self.tabs.currentChanged.connect(self._activate)
        self.tabs.tabCloseRequested.connect(self._close_agent)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_tabs()

    def _set_mode_labels(self):
        # Measure the full labels again, even if the old language was icon-only.
        self._label_width = 0
        self._labels = (tr("侧边栏"), tr("审阅"), tr("任务"))
        for index, label in enumerate(self._labels):
            self.tabs.setTabText(index, label.replace("&", "&&"))
            self.tabs.setTabToolTip(index, label)
            self.tabs.setAccessibleTabName(index, label)

    def refresh_language(self):
        self._set_mode_labels()
        for index in range(len(self._modes), self.tabs.count()):
            # Only the loading placeholder belongs to the app. Preserve the
            # full employee name and any disambiguating number on every tab.
            name = self.tabs.accessibleTabName(index)
            if name:
                close = self.tabs.tabButton(index, QTabBar.RightSide)
                close.setAccessibleName(tr("关闭 ") + name)
            else:
                self.tabs.setTabText(index, tr("子 Agent"))
        self._fit_tabs()

    def _fit_tabs(self):
        # Reserve room for the workspace close button. Compact project tools
        # first, then scroll whole agent names instead of clipping every tab.
        margin = self._top.contentsMargins()
        room = self.width() - margin.left() - margin.right() - self._close.width() - 2 * self._top.spacing()
        full = self.tabs.sizeHint().width() + self._label_width
        compact = full > room
        if compact != bool(self._label_width):
            for i, label in enumerate(self._labels):
                self.tabs.setTabText(i, "" if compact else label.replace("&", "&&"))
            self._label_width = full - self.tabs.sizeHint().width() if compact else 0

    def attach_agents(self, agents):
        # Only the selected detail follows the live feed. The list stays in its
        # own column and the other tabs retain keys rather than duplicate views.
        self._detail = agents.detail_page
        self.stack.addWidget(self._detail)
        self._detail.title_changed.connect(self._title)
        agents.cleared.connect(self._clear_agents)
        self.w.s.projects_removed.connect(self._prune_agents)

    def _agent_index(self, key):
        return next((i for i in range(len(self._modes), self.tabs.count())
                     if self.tabs.tabData(i) == key), -1)

    def _agent_tab(self, key):
        index = self._agent_index(key)
        if index < 0:
            index = self.tabs.addTab(tr("子 Agent"))
            self.tabs.setTabData(index, key)
            close = tool("x", "", lambda: self._close_agent(self._agent_index(key)))
            bind(close, "toolTip", "关闭详情")
            bind(close, "accessibleName", "关闭详情")
            close.setIcon(icon("x", 13, "muted"))
            close.setFixedSize(21, 21)
            self.tabs.setTabButton(index, QTabBar.RightSide, close)
            self._fit_tabs()
        return index

    def _title(self, chat, agent_id, name, tooltip):
        index = self._agent_index((chat, agent_id))
        if index < 0:
            return
        base = self.tabs.fontMetrics().elidedText(name or tr("子 Agent"), Qt.ElideRight, 90)
        others = {self.tabs.tabText(i) for i in range(self.tabs.count()) if i != index}
        title = base.replace("&", "&&")
        number = 1
        while title in others:
            number += 1
            title = f"{base} {number}".replace("&", "&&")
        if self.tabs.tabText(index) != title:
            self.tabs.setTabText(index, title)
            self._fit_tabs()
        self.tabs.setTabToolTip(index, tooltip)
        accessible = name if number == 1 else f"{name} {number}"
        self.tabs.setAccessibleTabName(index, accessible)
        self.tabs.tabButton(index, QTabBar.RightSide).setAccessibleName(tr("关闭 ") + accessible)

    def _prune_agents(self, _projects, chats):
        # Close background tabs first so a replacement is never selected
        # from the deleted project. The same worker id can span two chats.
        active = self.tabs.tabData(self.tabs.currentIndex())
        for i in reversed(range(len(self._modes), self.tabs.count())):
            key = self.tabs.tabData(i)
            if key != active and key[0] in chats:
                self._close_agent(i)
        if active and active[0] in chats:
            self._close_agent(self.tabs.currentIndex(), focus=False)

    def _close_agent(self, index, *, focus=True):
        key = self.tabs.tabData(index)
        if not key:
            return
        active = index == self.tabs.currentIndex()
        with QSignalBlocker(self.tabs):
            self.tabs.removeTab(index)
            if active:
                if self.tabs.count() > len(self._modes):
                    self.tabs.setCurrentIndex(min(index, self.tabs.count() - 1))
                else:
                    self.tabs.setCurrentIndex(self._return_tool or 0)
        self._fit_tabs()
        if active:
            if self.tabs.count() == len(self._modes) and self._return_tool is None:
                self.w.close_panel(animate=focus)
            else:
                self._activate(self.tabs.currentIndex())
                if focus:
                    self.tabs.setFocus()
        self._detail.forget(*key)

    def _clear_agents(self):
        # Drop labels as well as bodies when the connection identity changes.
        with QSignalBlocker(self.tabs):
            while self.tabs.count() > len(self._modes):
                self.tabs.removeTab(self.tabs.count() - 1)
        self._fit_tabs()
        if self.mode == "agents":
            self.w.close_panel(animate=False)

    def leave_detail(self):
        if self.mode == "agents":
            # Hiding the workspace keeps the tabs, without fetching a project
            # view or following an agent that is no longer on screen.
            index = self._return_tool or 0
            with QSignalBlocker(self.tabs):
                self.tabs.setCurrentIndex(index)
            self.mode = self._modes[index]
            self.stack.setCurrentIndex(index)
            self._detail.deactivate()
            self.mode_changed.emit(self.mode)

    def _activate(self, index, *args, opening=False):
        key = self.tabs.tabData(index)
        mode = "agents" if key else self._modes[index]
        changed = mode != self.mode
        if key and changed:
            self._return_tool = None if opening else self.stack.currentIndex()
        elif not key and self.mode == "agents":
            self._detail.deactivate()
        self.mode = mode
        if key:
            self.stack.setCurrentWidget(self._detail)
            self._detail.activate(*key)
        else:
            self.stack.setCurrentIndex(index)
            self.stack.currentWidget().activate(*args)
        if changed:
            self.mode_changed.emit(mode)

    def show_mode(self, mode, *args, opening=False):
        index = self._agent_tab(args) if mode == "agents" else self._modes.index(mode)
        # Opening a specific turn or location must not first load the default.
        with QSignalBlocker(self.tabs):
            self.tabs.setCurrentIndex(index)
        self._activate(index, *args, opening=opening)

    def refresh(self):
        if self.isVisible():
            self.stack.currentWidget().refresh()

    def find_in_panel(self):
        return self.isVisible() and self.stack.currentWidget().find_in_panel()

    def save_current(self):
        return self.isVisible() and self.mode == "files" and self.files.save_current()

    def can_close(self):
        if self.files.recovery_locked():
            # One count-only prompt also covers comments still attached to a live project.
            comments = sum(_has_comment(view) for view, _ in self.review._documents.values())
            return self.files.can_close(locked_comments=comments)
        return self.files.can_close() and self.review.can_close()
