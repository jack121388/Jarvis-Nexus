"""Read and annotate a captured unified diff without reopening any files."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from typing import NamedTuple, Optional

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QColor, QFontDatabase, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QHBoxLayout, QLabel,
    QTableView, QVBoxLayout, QWidget,
)

from ..i18n import bind, labeled, tr
from ..chat.answer_text import DraftTextEdit
from ..design import color, confirm_action, tool
from . import ActionBar, ActionButton, SearchField


@dataclass(frozen=True)
class Row:
    kind: str
    text: str
    hunk: int
    old: Optional[int] = None
    new: Optional[int] = None
    incomplete: bool = False


_HUNK = re.compile(r"^@@ -([0-9]{1,10})(?:,([0-9]{1,10}))? \+([0-9]{1,10})(?:,([0-9]{1,10}))? @@")
_ESCAPES = dict(a="\a", b="\b", f="\f", n="\n", r="\r", t="\t", v="\v")


def _decode(match):
    # Git quotes UTF-8 as sequences of octal bytes, not Unicode codepoints.
    if match[1]:
        try:
            return bytes(int(n, 8) for n in match[1][1:].split("\\")).decode("utf-8", "replace")
        except ValueError:
            return "\ufffd"
    return _ESCAPES.get(match[2], match[2])


def _path(raw, prefix=True):
    name = raw.partition("\t")[0]
    if len(name) > 1 and name.startswith('"') and name.endswith('"'):
        try:
            name = json.loads(name)
            name.encode("utf-8")
        except (ValueError, UnicodeError):
            name = re.sub(r"((?:\\[0-7]{3})+)|\\(.)", _decode, raw.partition("\t")[0][1:-1])
    if name == "/dev/null":
        return ""
    return name[2:] if prefix and name.startswith(("a/", "b/")) else name


def _git_names(value):
    quoted = re.match(r'^"(?:[^"\\]|\\.)*" ', value)
    if quoted:
        return _path(value[:quoted.end()-1]), _path(value[quoted.end():])
    # A plain Git path can itself contain " b/". Prefer the identical pair
    # when only a mode change or binary diff supplies names here.
    half = len(value) // 2
    if value[half:half+3] == " b/" and value[2:half] == value[half+3:]:
        return _path(value[:half]), _path(value[half+1:])
    sep = re.search(r' "?b/', value)
    if not sep:
        return "", _path(value)
    return _path(value[:sep.start()]), _path(value[sep.start()+1:])


def parse_patch(patch: str) -> list[dict]:
    return _parse_patch(patch, details=True)


def _parse_patch(patch, *, details):
    if not isinstance(patch, str) or not patch:
        return []
    raw = patch.split("\n")
    lines = [s.removesuffix("\r") for s in raw] if "\r" in patch else raw
    cut = len(patch) == 100001 and patch.endswith("…")
    files = []
    file = None
    first = old_left = new_left = 0
    old = new = 0
    hunk = -1
    has_body = bad = False

    def finish(end):
        if file is None:
            return
        file["truncated"] |= bool(old_left or new_left or bad or (cut and end == len(raw)))
        if details:
            rows = file["rows"]
            if end == len(raw) and raw[-1] and rows and file["truncated"]:
                rows[-1] = replace(rows[-1], incomplete=True)
            file["patch"] = "\n".join(raw[first:end]) + ("\n" if end < len(raw) else "")
        file["path"] = file["newPath"] or file["oldPath"]
        file["hunks"] = hunk + 1
        files.append(file)

    def start(i, before="", after=""):
        nonlocal file, first, old_left, new_left, hunk, has_body, bad
        finish(i)
        first, old_left, new_left, hunk, has_body, bad = i, 0, 0, -1, False, False
        file = dict(oldPath=before, newPath=after, status="M", rows=[],
                    additions=0, deletions=0, binary=False, truncated=False)

    i = 0
    while i < len(lines):
        text = lines[i]
        i += 1
        # A deleted or added line can look exactly like a file header.
        # Count it even when the collapsed conversation needs no row objects.
        if file and (old_left or new_left) and text and text[0] in "-+ ":
            sign = text[0]
            if sign == "-" and old_left:
                if details:
                    file["rows"].append(Row("del", text[1:], hunk, old=old, incomplete=bad))
                old += 1
                old_left -= 1
                file["deletions"] += 1
            elif sign == "+" and new_left:
                if details:
                    file["rows"].append(Row("add", text[1:], hunk, new=new, incomplete=bad))
                new += 1
                new_left -= 1
                file["additions"] += 1
            elif sign == " " and old_left and new_left:
                if details:
                    file["rows"].append(Row("context", text[1:], hunk, old, new, bad))
                old += 1
                new += 1
                old_left -= 1
                new_left -= 1
            else:
                bad = True
            continue
        if text.startswith("diff --git "):
            start(i-1, *_git_names(text[11:]))
            continue
        if file and file["binary"]:
            continue
        match = _HUNK.match(text)
        if match:
            if not file:
                start(i-1)
            file["truncated"] |= bool(old_left or new_left or bad)
            old, old_left = int(match[1]), int(match[2] or 1)
            new, new_left = int(match[3]), int(match[4] or 1)
            bad = bool((old_left and not old) or (new_left and not new))
            hunk += 1
            has_body = True
            if details:
                file["rows"].append(Row("hunk", text, hunk))
            continue
        if file and text.startswith("\\ "):
            has_body = True
            if details:
                file["rows"].append(Row("meta", text, hunk))
            continue
        if file and (old_left or new_left):
            bad = True
        elif text.startswith("--- ") and i < len(lines) and lines[i].startswith("+++ "):
            if not file or has_body:
                start(i-1)
            before, after = _path(text[4:]), _path(lines[i][4:])
            i += 1
            has_body = True
            file.update(oldPath=before, newPath=after)
            if not before:
                file["status"] = "A"
            elif not after:
                file["status"] = "D"
            elif before != after and file["status"] != "C":
                file["status"] = "R"
        elif file:
            if text.startswith("new file mode "):
                file.update(oldPath="", status="A")
            elif text.startswith("deleted file mode "):
                file.update(newPath="", status="D")
            elif text.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
                action, side, name = text.split(" ", 2)
                file["oldPath" if side == "from" else "newPath"] = _path(name, False)
                file["status"] = "C" if action == "copy" else "R"
            elif text.startswith(("Binary files ", "GIT binary patch")):
                file["binary"] = True
            elif text == "…" or text.startswith("@@") or (text.startswith(("+", "-")) and text != "-- "):
                file["truncated"] = True
    finish(len(raw))
    return files


class PatchEntry(NamedTuple):
    path: str
    occurrence: int
    old_path: str
    status: str
    additions: int
    deletions: int
    binary: bool
    partial: bool


class PatchSummary(NamedTuple):
    entries: tuple[PatchEntry, ...]
    additions: int
    deletions: int
    count: int
    partial: bool
    hidden: bool
    unknown: bool


def summarize_patch(patch: str, *, files=None) -> PatchSummary:
    """Keep only the counts and the inspector's (path, occurrence) keys."""
    if not isinstance(patch, str) or not patch.strip():
        return PatchSummary((), 0, 0, 0, False, False, False)
    if patch == "含敏感信息，已隐藏":
        return PatchSummary((), 0, 0, 0, False, True, False)
    if files is None:
        files = _parse_patch(patch, details=False)
    entries = []
    seen = {}
    count = additions = deletions = 0
    for file in files:
        path = file["path"]
        if not path or path not in seen:
            count += 1
        seen[path] = seen.get(path, 0) + 1
        additions += file["additions"]
        deletions += file["deletions"]
        entries.append(PatchEntry(path, seen[path], file["oldPath"], file["status"],
                                  file["additions"], file["deletions"],
                                  file["binary"], file["truncated"]))
    partial = any(entry.partial for entry in entries)
    return PatchSummary(tuple(entries), additions, deletions, count, partial, False, not entries)


