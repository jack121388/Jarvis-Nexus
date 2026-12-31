"""Inspect task-local changes and explicitly restore reviewed server files."""
import re

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QSizePolicy, QSplitter,
    QStackedWidget, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from .._selection import bind_selection, selected_row
from ..design import color, icon, tool
from ..i18n import bind, project_name, tr
from . import _snapshot_receipts as receipts
from ._center_view import Button, Caption, stamp
from ._snapshot_view import Preview, STATES, STATUS, configure, confirm, tip


_PAGE = 100
_ID = re.compile("[0-9a-f]{32}")
_LOADING = "正在读取快照…"
_NONE = "还没有可用快照。项目任务开始时会自动记录符合条件的文件。"
_OFFLINE = "连接服务器后可查看快照"
_ERROR = "快照数据不可用，请刷新后重试"
_LIMITED = "部分文件超过限制或无法安全读取，仅显示已记录的改动"


def _combo(caption):
    box = QComboBox()
    box.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
    box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    box.setMinimumWidth(64)
    box.currentTextChanged.connect(lambda text: box.setToolTip(tip(text)))
    bind(box, "accessibleName", caption)
    return box


def _valid_file(row):
    return (isinstance(row, dict) and _ID.fullmatch(row["id"]) and row["status"] in STATUS
            and row["restored"] in (0, 1) and row["reported"] in (0, 1)
            and isinstance(row["path"], str) and row["path"].isprintable() and len(row["path"]) <= 1024
            and all(row[key] is None or type(row[key]) is int and 0 <= row[key] <= 1 << 20
                    for key in ("oldSize", "newSize")))


