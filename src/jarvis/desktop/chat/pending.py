"""Edit one queued message against its original server revision."""

from contextlib import contextmanager
from html import escape
import re

from PySide6.QtCore import QEvent, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMenu,
    QPushButton, QVBoxLayout,
)
from shiboken6 import isValid

from .._selection import bind_selection, selected_row
from ..i18n import bind, tr
from ..design import confirm_action, icon, tool
from ..services._task_state import badge
from ..services.transport import RequestError
from .answer_text import EditorActions, TextOnlyEdit, preserves_prompt_text


def unavailable_hint():
    return tr("这条待发消息无法读取，已保留原记录。请核对后再移除。")


def queue_text(row):
    return tr("读取失败") if row.get("unavailable") else row.get("text") or ""


def movable(row):
    return row.get("status") == "queued" and not row.get("unavailable")


def queue_paused(rows):
    # An in-flight steer can still carry its former pause flag until accepted.
    return any(row["status"] == "queued" and row.get("paused") for row in rows)


def queue_heading(rows):
    queued = sum(row["status"] == "queued" for row in rows)
    steering = sum(row["status"] == "steering" for row in rows)
    parts = []
    if queued:
        parts.append((tr("队列暂停") if queue_paused(rows) else tr("待发送")) + f" · {queued}")
    if steering:
        parts.append(tr("正在引导 · {}", steering))
    return "   ".join(parts) or tr("暂无待发送的消息")


def queue_hint(rows, running):
    if not any(r["status"] == "queued" for r in rows):
        return tr("正在等待 Codex 确认补充指令。")
    if queue_paused(rows):
        return (tr("队列已暂停。先核对是否已执行。立即引导只补充当前任务。") if running else
                tr("队列已暂停。先核对是否已执行。发送此条将开始新一轮。"))
    if not running:
        return tr("发送此条将开始新一轮。")
    if any(r["status"] == "steering" for r in rows):
        return tr("引导获确认且本轮正常完成后，待发消息才会依次自动发送。")
    return tr("本轮正常完成后依次自动发送。立即引导只补充当前任务。")


def attachment_count(files, *, compact=False):
    if not files:
        return ""
    images = sum(1 for file in files if file.get("image"))
    if images == len(files):
        return tr("{} 张图", images) if compact else tr("{} 张图片", images)
    if images:
        return tr("{} 件含 {} 张图", len(files), images) if compact else tr("{} 个附件（含 {} 张图）", len(files), images)
    return tr("{} 个附件", len(files))


def queue_devices(row):
    """Use this message's preferences, never the current editor or running task."""
    sender = {"mac": tr("来自 Mac"), "windows": tr("来自 Windows")}.get(str(row.get("device")), "")
    if row.get("unavailable"):
        # The fallback has no verified target or message content.
        return "", sender, unavailable_hint()
    target = str(row.get("target"))
    label = {"mac": tr("默认 Mac"), "windows": tr("默认 Windows"), "server": tr("默认服务器"),
             "auto": tr("自动选设备")}.get(target, tr("设备偏好未知"))
    summary = " · ".join(filter(None, (sender, label)))
    hint = summary
    if target == "auto":
        hint += tr("\n未指定设备时，默认使用服务器上的当前工作目录。")
    elif target in ("mac", "windows", "server"):
        hint += tr("\n正文指定设备或传输方向时，优先按正文处理。")
    return label, summary, hint


def queue_updating(s):
    return s.cid in getattr(s, "_queue_writes", ())


def queue_error(message, other=False):
    status = getattr(message, "status", 0) or 0
    uncertain = getattr(message, "sent", False) and (not 400 <= status < 500 or status in (408, 499))
    if other:
        return (tr("其他对话的待发消息操作未能确认，请切回原对话核对，避免重复执行。") if uncertain
                else tr("其他对话的待发消息操作失败，请切回原对话核对。"))
    if uncertain:
        return (f"{message}\n" if status else "") + tr("未能确认操作结果，请先核对最新队列，避免重复执行。")
    return str(message)


