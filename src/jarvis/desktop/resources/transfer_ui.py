"""Native queue, version-specific collision choices and explicit move consent."""
from __future__ import annotations

import math
import time
from fractions import Fraction

from PySide6.QtCore import QItemSelectionModel, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QBoxLayout, QCheckBox, QDialog, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QPlainTextEdit, QProgressBar, QPushButton, QSizePolicy, QToolButton,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from .._selection import selected_item
from ..design import icon
from ..i18n import tr
from .browser_data import display, path_module
from .browser_view import date_text, size_text
from .labels import error_text, role_name
from .transfer_store import ACTIVE, FINISHED, WAITING, batch_action


def failure(code):
    messages = {
        "storage": "无法保存本机传输记录。请检查磁盘空间、权限及其他已打开的窗口。",
        "move_extra": "部分项目含有未复制的附加数据，已在源设备保留原件。",
        "move_legacy": "源设备不支持附加数据检查，已保留原件。请先更新源设备上的 Jarvis。",
        "move_unverified": "无法确认附加数据是否已全部复制，已在源设备保留相关原件。",
        "incomplete_tree": "文件夹含无法读取的项目，传输已停止。请单独选择可读的项目。",
        "interrupted": "上次传输中断。继续前会核对设备和文件版本。",
        "abort_pending": "传输已取消，目标设备暂时无法清理未完成的文件。",
        "uncertain": "未收到操作结果，请先核对两端的文件。",
    }
    return tr(messages[code]) if code in messages else error_text(code)


def _route(job):
    return role_name(job["source"]) + "  →  " + role_name(job["target"])


def _paths(job):
    source = job["current"] or job["paths"][0]
    target = job["output"] or job["directory"]
    return (role_name(job["source"]) + "  ·  " + display(source)
            + "   →   " + role_name(job["target"]) + "  ·  " + display(target))


def _title(job):
    path = job["paths"][0]
    first = path_module(path).basename(path_module(path).normpath(path)) or path
    if len(job["paths"]) > 1:
        return tr("{} 等 {} 项", display(first), len(job["paths"]))
    return display(job["name"] or first)


def _status(job):
    state = job["status"]
    if state == "running":
        if job.get("activity") == "verifying":
            return tr("校验 SHA-256")
        return tr({"scan": "正在统计", "copy": "传输中", "check": "核对移动结果",
                   "remove": "清理源文件"}.get(job["phase"], "传输中"))
    if state == "done" and job["move"] and job.get("error"):
        return tr("已保留原件")
    if state == "done" and job["skipped"]:
        return tr("已跳过 {} 项", job["skipped"])
    return tr({"queued": "排队中", "confirm": "等待确认", "conflict": "同名冲突", "retrying": "等待重试",
               "failed": "失败", "done": "已完成", "cancelled": "已取消", "paused": "已暂停",
               "pausing": "正在暂停", "cancelling": "正在取消"}[state])


def _stats(job):
    done = job["copied"] + job["offset"]
    total = job["size"] - job["skipped_size"]
    speed, eta = "—", "—"
    if job["phase"] == "scan":
        return 0, tr("已发现 {} 项", job["count"]), speed, eta
    if not total and job["count"] > 1:
        # Empty files and directories still require work. position counts
        # completed entries only during copy; later phases reuse the cursor.
        count = job["count"]
        copied = job["position"] if job["phase"] == "copy" else count
        return Fraction(copied, count), f"{copied} / {count}", speed, eta
    # Floats can round the last unacknowledged byte up to 100%.
    ratio = Fraction(done, total) if total else 0
    if job["status"] == "done":
        ratio = 1
    rate = job.get("speed", 0)
    if (rate > 0 and job["status"] == "running" and job["phase"] == "copy" and not job.get("activity")
            and time.monotonic() - job.get("sampled", 0) < 5 and total > done):
        speed = size_text(round(rate)) + "/s"
        seconds = math.ceil((total - done) / rate)
        eta = f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"
    sent, expected = size_text(done), size_text(total)
    amount = f"{sent} / {expected}"
    if done < total and sent == expected:
        amount += "  ·  " + tr("剩余 {}", size_text(total - done))
    return ratio, amount, speed, eta


