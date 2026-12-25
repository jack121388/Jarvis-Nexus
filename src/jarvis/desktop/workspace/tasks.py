"""Native turn inspector. Only display fields returned by the task API."""
from collections import OrderedDict
from datetime import datetime
from pathlib import PurePosixPath
from time import time

from PySide6.QtCore import QEvent, QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFontDatabase, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QHBoxLayout, QHeaderView, QLabel,
    QMenu, QPlainTextEdit, QPushButton, QSizePolicy, QTextEdit, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from ..i18n import bind, labeled, labels, tr
from ..chat.attachments import _Click
from ..design import color, icon, tool
from . import SearchField


_STATES = labels({"running": "执行中", "done": "已完成", "stopped": "已停止", "error": "失败",
           "unknown": "未确认", "completed": "已完成", "inProgress": "进行中", "pending": "待办"})
REPLY_STATES = labels({"replyReceived": "Jarvis 已收", "replyWritten": "已写出",
                "replyUnsent": "未转交", "replyUnknown": "转交未确认"})
REPLY_ISSUES = {"replyUnsent", "replyUnknown"}
_ISSUES = {"error", "stopped", "unknown"} | REPLY_ISSUES
_DEVICES = labels({"windows": "Windows", "mac": "Mac", "server": "服务器", "auto": "自动", "dev": "本机"})
_TOOLS = labels({"command": ("terminal", "运行命令"), "files": ("files", "编辑文件"),
          "mcp": ("link", "外部工具"), "search": ("search", "搜索"),
          "image": ("image", "图片"), "agent": ("devices", "协作任务"),
          "context": ("compact", "压缩上下文")})
_AGENTS = labels({"pendingInit": "待启动", "running": "运行中", "interrupted": "已中断",
           "completed": "完成", "errored": "出错", "shutdown": "已关闭", "notFound": "未找到"})
_HIDDEN = "含敏感信息，已隐藏"
_ROLE = Qt.ItemDataRole.UserRole
_DETAIL_FIELDS = ("state", "error", "tools", "progress", "proposed", "plan", "steers", "replies")
_PROGRAMS = {"git", "rg", "grep", "pytest", "python", "python3", "node", "npm", "pnpm",
             "yarn", "go", "cargo", "make", "cmake", "dotnet", "swift", "ruff", "tsc"}


def _one_line(value):
    return " ".join(value.split())


def _paths(item, root):
    """Resolve reported changes only inside the current server project."""
    if item.get("kind") != "files" or item.get("commandHidden"):
        return []
    paths = []
    for change in item.get("paths") or []:
        if change.get("op") not in ("add", "update"):
            continue
        path = PurePosixPath(change["path"])
        if path.is_absolute():
            if not root or not path.is_relative_to(root):
                continue
            path = path.relative_to(root)
        if path.parts and all(not p.startswith(".") for p in path.parts):
            paths.append(str(path))
    return paths


def _elapsed(seconds):
    if seconds is None:
        return ""
    seconds = max(0, seconds)
    if seconds < 60:
        return tr("{} 秒", f'{seconds:.1f}')
    minutes, seconds = divmod(int(seconds), 60)
    return tr("{} 分 {} 秒", minutes, seconds)