def queue_alive(w, s):
    return (isValid(w) and isValid(s) and w.s is s
            and not getattr(w, "_closed", False) and not getattr(s, "_closed", False))


def _connection(s):
    return getattr(s, "api", None), getattr(s, "_binding", None), getattr(s, "connection_epoch", None)


def queue_scope(s):
    return s.pid, s.cid, getattr(s, "navigation", None), _connection(s)


def queue_locked(s):
    chat = s.chat()
    return bool(getattr(s, "_closed", False) or getattr(s, "authorization_lost", False)
                or not s.online or s.loading or not s.cid or not chat or chat.get("archived")
                or chat.get("stopping") or chat.get("saving")
                or (chat.get("compact") or {}).get("state") == "running" or queue_updating(s))


def queue_context(s):
    """Track the intent of a gesture without invalidating it on streamed output."""
    chat = s.chat()
    queue = s.data.get("queue", []) if s.cid else []
    keys = tuple((r["id"], r["version"], r["status"], r.get("paused"), r.get("unavailable"),
                  r.get("files"), r.get("device"), r.get("target")) for r in queue)
    question = s.data.get("question") or {}
    return (s.pid, s.cid, keys, chat.get("latestTurn"), chat.get("status"),
            bool(question), question.get("id") if isinstance(question, dict) else None,
            s.loading, s.online, queue_locked(s), queue_updating(s),
            queue_scope(s), preserves_prompt_text(s.data))


def queue_payload(s, row, action, *, neighbor=None, text=None):
    payload = dict(chat=s.cid, id=row["id"], action=action, expectedVersion=row["version"])
    if action in ("run", "steer"):
        payload["expectedTurn"] = s.chat()["latestTurn"]
    if action in ("up", "down"):
        payload["expectedNeighbor"] = neighbor["id"]
    if action == "edit":
        if preserves_prompt_text(s.data):
            payload["action"] = "editRaw"
        payload["text"] = text
    return payload


def _valid_reply(payload, result):
    if not isinstance(result, dict) or result.get("ok") is not True:
        return False
    if payload.get("action") != "editRaw":
        return True
    version = result.get("version")
    return (isinstance(version, str) and re.fullmatch("[0-9a-f]{32}", version) is not None
            and version != payload.get("expectedVersion"))


def _confirmed_edit(payload, author, result, current):
    if (not _valid_reply(payload, result)
            or current.get("id") != payload["id"] or not current.get("version") or current.get("unavailable")
            or current.get("version") == payload["expectedVersion"]
            or (author and current.get("device") != author)):
        return False
    text = payload["text"]
    if payload["action"] == "edit":
        return current.get("text") == text.strip()
    # A different client can write the same words before our read completes.
    return (author in ("mac", "windows") and current.get("version") == result.get("version")
            and current.get("text") == (text if text.strip() else ""))


def queue_post(s, payload, success, failure):
    """Keep both queue views locked until a read started after the reply has landed."""
    cid = payload["chat"]
    if cid != s.cid or queue_locked(s):
        return False
    if not hasattr(s, "_queue_writes"):
        s._queue_writes = set()
    s._queue_writes.add(cid)
    connection = _connection(s)
    replied = False

    def finished(reply, failed=False):
        nonlocal replied
        if replied or not isValid(s) or getattr(s, "_closed", False):
            return
        replied = True
        if connection[:2] != _connection(s)[:2]:
            # A replacement API cannot verify or report a previous server's write.
            s._queue_writes.discard(cid)
            failure(None)
            s.changed.emit()
            return
        if not failed and not _valid_reply(payload, reply):
            # An invalid acknowledgement doesn't mean the write never ran.
            failed = True
            reply = RequestError(tr("服务器未返回有效回执"), 0, True)
        after = s.state_started

        def refreshed():
            if s.state_applied <= after:
                return
            s.changed.disconnect(refreshed)
            s._queue_writes.discard(cid)
            if not failed:
                success(reply)
            if isValid(s) and not getattr(s, "_closed", False):
                s.changed.emit()

        s.changed.connect(refreshed)
        if failed:
            failure(reply if connection == _connection(s) else None)
        if isValid(s) and not getattr(s, "_closed", False):
            s.refresh()

    s.api.post("queue", payload, finished, lambda error: finished(error, True))
    if isValid(s) and not getattr(s, "_closed", False) and cid in s._queue_writes:
        s.changed.emit()
    return True


