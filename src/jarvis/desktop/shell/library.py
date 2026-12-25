"""Native conversation search and archive."""
from datetime import datetime
import re

from PySide6.QtCore import QEvent, QItemSelectionModel, QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetrics, QInputMethodEvent
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QLayout, QLineEdit, QListWidget,
    QListWidgetItem, QPushButton, QStyle, QStyledItemDelegate, QTabBar, QVBoxLayout,
)

from ..i18n import bind, labels, project_name, tr, translated
from ..services import changes
from ..design import ProjectLabels, color, icon, project_text, protect_ime, tool
from .chat_groups import chat_status, chat_title, project_chat


_SOURCE = labels({"prompt": "提问", "answer": "回复", "proposal": "计划", "steer": "补充指令",
           "question": "问题", "reply": "回答"})
_COMMANDS = (
    ("new", "新对话", "write"), ("project", "新建项目", "folderPlus"),
    ("archive", "已归档", "archive"),
    ("files", "项目文件", "files"), ("review", "查看改动", "diff"),
    ("tasks", "任务详情", "activity"), ("agents", "子 Agent", "branch"),
    ("limits", "使用额度", "activity"),
    ("devices", "设备连接", "desktop"), ("settings", "设置", "gear"),
    ("compact", "压缩上下文", "compact"), ("outline", "对话目录", "outline"),
    ("find", "在当前对话中查找", "search"), ("recall", "提问历史", "history"),
    ("export", "导出项目", "download"),
    ("history", "提交历史", "history"), ("commit", "提交改动", "commit"),
    ("connection", "服务器连接与登录", "desktop"), ("shortcuts", "快捷键", "gear"),
)

_GLYPHS = {
    "back": "back", "forward": "forward", "previous": "left", "next": "right",
    "projects": "folder", "quick": "search", "tree": "files", "file_search": "search",
    "sidebar": "panel", "attention": "unread", "plan": "plan", "effort": "activity",
    "model": "auto", "archive_chat": "archive",
    "unread": "unread", "rename": "write", "pin": "pin",
}
_ALIASES = {
    "new": "new chat 新建会话", "project": "new project create folder 创建项目",
    "projects": "open project switch 项目切换", "quick": "open file",
    "agents": "subagent subagents 子agent 子任务 协作",
    "tree": "file tree", "file_search": "search files", "review": "diff changes 审阅",
    "pin": "chat 固定", "rename": "rename chat 改名", "archive": "archived chats",
    "archive_chat": "archive chat", "unread": "mark unread",
    "model": "select model 切换模型", "effort": "reasoning 推理",
    "plan": "plan mode", "shortcuts": "keyboard 快捷键", "settings": "preferences 偏好",
    "connection": "login", "recall": "prompt history",
}
_CHAT_ACTIONS = {"archive_chat", "rename", "unread", "pin"}


def _commands(keys, query, chat, *, unscoped=False):
    # Keep application commands without a shortcut alongside the keymap actions.
    by_id = {c.id: c for c in keys.commands} if keys else {}
    entries = {key: (name, glyph) for key, name, glyph in translated(_COMMANDS)}
    if unscoped:
        del entries["export"]
        entries["files"] = tr("文件"), "files"
    for key, glyph in _GLYPHS.items():
        if key in by_id and (key not in _CHAT_ACTIONS or chat):
            entries[key] = by_id[key].label, glyph
    query = query.lstrip("/>").strip()
    terms = query.split()
    matches = []
    for key, (name, glyph) in entries.items():
        command = by_id.get(key)
        label = command.label if command else name
        if key == "pin":
            label = tr("取消置顶当前对话") if chat.get("pinned") else tr("置顶当前对话")
            name = "unpin" if chat.get("pinned") else ""
        hint = keys.display(key) if command else ""
        text = " ".join((key, label, name, _ALIASES.get(key, ""), hint)).casefold()
        if all(word in text for word in terms):
            rank = 0 if query and query in (key, key.replace("_", " "), label.casefold(), hint.casefold()) else 1
            group = command.group if command else tr("命令")
            matches.append((rank, (("command", key), label, group, glyph, False, hint)))
    return [row for _, row in sorted(matches, key=lambda match: match[0])]