def _tool_detail(item, *, summary=False):
    kind = item.get("kind")
    glyph, fallback = _TOOLS.get(kind, ("activity", tr("使用工具")))
    label = item.get("label") or fallback
    if item.get("commandHidden"):
        return glyph, fallback, tr(_HIDDEN)
    if kind == "command":
        if item.get("action"):
            label = (item["action"] + " " + item.get("actionTarget", "")).strip()
        elif summary:
            program = (item.get("command") or label).partition(" ")[0]
            label = tr("运行 {}", program) if program in _PROGRAMS else fallback
    elif kind == "files":
        paths = item.get("paths", [])
        count = item.get("pathCount", len(paths))
        if count:
            label = tr("编辑 {} 个文件", count) if summary else tr("编辑了 {} 个文件", count)
    if summary:
        return glyph, _one_line(label), ""
    lines = []
    if kind == "command":
        command = item.get("command") or label
        if item.get("cwd"):
            lines.append(tr("工作目录  ") + item["cwd"])
        if item.get("commandTruncated"):
            lines.append(tr("命令过长，仅显示部分内容"))
        lines.append(command)
    elif kind == "files":
        operations = {"add": tr("新增"), "delete": tr("删除"), "update": tr("修改")}
        lines.extend(operations.get(p.get("op"), tr("变更")) + "  " + p["path"] for p in paths)
        if count > len(paths):
            lines.append(tr("另有 {} 个文件未显示", count - len(paths)))
    elif kind == "agent":
        states = item.get("agents") or {}
        lines.append(label)
        lines.extend(f"{name}  {states[key]}" for key, name in _AGENTS.items() if states.get(key))
    if not lines:
        lines.append(label)
    if item.get("exitCode") is not None:
        lines.append(tr("退出码  ") + str(item["exitCode"]))
    if item.get("outputHidden"):
        lines.append("\n" + tr(_HIDDEN))
    elif item.get("output"):
        lines.append("\n" + (tr("输出预览") if item.get("outputTruncated") else tr("输出")))
        lines.append(item["output"])
    return glyph, _one_line(label), "\n".join(lines)


def _reply_status(reply, running):
    # Older records have no delivery evidence. Leave their labels unchanged.
    if "delivery" not in reply:
        return ""
    delivery = reply["delivery"]
    if delivery == "received" and running:
        return "replyReceived"
    if delivery == "written":
        return "replyWritten"
    if delivery == "unsent":
        return "replyUnsent"
    return "replyUnknown"


def reply_warning(turn):
    running = turn.get("state") == "running"
    states = {_reply_status(reply, running) for reply in turn.get("replies") or ()}
    if "replyUnsent" in states:
        return tr("有回答未转交")
    return tr("回答转交未确认") if "replyUnknown" in states else ""


def _entries(turn, *, summary=False):
    """Use the same order and keys in the conversation and the inspector."""
    ended = turn.get("state", "running") != "running"
    if turn.get("error"):
        yield "error", "alert", tr("任务未完成"), turn["error"], "error", ""
    plan = turn.get("plan") or {}
    if plan.get("explanation"):
        yield "plan", "plan", tr("计划说明"), plan["explanation"], "", ""
    for i, step in enumerate(plan.get("steps") or []):
        state = step.get("status", "")
        if ended and state == "inProgress":
            state = "pending"
        glyph = {"completed": "check", "inProgress": "activity"}.get(state, "dot")
        yield f"step{i}", glyph, step["step"], step["step"], state, ""
    progress = {}
    for i, note in enumerate(turn.get("progress") or []):
        progress.setdefault(note["position"], []).append((i, note["text"]))
    tools = turn.get("tools") or []
    for i in range(len(tools) + 1):
        for index, text in progress.get(i, ()):
            yield f"note{index}", "chat", text if summary else _one_line(text)[:140], text, "", ""
        if i == len(tools):
            break
        item = tools[i]
        status = item.get("status") or "unknown"
        if status not in _STATES or (ended and status == "running"):
            status = "unknown"
        glyph, label, body = _tool_detail(item, summary=summary)
        ms = item.get("durationMs")
        duration = ((tr("约 ") if item.get("estimated") else "") + _elapsed(ms / 1000)
                    if ms is not None else "")
        yield f"tool{i}", glyph, label, body, status, duration
    if not summary:
        if turn.get("proposed"):
            yield "proposed", "plan", tr("建议的执行计划"), turn["proposed"], "", ""
        for i, steer in enumerate(turn.get("steers") or []):
            parts = [steer.get("text")] + [file["name"] for file in steer.get("files", [])]
            yield f"steer{i}", "chat", tr("补充指令"), "\n".join(filter(None, parts)), "", ""
    for i, reply in enumerate(turn.get("replies") or []):
        status = _reply_status(reply, turn.get("state") == "running")
        for j, entry in enumerate(reply["items"]):
            yield f"reply{i}-{j}", "chat", entry["question"], entry["answer"], status, ""