def _button(text, callback, primary=False):
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.setProperty("primary", primary)
    button.clicked.connect(lambda: callback())
    return button


def _label(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setProperty("muted", True)
    return label


def queue_preview(text, limit):
    # Collapse whitespace before clipping. At most 'limit' words can fit.
    line = " ".join(text.split(None, limit)[:limit])
    return line[:limit].rstrip() + ("…" if len(line) > limit else "")


def _preview(row):
    text = queue_preview(queue_text(row), 120)
    if text:
        return text
    names = "、".join(f["name"] for f in row.get("files") or [])
    return queue_preview(names, 120) or tr("未命名消息")


def _state(row, paused):
    return tr("正在引导") if row["status"] == "steering" else tr("已暂停") if paused else tr("待发送")


class _Queue(QDialog):
    def __init__(self, window, selected=None):
        super().__init__(window)
        self.host, self.s = window, window.s
        self.cid, self.pid = self.s.cid, self.s.pid
        self._target = selected["id"] if selected else None
        self.setWindowTitle(tr("编辑待发消息") if self._target else tr("待发消息"))
        screen = self.screen().availableGeometry()
        self.resize(min(500 if self._target else 560, screen.width() - 32),
                    min(300 if self._target else 480, screen.height() - 64))
        self._items = []
        self._state = None
        self._generation = 0
        self._base = {}
        self._saved = ""
        self._saved_item = None
        self._failure = None
        self._busy = self._closed = self._child_open = False

        box = QVBoxLayout(self)
        box.setContentsMargins(20, 16, 20, 16)
        top = QHBoxLayout()
        self.heading = _label()
        top.addWidget(self.heading, 1)
        self.detail = _label()
        self.detail.setWordWrap(False)
        self.detail.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(self.detail)
        top.addWidget(tool("refresh", tr("刷新队列"), self.s.refresh))
        box.addLayout(top)
        self.list = QListWidget()
        bind(self.list, 'accessibleName', "待发消息列表")
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setTextElideMode(Qt.TextElideMode.ElideRight)
        bind_selection(self.list, self._selection_changed)
        box.addWidget(self.list, 3)

        bar = QHBoxLayout()
        self.up = tool("up", tr("上移"), lambda: self._move("up"))
        self.down = tool("sendDown", tr("下移"), lambda: self._move("down"))
        self.remove = _button(tr("移除"), self._remove)
        self.files = _button(tr("查看附件"), self._attachments)
        for item in (self.up, self.down, self.remove, self.files):
            bar.addWidget(item)
        bar.addStretch()
        box.addLayout(bar)
        self.editor = TextOnlyEdit()
        bind(self.editor, 'accessibleName', "待发消息正文")
        bind(self.editor, 'placeholderText', "选择消息后可编辑")
        self.editor.textChanged.connect(self._controls)
        self.editor.compositionChanged.connect(self._controls)
        self.editor.fileRejected.connect(self._controls)
        self.editor.commit_guard.timeout.connect(self._controls)
        box.addWidget(self.editor, 2)
        self.info = _label()
        box.addWidget(self.info)

        close = _button(tr("关闭"), self.reject)
        self.reload = _button(tr("撤销编辑"), self._reload)
        self.save = _button(tr("保存更改"), self._save, bool(self._target))
        self.send = _button(tr("立即引导"), self._send, True)
        self._held = self._pressed = None
        self._actions = {self.up: "up", self.down: "down", self.remove: "cancel", self.reload: "reload",
                         self.files: "files", self.save: "edit", self.send: None}
        for button, action in self._actions.items():
            button.installEventFilter(self)
            button.pressed.connect(lambda name=action: self._capture(name))
        box.addWidget(EditorActions(close, self.reload, self.save, self.send))
        # A turn can end between Save and its reply. Keep both translations
        # in the same space so a longer Send label cannot cover the old Save.
        self.send.ensurePolished()
        steer_width = self.send.sizeHint().width()
        self.send.setText(tr("发送此条"))
        self.send.setMinimumWidth(max(steer_width, self.send.sizeHint().width()))
        if self._target:
            for widget in (self.list, self.up, self.down):
                widget.hide()
        self.s.changed.connect(self._sync)
        self.finished.connect(self._finish)
        self._sync()
        self.host.installEventFilter(self)
        if self._target:
            self.editor.setFocus()

    def _finish(self):
        self._closed = True
        if isValid(self.host):
            self.host.removeEventFilter(self)
        if isValid(self.s):
            self.s.changed.disconnect(self._sync)
        self.deleteLater()

    def _active(self):
        return not self._closed and isValid(self) and queue_alive(self.host, self.s)

    def eventFilter(self, obj, event):
        # A held pointer leaving and re-entering the button emits pressed() again.
        if obj in self._actions:
            if event.type() == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
                # A fast acknowledgement can put a different action under this pointer.
                self._held = self._pressed = None
                obj.setDown(False)
                return True
            if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._held = self._context(self._actions[obj])
            elif event.type() in (QEvent.Type.MouseButtonRelease, QEvent.Type.KeyPress):
                self._held = None
            return False
        if (obj is self.host and event.type() == QEvent.Type.Close
                and (self._dirty() or self._busy or self._child_open)):
            bind(self.info, 'text', "请先处理待发消息，再关闭窗口。")
            event.ignore()
            return True
        return super().eventFilter(obj, event)

    def reject(self):
        if self._dirty() and not self._confirm(tr("放弃这条消息尚未保存的编辑？"), tr("放弃编辑"), cancel=tr("继续编辑")):
            return
        if not self._closed:
            super().reject()

    @contextmanager
    def _child(self):
        # Do not destroy a live menu or confirmation inside its nested event loop.
        self._child_open = True
        try:
            yield
        finally:
            self._child_open = False
            if self._target and self._active():
                self._sync()

    def _confirm(self, text, action, *, cancel="取消"):
        cancel = tr(cancel)
        with self._child():
            return confirm_action(self, tr("待发消息"), text, action, cancel=cancel)

    def _rows(self):
        if self.s.cid != self.cid or self.s.pid != self.pid:
            return []
        rows = self.s.data.get("queue", [])
        return [q for q in rows if q["id"] == self._target] if self._target else rows

    def _dirty(self):
        return bool(self._base and (self.editor.composing or self.editor.message_text() != self._saved))

    def _sync(self):
        if not self._active():
            return
        state = queue_context(self.s)
        if state != self._state:
            self._generation += 1
            self._state = state
        rows = self._rows()
        if self._target and not rows and not self._busy and not self._dirty():
            if not self._child_open:
                self.accept()
            return
        all_rows = self.s.data.get("queue", []) if rows else []
        paused = queue_paused(all_rows)
        heading = queue_heading(rows)
        if self._target:
            heading = _state(rows[0], paused) if rows else tr("保留本地编辑")
            if rows and rows[0]["status"] == "steering":
                bind(self, 'windowTitle', "查看补充指令")
            elif rows and paused:
                bind(self, 'windowTitle', "核对待发消息")
            else:
                bind(self, 'windowTitle', "编辑待发消息")
            if rows and rows[0]["status"] == "queued" and paused:
                chat = self.s.chat()
                phase = badge(chat, self.s.data.get("question"))
                label = tr("任务运行中") if chat.get("status") == "running" else tr("待核对")
                if phase:
                    label = phase.short
                heading = tr("队列暂停 · ") + (label if self.s.online else tr("连接中断"))
        self.heading.setText(heading)
        if rows != self._items:
            chosen = self._base.get("id")
            dirty = self._dirty()
            self._items = rows
            with QSignalBlocker(self.list):
                index = -1 if chosen or self.list.count() else 0
                self.list.clear()
                for i, row in enumerate(rows):
                    summary = attachment_count(row.get("files"), compact=True)
                    target, _, hint = queue_devices(row)
                    label = "   ".join(filter(None, (str(i + 1), _state(row, paused), target, summary, _preview(row))))
                    item = QListWidgetItem(label)
                    item.setToolTip(hint)
                    item.setData(Qt.ItemDataRole.AccessibleDescriptionRole, hint)
                    self.list.addItem(item)
                    if row["id"] == chosen:
                        index = i
                self.list.setCurrentRow(index)
            # Never substitute the next message into the user's open edit.
            if not dirty:
                self._choose(index)
        self._controls()

    def _selection_changed(self):
        if self._closed:
            return
        if self._busy or self._dirty():
            # A programmatic selection can bypass the disabled list. Keep the
            # draft (or in-flight edit) on its original message, even after a reorder.
            index = next((i for i, row in enumerate(self._items) if row["id"] == self._base.get("id")), -1)
            with QSignalBlocker(self.list):
                self.list.setCurrentRow(index)
            return
        self._choose(selected_row(self.list))

    def _choose(self, index):
        row = self._items[index] if 0 <= index < len(self._items) else {}
        if row != self._base or self._dirty():
            self._base = row
            # Programmatic changes must not temporarily disable the focused list.
            with QSignalBlocker(self.editor):
                self.editor.setPlainText(queue_text(row))
            self._saved = self.editor.message_text()
        self._controls()

    def _reload(self):
        selected = self._context("reload")
        if self._pressed != selected:
            return
        if self._dirty() and not self._confirm(tr("放弃本地编辑并载入当前队列内容？"), tr("放弃并载入"), cancel=tr("继续编辑")):
            return
        if self._active() and selected == self._context("reload"):
            self._choose(selected_row(self.list))
            self._sync()

    def _current(self):
        index = selected_row(self.list)
        if not 0 <= index < len(self._items) or self._items[index]["id"] != self._base.get("id"):
            return {}
        return next((q for q in self._rows() if q["id"] == self._base.get("id")), {})

    def _edit_key(self, row):
        # A follow-up read and streaming updates must not erase the reason
        # a write failed while the user is still reviewing the same item.
        chat = self.s.chat()
        return (queue_scope(self.s), self.s.online, chat.get("latestTurn"), chat.get("status"),
                row.get("id"), row.get("version"), row.get("status"), row.get("paused"),
                bool(self.s.data.get("question")), self.editor.document().revision())

    def _controls(self):
        dirty = self._dirty()
        row = self._current()
        if self._failure and self._failure[0] != self._edit_key(row):
            self._failure = None
        chat = self.s.chat()
        changed = bool(self._base and self._base["version"] != row.get("version"))
        running = chat.get("status") == "running"
        held = (chat.get("stopping") or chat.get("saving") or
                (chat.get("compact") or {}).get("state") == "running")
        locked = self._busy or queue_locked(self.s)
        unavailable = bool(row.get("unavailable"))
        eligible = row.get("status") == "queued" and not changed
        writable = eligible and not locked and not unavailable
        text = self.editor.message_text()
        body = text.strip()
        valid = bool(body or row.get("files")) and len(text) <= 150000 and "\x00" not in text
        self.list.setEnabled(not dirty and not self._busy)
        self.editor.setReadOnly(not self.editor.composing and
                                (self._busy or held or unavailable or not (eligible or dirty)))
        self.reload.setVisible(dirty or (changed and bool(row)))
        self.reload.setEnabled(not self._busy and not self.editor.editing_candidate())
        self.reload.setText(tr("载入新版") if changed and row else tr("撤销编辑"))
        self.save.setVisible(dirty)
        self.save.setEnabled(writable and valid and not self.editor.editing_candidate())
        self.remove.setEnabled(eligible and not locked and not dirty and bool(row.get("version")))
        index = selected_row(self.list)
        for b, step in ((self.up, -1), (self.down, 1)):
            other = index + step
            b.setEnabled(writable and not dirty and 0 <= other < len(self._items)
                         and movable(self._items[other]))
        files = row.get("files") or []
        self.files.setVisible(bool(files))
        if files:
            self.files.setText(tr("查看 ") + attachment_count(files))
        self.files.setEnabled(not changed and not locked and not unavailable)
        self.send.setText(tr("正在引导") if row.get("status") == "steering" else
                          tr("立即引导") if running else tr("发送此条"))
        # Reserve a separate target even while disabled. Never replace Save
        # with Send in the same place when the acknowledgement arrives.
        self.send.setVisible(not unavailable)
        self.send.setEnabled(writable and not self.editor.editing_candidate() and not dirty
                             and not self.s.data.get("question")
                             and (not running or bool(chat.get("latestTurn"))))
        target, detail, hint = queue_devices(row) if row else ("", "", "")
        for widget in (self.detail, self.send):
            widget.setToolTip(hint)
            widget.setAccessibleDescription(hint)
        saved = not dirty and self._saved_item == (row.get("id"), row.get("version"))
        if saved:
            detail = (tr("已裁剪保存 · ") if body and text != row.get("text") else tr("已保存 · ")) + target
        self.detail.setText(detail)
        self.info.setToolTip("")
        if unavailable:
            message = unavailable_hint()
        elif self.editor.rejected_file():
            message = tr("这里只能发文字。请在对话输入框添加附件。")
        elif changed:
            if row:
                preview = _preview(row)
                self.info.setToolTip(preview)
                short = self.info.fontMetrics().elidedText(preview, Qt.TextElideMode.ElideRight, 168)
                message = tr("队列已更新，服务器内容为 ") + short
            else:
                message = tr("原消息已移除或执行，仍可复制本地编辑。")
        elif not self.s.online:
            message = tr("已断线。请在重新连接后核对队列。")
        elif self._failure:
            message = self._failure[1]
        elif self._busy or queue_updating(self.s):
            message = tr("正在更新队列…")
        elif held:
            message = tr("当前任务正在保存、停止或压缩，请稍候。")
        elif not row:
            message = tr("选择一条消息以查看详情。") if self._items else ""
        elif not eligible:
            message = tr("正在等待 Codex 确认这条补充指令。")
        elif dirty and valid and body and text != body and not preserves_prompt_text(self.s.data):
            message = tr("当前服务器会移除首尾空白和换行。保存后，“本机”指当前设备。")
        elif saved and body and text != row.get("text"):
            message = tr("服务器已移除首尾空白和换行。编辑框保留了原文。")
        elif dirty:
            message = tr("保存后，消息中的“本机”指当前设备。") if valid else tr("请输入有效内容，最多 150,000 字。")
        elif self.s.data.get("question"):
            message = tr("请先回答当前问题。")
        else:
            message = queue_hint(self.s.data.get("queue", []), running)
        self.info.setText(message)

    def _attachments(self):
        from .attachments import open_attachment
        target = self._pressed
        if target != self._context("files") or not self.files.isEnabled():
            bind(self.info, 'text', "消息已变化，请核对后再查看附件。")
            return
        row = self._current()
        files = row.get("files") or []
        if not files:
            return
        images = sum(1 for file in files if file.get("image"))
        if images == len(files):
            open_attachment(self.host, row, 0, queued_chat=self.cid)
            return
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        width = max(120, min(480, self.screen().availableGeometry().width() - 190))
        number = 0
        for i, attachment in enumerate(files):
            name = attachment["name"]
            image = bool(attachment.get("image"))
            if image:
                number += 1
                prefix = tr("图片 {}/{}", number, images)
            else:
                prefix = tr("文件 {}/{}", i + 1 - number, len(files) - images)
            label = menu.fontMetrics().elidedText(name, Qt.TextElideMode.ElideMiddle, width)
            action = menu.addAction(icon("image" if image else "attach"), prefix + "    " + label.replace("&", "&&"))
            action.setData(i)
            action.setToolTip(f"<qt>{escape(name)}</qt>")
        with self._child():
            selected = menu.exec(self.files.mapToGlobal(self.files.rect().bottomLeft()))
            menu.deleteLater()
        if selected and not self._closed and target == self._context("files") and self.files.isEnabled():
            open_attachment(self.host, row, selected.data(), queued_chat=self.cid)

    def _remove(self):
        selected = self._context("cancel")
        if self._pressed != selected:
            bind(self.info, 'text', "消息已变化，请核对后再移除。")
            return
        prompt = tr("从队列移除这条消息及其附件？")
        if self._current().get("unavailable"):
            prompt = unavailable_hint() + "\n" + prompt
        if self._confirm(prompt, tr("移除消息")) and self._active():
            if selected != self._context("cancel"):
                bind(self.info, 'text', "消息已变化，请核对后再移除。")
            else:
                self._post("cancel")

    def _save(self):
        if self._pressed != self._context("edit"):
            bind(self.info, 'text', "消息已变化，请核对后再保存。")
            return
        self._post("edit")

    def _neighbor(self, action):
        index = selected_row(self.list) + (-1 if action == "up" else 1)
        return self._items[index] if 0 <= index < len(self._items) else {}

    def _context(self, action=None):
        return (self._generation, queue_context(self.s), self._base.get("id"), self._base.get("version"),
                action, self.editor.message_text() if action in ("edit", "reload") else None)

    def _capture(self, action=None):
        self._pressed = self._held or self._context(action)

    def _move(self, action):
        if self._pressed != self._context(action):
            bind(self.info, 'text', "队列顺序已变化，请核对后再移动。")
            return
        self._post(action)

    def _send(self):
        if not self._active() or getattr(self.host, "_locked", False):
            return
        if self._pressed != self._context() or queue_locked(self.s):
            bind(self.info, 'text', "任务状态已变化，请核对后再操作。")
            return
        self._post("steer" if self.s.chat().get("status") == "running" else "run")

    def _failed(self, message, edit_key):
        if not queue_alive(self.host, self.s):
            return
        if message is None:
            if self._active():
                self._busy = False
                self._sync()
            return
        message = queue_error(message, other=(self.pid, self.cid) != (self.s.pid, self.s.cid))
        if self._active():
            self._busy = False
            self._failure = edit_key, message
            self._controls()
        if not getattr(self.host, "_locked", False):
            self.host.notify(message)

    def _post(self, action):
        if not self._active() or getattr(self.host, "_locked", False):
            return
        row = self._current()
        target = {"run": self.send, "steer": self.send, "edit": self.save,
                  "up": self.up, "down": self.down, "cancel": self.remove}[action]
        self._controls()
        if not target.isEnabled() or not row:
            return
        payload = queue_payload(self.s, row, action,
                                neighbor=self._neighbor(action) if action in ("up", "down") else None,
                                text=self.editor.message_text() if action == "edit" else None)
        self._failure = None
        edit_key = self._edit_key(row)
        self._busy = True
        self._controls()
        scope = queue_scope(self.s)
        author = self.s.data.get("device")

        def success(result):
            if self._active():
                self._busy = False
                current = self._current()
                if scope != queue_scope(self.s):
                    self._sync()
                    return
                if (action == "edit" and author == self.s.data.get("device") and not self.editor.composing
                        and self.editor.message_text() == payload["text"]
                        and _confirmed_edit(payload, author, result, current)):
                    self._base = current
                    self._saved = payload["text"]
                    self._saved_item = current["id"], current["version"]
                self._sync()

        if not queue_post(self.s, payload, success, lambda error: self._failed(error, edit_key)):
            self._busy = False
            self._controls()


def show_queue(w, selected=None):
    if not queue_alive(w, w.s) or getattr(w, "_locked", False) or getattr(w.s, "authorization_lost", False):
        return
    if selected is not None:
        if (not w.s.cid or not selected.get("id") or not selected.get("version") or not any(
                row["id"] == selected["id"] and row["version"] == selected["version"]
                for row in w.s.data.get("queue", []))):
            w.notify(tr("待发消息已变化，请刷新后重新选择。"))
            w.s.refresh()
            return
    if not w.s.cid or not w.s.data.get("queue"):
        w.notify(tr("暂无待发送的消息"))
        return
    dialog = _Queue(w, selected)
    dialog.open()
    return dialog
