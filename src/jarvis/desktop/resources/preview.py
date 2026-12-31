"""Nonmodal file preview shared by local, server and paired desktop files."""
from __future__ import annotations

from dataclasses import replace
from html import escape
from pathlib import Path
import re
from threading import Event

from PySide6.QtCore import QEvent, QSignalBlocker, QStandardPaths, Qt, QTimer
from PySide6.QtGui import QColor, QFontDatabase, QKeySequence, QShortcut, QTextCursor, QTextDocument
from PySide6.QtWidgets import (QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
                               QPlainTextEdit, QSizePolicy, QSpinBox, QStackedWidget, QToolTip,
                               QVBoxLayout, QWidget)
from shiboken6 import isValid

from ...resources.protocol import ResourceError
from ..chat import code_color
from ..chat.attachments import _Action, _Click, _ImageView
from ..design import color, icon, protect_ime, tool
from ..i18n import bind, tr
from . import preview_data, preview_pdf
from .browser_data import absolute, display, path_module, same_path
from .browser_view import date_text, size_text
from .labels import error_text, role_name


def _tool(symbol, title, callback):
    button = tool(symbol, tr(title), callback)
    bind(button, "toolTip", title)
    bind(button, "accessibleName", title)
    return button


def _label(muted=True):
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setProperty("muted", muted)
    return label


def _save_name(name):
    # Never pass a peer-provided path or a drive/device name to a native dialog.
    value = re.sub(r'[\x00-\x1f<>:"/\\|?*\x7f\u202a-\u202e\u2066-\u2069]', "_", name).strip().rstrip(". ")
    if re.fullmatch(r"(?i)(con|prn|aux|nul|clock\$|conin\$|conout\$|com[0-9¹²³]|lpt[0-9¹²³])",
                    value.split(".")[0].rstrip()):
        value = "_" + value
    return value if value and len(value.encode("utf-8", "replace")) <= 255 else "download"


class _Text(QPlainTextEdit):
    """Reuse chat's incremental tokenizer, retaining only the displayed page."""

    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setAcceptDrops(False)
        self.setTabChangesFocus(True)
        self.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance("    "))
        self.syntax = ""
        self.tail = None
        self.timer = QTimer(self, interval=10)
        self.timer.timeout.connect(self._advance)

    def present(self, text="", syntax=""):
        self.syntax = syntax
        self.setPlainText(text)
        self.highlight()

    def highlight(self):
        self.timer.stop()
        self.tail = None
        if self.syntax:
            block = (self.document().firstBlock(), self.syntax, self.toPlainText().split("\n"), None, None)
            _, self.tail = code_color.highlight([block], {})
            if self.tail:
                self.timer.start()
            self.viewport().update()

    def _advance(self):
        if not self.isVisible() or self.window().isMinimized():
            self.timer.stop()
        elif not self.tail.advance(self):
            self.tail = None
            self.timer.stop()
        self.viewport().update()

    def showEvent(self, event):
        super().showEvent(event)
        if self.tail:
            self.timer.start()