def project_path(path, root):
    """Map a captured server path to a project-relative name without resolving it."""
    if not isinstance(path, str) or not path.isprintable() or any(c in path for c in "\\:\ufffd"):
        return ""
    if path.startswith("/"):
        if not isinstance(root, str) or not root.startswith("/"):
            return ""
        root = root.removesuffix("/")
        if not root or not path.startswith(root + "/"):
            return ""
        if any(part in ("", ".", "..") for part in root[1:].split("/")):
            return ""
        path = path[len(root) + 1:]
    return "" if any(part in ("", ".", "..") for part in path.split("/")) else path


def _scope_label(scope, side, turn_number, commit):
    if scope == "turn":
        title = tr("第 {} 轮", turn_number) if turn_number else tr("本轮")
    elif scope == "commit":
        title = (tr("提交 ") + commit[:8]).rstrip()
    elif scope == "staged":
        return tr("已暂存 · ") + (tr("上次提交") if side == "old" else tr("暂存区"))
    elif scope == "unstaged":
        return tr("未暂存 · ") + (tr("暂存区") if side == "old" else tr("工作区"))
    else:
        title = tr("工作区")
    return title + (tr(" · 原文件") if side == "old" else tr(" · 新文件"))


class _Lines(QAbstractTableModel):
    """Qt requests just the visible cells, including in a long patch."""

    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []
        self.chosen = set()
        self.side = "new"
        self.hit = -1

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else 4

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return (tr("原"), tr("新"), "", tr("改动"))[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        n, col = index.row(), index.column()
        row = self.rows[n]
        ink = {"add": "ok", "del": "error", "hunk": "accent", "meta": "muted"}.get(row.kind)
        if role == Qt.DisplayRole:
            if col == 0:
                return str(row.old or "")
            if col == 1:
                return str(row.new or "")
            if col == 2:
                return {"add": "+", "del": "−"}.get(row.kind, "")
            return row.text.expandtabs(4)
        if role == Qt.TextAlignmentRole and col < 3:
            return Qt.AlignVCenter | (Qt.AlignRight if col < 2 else Qt.AlignCenter)
        if role == Qt.ToolTipRole:
            if row.incomplete:
                return tr("此行内容不完整，无法引用")
            if col < 2 and (row.old if col == 0 else row.new):
                return tr("点击选择这一侧，按住 Shift 再点另一行可扩选")
        if role == Qt.ForegroundRole:
            if col < 2:
                return QColor(color("accent" if n in self.chosen and col == (self.side == "new") else "muted"))
            if ink and (col == 2 or row.kind in ("meta", "hunk")):
                return QColor(color(ink))
        if role == Qt.BackgroundRole:
            if n in self.chosen and (col >= 2 or col == (self.side == "new")):
                return QColor(color("selection"))
            if n == self.hit:
                return QColor(color("active"))
            if row.kind in ("add", "del"):
                shade = QColor(color(ink))
                shade.setAlpha(28)
                return shade
            if col < 2 or row.kind in ("hunk", "meta"):
                return QColor(color("side"))
        return None


class _Table(QTableView):
    picked = Signal(int, int, bool)
    copyRequested = Signal()

    def mousePressEvent(self, event):
        index = self.indexAt(event.position().toPoint())
        super().mousePressEvent(event)
        if index.isValid() and event.button() == Qt.LeftButton:
            self.picked.emit(index.row(), index.column(), bool(event.modifiers() & Qt.ShiftModifier))

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.Copy):
            self.copyRequested.emit()
            return
        select = event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space)
        extend = bool(event.modifiers() & Qt.ShiftModifier)
        if not select:
            super().keyPressEvent(event)
        if select or (extend and event.key() in (Qt.Key_Up, Qt.Key_Down)):
            index = self.currentIndex()
            if index.isValid():
                self.picked.emit(index.row(), index.column(), extend)


