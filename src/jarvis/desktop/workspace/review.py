"""Project changes and historical Codex diffs in the desktop inspector."""

from hashlib import sha256

from PySide6.QtCore import QEvent, QSignalBlocker, QTimer, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QApplication, QComboBox, QHBoxLayout, QHeaderView, QLabel, QPushButton,
    QSizePolicy, QSplitter, QStackedWidget, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from .._selection import bind_selection, selected_item
from ..i18n import bind, labeled, labels, tr
from ..design import color, icon, tool
from . import ActionBar, ActionButton
from .diff import DiffView, parse_patch, project_path, summarize_patch
from .git import GitTools


_SCOPES = labels({"unstaged": "未暂存", "staged": "已暂存", "workspace": "工作区", "turn": "本轮"})
_OPERATIONS = labels({"unstaged": ("stage", "暂存"), "staged": ("unstage", "取消暂存")})
_STATUS = labels({"M": "修改", "D": "删除", "A": "新增", "R": "改名", "C": "复制"})


def _file_revision(file):
    # Turn and workspace diffs have no Git file version. Don't retain patch bodies.
    return (file.get("version"), file.get("commit"), file.get("status"), file.get("oldPath"), file.get("newPath"),
            file.get("binary"), file.get("truncated"), sha256(file["patch"].encode()).digest())


def _project_id(key):
    source, _ = key
    context, _, _ = source
    return context[0]


def _has_comment(view):
    return view.comment.composing or not view.comment.document().isEmpty()


def _label():
    value = QLabel()
    value.setTextFormat(Qt.TextFormat.PlainText)
    value.setProperty("muted", True)
    value.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return value


