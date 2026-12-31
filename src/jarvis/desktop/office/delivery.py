"""Native, session-bound files for completed tasks and verified worker results."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from pathlib import Path
from threading import Event

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QDialog, QFileDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
                               QPlainTextEdit, QSizePolicy, QSplitter, QStackedWidget, QVBoxLayout, QWidget)
from shiboken6 import isValid

from .._selection import bind_selection, selected_row
from ..chat.attachments import _Click, _ImageView
from ..design import icon, tool
from ..i18n import bind, tr
from ..resources import preview_data, preview_pdf
from ..resources.browser_view import _GLYPHS, date_text, size_text
from ..tasks._center_view import Button, Caption
from . import _delivery_data as data
from ._delivery_dialog import Download
from ._delivery_reader import MarkdownReader


def _summary(s):
    reply = s.data.get("delivery")
    if (s.cid and isinstance(reply, dict) and reply.get("chat") == s.cid
            and data.identifier(reply.get("turn")) and data.connected(s)):
        n = reply.get("count")
        if type(n) is int and 0 < n <= 16:
            return reply["turn"], n
    return "", 0


def latest(session):
    return _summary(session)[0]


def row_count(row):
    """A stopped or failed parent can expose only explicit, worker-only deliveries."""
    amount = row.get("deliveryCount")
    state = row.get("state")
    if (type(amount) is int and 0 < amount <= 16
            and (state == "done" or state in ("error", "stopped") and row.get("workerDeliveries") is True)):
        return amount
    return 0


def count(session, turn_id=""):
    """Snapshot only. Older deliveries need not have a mounted chat row."""
    tid, n = _summary(session)
    if not turn_id or turn_id == tid:
        return n
    if tid and data.identifier(turn_id):
        for row in reversed(session.data.get("turns", ())):
            if row.get("id") == turn_id:
                return row_count(row)
    return 0


def available(session, turn_id=""):
    return count(session, turn_id) > 0


def _cross_revision(session, cid):
    # A receipt can be open from a page that has since left the current
    # history window. Observe the server's withdrawal stamp on every page.
    chat = next((row for row in session.data.get("chats", ()) if row["id"] == cid), {})
    stamp = chat.get("deliveryRevision")
    if data.identifier(stamp):
        return stamp
    # Older servers have no per-chat revocation signal. Only trust the
    # original state revision when a different conversation is open.
    return None if cid == session.cid else session.data.get("rev")


def display(window, turn_id="", *, chat="", project="", parent=None, receipts=()):
    """Task Center may explicitly target another conversation in the same live session."""
    s = window.s
    cid, pid = chat or s.cid, project or s.pid
    context = data.context(window, cid, pid)
    if (not context or bool(chat) != bool(project) or turn_id != "" and not data.identifier(turn_id)
            or receipts and (not turn_id or not all(data.identifier(key) for key in receipts))):
        if not window._closed and not window._locked:
            window.notify(tr("请等待连接和对话加载完成"))
        return
    dialog = _Files(window, parent or window, context, cid, pid, turn_id, receipts)
    dialog.open()
    dialog.load()
    return dialog


def _tool(glyph, label, callback):
    button = tool(glyph, tr(label), callback)
    bind(button, "toolTip", label)
    bind(button, "accessibleName", label)
    return button


def _source(details, worker_only):
    if details:
        name, number = details
        if name:
            label = tr("员工任务") + (f" {number}" if number else "")
            return label + " · " + name
        if not worker_only:
            return tr("主任务")
    return tr("员工任务") if worker_only else tr("来源未确认")


class _Files(QDialog):
    decoded = Signal(object, object)

    def __init__(self, window, parent, context, cid, pid, tid, receipts=()):
        super().__init__(parent)
        self.w, self.s, self.context = window, window.s, context
        self.cid, self.pid, self.tid = cid, pid, tid
        self.revision = _cross_revision(self.s, cid)
        self.receipts = frozenset(receipts)
        self.items, self.before, self.trail = [], "", [""]
        self.sources = {}
        self.stop, self.closed = Event(), False
        self.picker = self.reading = self.result = self.selected = None
        self.setObjectName("deliveryDialog")
        bind(self, "windowTitle", "交付文件")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowFlag(Qt.WindowMaximizeButtonHint)
        self.setMinimumSize(460, 302)
        self.resize(QSize(890, 570).boundedTo(parent.size()))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(9)
        header = QHBoxLayout()
        self.head = Caption()
        self.head.setProperty("heading", True)
        self.history = Button("交付记录", "history")
        self.history.setMaximumWidth(200)
        self.history_active = not tid
        self.history.setVisible(bool(tid) and not self.receipts)
        self.history.clicked.connect(self._toggle)
        header.addWidget(self.head, 1)
        header.addWidget(self.history)
        header.addWidget(_tool("refresh", "刷新", self._reset))
        header.addWidget(_tool("x", "关闭", self.reject))
        layout.addLayout(header)

        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        listing = QWidget()
        left = QVBoxLayout(listing)
        left.setContentsMargins(0, 0, 6, 0)
        self.rows = QListWidget()
        self.rows.setObjectName("deliveredFiles")
        bind(self.rows, "accessibleName", "交付文件")
        self.rows.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.rows.setTextElideMode(Qt.ElideMiddle)
        self.rows.setUniformItemSizes(True)
        self.rows.setSpacing(2)
        self.rows.setMinimumWidth(126)
        self.rows.setIconSize(QSize(19, 19))
        bind_selection(self.rows, self._select)
        left.addWidget(self.rows, 1)
        paging = QHBoxLayout()
        back, forward = ("right", "left") if self.isRightToLeft() else ("left", "right")
        self.newer = _tool(back, "上一页", lambda: self._move(-1))
        self.older = _tool(forward, "下一页", lambda: self._move(1))
        self.page = Caption(muted=True)
        self.page.setAlignment(Qt.AlignCenter)
        for widget in (self.newer, self.page, self.older):
            paging.addWidget(widget, int(widget is self.page))
        left.addLayout(paging)
        split.addWidget(listing)

        preview = QWidget()
        # Preserve a readable preview after dragging the divider in a compact dialog.
        preview.setMinimumWidth(234)
        right = QVBoxLayout(preview)
        right.setContentsMargins(6, 0, 0, 0)
        right.setSpacing(4)
        title = QHBoxLayout()
        self.name = Caption()
        self.source = Caption()
        self.source.setObjectName("deliverySource")
        self.meta = Caption(muted=True)
        title.addWidget(self.name, 1)
        self.mode = Button("原文", "code")
        self.mode.setObjectName("deliveryMode")
        self.mode.setMaximumWidth(160)
        self.mode.clicked.connect(self._toggle_mode)
        self.mode.hide()
        title.addWidget(self.mode)
        right.addLayout(title)
        right.addWidget(self.source)
        right.addWidget(self.meta)
        self.stack = QStackedWidget()
        self.info = QLabel()
        self.info.setTextFormat(Qt.PlainText)
        self.info.setAlignment(Qt.AlignCenter)
        self.info.setProperty("muted", True)
        self.info.setWordWrap(True)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setTabChangesFocus(True)
        self.text.setUndoRedoEnabled(False)
        self.text.setAcceptDrops(False)
        self.reader = MarkdownReader()
        self.image = _ImageView()
        for view in (self.info, self.text, self.image, self.reader):
            view.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
            bind(view, "accessibleName", "结果预览")
            self.stack.addWidget(view)
        right.addWidget(self.stack, 1)
        actions = QHBoxLayout()
        actions.setSpacing(3)
        self.prev = _tool(back, "上一页", lambda: self._page(self.index - 1))
        self.next = _tool(forward, "下一页", lambda: self._page(self.index + 1))
        self.number = Caption(muted=True)
        for button in (self.prev, self.next, self.number):
            actions.addWidget(button, int(button is self.number))
        self.zoom = (_tool("minus", "缩小", lambda: self.image.zoom(.8)),
                     _tool("plus", "放大", lambda: self.image.zoom(1.25)),
                     _tool("expand", "适应窗口", self.image.fit))
        right.addLayout(actions)
        split.addWidget(preview)
        split.setSizes([240, 570])
        split.setStretchFactor(1, 1)
        layout.addWidget(split, 1)
        footer = QHBoxLayout()
        self.note = Caption(muted=True)
        self.save = Button("另存为", "download")
        self.save.setMaximumWidth(200)
        self.save.setObjectName("saveDelivery")
        self.save.setProperty("primary", True)
        _Click(self.save, lambda: (self.stop, self.selected), self._choose)
        footer.addWidget(self.note, 1)
        # Use the full dialog width for zoom so it never crowds out PDF pagination.
        for button in self.zoom:
            footer.addWidget(button)
        footer.addWidget(self.save)
        layout.addLayout(footer)
        self.debounce = QTimer(self, singleShot=True, interval=95)
        self.debounce.timeout.connect(self._read)
        self.decoded.connect(self._loaded, Qt.QueuedConnection)
        self.finished.connect(self._finish)
        self.s.changed.connect(self._check)
        self.s.api.unauthorized.connect(self.reject)
        QShortcut(QKeySequence.Save, self, activated=self.save.click)
        QShortcut(QKeySequence.SaveAs, self, activated=self.save.click)
        QShortcut(QKeySequence.Close, self, activated=self.reject)

    def _finish(self):
        self.closed = True
        self.stop.set()
        self.debounce.stop()
        if self.picker is not None:
            self.picker.reject()
        self.selected = None
        self.items.clear()
        self.sources.clear()
        self.name.clear()
        self.source.clear()
        self.meta.clear()
        self.rows.clear()
        self._clear("")

    def _check(self):
        if not isValid(self) or self.closed:
            return False
        if (not isValid(self.w) or self.context != data.context(self.w, self.cid, self.pid)
                or self.revision != _cross_revision(self.s, self.cid)):
            self.reject()
            return False
        if self.cid == self.s.cid:
            # A correction can withdraw a receipt without changing the chat
            # or connection. Absence from a paged chat alone proves nothing.
            turns = {item.turn for item in self.items}
            if not self.history_active:
                turns.add(self.tid)
            if any(row.get("id") in turns and row.get("state") != "running"
                   and not row_count(row)
                   for row in self.s.data.get("turns", ())):
                self.reject()
                return False
        return True

    def _new(self):
        self.stop.set()
        if self.picker is not None:
            self.picker.reject()
        self.debounce.stop()
        self.stop = Event()
        return self.stop

    def _reset(self):
        self.trail = [""]
        self.load()

    def _toggle(self):
        if self.receipts:
            return
        self.history_active = not self.history_active
        self._reset()

    def _move(self, delta):
        if delta < 0 and len(self.trail) > 1:
            self.trail.pop()
        elif delta > 0 and self.before:
            self.trail.append(self.before)
        else:
            return
        self.load()

    def load(self):
        if not self._check():
            return
        self.rows.setEnabled(True)
        stop = self._new()
        previous = self.selected
        self.selected = None
        self.name.clear()
        self.source.clear()
        self.sources.clear()
        self.meta.clear()
        self._clear(tr("正在载入…"))
        self.items, self.before = [], ""
        with QSignalBlocker(self.rows):
            self.rows.clear()
        turn = "" if self.history_active else self.tid
        self.head.setText(tr("交付文件") if turn else tr("交付记录"))
        self.history.setText(tr("交付记录") if turn else tr("交付文件"))
        self.history.setToolTip(self.history.text())
        self.history.setAccessibleName(self.history.text())
        self._paging()
        req = dict(action="list", chat=self.cid, project=self.pid)
        if turn:
            req["turn"] = turn
        elif self.trail[-1]:
            req["before"] = self.trail[-1]

        def done(reply):
            if stop.is_set() or not self._check():
                return
            try:
                self.items, self.before = data.page(reply, self.cid, self.pid, turn, self.trail)
                sources = data.sources(reply, self.items)
                if self.receipts:
                    self.items = [item for item in self.items if item.id in self.receipts]
            except (TypeError, ValueError):
                self._clear(tr("无法读取交付记录，请刷新后重试"))
                return
            self._paging()
            if not self.items:
                self._clear(tr("暂无交付文件"))
                return
            worker_only = bool(turn and (self.receipts or reply.get("workerDeliveries") is True))
            if worker_only:
                self.head.setText(tr("员工任务") + " · " + tr("交付文件"))
            names = Counter(it.name.casefold() for it in self.items)
            with QSignalBlocker(self.rows):
                for number, item in enumerate(self.items, 1):
                    glyph = _GLYPHS.get(item.name.rsplit(".", 1)[-1].lower(), "paper")
                    # Equal basenames need a stable visual distinction without
                    # exposing their parent directories.
                    prefix = f"{number}  ·  " if names[item.name.casefold()] > 1 else ""
                    key = item.turn, item.id
                    self.sources[key] = _source(sources.get(key), worker_only)
                    title = "\n".join((prefix + item.name, self.sources[key], date_text(item.at)))
                    row = QListWidgetItem(icon(glyph, 19, "accent"), title, self.rows)
                    row.setSizeHint(QSize(1, self.rows.fontMetrics().height() * 3 + 16))
                    row.setToolTip(title + " · " + size_text(item.size))
            index = next((i for i, item in enumerate(self.items)
                          if previous and (item.turn, item.id) == (previous.turn, previous.id)), 0)
            self.rows.setCurrentRow(index)

        def failed(error):
            # Older servers strictly validate the set of keys for a list.
            if getattr(error, "status", 0) == 400 and not stop.is_set() and self._check():
                self.s.api.post("deliveries", req, done, lambda _: done(None))
            else:
                done(None)

        self.s.api.post("deliveries", dict(req, downloads=True), done, failed)

    def _paging(self):
        for widget in (self.older, self.page, self.newer):
            widget.setVisible(bool(self.before or len(self.trail) > 1))
        self.newer.setEnabled(len(self.trail) > 1)
        self.older.setEnabled(bool(self.before))
        self.page.setText(str(len(self.trail)))

    def _clear(self, message):
        self.save.setEnabled(False)
        self.result = None
        self.index = 0
        self.note.clear()
        self.info.setText(message)
        self.stack.setCurrentWidget(self.info)
        self.image.display(None)
        self.text.clear()
        self.reader.clear()
        for widget in (self.mode, self.prev, self.next, self.number, *self.zoom):
            widget.hide()

    def _current(self):
        index = selected_row(self.rows)
        return self.items[index] if 0 <= index < len(self.items) else None

    def _select(self):
        if not self._check():
            return
        if not self.rows.isEnabled() and self.selected:
            with QSignalBlocker(self.rows):
                self.rows.setCurrentRow(self.items.index(self.selected))
            return
        self._new()
        self.selected = item = self._current()
        if item is None:
            self.name.clear()
            self.source.clear()
            self.meta.clear()
            self._clear("")
            return
        self.name.setText(item.name)
        self.source.setText(self.sources[item.turn, item.id])
        self.meta.setText(date_text(item.at, True) + "   ·   " + size_text(item.size))
        if item.downloadOnly:
            self._clear(tr("此文件无法预览，可另存原件"))
            self.save.setEnabled(True)
            return
        self._clear(tr("正在读取文件…"))
        self.debounce.start()

    def _read(self, destination=None):
        if not self._check() or not self.selected or self.selected.downloadOnly or self.reading:
            return
        stop, item = self.stop, self.selected
        self.reading = stop
        req = dict(action="read", chat=self.cid, project=self.pid, turn=item.turn, id=item.id)

        def received(payload):
            if not self._check():
                return
            self.reading = None
            if stop.is_set():
                # Rapid row changes coalesce into one outstanding download.
                if self.selected and not self.debounce.isActive():
                    self._read()
                return
            if destination is not None:
                if item.verified(payload):
                    return self._save(destination, payload)
                self.rows.setEnabled(True)
            if not isinstance(payload, bytes) or destination is not None:
                self._clear(tr("交付文件已更改或无法访问"))
                return
            self._decode(stop, lambda: data.preview(item, payload, stop))

        self.s.api.post("deliveries", req, received, lambda _: received(None), raw=True)

    def _decode(self, stop, work, fallback=None):
        def run():
            try:
                value = work()
            except Exception:
                value = fallback
            if not stop.is_set() and isValid(self):
                try:
                    self.decoded.emit(stop, value)
                except RuntimeError:
                    pass
        QThreadPool.globalInstance().start(run)

    def _toggle_mode(self):
        if self._check() and not self.mode.isHidden() and self.selected is self._current():
            self._show_mode(self.stack.currentWidget() is self.text)

    def _show_mode(self, reading):
        self.stack.setCurrentWidget(self.reader if reading else self.text)
        label, glyph = ("原文", "code") if reading else ("阅读", "paper")
        self.mode.setIcon(icon(glyph, 16, "fg"))
        for field in ("text", "toolTip", "accessibleName"):
            bind(self.mode, field, label)

    def _loaded(self, stop, result):
        if stop.is_set() or not self._check():
            return
        if result is None:
            self._clear(tr("交付文件已更改或无法访问"))
            return
        self.result = replace(result, image=None)
        self.save.setEnabled(True)
        note = "  ·  ".join(filter(None, (result.detail, tr(result.message))))
        self.mode.hide()
        if result.pages:
            sheet, text = result.pages[self.index]
            self.text.setPlainText(text)
            if result.syntax in ("md", "markdown") and self.reader.present(text):
                self._show_mode(True)
                self.mode.show()
            else:
                self.stack.setCurrentWidget(self.text)
            if sheet and sheet.isprintable() and not any(c in sheet for c in "<>"):
                self.name.setText(self.selected.name + "  ·  " + sheet)
            else:
                self.name.setText(self.selected.name)
        elif result.image is not None:
            self.stack.setCurrentWidget(self.image)
            self.image.display(result.image)
        else:
            self.info.setText(note or tr("此文件无法预览，可另存原件"))
            self.stack.setCurrentWidget(self.info)
            note = ""
        for widget in self.zoom:
            widget.setVisible(result.image is not None)
        for widget in (self.prev, self.next, self.number):
            widget.setVisible(result.count > 1)
        self.prev.setEnabled(self.index > 0)
        self.next.setEnabled(self.index + 1 < result.count)
        self.number.setText(f"{self.index + 1} / {result.count}")
        self.note.setText(note or tr("文件已核验"))

    def _page(self, index):
        result = self.result
        if not self._check() or not result or not 0 <= index < result.count:
            return
        self.index = index
        if result.pages:
            self._loaded(self.stop, result)
        elif result.pdf:
            stop = self._new()
            self.prev.setEnabled(False)
            self.next.setEnabled(False)
            self.save.setEnabled(False)
            self.note.setText(tr("正在载入…"))
            self._decode(stop, lambda: replace(result, image=preview_pdf.render(result.pdf, index, stop)[0]),
                         preview_data.Result("无法渲染此 PDF，可另存原件"))

    def _choose(self):
        if (not self._check() or not self.selected or self.selected is not self._current()
                or self.picker or not self.save.isEnabled()):
            return
        picker = self.picker = QFileDialog(self, tr("另存为"))
        picker.setAcceptMode(QFileDialog.AcceptSave)
        picker.setFileMode(QFileDialog.AnyFile)
        item = self.selected
        if item.downloadOnly:
            picker.setDefaultSuffix(Path(item.name).suffix[1:])
        picker.selectFile(self.selected.name)
        stop = self.stop

        def chosen(code):
            self.picker = None
            selected = picker.selectedFiles()
            picker.deleteLater()
            if (stop.is_set() or not self._check() or code != QDialog.Accepted
                    or self.selected is not item or item is not self._current() or len(selected) != 1):
                return
            if item.downloadOnly and Path(selected[0]).suffix.lower() != Path(item.name).suffix.lower():
                self.note.setText(tr("请保留原文件的扩展名"))
                return
            try:
                target = selected[0], data.destination(selected[0])
            except (OSError, ValueError, RuntimeError):
                self.note.setText(tr("无法保存，请选择其他位置"))
                return
            if item.downloadOnly:
                return self._download(item, target)
            self._new()
            self.save.setEnabled(False)
            self.rows.setEnabled(False)
            self.note.setText(tr("正在核对交付文件…"))
            self._read(target)

        picker.finished.connect(chosen)
        picker.open()

    def _download(self, item, target):
        dialog = self.picker = Download(self, item, target)
        stop = self.stop

        def finished():
            self.picker = None
            if not stop.is_set() and self._check() and self.selected is item:
                self.note.setText(dialog.message)

        dialog.finished.connect(finished)
        dialog.open()
        if item.kind == "media":
            dialog.start()

    def _save(self, destination, payload):
        try:
            ok = data.save(*destination, payload)
        except (OSError, ValueError, RuntimeError):
            ok = False
        self.rows.setEnabled(True)
        self.save.setEnabled(True)
        self.note.setText(tr("已保存交付文件") if ok else tr("无法保存，请选择其他位置"))