def _label(*, muted=False, heading=False):
    label = QLabel()
    label.setProperty("muted", muted)
    label.setProperty("heading", heading)
    label.setTextFormat(Qt.PlainText)
    label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    return label


def _caption(button, glyph, source, *values):
    text = tr(source, *values)
    button.setIcon(icon(glyph))
    button.setText(text)
    button.setToolTip(text)
    button.setAccessibleName(text)


class Prompt(QDialog):
    """A modeless decision, scoped to one persisted conflict token."""

    def __init__(self, manager, job, parent):
        # Keep a chain of modeless prompts transient to the resource window.
        # Between two queued prompts the active window can briefly be unset.
        resource = getattr(manager.hub, "dialog", None)
        active = QApplication.activeWindow()
        returning = getattr(manager, "_prompt_owner", None)
        if (isinstance(resource, QWidget) and isValid(resource) and resource.isVisible()
                and resource.isEnabled() and not resource.isMinimized()
                and (active in (None, resource) or (active is parent and returning is resource))):
            parent = resource
        super().__init__(parent)
        self.manager = manager
        self.group = job["id"]
        self.job = job
        self.token = job["prompt"]["token"]
        self.moving = job["status"] == "confirm"
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        self.heading = _label(heading=True)
        self.heading.setWordWrap(True)
        layout.addWidget(self.heading)
        self.paths = QPlainTextEdit()
        self.paths.setReadOnly(True)
        self.paths.setMinimumHeight(90)
        self.paths.setTabChangesFocus(True)
        layout.addWidget(self.paths, 1)
        self.note = _label(muted=True)
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.batch = QCheckBox()
        self.batch.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.batch.setVisible(not self.moving)
        layout.addWidget(self.batch)
        self.buttons = {}
        choices = ["move"] if self.moving else ["rename", "skip"]
        if not self.moving:
            extra = {"file": "replace", "dir": "merge"}.get(job["prompt"]["kind"])
            if extra:
                choices.append(extra)
        for action in choices + ["cancel", "later"]:
            button = QPushButton()
            button.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            button.setAutoDefault(False)
            button.setProperty("focusVisible", True)
            button.setProperty("primary", action == "rename")
            button.clicked.connect(lambda checked=False, value=action: self._choose(value))
            self.buttons[action] = button
            layout.addWidget(button)
        self.buttons["later"].setDefault(True)
        self.buttons["later"].setFocus()
        self.refresh_language()
        self.resize(500, 460 if self.moving else 490)

    def _choose(self, choice):
        if choice != "later":
            self.manager.resolve(self.group, choice, self.batch.isChecked(), token=self.token)
        self.accept()

    @staticmethod
    def _can_return(manager, owner):
        return (owner is not None and isValid(owner) and not manager.closed
                and owner is getattr(manager.hub, "dialog", None)
                and owner.isVisible() and owner.isEnabled() and not owner.isMinimized()
                and QApplication.applicationState() == Qt.ApplicationActive
                and not QApplication.activeModalWidget() and not QApplication.activePopupWidget())

    def _handoff(self, owner):
        # AppKit may give chat keyboard focus when the prompt disappears.
        # Hide it before done emits signals so a finished handler opening
        # another window or deliberately switching to chat always wins.
        manager = self.manager
        visible = {w for w in QApplication.topLevelWindows() if w.isVisible()}
        self.hide()
        # A window shown by a hide handler may still be awaiting activation.
        if (manager._dialog is not self or not self._can_return(manager, owner)
                or any(w.isVisible() and w not in visible for w in QApplication.topLevelWindows())):
            return
        main = getattr(manager.hub, "window", None)
        focus = QApplication.focusWindow()
        active = QApplication.activeWindow()
        if (isinstance(main, QWidget) and isValid(main) and active in (None, main)
                and (not (focus and focus.isVisible()) or focus is main.windowHandle())):
            # A queued successor can be constructed before Qt delivers this
            # activation. Carry the owner through that queue turn only.
            if active is main and getattr(manager, "_pending", None):
                manager._prompt_owner = owner
            owner.raise_()
            owner.activateWindow()

    def done(self, result):
        owner, manager = self.parentWidget(), self.manager
        follow = QApplication.activeWindow() is self and self._can_return(manager, owner)
        if (follow and QApplication.platformName() == "cocoa"
                and QApplication.focusWindow() in (None, self.windowHandle())):
            self._handoff(owner)
        super().done(result)
        if not follow or not isValid(owner):
            return

        def restore():
            # Let a new prompt or a deliberate change of window win. Qt keeps
            # the focused pane and its selection when the shell reactivates.
            focus = QApplication.focusWindow()
            if (manager._dialog is None and Prompt._can_return(manager, owner)
                    and QApplication.activeWindow() is None and QApplication.focusWidget() is None
                    and not (focus and focus.isVisible())):
                owner.activateWindow()

        def settle():
            if getattr(manager, "_prompt_owner", None) is owner:
                manager._prompt_owner = None
            # A finished slot may have queued a competing window activation.
            QTimer.singleShot(0, owner, restore)

        QTimer.singleShot(0, owner, settle)

    def refresh_language(self):
        job = self.job
        self.setWindowTitle(tr("确认移动") if self.moving else tr("同名冲突"))
        self.paths.setAccessibleName(tr("传输路径"))
        self._fit()
        if self.moving:
            self.heading.setText(tr("移动 {} 项，共 {}？", job["count"], size_text(job["size"])))
            self.note.setText(tr("移动后会移除原件。若无法确认附加数据已复制，会保留相关原件。取消时已移动的项目会留在目标位置。"))
            lines = [role_name(job["target"]) + "  ·  " + display(job["directory"]), "",
                     role_name(job["source"])]
            lines.extend(display(path) for path in job["paths"])
        else:
            prompt = job["prompt"]
            self.heading.setText(tr("目标位置已存在同名项目"))
            self.note.setText(tr("合并会保留原有内容，同名文件将单独处理。") if prompt["kind"] == "dir"
                              else tr("保留两者会自动为新项目添加编号。"))
            lines = [role_name(job["source"]) + "  ·  " + display(job["current"])]
            if prompt["kind"] == "file":
                lines.append(size_text(prompt["source_size"]) + "  ·  " + date_text(prompt["source_mtime"], True))
            lines.extend(("", role_name(job["target"]) + "  ·  " + display(prompt["path"])))
            if prompt["kind"] == "file":
                lines.append(size_text(prompt["size"]) + "  ·  " + date_text(prompt["mtime"], True))
        self.paths.setPlainText("\n".join(lines))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        labels = {"move": "确认移动", "rename": "保留两者", "merge": "合并文件夹", "replace": "替换已有文件",
                  "skip": "跳过", "cancel": "取消传输", "later": "稍后处理", "batch": "对本批次的同类冲突应用此选择"}
        for action, button in (*self.buttons.items(), ("batch", self.batch)):
            text = tr(labels[action])
            button.setAccessibleName(text)
            button.setToolTip(text)
            button.setText(button.fontMetrics().elidedText(text, Qt.ElideRight, max(80, self.width() - 92)))