class _Comment(DraftTextEdit):
    accepted = Signal()

    def keyPressEvent(self, event):
        if (event.key() in (Qt.Key_Return, Qt.Key_Enter)
                and event.modifiers() & Qt.ControlModifier):
            if not self.composing and not event.isAutoRepeat():
                self.accepted.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class DiffView(QWidget):
    hunkChanged = Signal(int)
    cleared = Signal()

    def __init__(self, w):
        super().__init__()
        self.w = w
        self.file = {}
        self._identity = None
        self._matches = []
        self._cursor = -1
        self._anchor = None
        self._selection = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)
        self.search = SearchField(self._end_find)
        bind(self.search, 'placeholderText', "在当前差异中查找")
        bind(self.search, 'accessibleName', "在当前差异中查找")
        self.search.setMaxLength(256)
        self.search.textChanged.connect(self._find)
        self.search.step.connect(self._step)
        self.found = QLabel()
        self.find_bar = QWidget()
        bar = QHBoxLayout(self.find_bar)
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(2)
        bar.addWidget(self.search, 1)
        bar.addWidget(self.found)
        bar.addWidget(tool("up", tr("上一个匹配"), lambda: self._step(-1)))
        bar.addWidget(tool("down", tr("下一个匹配"), lambda: self._step(1)))
        bar.addWidget(tool("x", tr("结束查找"), self._end_find))
        self.find_bar.hide()
        layout.addWidget(self.find_bar)
        self.note = QLabel()
        self.note.setProperty("muted", True)
        self.note.setWordWrap(True)
        self.note.hide()
        layout.addWidget(self.note)
        self.lines = _Lines(self)
        self.table = _Table()
        bind(self.table, 'accessibleName', "差异，左侧原行号，右侧新行号")
        self.table.setModel(self.lines)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(max(23, self.table.fontMetrics().height()+5))
        self.table.horizontalHeader().setMinimumSectionSize(14)
        self.table.horizontalHeader().setDefaultAlignment(Qt.AlignCenter)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(2, 19)
        self.table.picked.connect(self._pick)
        self.table.copyRequested.connect(self._copy)
        layout.addWidget(self.table, 1)

        self.target = labeled(QLabel, "点击行号引用，按住 Shift 可多选")
        self.target.setWordWrap(True)
        self.target.setProperty("muted", True)
        layout.addWidget(self.target)
        self.comment = _Comment()
        bind(self.comment, 'placeholderText', "评论这段代码（可选）")
        bind(self.comment, 'accessibleName', "行评论")
        self.comment.setFixedHeight(66)
        self.comment.textChanged.connect(self._comment_changed)
        self.comment.compositionChanged.connect(self._comment_changed)
        self.comment.accepted.connect(self._append)
        self.comment.hide()
        layout.addWidget(self.comment)
        self.extend = labeled(ActionButton, "扩选")
        self.extend.setCheckable(True)
        bind(self.extend, 'toolTip', "点击后，在同一侧再选择结束行")
        self.extend.toggled.connect(lambda checked: self.extend.setText(tr("选结束行") if checked else tr("扩选")))
        copy = tool("copy", tr("复制选中代码"), self._copy)
        self.cancel = labeled(ActionButton, "取消")
        self.cancel.setFocusPolicy(Qt.TabFocus)
        self.cancel.clicked.connect(self._discard)
        self.cancel.setProperty("flat", True)
        self.reference = labeled(ActionButton, "引用代码")
        self.reference.setFocusPolicy(Qt.TabFocus)
        self.reference.setProperty("primary", True)
        self.reference.clicked.connect(self._append)
        self.actions = ActionBar((self.extend, copy), (None, self.cancel, self.reference))
        self.actions.hide()
        layout.addWidget(self.actions)

    def has_draft(self):
        return self._selection is not None

    def can_leave(self):
        if self.comment.composing:
            self.w.notify(tr("请先完成输入法选字"))
            return False
        return not self.comment.toPlainText().strip() or confirm_action(
            self, tr("未添加的评论"), tr("要放弃这条尚未添加到对话的评论吗？"), tr("放弃评论"), cancel=tr("继续编辑"))

    def _discard(self):
        if self.can_leave():
            self._reset()
            self.cleared.emit()

    def _reset(self):
        self.lines.chosen.clear()
        self._selection = self._anchor = None
        self.comment.clear()
        self.comment.hide()
        self.actions.hide()
        self.extend.setChecked(False)
        bind(self.target, 'text', "点击行号引用，按住 Shift 可多选")
        self.target.setToolTip("")
        self.table.viewport().update()
        self.hunkChanged.emit(-1)

    def clear(self):
        self.set_file({}, "")

    def set_file(self, file, scope, turn_number=0):
        file = file or {}
        session = self.w.s
        destination = (session.pid, session.cid)
        identity = (destination, scope, turn_number, file.get("commit"), file.get("path"),
                    file.get("patch"), file.get("truncated"), file.get("binary"))
        if self._identity == identity:
            return
        self._identity = identity
        self._destination = destination
        self._scope = scope
        self._turn = turn_number
        if "rows" not in file:
            parsed = parse_patch(file.get("patch"))
            if parsed:
                file = {**parsed[0], **file, "truncated": parsed[0]["truncated"] or file.get("truncated")}
        self.file = file.copy()
        self._reset()
        self.lines.beginResetModel()
        rows = self.lines.rows = self.file.get("rows", [])
        self.lines.endResetModel()
        self.table.scrollToTop()
        self.table.horizontalScrollBar().setValue(0)
        metrics = self.table.fontMetrics()
        max_n = max((max(r.old or 0, r.new or 0) for r in rows), default=0)
        width = max(34, metrics.horizontalAdvance(str(max_n))+13)
        self.table.setColumnWidth(0, width)
        self.table.setColumnWidth(1, width)
        self.table.setColumnWidth(3, max(120, max(
            (metrics.horizontalAdvance(row.text.expandtabs(4))+24 for row in rows), default=0)))
        self._find()
        if file.get("binary"):
            reason = tr("二进制文件，无法按行审阅")
        elif file.get("truncated"):
            reason = tr("差异不完整，只能引用已完整显示的行")
        elif not rows:
            reason = tr("没有可预览的文本变化") if file else ""
        else:
            reason = ""
        self.note.setText(reason)
        self.note.setVisible(bool(reason))
        self.target.setVisible(bool(rows))
        self.table.horizontalHeader().setVisible(bool(rows))

    def _comment_changed(self):
        typed = bool(self.comment.toPlainText().strip())
        self.reference.setText(tr("添加到对话") if typed else tr("引用代码"))
        self.reference.setEnabled(not self.comment.composing)
        self.cancel.setEnabled(not self.comment.composing)
        self.extend.setEnabled(not typed and not self.comment.composing)
        if typed:
            self.extend.setChecked(False)

    def _pick(self, index, column, extend):
        rows = self.lines.rows
        row = rows[index]
        if self.comment.composing or self.comment.toPlainText().strip():
            self.w.notify(tr("请先添加或取消当前评论"))
            return
        if row.kind == "hunk":
            if self._selection is not None:
                self.w.notify(tr("请先引用或取消已选代码，再选择改动块"))
                return
            self.hunkChanged.emit(-1 if self.file.get("truncated") else row.hunk)
            self.target.setText(tr("第 %s 个改动块") % (row.hunk+1))
            return
        if row.kind == "meta":
            return
        extending = (extend or self.extend.isChecked()) and self._anchor is not None
        if column < 2:
            side = ("old", "new")[column]
        elif extending:
            side = self.lines.side
        else:
            side = "old" if row.new is None else "new"
        if extending and side != self.lines.side:
            self.w.notify(tr("请在同一侧选择结束行"))
            return
        if getattr(row, side) is None:
            self.w.notify(tr("这一侧没有对应代码，请点击有行号的一侧"))
            return
        anchor = self._anchor if extending else index
        if row.hunk != rows[anchor].hunk:
            self.w.notify(tr("改动块之间可能缺少代码，请在同一块内选取"))
            return
        start, end = sorted((anchor, index))
        chosen = [i for i in range(start, end+1) if getattr(rows[i], side) is not None]
        first, last = getattr(rows[start], side), getattr(rows[end], side)
        if (not first or last-first+1 != len(chosen) or any(rows[i].incomplete for i in chosen)):
            self.w.notify(tr("选区内容不完整，请缩小范围"))
            return
        path = self.file.get(side+"Path", self.file.get("path"))
        if not path or "\ufffd" in path or self.file.get("binary"):
            self.w.notify(tr("无法准确确定此处的原文和路径"))
            return
        label = _scope_label(self._scope, side, self._turn, self.file.get("commit", ""))
        source = "\n".join(rows[i].text for i in chosen)
        self._selection = (path, first, last, source, label)
        self._anchor = anchor
        self.lines.chosen = set(chosen)
        self.lines.side = side
        self.extend.setChecked(False)
        self.target.setText(tr("{} · 第 {}{} 行", label, first, ('–'+str(last) if last != first else '')))
        self.target.setToolTip(json.dumps(path, ensure_ascii=False))
        self.comment.show()
        self.actions.show()
        self.table.viewport().update()
        self.hunkChanged.emit(-1 if self.file.get("truncated") else row.hunk)

    def current_location(self):
        """Return a new-side range and the exact lines to verify in the editor."""
        file = self.file
        path = file.get("path")
        if (not path or file.get("newPath") != path or file.get("status") == "D"
                or file.get("binary") or file.get("truncated")
                or not project_path(path, self.w.s.project().get("path") if path.startswith("/") else None)):
            return ()
        if self._selection is not None:
            selected, first, last, text, _ = self._selection
            if self.lines.side == "new" and selected == path and text.strip():
                return first, last, tuple(text.split("\n"))
            return ()
        # A separator or closing brace alone is a poor automatic anchor.
        for row in self.lines.rows:
            if row.kind == "add" and row.new and not row.incomplete and any(c.isalnum() for c in row.text):
                return row.new, row.new, (row.text,)
        return ()

    def _copy(self):
        if self._selection is not None:
            QApplication.clipboard().setText(self._selection[3])
            self.w.notify(tr("已复制代码"))

    def _append(self):
        if not self._selection or self.comment.composing:
            return
        if self.w.compose.input.composing:
            self.w.notify(tr("请先完成输入法选字"))
            return
        s = self.w.s
        if self._destination != (s.pid, s.cid) or s.loading:
            self.w.notify(tr("对话已切换，请返回原对话添加评论"))
            return
        from .editor import format_reference
        try:
            text = format_reference(*self._selection, self.comment.toPlainText(),
                                    old_path=self.file.get("oldPath", ""),
                                    new_path=self.file.get("newPath", ""))
            if self.w.compose.append_text(text) is False:
                return
        except ValueError as error:
            self.w.notify(str(error))
            return
        self._reset()
        self.cleared.emit()

    def reading_position(self):
        row = max(0, self.table.rowAt(0))
        return (row, -self.table.rowViewportPosition(row), self.table.horizontalScrollBar().value(),
                not self.find_bar.isHidden(), self.search.text(), self._cursor)

    def restore_reading(self, position):
        # Search reveals a hit in the first column. Restore the actual viewport
        # last, since the reader may have scrolled away from that hit.
        row, offset, left, visible, text, match = position
        self.find_bar.setVisible(visible)
        self.search.setText(text)
        if match > 0:
            self._step(match)
        self.layout().activate()
        self.table.doItemsLayout()
        top = self.table.verticalHeader().sectionPosition(row)
        self.table.verticalScrollBar().setValue(top + min(offset, self.table.rowHeight(row) - 1))
        self.table.horizontalScrollBar().setValue(left)

    def find_in_panel(self):
        if not self.lines.rows:
            return False
        self.find_bar.show()
        self.search.setFocus()
        self.search.selectAll()
        return True

    def _end_find(self):
        self.search.clear()
        self.find_bar.hide()
        self.table.setFocus()

    def _find(self):
        word = self.search.text().casefold()
        self._matches = [i for i, row in enumerate(self.lines.rows) if word in row.text.casefold()] if word else []
        self._cursor = -1
        self._step(1)

    def _step(self, delta):
        if self._matches:
            self._cursor = (self._cursor+delta) % len(self._matches)
            self.lines.hit = self._matches[self._cursor]
            self.table.scrollTo(self.lines.index(self.lines.hit, 0), QAbstractItemView.PositionAtCenter)
        else:
            self.lines.hit = -1
        self.found.setText(f"{self._cursor+1}/{len(self._matches)}" if self.search.text() else "")
        self.table.viewport().update()