def _command_issue(w, origin, chat, action):
    if getattr(w, "_locked", False) or getattr(w.s, "authorization_lost", False):
        return tr("请重新验证设备后再执行命令")
    if action not in _CHAT_ACTIONS | {"compact", "plan", "model", "effort", "recall"}:
        return ""
    if origin != (w.s.pid, w.s.cid) or w.s.loading:
        return tr("当前对话已变化，请重新打开命令菜单")
    if action in _CHAT_ACTIONS:
        current = w.s.chat()
        if not current or current.get("archived") or not w.s.online:
            return tr("请确认对话仍可用且设备已连接")
        field = {"rename": "title", "pin": "pinned", "archive_chat": "archived"}.get(action)
        if field and changes.version(current, field) != changes.version(chat, field):
            return tr("对话状态已改变，请重新核对后操作")
        if action == "pin" and bool(current.get("pinned")) != bool(chat.get("pinned")):
            return tr("置顶状态已变化，请重新打开命令菜单")
    return ""


def _brief(state):
    queue = tr("待发{}", state.queued) if state.queued else ""
    if state.paused:
        queue += tr("(暂停)") if queue else tr("队列暂停")
    elif state.review:
        queue += tr("(待核对)") if queue else tr("队列待核对")
    steer = tr("引导{}", state.steering) if state.steering else state.steer
    return "  ".join(filter(None, (state.short or state.task, queue, steer)))


def _describe(item, title, note, unread, status=None):
    headline = re.sub(r"[\r\n\t\u2028\u2029]", " ", title)
    item.setText(headline + "\n" + note)
    item.setToolTip(title + "\n" + note)
    item.setData(Qt.ItemDataRole.AccessibleTextRole, (tr("未读 · ") if unread else "") + headline + " · " + note)
    if status:
        item.setData(Qt.ItemDataRole.UserRole + 3, status)