class Preview(QDialog):
    def __init__(self, hub, role, path, parent=None):
        super().__init__(parent or hub.window)
        self.setObjectName("resourcePreview")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint)
        room = self.screen().availableGeometry()
        self.resize(min(900, room.width() - 32), min(680, room.height() - 60))
        self.hub, self.role, self.path = hub, role, path
        self.binding = hub.binding(role)
        self.name = path_module(path).basename(path)
        self.entry = self.result = self.picker = None
        self.index = 0
        self.closed = False
        self.stop = Event()
        self.message, self.error = "", ""
        self.finished.connect(self._finish)
        self.destroyed.connect(lambda: self.stop.set())
        hub.changed.connect(self._check)
        box = QVBoxLayout(self)
        box.setContentsMargins(16, 12, 16, 14)
        box.setSpacing(8)
        top = QHBoxLayout()
        captions = QVBoxLayout()
        captions.setSpacing(3)
        self.title, self.meta = _label(False), _label()
        self.title.setProperty("heading", True)
        for label in (self.title, self.meta):
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            label.installEventFilter(self)
            captions.addWidget(label)
        self.title.setAccessibleDescription(display(path))
        self.title.setAccessibleName(display(self.name))
        top.addLayout(captions, 1)
        self.search = _tool("search", "查找", None)
        self.search.setCheckable(True)
        self.search.toggled.connect(self._toggle_search)
        top.addWidget(self.search)
        self.reload = _tool("refresh", "重新载入", self._reload)
        top.addWidget(self.reload)
        top.addWidget(_tool("x", "关闭", self.reject))
        box.addLayout(top)

        self.find_bar = QWidget()
        search = QHBoxLayout(self.find_bar)
        search.setContentsMargins(0, 0, 0, 0)
        self.query = QLineEdit()
        protect_ime(self.query)
        self.query.setMaxLength(512)
        bind(self.query, "placeholderText", "查找")
        bind(self.query, "accessibleName", "查找")
        self.query.returnPressed.connect(self._find)
        self.query.textChanged.connect(lambda: self.missing.hide())
        self.missing = _label()
        bind(self.missing, "text", "未找到匹配内容")
        self.missing.hide()
        search.addWidget(self.query, 1)
        search.addWidget(self.missing)
        search.addWidget(_tool("up", "上一个匹配项", lambda: self._find(True)))
        search.addWidget(_tool("down", "下一个匹配项", self._find))
        search.addWidget(_tool("x", "关闭查找", self._close_search))
        box.addWidget(self.find_bar)

        self.stack = QStackedWidget()
        self.info = _label()
        self.info.setWordWrap(True)
        self.info.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image, self.text = _ImageView(), _Text()
        self.image.scaled.connect(self._scale)
        for view in (self.info, self.image, self.text):
            self.stack.addWidget(view)
        box.addWidget(self.stack, 1)

        self.tools = QWidget()
        row = QHBoxLayout(self.tools)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        self.prev = _tool("left", "上一页", lambda: self._page(self.index - 1))
        self.number = QSpinBox()
        self.number.setMinimum(1)
        self.number.setKeyboardTracking(False)
        bind(self.number, "accessibleName", "页码")
        self.number.valueChanged.connect(lambda n: self._page(n - 1))
        self.total = _label()
        self.next = _tool("right", "下一页", lambda: self._page(self.index + 1))
        self.navigation = (self.prev, self.number, self.total, self.next)
        for widget in self.navigation:
            row.addWidget(widget)
        row.addStretch()
        self.scale = _label(False)
        self.scale.setMinimumWidth(self.fontMetrics().horizontalAdvance("1600%"))
        self.scale.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.zoom = (_tool("minus", "缩小", lambda: self.image.zoom(.8)), self.scale,
                     _tool("plus", "放大", lambda: self.image.zoom(1.25)),
                     _tool("zoomIn", "原始大小", self.image.zoom),
                     _tool("expand", "适应窗口", self.image.fit))
        self.zoom[3].setText("1:1")
        self.zoom[3].setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        for widget in self.zoom:
            row.addWidget(widget)
        box.addWidget(self.tools)
        self.note = _label()
        self.note.setWordWrap(True)
        box.addWidget(self.note)
        footer = QHBoxLayout()
        self.transfers = _tool("queue", "传输队列", lambda: self.hub.open("transfers"))
        self.transfers.hide()
        footer.addWidget(self.transfers)
        footer.addStretch()
        self.save = self._action("另存到本机", "download", self._save)
        self.attach = self._action("添加到对话", "attach", self._attach)
        footer.addWidget(self.save)
        footer.addWidget(self.attach)
        box.addLayout(footer)
        key = QKeySequence.StandardKey
        for sequence, callback in ((key.Find, self._open_search), (key.FindNext, self._find),
                                   (key.FindPrevious, lambda: self._find(True)), (key.Close, self.close),
                                   (key.Refresh, self.reload.click), (key.Save, self.save.click),
                                   (key.SaveAs, self.save.click), (key.ZoomIn, self.zoom[2].click),
                                   (key.ZoomOut, self.zoom[0].click), ("Ctrl+0", self.zoom[4].click),
                                   ("Ctrl+PgUp", self.prev.click), ("Ctrl+PgDown", self.next.click)):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.activated.connect(callback)
        self._placeholder("正在读取文件…")
        self.refresh_language()
        QTimer.singleShot(0, self, self._reload)

    def _action(self, title, glyph, callback):
        action = _Action(tr(title), glyph)
        action.setAutoDefault(False)
        action.setCursor(Qt.CursorShape.PointingHandCursor)
        bind(action, "text", title)
        bind(action, "accessibleName", title)
        _Click(action, lambda: self.entry, callback)
        return action

    def _finish(self):
        self.closed = True
        self.stop.set()
        self.entry = self.result = None
        if self.picker is not None:
            self.picker.reject()
        self.image.display(None)
        self.text.present()

    def shutdown(self):
        if not self.closed:
            self.reject()

    def _check(self):
        if not self.closed and self.binding != self.hub.binding(self.role):
            self.shutdown()
        return not self.closed

    def _run(self, work, done, failed):
        self.stop.set()
        self.stop = stop = Event()

        def deliver(callback, value):
            if not stop.is_set() and isValid(self) and self._check():
                callback(value)

        self.hub.submit(self, lambda: work(stop), lambda result: deliver(done, result),
                        lambda code: deliver(failed, code))

    def _reload(self):
        if not self._check() or self.picker is not None:
            return
        self.entry = self.result = None
        self.index = 0
        self.error = ""
        self._placeholder("正在读取文件…")
        call, role, path = self.hub.call, self.role, self.path
        self._run(lambda stop: preview_data.stat(call, role, path, stop), self._stat, self._failed)

    def _stat(self, entry):
        self.entry = entry
        self._actions()
        self._captions()
        call, role, path = self.hub.call, self.role, self.path
        self._run(lambda stop: preview_data.load(call, role, path, entry, stop), self._loaded, self._failed)

    def _failed(self, code):
        self.error = code
        self.entry = None
        self._placeholder("")

    def _placeholder(self, message):
        self._close_search()
        self.search.hide()
        self.tools.hide()
        self.image.display(None)
        self.text.present()
        self.stack.setCurrentWidget(self.info)
        self.message = message
        self._actions()
        self._captions()

    def _actions(self):
        enabled = self.entry is not None and self.entry["kind"] == "file"
        self.save.setEnabled(enabled)
        too_large = enabled and self.entry["size"] > 16 << 20
        self.attach.setEnabled(enabled and not too_large)
        self.attach.setToolTip(tr("附件不能超过 16 MB") if too_large else "")

    def _loaded(self, result):
        self.result = replace(result, image=None)
        self.message = result.message
        self.search.setVisible(bool(result.pages))
        if result.pages:
            self._page(0)
        elif result.image is not None:
            self._show_image(result.image)
        else:
            self._captions()

    def _page(self, index):
        content = self.result
        if not self._check() or not content or not 0 <= index < content.count:
            return
        self.index = index
        self.message = content.message
        if content.pages:
            self.stack.setCurrentWidget(self.text)
            wrap = content.syntax in ("", "txt", "md", "rst")
            mode = QPlainTextEdit.LineWrapMode
            self.text.setLineWrapMode(mode.WidgetWidth if wrap else mode.NoWrap)
            self.text.present(content.pages[index][1], content.syntax)
            self.missing.hide()
            self._captions()
        elif content.pdf:
            def ready(result):
                self.message = ""
                self._show_image(result[0])

            def failed(_):
                self._placeholder("无法渲染此 PDF，可另存原件")

            self._placeholder("正在载入…")
            self._run(lambda stop: preview_pdf.render(content.pdf, index, stop), ready, failed)

    def _show_image(self, image):
        self.stack.setCurrentWidget(self.image)
        self.image.display(image)
        self._captions()

    def _scale(self, scale):
        self.scale.setText(f"{scale * 100:.1f}%" if scale < .1 else f"{scale:.0%}")
        self.zoom[0].setEnabled(scale > .001)
        self.zoom[2].setEnabled(scale < 16)

    def _captions(self):
        title = display(self.name)
        details = [role_name(self.role)]
        if self.entry:
            details.append(size_text(self.entry["size"]))
            stamp = self.entry.get("mtime")
            if isinstance(stamp, (int, float)):
                details.append(date_text(stamp))
        current, result = self.stack.currentWidget(), self.result
        if result and result.pages and result.pages[self.index][0]:
            title += "  ·  " + display(result.pages[self.index][0])
        if result and result.detail and current is not self.info:
            details.append(result.detail)
        meta = "   ·   ".join(details)
        for label, value in ((self.title, title), (self.meta, meta)):
            label.setText(label.fontMetrics().elidedText(value, Qt.TextElideMode.ElideMiddle, label.width()))
            label.setAccessibleName(value)
        self.meta.setToolTip(meta)
        self.setWindowTitle(title + " · Jarvis")
        status = error_text(self.error) if self.error else tr(self.message)
        if current is self.info:
            if result and result.detail:
                status = result.detail + "\n\n" + status
            self.info.setText(status)
        self.note.setText(status)
        self.note.setVisible(bool(status) and current is not self.info)
        count = result.count if result else 0
        for item in self.navigation:
            item.setVisible(count > 1)
        for item in self.zoom:
            item.setVisible(current is self.image)
        self.tools.setVisible(count > 1 or current is self.image)
        self.prev.setEnabled(self.index > 0)
        self.next.setEnabled(self.index + 1 < count)
        if count > 1:
            self.total.setText(f"/ {count}")
            with QSignalBlocker(self.number):
                self.number.setMaximum(count)
                self.number.setValue(self.index + 1)

    def refresh_language(self):
        if not self.closed:
            self.prev.setIcon(icon("right" if self.isRightToLeft() else "left"))
            self.next.setIcon(icon("left" if self.isRightToLeft() else "right"))
            self._actions()
            self._captions()

    def refresh_theme(self):
        if not self.closed:
            self.image.setBackgroundBrush(QColor(color("side")))
            self.text.highlight()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Resize and hasattr(self, "zoom") and not self.closed:
            self._captions()
        elif event.type() == QEvent.Type.ToolTip and obj is self.title:
            text = "<qt>" + escape(obj.accessibleDescription()) + "</qt>"
            QToolTip.showText(event.globalPos(), text, obj)
            return True
        return super().eventFilter(obj, event)

    def _toggle_search(self, checked):
        text_page = self.stack.currentWidget() is self.text
        visible = checked and text_page
        with QSignalBlocker(self.search):
            self.search.setChecked(visible)
        self.find_bar.setVisible(visible)
        if visible:
            self.query.setFocus()
            self.query.selectAll()
        elif text_page:
            self.text.setFocus()

    def _open_search(self):
        self._toggle_search(True)

    def _close_search(self):
        self._toggle_search(False)

    def _find(self, backward=False):
        if not self.query.text() or self.find_bar.isHidden():
            self._open_search()
            return
        flags = QTextDocument.FindFlag.FindBackward if backward else QTextDocument.FindFlag(0)
        cursor = self.text.textCursor()
        if not self.text.find(self.query.text(), flags):
            self.text.moveCursor(QTextCursor.MoveOperation.End if backward else QTextCursor.MoveOperation.Start)
            if not self.text.find(self.query.text(), flags):
                self.text.setTextCursor(cursor)
                self.missing.show()
                return
        self.missing.hide()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and not self.find_bar.isHidden():
            self._close_search()
            return
        if not event.modifiers() and self.result and self.result.count > 1:
            if event.key() in (Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
                self._page(self.index + (1 if event.key() == Qt.Key.Key_PageDown else -1))
                return
        super().keyPressEvent(event)

    def _save(self):
        if self._check() and self.entry and self.picker is None:
            path = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
            picker = self.picker = QFileDialog(self, tr("另存到本机"), path)
            picker.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
            picker.setSupportedSchemes(["file"])
            picker.setOption(QFileDialog.Option.DontConfirmOverwrite)  # Manager checks conflicts and versions.
            picker.selectFile(_save_name(self.name))
            picker.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            picker.fileSelected.connect(self._enqueue)
            picker.finished.connect(self._dismiss_picker)
            picker.open()

    def _dismiss_picker(self):
        self.picker = None

    def _enqueue(self, filename):
        if not self._check() or not self.entry or not absolute(filename):
            return
        if self.role == self.hub.role and same_path(self.path, filename):
            self.hub.notify(tr("请选择其他保存位置或文件名"))
            return
        target = Path(filename)
        try:
            job = self.hub.files.enqueue(self.role, [self.path], self.hub.role, str(target.parent),
                                         name=target.name, version=self.entry["version"])
        except ResourceError as error:
            self.hub.notify(error_text(error.code))
        else:
            if job:
                self.transfers.show()
                self.hub.notify(tr("已添加到传输队列"))

    def _attach(self):
        if self._check() and self.entry and self.attach.isEnabled():
            self.hub.attach(self.role, [self.path], version=self.entry["version"])


def open_preview(hub, role, path, parent=None):
    window = Preview(hub, role, path, parent)
    window.show()
    return window