def activity_entries(turn):
    """Conversation summaries never assemble commands, paths or output."""
    for key, glyph, label, body, status, duration in _entries(turn, summary=True):
        yield key, glyph, body if key == "plan" else label, status, duration


def entry_identity(turn, key):
    """Plan steps and progress can be replaced at the same list index."""
    try:
        if key.startswith("tool"):
            item = turn["tools"][int(key[4:])]
            return item.get("id") or (item.get("kind"), key)
        if key.startswith("step"):
            return turn["plan"]["steps"][int(key[4:])]["step"]
        if key.startswith("note"):
            note = turn["progress"][int(key[4:])]
            return note["position"], note["text"]
        if key == "plan":
            return turn["plan"].get("explanation")
    except (IndexError, KeyError, TypeError, ValueError):
        return None
    return key


def _same_entry(previous, turn, key):
    before = entry_identity(previous, key)
    after = entry_identity(turn, key)
    if before == after:
        return True
    # A progress message can grow in place. A different message can also
    # arrive late and displace it, even across intervening tool calls.
    return (key.startswith("note") and before and after and before[0] == after[0]
            and after[1].startswith(before[1])
            and len(turn["progress"]) == len(previous["progress"]))


def _shifted_notes(previous, turn):
    """A late progress message shifts the keys of the following rows only."""
    before = previous.get("progress") or []
    after = turn.get("progress") or []
    if len(before) >= len(after) or before == after[:len(before)]:
        return {}
    moved = {}
    j = 0
    for i, note in enumerate(before):
        while j < len(after) and after[j] != note:
            j += 1
        if j == len(after):
            return {}
        if j != i:
            moved[f"note{j}"] = f"note{i}"
        j += 1
    return moved