def _headline(metrics, text, query, width):
    """Reserve room for the actual match before shortening either side."""
    right = Qt.TextElideMode.ElideRight
    hit = re.search(re.escape(query), text, re.IGNORECASE) if query else None
    if not hit:
        return metrics.elidedText(text, right, width), "", ""
    prefix, word, suffix = text[:hit.start()], hit[0], text[hit.end():]
    room = width - metrics.horizontalAdvance(word)
    if room < 0:
        label = metrics.elidedText(word, right, width)
        return label, "", label.removesuffix("…")
    left = max(room // 2, room - metrics.horizontalAdvance(suffix))
    prefix = metrics.elidedText(prefix, Qt.TextElideMode.ElideLeft, left)
    suffix = metrics.elidedText(suffix, right, room - metrics.horizontalAdvance(prefix))
    return prefix + word + suffix, prefix, word


class _ProjectOption(QStyledItemDelegate):
    """Shorten only the painted name so keyboard lookup still uses the original."""

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if index.row() > 0 and option.rect.width() > 0:
            option.text = project_text(option.text, self.projects, option.fontMetrics, option.rect.width() - 10)


def _detail(note, status, projects, metrics, width):
    if not status or metrics.horizontalAdvance(note) <= width:
        return metrics.elidedText(note, Qt.ElideRight, width), ""
    summary, brief, project, tail = status
    # Preserve the task status before budgeting space for the name.
    sep = "  ·  "
    minimum = min(metrics.horizontalAdvance(project), metrics.horizontalAdvance(tr("项目…名称")))
    for state in (summary, brief):
        head = state + sep
        room = width - metrics.horizontalAdvance(head) - 1
        if project and room >= minimum:
            end = sep + tail
            if room - metrics.horizontalAdvance(end) < max(minimum, room // 2):
                end = ""
            label = project_text(project, projects, metrics, room - metrics.horizontalAdvance(end))
            return head + label + end, ""
    # A busy queue may use the entire detail line. Move the project up instead.
    state = summary if metrics.horizontalAdvance(summary) <= width else brief
    return metrics.elidedText(state, Qt.ElideRight, width), project


class _Row(QStyledItemDelegate):
    query = ""
    commands_only = False

    def sizeHint(self, option, index):
        lines = 1 if self.commands_only else 2
        return QSize(100, option.fontMetrics.height() * lines + 16)

    def paint(self, painter, option, index):
        painter.save()
        selected = option.state & QStyle.StateFlag.State_Selected
        if selected or option.state & QStyle.StateFlag.State_MouseOver:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(color("active" if selected else "hover")))
            painter.drawRoundedRect(option.rect.adjusted(1, 1, -1, -1), 7, 7)
        rect = option.rect
        index.data(Qt.ItemDataRole.DecorationRole).paint(
            painter, rect.left() + 11, rect.center().y() - 9, 18, 18)
        title, _, note = index.data().partition("\n")
        area = rect.adjusted(40, 0, -10, 0)
        font = QFont(option.font)
        hint = index.data(Qt.ItemDataRole.UserRole + 2)
        if hint:
            font.setPixelSize(max(12, option.fontMetrics.height() - 7))
            painter.setFont(font)
            metrics = QFontMetrics(font)
            width = metrics.horizontalAdvance(hint) + 12
            if width < area.width() - 72:
                badge = area.adjusted(area.width() - width, 0, 0, 0)
                badge.setHeight(metrics.height() + 4)
                badge.moveTop(rect.center().y() - badge.height() // 2)
                painter.setPen(QColor(color("border")))
                painter.setBrush(QColor(color("side")))
                painter.drawRoundedRect(badge, 5, 5)
                painter.setPen(QColor(color("muted")))
                painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, hint)
                area.setRight(badge.left() - 10)
            font = QFont(option.font)
        detail_font = QFont(font)
        detail_font.setBold(False)
        detail_font.setPixelSize(max(12, option.fontMetrics.height() - 7))
        small = QFontMetrics(detail_font)
        status = index.data(Qt.ItemDataRole.UserRole + 3)
        detail, project = _detail(note, status, self.projects, small, area.width())
        font.setBold(bool(index.data(Qt.ItemDataRole.UserRole + 1)))
        painter.setFont(font)
        height = rect.height() // 2
        line = area if self.commands_only else area.adjusted(0, 3, 0, -height + 3)
        metrics = QFontMetrics(font)
        if project:
            tag = project_text(project, self.projects, small, line.width() // 2)
            painter.setFont(detail_font)
            painter.setPen(QColor(color("muted")))
            painter.drawText(line, Qt.AlignRight | Qt.AlignVCenter, tag)
            painter.setFont(font)
            line.adjust(0, 0, -small.horizontalAdvance(tag) - 10, 0)
        key = index.data(Qt.ItemDataRole.UserRole)
        if key and key[0] == "project":
            compact = project_text(title, self.projects, metrics, line.width())
            if self.query.casefold() in compact.casefold():
                title = compact
        label, prefix, word = _headline(metrics, title, self.query, line.width())
        if word:
            x = area.left() + metrics.horizontalAdvance(prefix)
            painter.fillRect(x, line.center().y() - metrics.height()//2,
                             metrics.horizontalAdvance(word), metrics.height(),
                             QColor(color("selection")))
        painter.setPen(QColor(color("fg")))
        painter.drawText(line, Qt.AlignmentFlag.AlignVCenter, label)
        if self.commands_only:
            painter.restore()
            return
        painter.setFont(detail_font)
        painter.setPen(QColor(color("muted")))
        painter.drawText(area.adjusted(0, height - 3, 0, -3), Qt.AlignmentFlag.AlignVCenter, detail)
        painter.restore()


class _Results(QListWidget):
    _drag_epoch = None

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_epoch = self.window()._selection_epoch

    def mouseMoveEvent(self, event):
        if self._drag_epoch is None or not event.buttons() & Qt.MouseButton.LeftButton:
            return super().mouseMoveEvent(event)
        # Continue a native drag unless the selection changed outside this gesture.
        owner = self.window()
        if self._drag_epoch == owner._selection_epoch:
            super().mouseMoveEvent(event)
            self._drag_epoch = owner._selection_epoch

    def selectionCommand(self, index, event=None):
        # Qt may defer selection until release. Never undo a later choice.
        if (event is not None and event.type() == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.LeftButton
                and self._drag_epoch is not None and self._drag_epoch != self.window()._selection_epoch):
            return QItemSelectionModel.SelectionFlag.NoUpdate
        return super().selectionCommand(index, event)


class _Library(QDialog):
    def __init__(self, window, mode):
        super().__init__(window)
        commands = mode == "commands"
        if commands:
            mode = "search"
        self.w, self.s, self.mode = window, window.s, mode
        self.keys = getattr(window, "keys", None)
        self.origin = self.s.pid, self.s.cid
        self.chat = dict(self.s.chat()) if self.s.cid else {}
        self.setWindowTitle({"archive": tr("已归档"), "search": tr("搜索")}[mode])
        self.setObjectName(mode + "Dialog")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        available = self.screen().availableGeometry()
        self.resize(min(640, available.width() - 40), min(530, available.height() - 80))
        self.closed = self.composing = self.pending = self.writing = False
        self._selected = self._press = self._held = self._visit = None
        self._archive_notice = ""
        self._selection_epoch = 0
        self.cursor = self.error = ""
        self.hits = []
        self.ticket = 0
        self.shown = []
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._fetch)
        self.finished.connect(self._finish)

        layout = self._archive_layout() if mode == "archive" else QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 16)
        layout.setSpacing(10)
        self.input = QLineEdit()
        self.input.setObjectName("libraryQuery")
        self.input.setClearButtonEnabled(True)
        self.input.setMaxLength(140)
        self.input.setPlaceholderText({"search": tr("搜索对话、项目、消息或命令"),
                                       "archive": tr("搜索已归档的对话和消息")}[mode])
        self.input.textChanged.connect(self._reset)
        layout.addWidget(self.input)
        bar = QHBoxLayout()
        self.tabs = QTabBar()
        bind(self.tabs, 'accessibleName', "结果类型")
        self.tabs.setExpanding(False)
        self.tabs.setDrawBase(False)
        for title in (tr("全部"), tr("消息"), tr("对话")):
            self.tabs.addTab(title)
        if mode == "search":
            self.tabs.addTab(tr("命令"))
        if commands:
            self.tabs.setCurrentIndex(3)
        bar.addWidget(self.tabs)
        bar.addStretch()
        self.projects = QComboBox()
        bind(self.projects, 'accessibleName', "按项目筛选")
        self.projects.setMaximumWidth(200)
        self.projects.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.projects.setMinimumContentsLength(9)
        self.projects.addItem(tr("全部项目"), "")
        self._project_ids = set()
        self._labels = ProjectLabels()
        options = _ProjectOption(self.projects)
        options.projects = self._labels
        self.projects.setItemDelegate(options)
        self.projects.setLabelDrawingMode(QComboBox.LabelDrawingMode.UseDelegate)
        self.projects.view().setProperty("wrapItemTips", True)
        self.projects.currentTextChanged.connect(self.projects.setToolTip)
        bar.addWidget(self.projects)
        layout.addLayout(bar)
        self.results = _Results(self)
        self.results.setObjectName("libraryResults")
        self.results.setAccessibleName(self.windowTitle() + tr("结果"))
        self.results.setItemDelegate(_Row(self.results))
        self.results.itemDelegate().projects = self._labels
        self.results.setMouseTracking(True)
        self.results.setUniformItemSizes(True)
        self.results.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.results.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.results.itemPressed.connect(self._pressed)
        self.results.itemClicked.connect(self._clicked)
        layout.addWidget(self.results, 1)
        self.empty = QLabel()
        self.empty.setProperty("muted", True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.empty, 1)
        bottom = QHBoxLayout()
        self.status = QLabel()
        self.status.setProperty("muted", True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        bottom.addWidget(self.status, 1)
        self.open_row = QPushButton(tr("恢复并打开") if mode == "archive" else tr("打开"))
        self.open_row.setProperty("primary", True)
        self.open_row.setAutoDefault(False)
        for widget in (self.input, self.results, self.open_row):
            widget.installEventFilter(self)
        protect_ime(self.input)
        self.open_row.pressed.connect(self._pressed)
        self.open_row.clicked.connect(self._clicked)
        bottom.addWidget(self.open_row)
        layout.addLayout(bottom)
        self.tabs.currentChanged.connect(self._reset)
        self.projects.currentIndexChanged.connect(self._reset)
        self.results.itemSelectionChanged.connect(self._selection_changed)
        self.s.projects_removed.connect(self._projects_removed)
        self.s.changed.connect(self._draw)
        if self.keys and mode == "search":
            self.keys.changed.connect(self._draw)
        self._reset()
        self.input.setFocus()

    def _archive_layout(self):
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        # Paint the dimmer even on layered windows. Zero-alpha pixels pass clicks through.
        self.setAttribute(Qt.WA_NoSystemBackground, False)
        self.setAttribute(Qt.WA_StyledBackground)
        self.setStyleSheet(
            "QDialog#archiveDialog { background: rgba(0, 0, 0, 36); }"
            "QFrame#archivePanel { background: palette(window); border: 1px solid palette(mid);"
            " border-radius: 16px; }")
        outer = QVBoxLayout(self)
        # The overlay tracks its owner's bounds even before Qt processes
        # the panel's queued layout request after a resize.
        outer.setSizeConstraint(QLayout.SetNoConstraint)
        outer.setContentsMargins(18, 18, 18, 18)
        self.panel = QFrame()
        self.panel.setObjectName("archivePanel")
        self._panel_size = self.size()
        self.panel.setFixedSize(self._panel_size.boundedTo(self.w.size() - QSize(36, 36)))
        outer.addWidget(self.panel, 0, Qt.AlignCenter)
        layout = QVBoxLayout(self.panel)
        header = QHBoxLayout()
        title = QLabel(self.windowTitle())
        title.setProperty("heading", True)
        header.addWidget(title, 1)
        close = tool("close", tr("关闭已归档"), self.reject)
        close.setObjectName("archiveClose")
        header.addWidget(close)
        layout.addLayout(header)
        return layout

    def _fit_archive(self):
        self.panel.setFixedSize(self._panel_size.boundedTo(self.w.size() - QSize(36, 36)))
        self.setGeometry(self.w.geometry())

    def open(self):
        if self.mode != "archive":
            return super().open()
        # QDialog.open() creates a native sheet without window controls on macOS.
        self._fit_archive()
        self.w.installEventFilter(self)
        self.setModal(True)
        self.show()

    def mousePressEvent(self, event):
        if (self.mode == "archive" and event.button() == Qt.LeftButton
                and not self.panel.geometry().contains(event.position().toPoint())
                and not QApplication.activePopupWidget()):
            event.accept()
            self.reject()
            return
        super().mousePressEvent(event)

    def _finish(self):
        self.closed = True
        if self.mode == "archive":
            self.w.removeEventFilter(self)
        self.ticket += 1
        self.timer.stop()

    def _projects_removed(self, projects, _chats):
        if self.closed:
            return
        if self.origin[0] in projects:
            self.chat = {}
        pid = self.projects.currentData()
        with QSignalBlocker(self.projects):
            if pid in projects:
                self.projects.setCurrentIndex(0)
            for i in reversed(range(1, self.projects.count())):
                if self.projects.itemData(i) in projects:
                    self.projects.removeItem(i)
        self._project_ids.difference_update(projects)
        self.projects.setToolTip(self.projects.currentText())
        # Even an unfiltered cursor may point to a deleted turn. Discard
        # older replies, but don't select another chat on a remote deletion.
        if not pid or pid in projects:
            self._restart_search(reset=False)

    def _reset(self):
        self._visit = None
        self._archive_notice = ""
        self.query = self.input.text().strip()
        self.results.itemDelegate().query = re.sub(r"[\r\n\t\u2028\u2029]", " ", self.query)
        commands = self.tabs.currentIndex() == 3
        self.projects.setVisible(not commands)
        self.results.itemDelegate().commands_only = commands
        if self.mode == "search":
            self.setWindowTitle(tr("命令") if commands else tr("搜索"))
            self.input.setPlaceholderText(tr("按名称或快捷键查找命令") if commands else tr("搜索对话、项目、消息或命令"))
            self.results.setAccessibleName(self.windowTitle() + tr("结果"))
        self._restart_search(reset=True)

    def _restart_search(self, *, reset):
        self.ticket += 1
        self.timer.stop()
        self.hits = []
        self.error = self.cursor = ""
        self.pending = self.tabs.currentIndex() < 2 and bool(self.query)
        self._draw(reset)
        if self.pending and not self.composing:
            self.timer.start(180)

    def _fetch(self):
        self.ticket += 1
        ticket = self.ticket
        params = dict(view="messages", q=self.query,
                      archived=int(self.mode == "archive"))
        if self.projects.currentData():
            params["project"] = self.projects.currentData()
        if self.cursor:
            params["cursor"] = self.cursor
        self.pending, self.error = True, ""
        self._draw()

        def received(data):
            if ticket == self.ticket:
                self.pending = False
                self.hits.extend(data["matches"])
                self.cursor = data.get("next", "")
                self._draw()

        def failed(message):
            if ticket == self.ticket:
                self.pending, self.error = False, message
                self._draw()

        self.s.api.get("search", params, received, failed)

    def _draw(self, reset=False):
        if self.closed:
            return
        if self._visit and not self._can_visit():
            self._visit = None
        # Keep an archive selection bound to its observed revision. A refresh
        # can remove this row or change its version without changing its text.
        stale = not reset and self._selected and self._selected != self._archive_key()
        if stale and not self._visit:
            self._archive_notice = tr("对话状态已变化，请重新选择")
        index = self.tabs.currentIndex()
        query, pid = self.query.casefold(), self.projects.currentData()
        scopes = self.s.data["projects"]
        unscoped = next((p["id"] for p in scopes if p.get("unscoped")), None)
        projects = {p["id"]: project_name(p, self.s) for p in scopes if p["id"] != unscoped}
        self._labels.update({"name": name} for name in projects.values())
        self.projects.setItemText(0, tr("全部") if unscoped else tr("全部项目"))
        # Projects created elsewhere may arrive while the filter is open.
        # Append without resetting the selected project or an in-flight search.
        for key, name in projects.items():
            if key not in self._project_ids:
                self._project_ids.add(key)
                self.projects.addItem(name, key)
                self.projects.setItemData(self.projects.count() - 1, name, Qt.ToolTipRole)
            elif key == self.s.data.get("initialProject"):
                # A new or removed project can change the workspace's display name.
                row = self.projects.findData(key)
                if self.projects.itemText(row) != name:
                    self.projects.setItemText(row, name)
                    self.projects.setItemData(row, name, Qt.ToolTipRole)
        chats = [project_chat(self.s, c) for c in self.s.data["chats"]
                 if bool(c["archived"]) == (self.mode == "archive")
                 and (not pid or c["project"] == pid)]
        lookup = {c["id"]: c for c in chats}
        chats = [c for c in chats if query in chat_title(c).casefold()]
        rows = []
        if index in (1, 3):
            chats = []
        elif index == 0 and self.mode == "search":
            chats = chats[:6 if query else 10]
        summaries = {}
        for c in chats:
            state = chat_status(c)
            project = tr("无项目") if c["project"] == unscoped else projects.get(c["project"], "")
            stamp = datetime.fromtimestamp(c["updated"]).strftime("%m/%d %H:%M")
            key = ("chat", c["id"], "")
            summary = state.long
            summaries[key] = (summary, _brief(state), project, stamp)
            note = "  ·  ".join(filter(None, (summary, project, stamp)))
            unread = bool((c.get("activity") or {}).get("unread"))
            rows.append((key, chat_title(c), note, "unread" if unread else state.icon, unread))
        for hit in self.hits:
            c = lookup.get(hit["chat"])
            if c:
                source, part = hit.get("source"), hit.get("part")
                key = ("chat", c["id"], hit["turn"])
                if source in _SOURCE and type(part) is int and part >= 0:
                    key += ((source, part, self.query),)
                label = _SOURCE.get(source, tr("消息"))
                project = tr("无项目") if c["project"] == unscoped else projects.get(c["project"], "")
                title = chat_title(c)
                note = "  ·  ".join((label, project, title))
                summaries[key] = (label, label, project, title)
                rows.append((key, hit["snippet"], note, "chat", False))
        if self.cursor or self.error:
            rows.append((("more",), tr("正在加载…") if self.pending else tr("重试") if self.error else tr("加载更多"),
                         self.error or tr("查看更早的匹配消息"), "refresh" if self.error else "down", False))
        if self.mode == "search":
            if index == 0:
                for p in scopes:
                    key = p["id"]
                    if key == unscoped:
                        continue
                    name = projects[key]
                    if (not pid or key == pid) and (query in name.casefold() or query in p["name"].casefold()):
                        rows.append((("project", key), name, tr("在此项目中新建对话"), "folder", False))
            if index == 3 or (index == 0 and not pid):
                rows.extend(_commands(self.keys, query, self.chat, unscoped=bool(unscoped and self.s.pid == unscoped)))
        self.empty.setText(tr("正在搜索…") if self.pending else
                           tr("输入关键词搜索消息") if index == 1 and not query else
                           tr("暂无匹配的内容"))
        self.empty.setVisible(not rows)
        self.results.setVisible(bool(rows))
        if reset or stale or rows != self.shown:
            keep = self._key() if not reset else None
            old = self.results.currentRow()
            y = self.results.verticalScrollBar().value()
            self._selection_epoch += 1
            self.results.blockSignals(True)
            self.results.clear()
            best = 0 if reset or not self.shown else -1
            if keep and keep[0] == "more":
                best = min(old, len(rows)-1)
            for i, (key, title, note, symbol, unread, *extra) in enumerate(rows):
                item = QListWidgetItem(icon(symbol, 18), "")
                _describe(item, title, note, unread, summaries.get(key))
                item.setData(Qt.ItemDataRole.UserRole, key)
                item.setData(Qt.ItemDataRole.UserRole + 1, unread)
                if extra and extra[0]:
                    item.setData(Qt.ItemDataRole.UserRole + 2, extra[0])
                    item.setData(Qt.ItemDataRole.AccessibleDescriptionRole, extra[0])
                self.results.addItem(item)
                if key == keep and key[0] != "more":
                    best = i
            self.shown = rows
            if stale or (not reset and self._archive_notice and not keep):
                best = -1
            self.results.setCurrentRow(best if rows else -1)
            self.results.verticalScrollBar().setValue(0 if reset else y)
            self.results.blockSignals(False)
            self._selected = self._archive_key()
        self._buttons()

    def _archive_key(self):
        if self.mode == "archive":
            c = self._chat()
            if c.get("archived"):
                return (self._key(), c["project"], changes.version(c, "archived"),
                        c.get("latestTurn"), c.get("title"), c.get("pinned"))

    def _selection_changed(self):
        # A delayed mouse release can re-select the original row after a move.
        self._selection_epoch += 1
        # Assistive selection can leave the current index on the previous result.
        # Move it without selecting again or activating the row.
        selection = self.results.selectionModel()
        indexes = selection.selectedIndexes()
        if len(indexes) == 1 and indexes[0] != selection.currentIndex():
            selection.setCurrentIndex(indexes[0], QItemSelectionModel.SelectionFlag.NoUpdate)
        self._selected = self._archive_key()
        self._visit = None
        self._archive_notice = ""
        self._buttons()

    def _can_visit(self):
        return (not self.closed and self.s.online and not self.s.loading
                and not getattr(self.s, "authorization_lost", False)
                and not getattr(self.w, "_locked", False)
                and self.origin == (self.s.pid, self.s.cid))

    def _capture(self, sender, item=None):
        # A refresh may replace this row with a completely different command.
        return sender, item or self.results.currentItem(), self._selection_epoch

    def _pressed(self, item=None):
        self._press = self._held or self._capture(self.sender(), item)

    def _clicked(self, item=None):
        pressed, self._press = self._press, None
        if not pressed or self.closed or self.composing or self.writing:
            return
        sender, target, epoch = pressed
        if (epoch != self._selection_epoch or sender is not self.sender()
                or target is not self.results.currentItem()
                or (isinstance(item, QListWidgetItem) and target is not item)):
            return
        self._choose()

    def _key(self):
        current = self.results.currentIndex()
        if current.isValid() and self.results.selectionModel().selectedIndexes() == [current]:
            return current.data(Qt.ItemDataRole.UserRole)

    def _chat(self):
        key = self._key()
        if key and key[0] == "chat":
            return next((c for c in self.s.data["chats"] if c["id"] == key[1]), {})
        return {}

    def _buttons(self):
        key = self._key()
        more = bool(key and key[0] == "more")
        command = bool(key and key[0] == "command")
        issue = _command_issue(self.w, self.origin, self.chat, key[1]) if command else ""
        if self.mode == "archive" and not more and not self._can_visit():
            issue = (tr("请等待连接和对话加载完成") if not self.s.online or self.s.loading
                     else tr("当前对话已变化，请重新打开已归档列表"))
        self.open_row.setText((tr("重试") if self.error else tr("加载更多")) if more else
                              tr("执行") if command else tr("恢复并打开") if self.mode == "archive" else tr("打开"))
        self.open_row.setEnabled(bool(key) and not self.writing and not self.composing
                                 and not (more and self.pending) and not issue)
        hint = tr("↑ ↓ 选择    Enter {}    Esc 关闭", self.open_row.text()) if key else tr("Esc 关闭")
        if not key and self.results.count():
            hint = tr("请选择一项结果")
        self.status.setText(issue or self._archive_notice or
                            (tr("正在搜索消息…") if self.pending else hint))

    def _choose(self):
        key = self._key()
        if (not key or self.writing or self.closed or self.composing
                or getattr(self.w, "_locked", False) or getattr(self.s, "authorization_lost", False)):
            return
        if key[0] == "more":
            if not self.pending:
                self._fetch()
        elif key[0] == "command":
            w, origin, chat, action = self.w, self.origin, self.chat, key[1]
            if _command_issue(w, origin, chat, action):
                self._buttons()
                return
            keys = self.keys
            self.accept()
            if not keys:
                return w.run(action)

            # Finish closing this modal before opening a menu or a second dialog.
            def execute():
                issue = _command_issue(w, origin, chat, action)
                if issue:
                    w.notify(issue)
                elif action in ("files", "agents"):
                    w.run(action)
                else:
                    keys.invoke(action)

            QTimer.singleShot(0, w, execute)
        elif key[0] == "project":
            self.accept()
            self.s.select(pid=key[1])
        else:
            c = self._chat()
            if not c:
                return

            target = dict(cid=c["id"], pid=c["project"], focus=key[2])
            if len(key) > 3:
                target["match"] = key[3]
            if self.mode == "archive":
                if self._can_visit() and self._selected and self._selected == self._archive_key():
                    self._restore(c, target)
                else:
                    self._draw()
            elif not c["archived"]:
                self.accept()
                self.s.select(**target)

    def _restore(self, record, target):
        session = self.s
        version = changes.version(record, "archived")
        ticket = self._visit = object()
        self.writing = True
        self._archive_notice = tr("正在恢复对话…")
        self._buttons()

        def finish(message):
            if not self.closed:
                self.writing = False
                self._archive_notice = message if self._visit is ticket else ""
                self._visit = None
                self._buttons()
            session.refresh()

        def restored(result):
            # A watch update may remove the restored row before its receipt.
            # Only a deliberate selection change should cancel that navigation.
            if self._visit is not ticket or not self._can_visit():
                return finish("")
            current = next((c for c in session.data["chats"] if c["id"] == target["cid"]), None)
            if (not current or current["project"] != target["pid"]
                    or changes.version(current, "archived") not in (version, result.get("version"))):
                return finish(tr("对话状态已变化，请重新核对"))
            self.accept()
            session.select(**target)

        self.w.submit_change(record, "archived", False, restored, lambda error: finish(str(error)))

    def eventFilter(self, obj, event):
        if obj is self.w and event.type() in (QEvent.Move, QEvent.Resize):
            self._fit_archive()
            return False
        if obj is self.open_row:
            # Qt emits pressed() again if the held pointer leaves and re-enters.
            if (event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                    and event.button() == Qt.MouseButton.LeftButton):
                self._held = self._capture(obj)
            elif event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                self._held = None
            return False
        if obj is self.input and event.type() in (QEvent.Type.InputMethod, QEvent.Type.FocusOut):
            composing = event.type() == QEvent.Type.InputMethod and bool(event.preeditString())
            if composing != self.composing:
                self.composing = composing
                self.results.setEnabled(not composing)
                if composing:
                    self._press = self._visit = None
                    self.ticket += 1
                    self.timer.stop()
                elif self.pending:
                    self.timer.start(180)
                self._buttons()
        if event.type() == QEvent.Type.KeyPress and self.composing and event.key() == Qt.Key.Key_Escape:
            QApplication.inputMethod().reset()
            QApplication.sendEvent(self.input, QInputMethodEvent())
            return True
        if event.type() == QEvent.Type.KeyPress and not self.composing:
            key = event.key()
            if key == Qt.Key.Key_Escape:
                self.reject()
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if not event.isAutoRepeat():
                    self._choose()
                return True
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                if self.results.count():
                    step = 1 if key == Qt.Key.Key_Down else -1
                    self.results.setCurrentRow((self.results.currentRow() + step) % self.results.count())
                return True
        return super().eventFilter(obj, event)


def dispatch(w, action, *args):
    if action in ("search", "commands", "archive"):
        dialog = _Library(w, action)
        dialog.open()
        if action == "commands":
            height = dialog.results.sizeHintForRow(0)
            if height > 0:
                dialog.resize(dialog.width(), dialog.height() - dialog.results.viewport().height() % height)
        return dialog