class Page(QWidget):
    def __init__(self, hub, parent=None):
        super().__init__(parent)
        self.hub = hub
        self.manager = hub.files
        self.rows = {}
        self._selection = ()
        self.closed = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        header = QHBoxLayout()
        self.summary = _label(heading=True)
        header.addWidget(self.summary, 1)
        self.select_all = self._button(header, self._toggle_selection)
        self.select_all.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.clear = self._button(header, self.manager.clear_finished)
        layout.addLayout(header)
        self.empty = _label(muted=True)
        self.empty.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.empty, 1)
        self.list = QTreeWidget()
        self.list.setProperty("wrapItemTips", True)
        self.list.setRootIsDecorated(False)
        self.list.setUniformRowHeights(True)
        self.list.setColumnCount(6)
        self.list.setTextElideMode(Qt.ElideMiddle)
        self.list.setAlternatingRowColors(False)
        self.list.header().setStretchLastSection(False)
        self.list.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.itemSelectionChanged.connect(self._selection_changed)
        self.list.currentItemChanged.connect(self._details)
        self.list.itemActivated.connect(self._activate)
        layout.addWidget(self.list, 1)
        self.batch_panel = QWidget()
        batch = QVBoxLayout(self.batch_panel)
        batch.setContentsMargins(0, 0, 0, 0)
        batch.setSpacing(6)
        self.batch_summary = _label(heading=True)
        self.batch_summary.setWordWrap(True)
        batch.addWidget(self.batch_summary)
        self.batch_row = QHBoxLayout()
        self.batch_row.addStretch()
        self.batch_buttons = {}
        for op in ("pause", "resume", "retry"):
            self.batch_buttons[op] = self._button(self.batch_row, lambda op=op: self._batch(op))
            self.batch_buttons[op].setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        batch.addLayout(self.batch_row)
        layout.addWidget(self.batch_panel)
        self.panel = QWidget()
        detail = QVBoxLayout(self.panel)
        detail.setContentsMargins(0, 0, 0, 0)
        detail.setSpacing(6)
        self.caption = _label(heading=True)
        self.caption.setWordWrap(True)
        detail.addWidget(self.caption)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setFixedHeight(7)
        self.bar.setTextVisible(False)
        detail.addWidget(self.bar)
        self.path = QLineEdit()
        self.path.setReadOnly(True)
        self.path.setFrame(False)
        detail.addWidget(self.path)
        self.note = _label(muted=True)
        self.note.setWordWrap(True)
        detail.addWidget(self.note)
        footer = QHBoxLayout()
        self.folder = self._button(footer, self._browse)
        self.origin = self._button(footer, self._browse_source)
        footer.addStretch()
        self.cancel = self._button(footer, self._cancel)
        self.action = self._button(footer, self._activate)
        detail.addLayout(footer)
        layout.addWidget(self.panel)
        self.manager.changed.connect(self.refresh)
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self._tick)
        self.timer.start()
        for key, fn in ((Qt.Key_Space, self._activate), (Qt.Key_Delete, self._cancel)):
            shortcut = QShortcut(QKeySequence(key), self.list)
            shortcut.setContext(Qt.WidgetShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(fn)
        self.refresh_language()

    @staticmethod
    def _button(layout, fn):
        button = QToolButton()
        button.setMinimumSize(32, 32)
        button.setFocusPolicy(Qt.StrongFocus)
        button.setProperty("focusVisible", True)
        button.setCursor(Qt.PointingHandCursor)
        button.clicked.connect(lambda checked=False: fn())
        layout.addWidget(button)
        return button

    def refresh_language(self):
        self.manager.refresh_language()
        self.list.setHeaderLabels([tr(label) for label in ("名称", "设备", "状态", "进度", "速度", "预计剩余")])
        self.list.setAccessibleName(tr("传输队列"))
        self.path.setAccessibleName(tr("传输路径"))
        self.bar.setAccessibleName(tr("进度"))
        _caption(self.clear, "trash", "清除已结束记录")
        _caption(self.cancel, "cancel", "取消传输")
        _caption(self.folder, "folderOpen", "打开目标文件夹")
        _caption(self.origin, "folder", "打开源文件夹")
        self.refresh(force=True)

    def _tick(self):
        if self.isVisible() and self.manager.busy():
            self.refresh()

    def _toggle_selection(self):
        if len(self.list.selectedItems()) == self.list.topLevelItemCount():
            self.list.clearSelection()
        else:
            self.list.selectAll()
        self.list.setFocus()

    def _selection_changed(self):
        # Keep the single-item shortcuts tied to a real selection after
        # Ctrl/Command-click deselects the row carrying the keyboard cursor.
        self._selection = self._groups()
        item = selected_item(self.list)
        if item is not None and item is not self.list.currentItem():
            self.list.selectionModel().setCurrentIndex(self.list.indexFromItem(item), QItemSelectionModel.NoUpdate)
        self._details()

    def _groups(self):
        usable = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        return tuple(item.data(0, Qt.UserRole) for item in self.list.selectedItems()
                     if item.flags() & usable == usable)

    def _batch(self, action):
        # Re-read Qt's selection at the click, even if a row disappeared
        # between drawing the count and dispatching the action.
        groups = self._groups()
        if len(groups) > 1:
            self.manager.batch(action, groups)

    def _batch_details(self, groups):
        counts = {"pause": 0, "resume": 0, "retry": 0}
        ended = pending = moves = 0
        for group in groups:
            job = self.manager.jobs.get(group)
            if not job or job["status"] in FINISHED:
                ended += 1
                continue
            if job["status"] in ("pausing", "cancelling"):
                pending += 1
                continue
            op = batch_action(job)
            if op:
                counts[op] += 1
                if op == "resume" and job["move"]:
                    moves += 1
        parts = [tr("已选 {} 个任务", len(groups))]
        if moves:
            parts.append(tr("继续时包含 {} 个移动任务", moves))
        if ended:
            parts.append(tr("{} 个已结束", ended))
        if pending:
            parts.append(tr("{} 个正在处理", pending))
        separate = len(groups) - ended - pending - sum(counts.values())
        if separate:
            parts.append(tr("{} 个需单独处理", separate))
        self.batch_summary.setText("  ·  ".join(parts))
        for op, glyph, label in (("pause", "pause", "暂停 {} 项"), ("resume", "play", "继续 {} 项"),
                                 ("retry", "retry", "重试 {} 项")):
            button = self.batch_buttons[op]
            _caption(button, glyph, label, counts[op])
            button.setEnabled(bool(counts[op]) and not self.manager.unavailable)

    def _selected(self):
        item = selected_item(self.list)
        if item is None or item is not self.list.currentItem():
            return None
        return self.manager.jobs.get(item.data(0, Qt.UserRole))

    def _sole_active(self, role=""):
        groups = [group for group, job in self.manager.jobs.items()
                  if job["status"] in ACTIVE and (not role or role in (job["source"], job["target"]))]
        return groups[0] if len(groups) == 1 else None

    def _browse(self):
        job = self._selected()
        if job:
            if not job["target_id"] or self.hub.binding(job["target"]) != job["target_id"]:
                self.hub.notify(error_text("changed"))
                return
            self.hub.browse(job["target"], job["directory"])

    def _browse_source(self):
        job = self._selected()
        if not job or not job.get("source_id"):
            return
        if self.hub.binding(job["source"]) != job["source_id"]:
            self.hub.notify(error_text("changed"))
            return
        source = job["current"] or job["paths"][0]
        module = path_module(source)
        self.hub.browse(job["source"], module.dirname(module.normpath(source)))

    def _cancel(self):
        job = self._selected()
        if job and job["status"] not in FINISHED:
            self.manager.cancel(job["id"])

    def _activate(self, row=None, *_):
        job = self._selected()
        if not job or (row is not None and row is not self.list.currentItem()):
            return
        state, group = job["status"], job["id"]
        if job.get("cleanup"):
            self.manager.cleanup(group)
        elif state in WAITING:
            self.manager.prompt(group)
        elif state in ("queued", "running", "retrying"):
            self.manager.pause(group)
        elif state in ("paused", "failed") and not job["intent"]:
            self.manager.resume(group)
        else:
            self._browse()

    def _details(self, *_):
        groups = self._selection
        many = len(groups) > 1
        count = self.list.topLevelItemCount()
        self.select_all.setVisible(count > 1)
        text = tr("取消全选") if many and len(groups) == count else tr("全选")
        self.select_all.setText(text)
        self.select_all.setAccessibleName(text)
        self.select_all.setToolTip(text + "  ·  " + tr("仅对选中的任务批量暂停、继续或重试"))
        self.batch_panel.setVisible(many)
        if many:
            self._batch_details(groups)
        job = None if many else self._selected()
        self.panel.setVisible(bool(job))
        if not job:
            self._fit()
            return
        state = job["status"]
        ratio, amount, rate, eta = _stats(job)
        self.bar.setValue(math.floor(ratio * 1000))
        parts = [_status(job), amount]
        if rate != "—":
            parts.extend((rate, tr("预计剩余 {}", eta)))
        self.caption.setText("   ·   ".join(parts))
        info = _paths(job)
        if self.path.text() != info:
            self.path.setText(info)
            if job["output"]:
                self.path.end(False)
            else:
                self.path.home(False)
            self.path.setToolTip(info)
        notes = []
        if job["error"]:
            notes.append(failure(job["error"]))
        if job.get("unconfirmed") and job["error"] != "uncertain":
            notes.append(failure("uncertain"))
        reselect = state == "failed" and job["error"] in ("changed", "not_found", "incomplete_tree")
        retained = state == "done" and job["move"] and bool(job["error"])
        self.origin.setVisible(reselect or retained)
        if retained and job["skipped"]:
            notes.append(tr("已跳过 {} 项", job["skipped"]))
        if state == "failed" and job["move"] and job["verified"] and job["error"] == "changed":
            notes.append(tr("目标位置已有副本，请核对两端的文件。"))
        if reselect and job["error"] == "changed":
            notes.append(tr("若源文件已修改，请重新选择文件并新建传输。重试只会使用原版本。"))
        if job.get("cleanup"):
            notes.append(tr("目标设备上线后可重试清理。清除记录后将无法重试。"))
        if job["verified"]:
            notes.append(tr("已通过 SHA-256 校验的文件数为 {}", job["verified"]))
        if job["moved"]:
            notes.append(tr("已移动 {} 项", job["moved"]))
        if state == "cancelled" and (job["verified"] or job["moved"]):
            notes.append(tr("已完成的项目会保留在目标位置。"))
        self.note.setText("  ·  ".join(notes))
        self.note.setVisible(bool(notes))
        self.cancel.setVisible(state not in FINISHED)
        self.cancel.setEnabled(state != "cancelling" and not self.manager.unavailable)
        self.action.setVisible((state not in FINISHED or bool(job.get("cleanup")))
                               and not job["intent"] and not self.manager.unavailable)
        self.action.setEnabled(state not in ("pausing", "cancelling"))
        glyph, text = {"paused": ("play", "继续"), "failed": ("retry", "重试"),
                       "confirm": ("transfer", "确认移动"), "conflict": ("files", "处理冲突")}.get(
                           state, ("pause", "暂停"))
        if job.get("cleanup"):
            glyph, text = "retry", "重试清理"
        _caption(self.action, glyph, text)
        self._fit()

    def refresh(self, *, force=False):
        if self.closed:
            return
        jobs = self.manager.jobs
        for group in list(self.rows):
            if group not in jobs:
                item, _ = self.rows.pop(group)
                self.list.takeTopLevelItem(self.list.indexOfTopLevelItem(item))
        new_active = None
        for group, job in jobs.items():
            if group not in self.rows:
                if job["status"] in ACTIVE:
                    new_active = group
                row = QTreeWidgetItem()
                row.setData(0, Qt.UserRole, group)
                self.list.insertTopLevelItem(0, row)
                self.rows[group] = row, None
            row, previous = self.rows[group]
            if not force and previous is job and job["status"] != "running":
                continue
            ratio, amount, speed, eta = _stats(job)
            progress = amount if job["phase"] == "scan" else f"{math.floor(ratio * 100)}%"
            values = (_title(job), _route(job), _status(job), progress, speed, eta)
            # Multi-selection replaces the detail panel, and the device
            # column collapses on narrow screens. Disambiguate equal names.
            info = (tr("移动") if job["move"] else tr("复制")) + "  ·  " + _paths(job)
            row.setData(0, Qt.AccessibleDescriptionRole, info)
            tips = (values[0] + "  ·  " + info, values[1], values[2], amount, speed, eta)
            for index, value in enumerate(values):
                row.setText(index, value)
                row.setToolTip(index, tips[index])
            glyph, tone = {"done": ("check", "ok"), "failed": ("alert", "error"),
                           "paused": ("pause", "muted"), "cancelled": ("cancel", "muted"),
                           "conflict": ("alert", "permission"), "confirm": ("alert", "permission")}.get(
                               job["status"], ("transfer" if job["move"] else "copy", "accent"))
            if job["status"] == "done" and job["move"] and job.get("error"):
                glyph, tone = "alert", "permission"
            row.setIcon(0, icon(glyph, 17, tone))
            self.rows[group] = row, job
        self.summary.setText(tr("传输队列") + f"  ·  {len(jobs)}")
        self.empty.setText(failure("storage") if self.manager.unavailable else tr("暂无传输记录"))
        self.empty.setVisible(not jobs)
        self.list.setVisible(bool(jobs))
        self.clear.setEnabled(any(job["status"] in FINISHED for job in jobs.values())
                              and not self.manager.unavailable)
        # Follow a newly added transfer once. Progress updates must never
        # pull the selection away from a result the user chose afterwards.
        selected = self._selected() if new_active else None
        if (new_active and (not self._selection or (selected and selected["status"] in FINISHED))
                and self._sole_active() == new_active):
            self.list.setCurrentItem(self.rows[new_active][0])
        elif jobs and not self.list.currentItem():
            self.list.setCurrentItem(self.list.topLevelItem(0))
        self._details()

    def _fit(self):
        if not self.batch_panel.isHidden():
            width = sum(b.sizeHint().width() for b in self.batch_buttons.values()) + 2 * self.batch_row.spacing()
            self.batch_row.setDirection(QBoxLayout.LeftToRight if self.width() >= width else QBoxLayout.TopToBottom)
        room = self.width() - 40
        header = self.summary.fontMetrics().horizontalAdvance(self.summary.text()) + 64
        if not self.select_all.isHidden():
            header += self.select_all.sizeHint().width()
        full = header + self.clear.fontMetrics().horizontalAdvance(self.clear.text()) <= self.width()
        self.clear.setToolButtonStyle(Qt.ToolButtonTextBesideIcon if full else Qt.ToolButtonIconOnly)
        for button in (self.action, self.cancel, self.folder, self.origin):
            if button.isHidden():
                continue
            width = button.fontMetrics().horizontalAdvance(button.text()) + 46
            full = room >= width + 80
            button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon if full else Qt.ToolButtonIconOnly)
            room -= width if full else 36

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = event.size().width()
        compact = width < 350
        for column, size, threshold in ((1, 155, 820), (2, 94 if compact else 128, 230),
                                        (3, 64 if compact else 94, 0), (4, 106, 530), (5, 98, 620)):
            self.list.setColumnHidden(column, width < threshold)
            self.list.setColumnWidth(column, size)
        self._fit()

    def select(self, role):
        active = self._sole_active(role)
        for index in range(self.list.topLevelItemCount()):
            row = self.list.topLevelItem(index)
            job = self.manager.jobs[row.data(0, Qt.UserRole)]
            if active and job["id"] != active:
                continue
            if not role or role in (job["source"], job["target"]):
                self.list.setCurrentItem(row, 0, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
                break
        self.list.setFocus()

    def shutdown(self):
        self.closed = True
        self.timer.stop()