class _Detail(QWidget):
    """Keep text selection and scroll offsets intact as a command runs."""

    def __init__(self, owner, item):
        super().__init__()
        self.owner, self.item = owner, item
        self.body = ""
        self._held = self._pressed = None
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setUndoRedoEnabled(False)
        bind(self.text, 'accessibleName', "执行记录")
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.text.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.text.setMinimumWidth(0)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 1, 3, 5)
        layout.setSpacing(1)
        layout.addWidget(self.text)
        row = QHBoxLayout()
        row.setSpacing(2)
        self.hint = labeled(QLabel, "可选中部分内容")
        self.hint.setProperty("muted", True)
        self.hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row.addWidget(self.hint, 1)
        self.files = tool("files", tr("打开项目中的当前文件"), self._open)
        self.copy = self._action("copy", tr("复制执行记录"), self._copy)
        self.quote = self._action("quote", tr("引用到对话"), self._quote)
        row.addWidget(self.files)
        row.addWidget(self.copy)
        row.addWidget(self.quote)
        layout.addLayout(row)

    def update_body(self, body):
        self.files.setVisible(bool(self.owner.paths(self.item)))
        key = self.item.data(0, _ROLE)
        if key.startswith("reply"):
            group = int(key[5:].split("-")[0])
            device = self.owner._turn["replies"][group].get("device")
            self.hint.setText(tr("回答来自 {}", _DEVICES[device]) if device in ("windows", "mac") else tr("可选中部分内容"))
            bind(self.hint, 'toolTip', "可选中部分内容")
        if self.body == body:
            return
        v, h = self.text.verticalScrollBar(), self.text.horizontalScrollBar()
        cursor = self.text.textCursor()
        pos, anchor, top, left = cursor.position(), cursor.anchor(), v.value(), h.value()
        selected = cursor.selectedText()
        follow = not cursor.hasSelection() and top == v.maximum()
        wiped = tr(_HIDDEN) in body and tr(_HIDDEN) not in self.body
        self.body = body
        self.text.setPlainText(body)
        if not wiped:
            cursor = self.text.textCursor()
            end = self.text.document().characterCount() - 1
            cursor.setPosition(min(anchor, end))
            cursor.setPosition(min(pos, end), QTextCursor.MoveMode.KeepAnchor)
            if selected and cursor.selectedText() != selected:
                cursor.clearSelection()
            self.text.setTextCursor(cursor)
        self.copy.setEnabled(bool(body) and body != tr(_HIDDEN))
        self.quote.setEnabled(self.copy.isEnabled())
        lines = max(2, min(10, self.text.blockCount()))
        self.text.setFixedHeight(self.text.fontMetrics().lineSpacing() * lines + 32)
        self.item.child(0).setSizeHint(0, QSize(1, self.text.height() + 48))
        v.setValue(v.maximum() if follow else top)
        h.setValue(left)
        self.match(self.owner.search.text().strip())

    def match(self, query):
        cursor = self.text.document().find(query) if query else None
        if cursor and not cursor.isNull():
            mark = QTextEdit.ExtraSelection()
            mark.cursor = cursor
            mark.format.setBackground(QColor(color("selection")))
            self.text.setExtraSelections([mark])
        else:
            self.text.setExtraSelections([])
        return cursor

    def _value(self):
        return self.text.textCursor().selectedText().replace("\u2029", "\n") or self.body

    def _target(self):
        # Don't hold a second copy of output that may later be redacted.
        return self.owner.cid, self.owner.tid, hash(self._value())

    def eventFilter(self, obj, event):
        # Qt can emit pressed again on mouse re-entry.
        if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            self._held = self._target()
        elif event.type() == QEvent.Type.MouseButtonRelease:
            self._held = None
        return False

    def _action(self, glyph, title, callback):
        def capture():
            self._pressed = self._held or self._target()

        def apply():
            if self._pressed == self._target() and self.isVisible() and self.owner.cid == self.owner.w.s.cid:
                callback()

        button = tool(glyph, title, None)
        button.installEventFilter(self)
        button.pressed.connect(capture)
        button.clicked.connect(apply)
        return button

    def _copy(self):
        QApplication.clipboard().setText(self._value())
        self.owner.w.notify(tr("已复制"))

    def _open(self):
        paths = self.owner.paths(self.item)
        if not paths:
            return
        if len(paths) == 1:
            self.owner.w.show_panel("files", paths[0])
            return
        menu = QMenu(self)
        for name in paths:
            action = menu.addAction(name.replace("&", "&&"))
            action.triggered.connect(lambda checked=False, path=name:
                                     self.owner.w.show_panel("files", path)
                                     if path in self.owner.paths(self.item) else None)
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(self.files.mapToGlobal(self.files.rect().bottomLeft()))

    def _quote(self):
        panel = self.owner
        if panel.cid != panel.w.s.cid or panel.w.s.loading:
            return
        data = self._value()
        if len(data) > 30000:
            panel.w.notify(tr("请先选中要引用的部分"))
            return
        heading = tr("第 {} 轮 · 执行记录", panel.number)
        if panel.w.compose.append_text(heading + "\n> " + data.replace("\n", "\n> ") + "\n\n"):
            if not panel.w.compose.isVisible():
                panel.w.close_panel()
            panel.w.compose.focus_input()