class _Selector(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as painter:
            x = 6 if self.isRightToLeft() else self.width() - 22
            icon("down", 16).paint(painter, x, (self.height() - 16) // 2, 16, 16)


class _FileTitle(QLabel):
    def __init__(self):
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setProperty("heading", True)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def set_name(self, name):
        self.setToolTip(name)
        self.setAccessibleName(name)
        self._elide()

    def _elide(self):
        name = self.toolTip().rsplit("/", 1)[-1]
        self.setText(self.fontMetrics().elidedText(name, Qt.TextElideMode.ElideMiddle, self.width()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()


class Review(QWidget):
    """Keep Git writes tied to the exact snapshot the user has inspected."""

    def __init__(self, w):
        super().__init__()
        self.w, self.s = w, w.s
        self._origin = self._context = None
        self._held = self._key = self._file = None
        self._locate = None
        self._turn_labels = None
        self._places = {}
        self._documents = {}
        self._reader = None
        self._positions = {}
        self._stamp = None
        self._cache = {}
        self._pending = {}
        self._source = self._page = self._snapshot = None
        self._rows = []
        self._hunk = -1
        self._intent = ""
        self.git = GitTools(w, self, self._git_changed)

        self.scope = _Selector()
        self.scope.setObjectName("reviewScope")
        bind(self.scope, 'accessibleName', "审阅范围")
        for key, title in _SCOPES.items():
            self.scope.addItem(title, key)
        self.scope.currentIndexChanged.connect(self._scope_changed)
        self.reload = tool("refresh", tr("刷新改动"), self._reload)
        self.commit_drafts = tool("draft", tr("Git 提交说明"), self.git.show_drafts)
        self.commit_drafts.setObjectName("reviewCommitDrafts")
        self.commit_drafts.hide()
        self.history = tool("history", tr("提交历史"), self._history)
        self.commit = labeled(QPushButton, "提交")
        self.commit.setProperty("primary", True)
        self.commit.setObjectName("reviewCommit")
        self.commit.clicked.connect(self._commit)
        self.init = labeled(QPushButton, "初始化仓库")
        self.init.hide()
        self.init.clicked.connect(self._init)

        self.turns = _Selector()
        bind(self.turns, 'accessibleName', "选择对话轮次")
        self.turns.setObjectName("reviewTurn")
        self.turns.currentIndexChanged.connect(self._turn_changed)
        for widget in (self.turns, self.scope):
            widget.setCursor(Qt.CursorShape.PointingHandCursor)
            widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            widget.setMinimumContentsLength(5)
            widget.setStyleSheet("""
                QComboBox { background: palette(button); border: 1px solid transparent;
                            border-radius: 7px; padding: 5px 8px; }
                QComboBox:focus { border-color: palette(link); }
                QComboBox::drop-down { width: 23px; border: none; }
                QComboBox::down-arrow { image: none; }
            """)
        self.branch = _label()
        self.summary = _label()
        self.summary.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)

        self.files = QTreeWidget()
        self._file_colors = None
        self.files.setObjectName("reviewFiles")
        self.files.setProperty("wrapItemTips", True)
        self.files.setRootIsDecorated(False)
        self.files.setColumnCount(4)
        self.files.setHeaderHidden(True)
        bind(self.files, 'accessibleName', "有改动的文件")
        self.files.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.files.setUniformRowHeights(True)
        self.files.setMinimumHeight(24)
        self.files.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        head = self.files.header()
        head.setStretchLastSection(False)
        for i in range(4):
            head.setSectionResizeMode(i, QHeaderView.ResizeMode.Stretch if i == 1
                                      else QHeaderView.ResizeMode.ResizeToContents)
        bind_selection(self.files, self._pick)
        self.files.itemDoubleClicked.connect(self._open)

        self.title = _FileTitle()
        self.open_file = tool("files", tr("打开当前文件"), None)
        self.copy_path = tool("copy", tr("复制文件路径"), None)
        self.file_action = ActionButton()
        self.file_action.setObjectName("reviewStageFile")
        self.part_action = ActionButton()
        self.part_action.setObjectName("reviewStageHunk")
        self._bind_file(self.open_file, self._open)
        self._bind_file(self.copy_path, self._copy)
        self._bind_file(self.file_action, lambda: self._stage(False))
        self._bind_file(self.part_action, lambda: self._stage(True))
        self.note = _label()
        self.note.setWordWrap(True)
        self.note.setObjectName("reviewNote")
        self.empty = _label()
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pages = QStackedWidget()
        self.pages.addWidget(self.empty)
        panel = QWidget()
        body = QVBoxLayout(panel)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(5)
        self.spacer = QWidget()
        self.spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        body.addWidget(ActionBar((self.title, self.copy_path, self.open_file),
                                 (self.spacer, self.part_action, self.file_action)))
        body.addWidget(self.note)
        body.addWidget(self.pages, 1)
        self.split = split = QSplitter(Qt.Orientation.Vertical)
        self._list_height = 130
        split.splitterMoved.connect(self._remember_height)
        split.addWidget(self.files)
        split.addWidget(panel)
        split.setChildrenCollapsible(False)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([self._list_height, 465])
        outer = QVBoxLayout(self)
        outer.setSpacing(7)
        outer.setContentsMargins(10, 7, 10, 10)
        self.scope.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        outer.addWidget(ActionBar((self.scope,), (self.reload, self.commit_drafts, self.history,
                                                  self.commit, self.init)))
        info = QHBoxLayout()
        info.addWidget(self.branch, 1)
        info.addWidget(self.turns, 1)
        info.addWidget(self.summary)
        outer.addLayout(info)
        outer.addWidget(split, 1)
        self.s.projects_removed.connect(self._projects_removed)

    def has_edits(self, pid):
        return any(_project_id(key) == pid and _has_comment(view)
                   for key, (view, _) in self._documents.items())

    def _projects_removed(self, projects, _chats):
        for key, (view, file) in list(self._documents.items()):
            if _project_id(key) not in projects:
                continue
            if _has_comment(view):
                self.w.workspace.files.keep_removed_edit(tr("{} · 审阅评论", file['path']), view.comment)
            del self._documents[key]
            self.pages.removeWidget(view)
            view.deleteLater()
        self._places = {key: place for key, place in self._places.items() if key[0] not in projects}
        self._positions = {k: pos for k, pos in self._positions.items() if _project_id(k) not in projects}
        if self._context and self._context[0] in projects:
            self._pending.clear()
            self._cache.clear()
            self._page = self._file = self._snapshot = None
            self._rows = []
            self._shown = {}
            self.pages.setCurrentWidget(self.empty)
            with QSignalBlocker(self.files):
                self.files.clear()

    def activate(self, target=None, location=None, *args):
        if isinstance(target, dict):
            target = target.get("id")
        self._sync_context()
        self._intent = ""
        self._locate = None
        if target in ("commit", "history"):
            self._intent = target
        elif target in _SCOPES:
            self._place["scope"] = target
        elif target:
            self._place.update(scope="turn", turn=target)
            if target in self.s.data.get("turnIds", ()):
                self._locate = location
            else:
                self.w.notify(tr("此对话中找不到该轮改动"))
        self.refresh()

    def _navigation(self):
        return self.s.pid, self.s.cid, self.s.api, getattr(self.s, "navigation", 0)

    def _sync_context(self):
        s = self.s
        reader = (s.api, getattr(s, "_binding", None), s.data.get("device"), s.data.get("initialProject"))
        if self._reader != reader:
            self._reader = reader
            self._positions.clear()
            self._stamp = self._snapshot = self._page = None
        origin = self._navigation()
        if self._origin != origin:
            self._origin = origin
            self._context = self.s.pid, self.s.cid
            self._place = self._places.setdefault(self._context, {"paths": {}})
            self._locate = None
            self._intent = ""
            self._stamp = None

    def _scope_changed(self):
        self._place["scope"] = self.scope.currentData()
        self._locate = None
        self._intent = ""
        self.refresh()

    def _turn_changed(self):
        self._place["turn"] = self.turns.currentData()
        self._locate = None
        self._intent = ""
        self.refresh()

    def _git_changed(self):
        self._stamp = None
        self.s.refresh()
        if self.isVisible():
            self.refresh()

    def _reload(self):
        self._stamp = None
        self.refresh()

    def _read(self, name, tid=""):
        """One in-flight read per source. A navigation invalidates its ticket."""
        if not self._online() or name in self._pending or name in self._cache:
            return
        token = self._pending[name] = object()
        pid, cid = self._context

        def result(value):
            if self._pending.get(name) is not token:
                return
            self._pending.pop(name)
            if self._origin != self._navigation() or not self._online():
                return
            if name == "turn" and "error" not in value:
                rows = value.get("turns", [])
                if value.get("chat") == cid and len(rows) == 1 and rows[0].get("id") == tid:
                    value = rows[0]
                else:
                    value = {"error": tr("轮次发生变化，请刷新后重试")}
            self._cache[name] = value
            if self._context == (self.s.pid, self.s.cid):
                self._render()

        params = dict(chat=cid, first=tid, last=tid) if tid else dict(project=pid)
        self.s.api.get("turns" if tid else name, params, result, lambda msg: result({"error": msg}))

    def _online(self):
        return bool(self.s.pid and self.s.online and not self.s.loading
                    and not getattr(self.s, "authorization_lost", False)
                    and not getattr(self.s, "_closed", False) and not getattr(self.w, "_closed", False))

    def refresh(self):
        self._sync_context()
        stamp = self.s.pid, self.s.project().get("fileRevision"), self._online()
        if stamp != self._stamp:
            self._stamp = stamp
            self._pending.clear()
            self._cache.clear()
        self._read("git")
        self._render()

    def update_draft_button(self):
        self.commit_drafts.setVisible(self.git.drafts_available())

    def _render(self):
        self.update_draft_button()
        git = self._cache.get("git", {})
        # Conversations outside a project can still review each turn's diff.
        turns_only = self.s.project().get("unscoped") is True and not git.get("available")
        if "scope" not in self._place and git and not turns_only:
            self._place["scope"] = "staged" if git.get("staged") and not git.get("unstaged") else "unstaged"
        scope = "turn" if turns_only else self._place.get("scope", "unstaged")
        self.scope.setVisible(not turns_only)
        ids = self.s.data.get("turnIds", [])
        with QSignalBlocker(self.scope):
            for i, (key, label) in enumerate(_SCOPES.items()):
                n = len(git.get(key, ())) if key in _OPERATIONS else 0
                title = label + (" · " + str(n) if n else "")
                if self.scope.itemText(i) != title:
                    self.scope.setItemText(i, title)
            self.scope.setCurrentIndex(self.scope.findData(scope))
        self.turns.setVisible(scope == "turn")
        self.branch.setVisible(scope != "turn")
        self.branch.setText(git.get("branch", ""))
        self.branch.setToolTip(self.branch.text())
        self.reload.setEnabled(self._online() and not self._pending and not self.git.busy)
        can_init = scope != "turn" and bool(git.get("canInit"))
        show_git = not turns_only and not git.get("canInit")
        self.init.setVisible(can_init)
        self.init.setEnabled(can_init and self._online() and not self.git.busy)
        self.history.setVisible(show_git)
        self.history.setEnabled(bool(git.get("available") and self._online() and not self.git.busy))
        self.commit.setVisible(show_git)
        self.commit.setEnabled(bool(git.get("canCommit") and self._online() and not self.git.busy))
        self.commit.setToolTip(git.get("commitBlock") or (tr("提交 ") + str(len(git.get("staged", ()))) + tr(" 个已暂存文件")))

        number = 0
        tid = ""
        hint = (tr(git.get("error")) or tr(git.get("blocked"))) if turns_only else ""
        locate = None
        if scope == "turn":
            tid = self._place.get("turn") or (ids[-1] if ids else "")
            if tid not in ids:
                tid = ""
                self._locate = None
            number = ids.index(tid) + 1 if tid else 0
            with QSignalBlocker(self.turns):
                labels_key = tuple(ids), tr("第 {} 轮")
                if self._turn_labels != labels_key:
                    self._turn_labels = labels_key
                    self.turns.clear()
                    for n in range(len(ids), 0, -1):
                        self.turns.addItem(tr("第 {} 轮", n), ids[n - 1])
                self.turns.setCurrentIndex(len(ids) - number if number else -1)
            if getattr(self, "_requested_turn", None) != tid:
                self._requested_turn = tid
                self._pending.pop("turn", None)
                self._cache.pop("turn", None)
            turn = next((t for t in self.s.data.get("turns", []) if t["id"] == tid), None)
            if tid and not turn:
                self._read("turn", tid)
                turn = self._cache.get("turn")
            elif turn:
                self._pending.pop("turn", None)
                self._cache.pop("turn", None)
            if turn:
                locate, self._locate = self._locate, None
            patch = (turn or {}).get("diff", "")
            if self._source == (self._context, scope, tid) and self._snapshot == patch:
                rows = self._rows
            else:
                rows = parse_patch(patch)
                self._summary = summarize_patch(patch, files=rows)
            snapshot = patch
            empty = tr("本轮没有文件改动") if tid else tr("选择有消息的对话后查看本轮改动")
            if self._summary.partial:
                hint = tr("本轮仅保留了部分改动")
            if not tid and self._place.get("turn"):
                empty = tr("此对话中找不到该轮改动")
            elif tid and not turn:
                empty = tr("正在读取这轮改动…") if self.s.online else tr("重新连接后即可查看改动")
            elif (turn or {}).get("error") and not patch:
                empty = turn["error"]
            elif patch and not rows:
                empty = tr("此改动含敏感信息，已隐藏") if self._summary.hidden else tr("无法解析本轮改动")
            elif rows:
                empty = tr("改动列表已更新，请重新选择文件")
        else:
            if scope == "workspace":
                self._read("review")
            payload = self._cache.get("review", {}) if scope == "workspace" else git
            snapshot = payload
            rows = payload.get("files" if scope == "workspace" else scope, [])
            empty = _SCOPES[scope] + tr("没有改动")
            if not payload:
                empty = tr("正在读取改动…") if self.s.online else tr("重新连接后即可查看改动")
            elif payload.get("error"):
                empty = payload["error"]
            elif not payload.get("available"):
                empty = git.get("blocked") or tr("当前工作区没有 Git 仓库")
            elif not rows and scope == "unstaged" and git.get("staged"):
                empty = tr("所有改动均已暂存")
            hint = git.get("blocked", "")
            if scope == "staged" and not hint:
                hint = git.get("commitBlock", "")
            if payload.get("truncated") and not hint:
                hint = tr("部分改动未能完整显示")
        if not self.s.pid:
            empty = tr("请选择一个项目")
        self.empty.setText(empty)
        self._hint = hint
        source = self._context, scope, tid
        if self._source != source or snapshot != self._snapshot:
            self._source, self._snapshot = source, snapshot
            self._number = number
            self._rows = rows
            self._list(locate)
        if locate:
            self._reveal(locate)
        self._update_colors()
        self._controls()
        if self._intent and git and self._online():
            intent, self._intent = self._intent, ""
            if not self.isVisible():
                return
            if intent == "history":
                self._history()
            else:
                self._commit()

    def _remember_height(self, position, index):
        if self.files.topLevelItemCount() > 4:
            self._list_height = position

    def _update_colors(self):
        colors = color("muted"), color("ok"), color("error")
        if colors != self._file_colors:
            self._file_colors = colors
            for i in range(self.files.topLevelItemCount()):
                item = self.files.topLevelItem(i)
                for column, ink in zip((0, 2, 3), colors):
                    item.setForeground(column, QColor(ink))

    def _list(self, locate=None):
        # Hiding the list during refresh can clamp the old table's scroll range.
        position = self._page.reading_position() if self._page else None
        # A turn may contain several distinct patches for the same path.
        # A retained annotation belongs to just one occurrence.
        by_path = {}
        self._shown = {}
        for row in self._rows:
            path = row["path"]
            by_path[path] = by_path.get(path, 0) + 1
            self._shown[(path, by_path[path])] = row
        self._frozen = set()
        for (source, key), (page, previous) in self._documents.items():
            if source == self._source and page.has_draft():
                if self._shown.get(key) != previous:
                    self._shown[key] = previous
                    self._frozen.add(key)
        self._keys = list(self._shown)
        target = locate or self._place["paths"].get(self._source)
        index = -1 if locate or (target is None and self._source in self._place["paths"]) else 0
        scroll = self.files.verticalScrollBar().value()
        with QSignalBlocker(self.files):
            self.files.clear()
            for i, (key, file) in enumerate(self._shown.items()):
                path = file["path"]
                if key == target:
                    index = i
                status = file.get("status", "M")
                info = _STATUS.get(status, status)
                if key in self._frozen:
                    info = tr("原稿")
                if self._source[1] == "turn" and file.get("binary"):
                    info += tr(" · 二进制")
                elif self._source[1] == "turn" and file.get("truncated"):
                    info += tr(" · 部分")
                name = path or tr("未命名文件")
                if by_path.get(path, 0) > 1 or key[1] > 1:
                    name += " · " + str(key[1])
                added, removed = file.get("additions", 0), file.get("deletions", 0)
                show_counts = self._source[1] != "turn" or (not file.get("binary") and (added or removed))
                item = QTreeWidgetItem([info, name, "+" + str(added) if show_counts else "",
                                        "−" + str(removed) if show_counts else ""])
                item.setToolTip(1, path)
                self.files.addTopLevelItem(item)
            self.files.setCurrentItem(self.files.topLevelItem(index))
        self._file_colors = None
        self._update_colors()
        self.files.verticalScrollBar().setValue(scroll)
        count = len(self._shown)
        height = self.files.sizeHintForRow(0) if count else 0
        self.files.setMaximumHeight(count * height + 4 if 0 < count <= 4 and height > 0 else 16777215)
        self.files.setVisible(bool(self._shown))
        self.split.setSizes([min(self._list_height, self.files.maximumHeight()), max(1, self.split.height())])
        if self._source[1] == "turn" and self._shown and not self._frozen:
            self.summary.setText((tr("部分 · ") if self._summary.partial else "") + str(self._summary.count) + tr(" 个文件"))
        else:
            self.summary.setText(str(count) + (tr(" 项") if self._frozen else tr(" 个文件")) if count else "")
        self._pick(position=position)

    def _reveal(self, key):
        """Resolve the occurrence after the turn arrives, even if it was already on screen."""
        if key not in self._shown:
            self.files.setCurrentItem(None)
            if self._shown:
                self.w.notify(tr("改动列表已更新，请重新选择文件"))
            return
        item = self.files.topLevelItem(self._keys.index(key))
        self.files.setCurrentItem(item)
        page = self._page

        def scroll():
            if page is not self._page or self._origin != self._navigation() or key != self._key:
                return
            if self._selected_key() != key:
                return
            self.files.scrollToItem(selected_item(self.files))
            if page.has_draft():
                self._scroll_selection()
            else:
                first = next((i for i, row in enumerate(page.lines.rows) if row.kind in ("add", "del")), None)
                if first is not None:
                    page.table.scrollTo(page.lines.index(first, 0), page.table.ScrollHint.PositionAtCenter)

        # Let the splitter and the column widths settle before scrolling.
        QTimer.singleShot(0, self, scroll)

    def _selected_key(self):
        item = selected_item(self.files)
        i = self.files.indexOfTopLevelItem(item) if item else -1
        return self._keys[i] if 0 <= i < len(self._keys) else None

    def _pick(self, *, position=None):
        self._key = self._selected_key()
        file = self._shown.get(self._key)
        key = self._source, self._key
        saved = self._positions.pop(key, None)
        for old, (view, previous) in list(self._documents.items()):
            if view.has_draft() or (old == key and view is self._page and previous == file):
                continue
            if old != key and view is self._page and previous.get("patch") and view.lines.rows:
                self._positions[old] = _file_revision(previous), position or view.reading_position()
                if len(self._positions) > 32:
                    del self._positions[next(iter(self._positions))]
            del self._documents[old]
            self.pages.removeWidget(view)
            view.deleteLater()
        self._file = file
        self.title.set_name(selected_item(self.files).text(1) if file else "")
        if self._shown:
            self._place["paths"][self._source] = self._key
        if file:
            if key not in self._documents:
                page = DiffView(self.w)
                self.pages.addWidget(page)
                page.hunkChanged.connect(self._hunk_changed)
                page.cleared.connect(self._cleared)
                self._documents[key] = (page, None)
            page, original = self._documents[key]
            if self._page is not page or original != file:
                self._hunk = -1
            self._page = page
            self.pages.setCurrentWidget(page)
            if original != file:
                self._documents[key] = (page, file)
                page.set_file(file, self._source[1], self._number)
        else:
            self._page = None
            self.pages.setCurrentWidget(self.empty)
        self._controls()
        if (saved and file and file.get("patch") and saved[0] == _file_revision(file)
                and not self._page.has_draft()):
            self._page.restore_reading(saved[1])

    def _cleared(self):
        if self._frozen:
            self._list()
        self._controls()

    def _hunk_changed(self, number):
        if self.sender() is self._page:
            self._hunk = number
            self._controls()
            if self._page.has_draft():
                QTimer.singleShot(0, self, self._scroll_selection)

    def _scroll_selection(self):
        page = self._page
        if page and page.lines.chosen:
            table = page.table
            row = min(page.lines.chosen)
            top = table.rowViewportPosition(row)
            if top < 0 or top + table.rowHeight(row) > table.viewport().height():
                left = table.horizontalScrollBar().value()
                table.scrollTo(page.lines.index(row, 0), table.ScrollHint.PositionAtCenter)
                table.horizontalScrollBar().setValue(left)

    def _controls(self):
        file = self._file or {}
        path = file.get("path")
        frozen = self._key in self._frozen
        scope = self._source[1]
        action, word = _OPERATIONS.get(scope, ("", ""))
        enabled = bool(file and action and not frozen and self._online() and file.get("allowed")
                       and self._context == (self.s.pid, self.s.cid) and not self.git.busy)
        turn = scope == "turn"
        self.title.setVisible(turn and bool(file))
        self.spacer.setVisible(not turn)
        caption = tr("打开文件") if turn else ""
        if turn and self._page and not frozen and self._page.has_draft():
            location = self._page.current_location()
            if location:
                caption = tr("打开第 {} 行", location[0]) if location[0] == location[1] else tr("打开所选行")
        if self.open_file.text() != caption:
            self.open_file.setText(caption)
            self.open_file.setToolButtonStyle(Qt.ToolButtonTextOnly if turn else Qt.ToolButtonIconOnly)
            self.open_file.setFixedWidth(self.open_file.fontMetrics().horizontalAdvance(caption) + 14 if turn else 30)
            self.open_file.setAccessibleName(caption or tr("打开当前文件"))
        self.open_file.setVisible(bool(self._current_path()))
        self.open_file.setEnabled(bool(file) and self._online())
        self.copy_path.setVisible(bool(path))
        self.copy_path.setEnabled(bool(path))
        self.file_action.setVisible(bool(file and action))
        self.file_action.setText(word + tr("文件"))
        self.file_action.setEnabled(enabled)
        hunks = file.get("hunks", 0)
        self.part_action.setVisible(bool(action and hunks > 1))
        self.part_action.setEnabled(enabled and 0 <= self._hunk < hunks)
        self.part_action.setText(word + tr("此块"))
        bind(self.part_action, 'toolTip', "先在下方选择一个改动块")
        hint = file.get("reason") or self._hint or file.get("note") or ""
        if file.get("truncated"):
            if turn and not file.get("binary"):
                hint = ""  # DiffView already explains this file's incomplete lines.
            elif not hint:
                hint = tr("差异不完整，仅显示可预览的内容")
        if frozen:
            hint = tr("差异已更新。当前选区保留原文，取消或添加后查看新版本。")
        self.note.setText(hint)
        self.note.setVisible(bool(hint))

    def _current_path(self):
        if not self._file or self._file.get("status") == "D":
            return ""
        path = project_path(self._file.get("path"), self.s.project().get("path"))
        # Git can review dotfiles, but the project browser cannot open them.
        return "" if any(part.startswith(".") for part in path.split("/")) else path

    def _file_target(self, button):
        chosen = self._page and self._page.lines.chosen
        return (button, self._origin, self._source, self._key, self._hunk,
                id(self._snapshot), id(self._file), id(chosen or None))

    def eventFilter(self, obj, event):
        # Re-entering the button during a drag emits pressed again.
        if (event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                and event.button() == Qt.MouseButton.LeftButton):
            self._held = self._file_target(obj)
        elif event.type() == QEvent.Type.MouseButtonRelease:
            self._held = None
        return False

    def _bind_file(self, button, callback):
        pressed = None

        def arm():
            nonlocal pressed
            pressed = self._held or self._file_target(button)

        def click():
            if (pressed == self._file_target(button) and self._origin == self._navigation()
                    and not self.s.loading and not getattr(self.s, "authorization_lost", False)):
                callback()

        button.installEventFilter(self)
        button.pressed.connect(arm)
        button.clicked.connect(click)

    def _open(self, item=None, *args):
        if not self._online() or self._origin != self._navigation():
            return
        if self._key != self._selected_key() or (item is not None and item is not selected_item(self.files)):
            return
        path = self._current_path()
        if path:
            location = () if self._key in self._frozen else self._page.current_location()
            if not location and self._page.has_draft():
                self.w.notify(tr("选区无法对应到当前文件，仅打开文件"))
            self.w.show_panel("files", path, *location)

    def _copy(self):
        if self._file and self._key == self._selected_key():
            QApplication.clipboard().setText(self._file["path"])
            self.w.notify(tr("已复制文件路径"))

    def _stage(self, part):
        control = self.part_action if part else self.file_action
        if (control.isEnabled() and self._file and self._key == self._selected_key()
                and self._online() and self._context == (self.s.pid, self.s.cid)):
            action = _OPERATIONS[self._source[1]][0]
            self.git.stage(self.s.pid, self._snapshot, self._file, action, self._hunk if part else None)
            self._controls()

    def _init(self):
        if self.init.isEnabled() and self._online() and self._context == (self.s.pid, self.s.cid):
            self.git.init(self.s.pid)
            self._render()

    def _commit(self):
        git = self._cache.get("git", {})
        if not git.get("available") and self.s.project().get("unscoped") is True:
            self.w.notify(tr(git.get("error")) or tr(git.get("blocked")) or tr("当前工作区没有 Git 仓库"))
        elif self._online() and self._context == (self.s.pid, self.s.cid) and git.get("canCommit"):
            self.git.commit(self.s.pid, git)
        else:
            self.w.notify(git.get("commitBlock") or tr("请先暂存需要提交的改动"))

    def _history(self):
        if self.history.isEnabled() and self._context == (self.s.pid, self.s.cid):
            self.git.history(self.s.pid)
        else:
            self.w.notify(tr("当前工作区没有可用的 Git 历史"))

    def can_close(self):
        return all(view.can_leave() for view, _ in list(self._documents.values()) if view.has_draft())

    def find_in_panel(self):
        if self._page:
            return self._page.find_in_panel()
        return False