class Page(QWidget):
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.w, self.s = window, window.s
        self._closed = self._writing = self._prompt = False
        self._scope = self._session()
        self._ticket = self._settings = self._detail = self._patch = None
        self._delivery_check, self._matches = "", None
        self._rows, self._wanted, self._selected = [], "", ""
        self._offset = self._total = 0
        self._names = {}
        self._hint = _LOADING
        self._poll = QTimer(self, interval=5000)
        self._poll.timeout.connect(self._tick)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        top = QHBoxLayout()
        top.setSpacing(5)
        self.project = _combo("按项目筛选")
        self.project.currentIndexChanged.connect(self._filter)
        top.addWidget(self.project, 2)
        self.task = _combo("选择任务快照")
        self.task.currentIndexChanged.connect(self._choose)
        top.addWidget(self.task, 5)
        self.previous = tool("left", tr("上一页"), lambda: self._move(-1))
        self.next = tool("right", tr("下一页"), lambda: self._move(1))
        for button, label in ((self.previous, "上一页"), (self.next, "下一页")):
            bind(button, "toolTip", label)
            bind(button, "accessibleName", label)
            top.addWidget(button)
        self.open_task = Button("查看任务", "newTab")
        self.open_task.clicked.connect(self._open)
        top.addWidget(self.open_task)
        self.reload = tool("refresh", tr("刷新快照"), self.refresh)
        bind(self.reload, "accessibleName", "刷新快照")
        bind(self.reload, "toolTip", "刷新快照")
        top.addWidget(self.reload)
        layout.addLayout(top)

        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)
        self.message = QLabel()
        self.message.setTextFormat(Qt.PlainText)
        self.message.setAlignment(Qt.AlignCenter)
        self.message.setProperty("muted", True)
        self.message.setWordWrap(True)
        self.message.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.stack.addWidget(self.message)
        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.stack.addWidget(self.splitter)
        self.files = QListWidget()
        self.files.setTextElideMode(Qt.ElideMiddle)
        self.files.setMinimumWidth(150)
        self.files.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.files.setUniformItemSizes(True)
        bind_selection(self.files, self._pick)
        bind(self.files, "accessibleName", "快照中的文件改动")
        self.splitter.addWidget(self.files)
        pane = QWidget()
        pane.setMinimumWidth(180)
        body = QVBoxLayout(pane)
        body.setContentsMargins(10, 0, 0, 0)
        body.setSpacing(5)
        self.title = Caption()
        self.title.setProperty("heading", True)
        self.summary = Caption()
        self.delivery_match = Caption()
        self.delivery_match.setObjectName("snapshotDeliveryMatch")
        self.preview = Preview()
        heading = QHBoxLayout()
        heading.setSpacing(2)
        heading.addWidget(self.title, 1)
        self.position = QLabel()
        self.position.setTextFormat(Qt.PlainText)
        heading.addWidget(self.position)
        self.back = tool("chevronUp", "", lambda: self.preview.jump(-1))
        self.forward = tool("chevronDown", "", lambda: self.preview.jump(1))
        self.fit = tool("expand", "", None)
        self.fit.setCheckable(True)
        self.fit.setChecked(True)
        self.fit.toggled.connect(self.preview.wrap)
        self._review_tools = ((self.back, "上一个", "Shift+F7"), (self.forward, "下一个", "F7"),
                              (self.fit, "适应窗口", "Alt+Z"))
        for button, _, key in self._review_tools:
            button.setFixedSize(26, 26)
            heading.addWidget(button)
            shortcut = QShortcut(QKeySequence(key), pane)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(lambda b=button: b.isVisible() and b.click())
        self.preview.cursorPositionChanged.connect(self._position)
        self.preview.verticalScrollBar().valueChanged.connect(self._position)
        body.addLayout(heading)
        body.addWidget(self.summary)
        body.addWidget(self.delivery_match)
        body.addWidget(self.preview, 1)
        self.splitter.addWidget(pane)
        self.splitter.setSizes([230, 470])

        self.note = Caption()
        self.note.setObjectName("notice")
        layout.addWidget(self.note)
        bottom = QHBoxLayout()
        bottom.setSpacing(6)
        self.retention = Button("保留设置", "settings")
        self.retention.clicked.connect(self._configure)
        self.usage = Caption(muted=True)
        self.revert = Button("回退文件", "restore")
        self.revert.clicked.connect(lambda: self._restore(True))
        self.revert_all = Button("回退任务", "history")
        self.revert_all.clicked.connect(lambda: self._restore(False))
        bottom.addWidget(self.retention)
        bottom.addWidget(self.usage, 1)
        bottom.addWidget(self.revert)
        bottom.addWidget(self.revert_all)
        layout.addLayout(bottom)
        shortcut = QShortcut(QKeySequence(QKeySequence.Refresh), self)
        shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        shortcut.activated.connect(self.refresh)
        self.s.changed.connect(self._changed)
        self.s.projects_removed.connect(self._removed)
        self.refresh_language()

    def _session(self):
        s, api = self.s, self.s.api
        binding = getattr(s, "_binding", None)
        ready = (s.online and not getattr(s, "authorization_lost", False)
                 and not getattr(self.w, "_locked", False) and not getattr(self.w, "_closed", False)
                 and api is not None and not getattr(api, "_closed", False)
                 and not getattr(s, "_closed", False) and (not binding or binding == s._identity(s.data)))
        return (api, getattr(api, "base", ""), binding, s.data.get("device"), s.data.get("initialProject"),
                getattr(s, "connection_epoch", 0), bool(ready))

    def _changed(self):
        if self._closed:
            return
        if self._scope != self._session():
            self._scope = self._session()
            self._removed()
        elif (self._detail or self._ticket) and self._concealed(self._wanted):
            self._discard_review(STATES["hidden"])
        elif self._matches and not self._matches.live(self.s):
            # A chat outside the mounted history can only signal a revision.
            # Clear the old bytes first, then ask for the current snapshot.
            self._discard_review(_LOADING)
            self.refresh()

    def _concealed(self, tid):
        # A completed inspection may change only the answer. A missing row
        # in paged history says nothing about the task's visibility.
        return bool(tid) and any(
            isinstance(row, dict) and row.get("id") == tid and (
                row.get("redacted") or row.get("hidden") or row.get("isSecret")
                or any(row.get(key) == STATES["hidden"] for key in ("answer", "error", "diff")))
            for row in self.s.data.get("turns", ()))

    def _discard_review(self, hint):
        if not self._writing:
            self._ticket = None  # Drop late reads, never lose a pending write's outcome.
        self._empty(hint)
        for dialog in self.findChildren(QDialog, "snapshotRestoreConfirmation"):
            if dialog.isVisible():
                dialog.reject()

    def _removed(self, *_):
        if self._closed:
            return
        self._wanted = self._selected = ""
        self._ticket = self._settings = None
        self._rows, self._writing = [], False
        self._offset = self._total = 0
        self._names = {}
        self._options()
        self._empty(_OFFLINE)
        self.refresh()

    def _empty(self, hint):
        self._hint, self._detail, self._patch = hint, None, None
        self._delivery_check, self._matches = "", None
        with QSignalBlocker(self.files):
            self.files.clear()
        self._render()

    def _post(self, req, done, *, write=False):
        if self._scope != self._session() or not self._scope[-1] or self._closed or self._writing:
            self._changed()
            return
        self._writing = write
        self._ticket = token = object()
        self._controls()

        def finish(data, error=None):
            if not isValid(self) or self._closed or self._ticket is not token:
                return
            self._ticket, self._writing = None, False
            if self._scope != self._session():
                self._changed()
                return
            if req["action"] in ("detail", "diff") and self._concealed(req["task"]):
                self._discard_review(STATES["hidden"])
                return
            self._controls()
            try:
                if error is None and isinstance(data, dict):
                    return done(data)
            except (AttributeError, KeyError, ValueError, TypeError, OverflowError, IndexError):
                pass
            if write and (error is None or not getattr(error, "status", None)):
                self._empty("操作结果未确认，请刷新核对，避免重复操作")
            else:
                self._empty(str(error) if error else _ERROR)

        self.s.api.post("snapshots", req, finish, lambda error: finish(None, error))

    def refresh(self):
        if self._closed or self._writing or self._prompt or not self.isVisible():
            return
        if self._scope != self._session():
            self._changed()
            return
        if not self._scope[-1]:
            self._empty(_OFFLINE)
            return
        self._wanted = self._wanted or self.task.currentData() or ""
        self._empty(_LOADING)
        self._post(self._params(), self._loaded)

    def _params(self):
        req = dict(action="list", offset=self._offset)
        if self.project.currentData():
            req.update(project=self.project.currentData())
        if self._wanted:
            req.update(focus=self._wanted)
        return req

    def _loaded(self, data, polling=False):
        settings, rows = data["settings"], data["tasks"]
        if (not _ID.fullmatch(settings["revision"]) or not 1 <= settings["days"] <= 365
                or not 16 <= settings["mib"] <= 4096 or not 0 <= settings["used"] <= 4096 << 20
                or not isinstance(data["projects"], dict) or not all(
                    _ID.fullmatch(k) and isinstance(v, str) for k, v in data["projects"].items())
                or not all(type(data[k]) is int and 0 <= data[k] < 2**31 for k in ("total", "offset"))
                or not isinstance(rows, list) or len(rows) > _PAGE or not all(
                    _ID.fullmatch(row["id"]) and row["project"] in data["projects"] and row["name"].isprintable()
                    and (row["state"] in STATES or row["state"] == "ready")
                    and 0 <= row["restored"] <= row["count"] <= 256 for row in rows)):
            raise ValueError()
        previous = next((r for r in self._rows if r["id"] == self._wanted), None)
        current = next((r for r in rows if r["id"] == self._wanted), None)
        unchanged = self._rows == rows and self._names == data["projects"]
        self._offset, self._total = data["offset"], data["total"]
        self._settings, self._rows, self._names = settings, rows, data["projects"]
        if not polling or not unchanged:
            self._options()
        if polling and previous == current and (self._wanted or not rows):
            self._render()
            # A receipt can be published or withdrawn while the snapshot
            # version stays the same. Never reset the selection or diff for it.
            check = receipts.check(data)
            if self._detail and current and check != self._delivery_check:
                self._delivery_check, self._matches = "", None
                self._render_match()
                if check:
                    self._post(dict(action="detail", task=current["id"]),
                               lambda reply: self._inspect(reply, polling=True))
            return
        if self.task.currentData():
            self._choose()
        elif self._wanted:
            self._empty("此任务没有可用快照，可能尚未开始或快照已过期")
        else:
            self._empty(_NONE)

    def _options(self):
        project, task = self.project.currentData(), self._wanted or self.task.currentData()
        names = {pid: project_name(dict(id=pid, name=name), self.s) for pid, name in self._names.items()}
        with QSignalBlocker(self.project):
            self.project.clear()
            self.project.addItem(tr("全部项目"), "")
            for pid, label in sorted(names.items(), key=lambda pair: pair[1].casefold()):
                self.project.addItem(label, pid)
            self.project.setCurrentIndex(max(0, self.project.findData(project)))
        with QSignalBlocker(self.task):
            self.task.clear()
            for row in self._rows:
                if self.project.currentData() and row["project"] != self.project.currentData():
                    continue
                count = row["count"]
                suffix = (tr("已回退") if count and row["restored"] == count else
                          tr("{} 个文件", count) if count else tr(STATES.get(row["state"], _NONE)))
                title = " · ".join([stamp(row["created"]), names[row["project"]], row["id"][:8], suffix])
                self.task.addItem(title, row["id"])
                self.task.setItemData(self.task.count()-1, tip(title), Qt.ToolTipRole)
            self.task.setCurrentIndex(self.task.findData(task) if task else 0)
        self.task.setToolTip(tip(self.task.currentText()))
        self.project.setToolTip(tip(self.project.currentText()))

    def _filter(self):
        self._offset = 0
        self._move(0)

    def _move(self, step):
        self._wanted = self._selected = ""
        self._offset = max(0, self._offset + step * _PAGE)
        with QSignalBlocker(self.task):
            self.task.setCurrentIndex(-1)
        self.refresh()

    def _choose(self):
        self._ticket = None
        tid = self.task.currentData()
        if tid != self._wanted:
            self._selected = ""
        self._wanted = tid or ""
        self._empty(_LOADING if tid else _NONE)
        if tid:
            self._post(dict(action="detail", task=tid), self._inspect)

    def _inspect(self, data, polling=False):
        files = data["files"]
        if (data["task"] != self.task.currentData() or not _ID.fullmatch(data["version"])
                or not isinstance(files, list) or len(files) > 256 or not all(map(_valid_file, files))
                or len({row["id"] for row in files}) != len(files)
                or type(data["limited"]) is not bool or data["state"] not in (*STATES, "ready")):
            raise ValueError()
        project = next((r["project"] for r in self._rows if r["id"] == data["task"]
                        and r.get("version") == data["version"] and r["state"] == "ready"), None)
        self._delivery_check, self._matches = receipts.check(data), receipts.read(data, project)
        if self._matches and not self._matches.live(self.s):
            self._delivery_check, self._matches = "", None
        data = {k: v for k, v in data.items() if k not in ("deliveryMatches", "deliveryCheck")}
        if polling and data == self._detail:
            self._render_match()
            return
        self._detail = data
        self._hint = STATES.get(data["state"], "")
        self._display_files()
        self._pick()

    def _display_files(self):
        with QSignalBlocker(self.files):
            self.files.clear()
            selected = -1 if self._selected is None else 0
            for i, row in enumerate(self._detail["files"]):
                done = row["restored"]
                mark = tr("已回退") if done else tr(STATUS[row["status"]])
                text = mark + "  ·  " + row["path"]
                item = QListWidgetItem(text)
                item.setToolTip(tip(text))
                if done:
                    item.setIcon(icon("check", 15, "ok"))
                    item.setForeground(QColor(color("muted")))
                else:
                    tone = {"A": "ok", "D": "error", "M": "accent"}[row["status"]]
                    item.setIcon(icon("files", 15, tone))
                self.files.addItem(item)
                if self._selected == row["id"]:
                    selected = i
            self.files.setCurrentRow(selected)

    def _current(self):
        i = selected_row(self.files)
        if self._detail and 0 <= i < len(self._detail["files"]):
            return self._detail["files"][i]

    def _pick(self):
        if self._writing:
            with QSignalBlocker(self.files):
                index = next((i for i, f in enumerate(self._detail["files"]) if f["id"] == self._selected), -1)
                self.files.setCurrentRow(index)
            return
        row = self._current()
        self._patch = self._ticket = None
        # An explicit clear should survive a redraw. A task with no files
        # still needs its initial selection when changes arrive later.
        self._selected = row["id"] if row else (None if self.files.count() else "")
        self._render()
        if row:
            self._post(dict(action="diff", task=self._detail["task"], file=row["id"]), self._show_diff)

    def _show_diff(self, data):
        row = self._current()
        if (not row or row["path"] != data["path"] or data["status"] != row["status"]
                or not isinstance(data["patch"], str) or len(data["patch"]) > 125000):
            raise ValueError()
        self._patch = data
        self._render()

    def _position(self):
        count = len(self.preview.hunks)
        if count > 1:
            index = self.preview.current_hunk() + 1
            text = f"{index} / {count}"
            if self.position.text() == text:
                return
            self.position.setText(text)
            self.position.setAccessibleName(tr("第 %s 个改动块") % index)
            self.preview.viewport().update()

    def _render_match(self):
        row = self._current()
        text = self._matches.label(row["id"]) if row and self._matches and self._patch else ""
        self.delivery_match.setText(text)
        self.delivery_match.setToolTip(tip(text) if text else "")
        self.delivery_match.setVisible(bool(text))

    def _render(self):
        row, delta = self._current(), self._patch
        self.stack.setCurrentWidget(self.splitter if self._detail and self._detail["files"] else self.message)
        self.message.setText(tr(self._hint))
        notes = []
        if row and self._hint:
            notes.append(tr(self._hint))
        if self._detail and self._detail["limited"]:
            notes.append(tr(_LIMITED))
        if row:
            self.title.setText(row["path"])
            self.title.setToolTip(tip(row["path"]))
            info = [tr(STATUS[row["status"]]), tr("文件工具已报告") if row["reported"] else tr("任务期间变化，来源待核对")]
            text = tr(_LOADING)
            if delta:
                if delta.get("binary"):
                    text = tr("二进制文件，无法按行预览")
                    info.append(" → ".join("—" if row[k] is None else str(row[k]) + " B" for k in ("oldSize", "newSize")))
                else:
                    text = delta["patch"] or tr("没有可预览的文本变化")
                    info.append(f'+{delta["additions"]}  −{delta["deletions"]}')
                if delta.get("truncated"):
                    notes.append(tr("差异过大，未完整显示"))
                if delta.get("note"):
                    notes.append(tr(delta["note"]))
            self.summary.setText(" · ".join(info))
            self.preview.setPlainText(text)
        else:
            self.title.clear()
            self.title.setToolTip("")
            self.summary.clear()
            self.preview.clear()
        self._render_match()
        self.fit.setVisible(bool(row and delta and delta["patch"] and not delta.get("binary")))
        for widget in (self.back, self.forward, self.position):
            widget.setVisible(len(self.preview.hunks) > 1)
        self._position()
        self.note.setText("  ·  ".join(notes))
        self.note.setVisible(bool(notes))
        policy = self._settings
        self.usage.setText("" if not policy else tr("{} 天 · 已用 {} / {} MiB", policy["days"],
                                                     f'{policy["used"] / 1048576:.2f}', policy["mib"]))
        self._controls()

    def _controls(self):
        ready = not self._closed and self._scope[-1] and not self._writing and not self._prompt
        for widget in (self.project, self.task, self.files, self.reload):
            widget.setEnabled(ready)
        for button in (self.previous, self.next):
            button.setVisible(self._total > _PAGE)
        self.previous.setEnabled(ready and self._offset > 0)
        self.next.setEnabled(ready and self._offset + len(self._rows) < self._total)
        self.retention.setEnabled(ready and bool(self._settings))
        self.open_task.setEnabled(ready and bool(self.task.currentData()))
        row = self._current()
        allow = (ready and row and row["id"] == self._selected and self._detail["state"] == "ready" and self._patch)
        self.revert.setEnabled(bool(allow and not row["restored"]))
        self.revert_all.setEnabled(bool(allow and any(not x["restored"] for x in self._detail["files"])))

    def _open(self):
        if self.task.currentData() and self._scope == self._session() and self._scope[-1]:
            self.w.open_tasks(kind="center", task=self.task.currentData())

    def _configure(self):
        if not self.retention.isEnabled():
            return
        scope, previous = self._scope, self._settings
        self._prompt = True
        values = configure(self, previous)
        if not isValid(self) or self._closed:
            return
        self._prompt = False
        self._controls()
        if self._settings is not previous or scope != self._session():
            self.refresh()
            return
        if values:
            self._post(dict(action="settings", **values), lambda _: self.refresh(), write=True)

    def _restore(self, single):
        if not (self.revert if single else self.revert_all).isEnabled():
            return
        scope, task, row = self._scope, self._detail, self._current()
        if not row or row["id"] != self._selected or not self._patch:
            return
        rows = [row] if single else [x for x in task["files"] if not x["restored"]]
        self._prompt = True
        approved = confirm(self, self.task.currentText(), rows, single, task["limited"])
        if not isValid(self) or self._closed:
            return
        self._prompt = False
        self._controls()
        if task is not self._detail or self._session() != scope:
            self.refresh()
            return
        if not approved or row is not self._current() or not self._patch:
            return
        req = dict(action="restore", task=task["task"], version=task["version"], confirm=True)
        if single:
            req.update(file=row["id"])

        def done(data):
            if data["restored"] != len(rows):
                raise ValueError()
            self.w.notify(tr("已回退 {} 个文件", len(rows)))
            self.s.refresh()
            self.refresh()

        self._post(req, done, write=True)

    def focus_task(self, tid):
        if self._closed or self._writing or tid and not _ID.fullmatch(tid):
            return
        self._wanted, self._selected = tid, ""
        self._offset = 0
        with QSignalBlocker(self.project), QSignalBlocker(self.task):
            self.project.setCurrentIndex(0)
            self.task.setCurrentIndex(-1)
        self.refresh()

    def _tick(self):
        if (self._closed or not self.isVisible() or self._writing or self._prompt or self._ticket is not None
                or self.task.view().isVisible() or self.project.view().isVisible()):
            return
        if self._session() != self._scope:
            self._changed()
        elif (self._scope[-1] and not self._detail and self._hint in (_LOADING, STATES["hidden"])
              and not self._concealed(self._wanted)):
            self.refresh()
        elif self._scope[-1] and self._settings and (self._detail or self._hint == _NONE
                                                     or (self._wanted and not self.task.currentData())):
            self._post(self._params(), lambda data: self._loaded(data, polling=True))

    def showEvent(self, event):
        super().showEvent(event)
        if not self._closed:
            self._poll.start()
            self.refresh()

    def hideEvent(self, event):
        self._poll.stop()
        if not self._writing:
            self._ticket = None
        self._empty(_LOADING)
        super().hideEvent(event)

    def refresh_theme(self):
        self.preview.colors.rehighlight()
        self.summary.setStyleSheet(f'color:{color("sideText")}')
        for button, label, key in self._review_tools:
            name = tr(label) if button is self.fit else tr("改动") + " · " + tr(label)
            button.setAccessibleName(name)
            button.setToolTip(name + "  " + QKeySequence(key).toString(QKeySequence.NativeText))
        if self._detail:
            self._display_files()
        self._render()

    def refresh_language(self):
        self.previous.setIcon(icon("right" if self.isRightToLeft() else "left"))
        self.next.setIcon(icon("left" if self.isRightToLeft() else "right"))
        self._options()
        self.refresh_theme()

    def shutdown(self):
        self._closed = True
        self._poll.stop()
        self._ticket = self._settings = None
        self._rows = []
        self._names = {}
        self._options()
        self._empty(_OFFLINE)