class _Records(QTreeWidget):
    def sizeHintForColumn(self, column):
        width = super().sizeHintForColumn(column)
        if column == 1:
            # Reserve at least half the row for the command or file name.
            width = min(width, self.viewport().width() // 2)
        return width


class Tasks(QWidget):
    def __init__(self, w):
        super().__init__()
        self.w = w
        self.cid = self.tid = ""
        self.number = 0
        self._ids = []
        self._pin = self._turn = self._request = self._extra = None
        self._destination = None
        self._load_failed = False
        self._memory = OrderedDict()
        self._rows = {}
        self._hits = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 6)
        layout.setSpacing(7)
        bar = QHBoxLayout()
        self.picker = QComboBox()
        bind(self.picker, 'accessibleName', "选择任务轮次")
        self.picker.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.picker.activated.connect(self._pick)
        self._jump_epoch = 0
        self.jump = tool("link", tr("定位到对话中的这一轮"), None)
        _Click(self.jump, lambda: (self._jump_epoch, w.s.navigation, w.s.connection_epoch), self._jump)
        self.diff = tool("diff", tr("查看本轮改动"), self._review)
        bar.addWidget(self.picker, 1)
        bar.addWidget(self.jump)
        bar.addWidget(self.diff)
        layout.addLayout(bar)
        self.info = QLabel()
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        self.info.setWordWrap(True)
        self.info.setProperty("heading", True)
        layout.addWidget(self.info)
        self.meta = QLabel()
        self.meta.setTextFormat(Qt.TextFormat.PlainText)
        self.meta.setWordWrap(True)
        self.meta.setProperty("muted", True)
        layout.addWidget(self.meta)
        controls = QHBoxLayout()
        controls.setSpacing(2)
        self.search = SearchField()
        bind(self.search, 'placeholderText', "查找本轮命令、文件、输出")
        bind(self.search, 'accessibleName', "查找本轮命令、文件、输出")
        self.search.textChanged.connect(self._filter)
        self.search.step.connect(self._move)
        self.previous = tool("up", tr("上一个结果"), lambda: self._move(-1))
        self.next = tool("down", tr("下一个结果"), lambda: self._move(1))
        self.errors = labeled(QPushButton, "异常")
        self.errors.setCheckable(True)
        bind(self.errors, 'toolTip', "只看异常操作和未转交或转交未确认的回答")
        self.errors.toggled.connect(self._filter)
        self.previous.setEnabled(False)
        self.next.setEnabled(False)
        controls.addWidget(self.search, 1)
        controls.addWidget(self.previous)
        controls.addWidget(self.next)
        controls.addWidget(self.errors)
        layout.addLayout(controls)
        self.note = QLabel()
        self.note.setProperty("muted", True)
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.tree = _Records()
        self.tree.setProperty("wrapItemTips", True)
        self.tree.setHeaderHidden(True)
        self.tree.setColumnCount(2)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tree.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.tree.setIndentation(15)
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        bind(self.tree, 'accessibleName', "执行过程")
        self.tree.setExpandsOnDoubleClick(False)
        self.tree.itemExpanded.connect(self._expand)
        self.tree.itemClicked.connect(self._click)
        self.tree.installEventFilter(self)
        layout.addWidget(self.tree, 1)
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._summary)

    def eventFilter(self, obj, event):
        if (obj is self.tree and event.type() == QEvent.KeyPress
                and event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space)
                and event.modifiers() in (Qt.NoModifier, Qt.KeypadModifier)):
            item = self.tree.currentItem()
            if item and item.childCount():
                if not event.isAutoRepeat():
                    self._click(item, 0)
                return True
        return super().eventFilter(obj, event)

    def activate(self, *args):
        target = args[0] if args else None
        self._load_failed = False
        self._destination = None
        if isinstance(target, dict):
            if target.get("entry"):
                cid = target.get("chat", self.w.s.cid)
                self._destination = (cid, target.get("id"), target["entry"], target.get("identity"))
            target = target.get("id")
        self.refresh(target)

    def find_in_panel(self):
        self.search.setFocus()
        self.search.selectAll()
        return True

    def paths(self, item):
        key = item.data(0, _ROLE)
        if self.w.s.cid != self.cid or not self._turn or not key.startswith("tool"):
            return []
        row = self._turn["tools"][int(key[4:])]
        if row.get("kind") != "files":
            return []
        return _paths(row, self.w.s.project().get("path"))

    def _pick(self, index):
        if index < 0:
            return
        self._pin = self.picker.itemData(index) if index else None
        self._destination = self._request = None
        self._load_failed = False
        self.refresh()

    def _review(self):
        if self._turn and self.cid == self.w.s.cid:
            self.w.show_panel("review", self._turn)

    def _jump(self):
        if self.tid and self.cid == self.w.s.cid:
            self.w.show_turn(self.tid)

    def _remember(self):
        if self.tid and self._turn:
            self._memory[self.cid, self.tid] = (
                {k: hash(entry_identity(self._turn, k)) for k, item in self._rows.items() if item.isExpanded()},
                self.tree.verticalScrollBar().value())
            if len(self._memory) > 60:
                self._memory.popitem(last=False)
        self.tree.clear()
        self._rows.clear()
        self._hits.clear()
        self.previous.setEnabled(False)
        self.next.setEnabled(False)
        self._request = self._turn = None
        self._load_failed = False

    def refresh(self, target=None):
        s = self.w.s
        turns = s.data.get("turns", [])
        ids = s.data.get("turnIds") or [t["id"] for t in turns]
        changed = self.cid != s.cid
        if self._destination and (self._destination[0] != s.cid or self._destination[1] not in ids):
            self._destination = target = None
            self.w.notify(tr("任务已变化，请重新选择"))
        if changed or self._pin not in ids:
            self._pin = None
        if target and target in ids:
            self._pin = target
        tid = self._pin or (ids[-1] if ids else "")
        if changed or self.tid != tid:
            self._jump_epoch += 1
            self._remember()
            self.cid, self.tid = s.cid, tid
            if changed:
                self._extra = None
                with QSignalBlocker(self.search), QSignalBlocker(self.errors):
                    self.search.clear()
                    self.errors.setChecked(False)
        if ids != self._ids or changed:
            self._ids = list(ids)
            with QSignalBlocker(self.picker):
                self.picker.clear()
                by_id = {t["id"]: t for t in turns}
                for i, key in reversed(list(enumerate(ids, 1))):
                    text = _one_line((by_id.get(key, {}).get("text") or "").lstrip()[:80])
                    self.picker.addItem(tr("第 {} 轮", i) + ("   " + text[:40] if text else ""), key)
        self.number = self._ids.index(tid) + 1 if tid else 0
        self.picker.setCurrentIndex(len(ids) - self.number if tid else -1)
        self.jump.setEnabled(bool(tid))
        if not tid:
            self.diff.hide()
            self._summary()
            bind(self.note, 'text', "执行记录将在开始任务后显示")
            return
        turn = next((t for t in turns if t["id"] == tid), None)
        if self._extra and self._extra["id"] == tid:
            if turn is None:
                turn = self._extra
            else:
                self._extra = None
        if turn is None:
            # A resync can keep a turn ID but drop its body. Retire the old
            # rows until the detail request supplies the current snapshot.
            if self._turn is not None:
                self._remember()
            self.diff.hide()
            self._summary()
            self._fetch()
            return
        self._request = None
        self.diff.setVisible(bool(turn.get("diff")))
        # Reply text streams far more often than command status changes.
        previous = self._turn
        self._turn = turn
        if previous is None or any(previous.get(k) != turn.get(k) for k in _DETAIL_FIELDS):
            self._render(previous)
        self._summary()
        if self._destination:
            cid, tid, key, expected = self._destination
            self._destination = None
            item = self._rows.get(key)
            if ((cid, tid) != (self.cid, self.tid) or not item
                    or expected is not None and expected != entry_identity(turn, key)):
                self.w.notify(tr("执行记录已更新，请重新选择"))
                return
            if item.isHidden():
                with QSignalBlocker(self.search), QSignalBlocker(self.errors):
                    if not self._matches(item, self.search.text().strip().casefold()):
                        self.search.clear()
                    if item.data(1, _ROLE) not in _ISSUES:
                        self.errors.setChecked(False)
                self._filter()
            self._reveal(item)

    def _fetch(self):
        if self._request or self._load_failed:
            return
        s = self.w.s
        if not s.online:
            bind(self.note, 'text', "连接恢复后读取本轮记录")
            return
        ticket = self._request = object()
        cid, tid = self.cid, self.tid
        bind(self.note, 'text', "读取任务详情…")

        def failed(message):
            if self._request is ticket and s.cid == cid:
                self._request = self._destination = None
                self._load_failed = True
                self.note.setText(message + tr("，重新选择本轮可重试"))

        def done(result):
            if self._request is not ticket or s.cid != cid:
                return
            items = result.get("turns") or []
            if result.get("chat") != cid or len(items) != 1 or items[0]["id"] != tid:
                failed(tr("轮次不匹配"))
                return
            self._extra = items[0]
            self.refresh()

        s.api.get("turns", dict(chat=cid, first=tid, last=tid), done, failed)

    def hideEvent(self, event):
        super().hideEvent(event)
        self._timer.stop()
        if not event.spontaneous():
            self._jump_epoch += 1
            self._request = self._destination = None

    def showEvent(self, event):
        super().showEvent(event)
        self._summary()

    def _summary(self):
        t = self._turn
        if not t:
            self._timer.stop()
            self.info.setText(tr("轮次详情") if self.tid else tr("暂无任务"))
            self.meta.clear()
            self.meta.setToolTip("")
            return
        running = t.get("state") == "running"
        online = self.w.s.online
        if running and online and self.isVisible() and not self._timer.isActive():
            self._timer.start()
        elif not running or not online:
            self._timer.stop()
        if self.cid != self.w.s.cid:
            self._timer.stop()
            return
        chat = self.w.s.chat() or {}
        state = _STATES.get(t.get("state"), tr("未确认"))
        if running:
            if not online:
                state = tr("连接中断，等待重连")
            elif chat.get("saving"):
                state = tr("正在保存结果")
            elif chat.get("stopping"):
                state = tr("正在停止")
            elif chat.get("waiting") or self.w.s.data.get("question"):
                state = tr("等待你的回答")
        seconds = t.get("duration")
        when = t.get("created")
        if running and online and when:
            seconds = time() - when
        steps = (t.get("plan") or {}).get("steps") or []
        completed = sum(item.get("status") == "completed" for item in steps)
        warning = reply_warning(t)
        if warning and t.get("state") == "done":
            state = tr("本轮已结束")
        summary = [warning, state, _elapsed(seconds), tr("计划 {}/{}", completed, len(steps)) if steps else "",
                   tr("{} 次操作", len(t.get('tools') or []))]
        self.info.setText("  ·  ".join(filter(None, summary)))
        source = _DEVICES.get(t.get("device"), "")
        target = _DEVICES.get(t.get("target"), "")
        origin = t.get("originDevice")
        stamp = datetime.fromtimestamp(when).strftime("%m-%d %H:%M") if when else ""
        preference = tr("偏好 {}", target) if target else ""
        if t.get("device") in ("windows", "mac") and origin in ("windows", "mac") and origin != t["device"]:
            device = tr("{} 提交  ·  “本机”指 {}", source, _DEVICES[origin])
            prefix = "  ·  ".join(filter(None, (device, preference)))
            meta = [stamp, t.get("model")]
        else:
            prefix = ""
            meta = [stamp, tr("{} 发起", source) if source else "", preference, t.get("model")]
        model_index = len(meta) - 1
        usage = t.get("usage") or {}
        if "input" in usage and "output" in usage:
            meta.append(tr("输入 {} / 输出 {}", f"{usage['input']:,}", f"{usage['output']:,}"))
        detail = "  ·  ".join(filter(None, meta))
        full = "\n".join(filter(None, (prefix, detail)))
        self.meta.setToolTip(full)
        model = t.get("model")
        if model:
            room = max(80, self.contentsRect().width() - 28)
            short = self.meta.fontMetrics().elidedText(model, Qt.ElideMiddle, room)
            meta[model_index] = short
            detail = "  ·  ".join(filter(None, meta))
        self.meta.setText("\n".join(filter(None, (prefix, detail))))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width() and self._turn:
            self._summary()

    def _render(self, previous):
        first = previous is None
        tree = self.tree
        scroll = tree.verticalScrollBar()
        records = list(_entries(self._turn))
        keys = {r[0] for r in records}
        opened, top = self._memory.get((self.cid, self.tid), ({}, 0)) if first else ({}, scroll.value())
        tree.setUpdatesEnabled(False)
        try:
            moved = _shifted_notes(previous, self._turn) if previous else {}
            for new, old in reversed(moved.items()):
                if old in self._rows:
                    item = self._rows[new] = self._rows.pop(old)
                    item.setData(0, _ROLE, new)
            for key, item in list(self._rows.items()):
                if key not in keys or (previous and key not in moved and not _same_entry(previous, self._turn, key)):
                    if item.isSelected():
                        tree.setCurrentItem(None)
                    self._rows.pop(key)
                    tree.takeTopLevelItem(tree.indexOfTopLevelItem(item))
            for index, (key, glyph, label, body, status, duration) in enumerate(records):
                item = self._rows.get(key)
                if item is None:
                    item = self._rows[key] = QTreeWidgetItem()
                    item.setData(0, _ROLE, key)
                    tree.insertTopLevelItem(index, item)
                    QTreeWidgetItem(item)
                if item.text(0) != label or item.data(1, _ROLE) != status:
                    item.setText(0, label)
                    item.setToolTip(0, label)
                    item.setData(1, _ROLE, status)
                    tone = "error" if status in _ISSUES else "accent" if status == "running" else "muted"
                    item.setIcon(0, icon(glyph, 15, tone))
                caption = REPLY_STATES.get(status) or _STATES.get(status)
                status_text = " · ".join(filter(None, (caption, duration)))
                item.setText(1, status_text)
                item.setToolTip(1, tr("已写入 Codex 的输入管道，无法确认模型是否收到。")
                                if status == "replyWritten" else status_text)
                item.setData(0, _ROLE + 1, body)
                detail = tree.itemWidget(item.child(0), 0)
                if detail:
                    detail.update_body(body)
                if ((key in opened and opened[key] == hash(entry_identity(self._turn, key)))
                        or (key == "error" and (self.cid, self.tid) not in self._memory and first)):
                    item.setExpanded(True)
            self._filter()
            tree.doItemsLayout()
            scroll.setValue(top)
        finally:
            tree.setUpdatesEnabled(True)

    def _expand(self, item):
        if not item.childCount() or self.tree.itemWidget(item.child(0), 0):
            return
        # Spanning on insertion would synchronously lay out the whole tree
        # once per record, even when every detail is collapsed.
        item.child(0).setFirstColumnSpanned(True)
        detail = _Detail(self, item)
        self.tree.setItemWidget(item.child(0), 0, detail)
        detail.update_body(item.data(0, _ROLE + 1))

    def _click(self, item, column):
        if item.childCount():
            item.setExpanded(not item.isExpanded())

    @staticmethod
    def _matches(item, needle):
        return not needle or any(needle in t.casefold() for t in (
            item.text(0), item.text(1), item.data(0, _ROLE + 1)))

    def _filter(self, *_):
        if _:
            self._destination = None
        if not self._turn:
            return  # Keep loading, offline and retry messages until the turn arrives.
        query = self.search.text().strip()
        needle = query.casefold()
        self._hits = []
        failures = 0
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            error = item.data(1, _ROLE) in _ISSUES
            failures += error
            show = self._matches(item, needle) and (error or not self.errors.isChecked())
            item.setHidden(not show)
            if show:
                self._hits.append(item)
            detail = self.tree.itemWidget(item.child(0), 0)
            if detail:
                detail.match(query)
        self.previous.setEnabled(bool(self._hits))
        self.next.setEnabled(bool(self._hits))
        if not self.tid:
            msg = tr("执行记录将在开始任务后显示")
        elif not self._rows:
            msg = tr("本轮暂无执行记录")
        elif not self._hits:
            msg = tr("没有匹配的记录") if query else tr("本轮没有异常")
        elif query or self.errors.isChecked():
            msg = tr("{} 条匹配记录", len(self._hits))
        else:
            msg = (tr("{} 条异常  ·  ", failures) if failures else "") + tr("点击记录查看详情")
        self.note.setText(msg)

    def _move(self, step):
        if not self._hits:
            return
        current = self.tree.currentItem()
        if current in self._hits:
            index = (self._hits.index(current) + step) % len(self._hits)
        else:
            index = 0 if step > 0 else -1
        self._reveal(self._hits[index])

    def _reveal(self, item):
        item.setExpanded(True)
        self.tree.setCurrentItem(item)
        item.setSelected(True)
        self.tree.doItemsLayout()
        self.tree.scrollToItem(item, QAbstractItemView.ScrollHint.PositionAtTop)
        detail = self.tree.itemWidget(item.child(0), 0)
        if detail:
            cursor = detail.match(self.search.text().strip())
            if cursor and not cursor.isNull():
                cursor.clearSelection()
                detail.text.setTextCursor(cursor)
                detail.text.ensureCursorVisible()
