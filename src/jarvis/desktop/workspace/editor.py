"""Native file viewer, line annotations and versioned saves."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import PurePosixPath
from typing import NamedTuple, Protocol, runtime_checkable

from PySide6.QtCore import QBuffer, QByteArray, QEvent, QIODevice, QPoint, QSaveFile, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QAction, QFontDatabase, QImageReader, QInputMethodEvent, QPainter, QPixmap, QTextCursor
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QInputDialog, QLabel,
    QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSplitter, QStackedWidget,
    QVBoxLayout, QWidget,
)

from ..i18n import bind, labeled, labels, tr
from ..chat.answer_text import DraftTextEdit
from ..design import confirm_action, tool
from . import ActionBar, ActionButton, SearchField


_MIB = 1 << 20
_NO_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MENU_LABELS = labels({"edit-undo": "撤销", "edit-redo": "重做", "edit-cut": "剪切", "edit-copy": "复制",
                "edit-paste": "粘贴", "edit-delete": "删除", "select-all": "全选"})


@runtime_checkable
class _CodeTarget(Protocol):
    def active(self, w) -> bool: ...
    def locate(self, editor: Editor) -> bool: ...


class _Location(NamedTuple):
    first: int
    last: int | None
    expected: tuple[str, ...] | _CodeTarget | None = None
    scope: tuple | None = None


def _path(name):
    return json.dumps(name, ensure_ascii=False).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _lines(first, last):
    return tr("第 {} 行", first) if first == last else tr("第 {}–{} 行", first, last)


def format_reference(path: str, start: int, end: int, code: str, scope: str = "工作区文件",
                     comment: str = "", *, old_path: str = "", new_path: str = "") -> str:
    """Include a literal snapshot, so a later edit cannot retarget a comment."""
    scope = tr(scope)
    if not path or not isinstance(code, str) or not 1 <= start <= end:
        raise ValueError(tr("请重新选择要引用的代码"))
    if len(code) > 30000:
        raise ValueError(tr("一次最多引用 30,000 字，请缩小选区"))
    header = f"@{_path(path)} {_lines(start, end)}（{scope}）"
    if old_path and new_path and old_path != new_path:
        header += tr("\n原路径 {} → 新路径 {}", _path(old_path), _path(new_path))
    # Choose a fence longer than any embedded delimiter. Each quoted line
    # has a prefix so even a nested Markdown block keeps its indentation.
    fence = "`" * max(3, 1 + max((len(m[0]) for m in re.finditer(r"`+", code)), default=0))
    block = "> " + code.replace("\u2028", "\n").replace("\u2029", "\n").replace("\n", "\n> ")
    result = f"{header}\n> {fence}\n{block}\n> {fence}"
    return result + ("\n\n" + comment.strip() if comment.strip() else "")


def _read_text(data):
    if len(data) <= 2 * _MIB:
        try:
            value = data.decode("utf-8-sig")
        except UnicodeError:
            return None
        if not _NO_TEXT.search(value):
            return value.replace("\r\n", "\n").replace("\r", "\n")
    return None


def _encode(original, text):
    """Keep the saved copy's BOM and line endings, including mixed endings."""
    bom = b"\xef\xbb\xbf" if original.startswith(b"\xef\xbb\xbf") else b""
    if b"\r" in original:
        separators = re.compile(r"\r\n?|\n")
        previous = original.decode("utf-8")
        default = separators.search(previous).group()
        breaks = (m.group() for m in separators.finditer(previous))
        text = re.sub("\n", lambda _: next(breaks, default), text)
    return bom + text.encode()


def _preview(data):
    source = QBuffer()
    source.setData(QByteArray(data))
    source.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(source)
    if bytes(reader.format()) not in (b"jpeg", b"png", b"bmp", b"webp", b"gif"):
        return None
    size = reader.size()
    if size.isEmpty() or size.width() * size.height() > 20_000_000:
        return None
    reader.setAutoTransform(True)
    return QPixmap.fromImage(reader.read())


def _raw(edit):
    # toPlainText() normalizes non-breaking spaces into ordinary spaces.
    return edit.document().toRawText().replace("\u2029", "\n")


class _Numbers(QWidget):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
        self.anchor = 1
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        bind(self, 'toolTip', "单击行号选择整行，拖动或按住 Shift 可选多行")

    def paintEvent(self, event):
        code = self.code
        first, last = code.span()
        block = code.firstVisibleBlock()
        top = code.blockBoundingGeometry(block).translated(code.contentOffset()).top()
        height = code.fontMetrics().height()
        palette = code.palette()
        with QPainter(self) as painter:
            painter.fillRect(event.rect(), palette.alternateBase())
            while block.isValid() and top < event.rect().bottom() + 1:
                row = block.blockNumber() + 1
                size = code.blockBoundingRect(block).height()
                if first <= row <= last:
                    painter.fillRect(0, int(top), self.width(), int(size), palette.highlight())
                    painter.setPen(palette.highlightedText().color())
                else:
                    painter.setPen(palette.placeholderText().color())
                painter.drawText(0, int(top), self.width() - 7, height,
                                 Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, str(row))
                top += size
                block = block.next()

    def _row(self, event):
        return self.code.cursorForPosition(event.position().toPoint()).blockNumber() + 1

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            row = self._row(event)
            if not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.anchor = row
            self.code.setFocus()
            self.code.select_lines(self.anchor, row)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton:
            self.code.select_lines(self.anchor, self._row(event))


class _Code(QPlainTextEdit):
    rangeChanged = Signal()
    compositionChanged = Signal()
    composing = False

    def __init__(self):
        super().__init__()
        self._explicit = None
        self._ime_selection = None
        bind(self, 'accessibleName', "文件内容")
        face = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        face.setPixelSize(13)
        self.setFont(face)
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(" ") * 4)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setStyleSheet("QPlainTextEdit{border:0;padding:0;}")
        self.numbers = _Numbers(self)
        self.blockCountChanged.connect(self._layout)
        self.updateRequest.connect(lambda *_: self.numbers.update())
        self.cursorPositionChanged.connect(self._moved)
        self.selectionChanged.connect(self._moved)
        self.textChanged.connect(self._moved)
        self._layout()

    def inputMethodEvent(self, event):
        if self.isReadOnly():
            event.ignore()
            return
        previous = self.composing
        cursor = self.textCursor()
        saved = None
        if self._ime_selection:
            revision, selection, explicit = self._ime_selection
            if (self.document().revision() == revision and not cursor.hasSelection()
                    and cursor.position() == selection.selectionStart()):
                saved = selection, explicit
        self._ime_selection = None
        # Qt normally deletes a selection at the first preedit. Park the
        # cursor at its start so cancellation leaves even the undo stack intact.
        committing = event.commitString() or event.replacementStart() or event.replacementLength()
        if committing and saved:
            self.setTextCursor(saved[0])
            saved = None
        elif not committing and event.preeditString() and cursor.hasSelection():
            saved = self.textCursor(), self._explicit
            cursor.setPosition(cursor.selectionStart())
            self.setTextCursor(cursor)
        self.composing = bool(event.preeditString())
        super().inputMethodEvent(event)
        if saved:
            if self.composing:
                self._ime_selection = self.document().revision(), *saved
            elif not event.attributes():
                self.setTextCursor(saved[0])
                self._explicit = saved[1]
                self.rangeChanged.emit()
        if previous != self.composing:
            self.compositionChanged.emit()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        if self.composing:
            self.inputMethodEvent(QInputMethodEvent())

    def _moved(self):
        self._explicit = None
        self.numbers.update()
        self.rangeChanged.emit()

    def _layout(self):
        if self.numbers.font() != self.font():
            self.numbers.setFont(self.font())
        width = self.fontMetrics().horizontalAdvance("9" * len(str(self.blockCount()))) + 18
        if self.viewportMargins().left() != width:
            self.setViewportMargins(width, 0, 0, 0)
        self.numbers.setGeometry(0, self.viewport().y(), width, self.viewport().height())

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange and hasattr(self, "numbers"):
            self._layout()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout()

    def span(self):
        if self._explicit:
            return self._explicit
        cursor, doc = self.textCursor(), self.document()
        start = cursor.selectionStart()
        last = max(start, cursor.selectionEnd() - 1)
        return doc.findBlock(start).blockNumber() + 1, doc.findBlock(last).blockNumber() + 1

    def select_lines(self, start, end=None):
        bound = lambda n: max(1, min(int(n), self.blockCount()))
        a, b = bound(start), bound(end or start)
        self.numbers.anchor = a
        first, last = min(a, b), max(a, b)
        doc = self.document()
        left = doc.findBlockByNumber(first - 1).position()
        tail = doc.findBlockByNumber(last - 1)
        right = tail.position() + tail.length() - 1
        cursor = self.textCursor()
        cursor.setPosition(left if a <= b else right)
        cursor.setPosition(right if a <= b else left, QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cursor)
        self._explicit = first, last
        self.numbers.update()
        self.rangeChanged.emit()

    def _line_text(self, first, last):
        doc = self.document()
        a = doc.findBlockByNumber(first - 1)
        b = doc.findBlockByNumber(last - 1)
        cursor = QTextCursor(a)
        cursor.setPosition(b.position() + b.length() - 1, QTextCursor.MoveMode.KeepAnchor)
        return cursor.selectedText().replace("\u2029", "\n")

    def selected_code(self):
        first, last = self.span()
        if self._explicit and first < last == self.blockCount() and self.document().lastBlock().length() == 1:
            last -= 1
        if not self._contains(first, last):
            raise ValueError(tr("请先选择文件中的代码"))
        code = self._line_text(first, last)
        if len(code) > 30000:
            raise ValueError(tr("一次最多引用 30,000 字，请缩小选区"))
        return first, last, code

    def replace_text(self, text):
        # An external update elsewhere in the file should not collapse the
        # user's selection. Preserve both endpoints relative to the same lines.
        doc, cursor = self.document(), self.textCursor()
        pos, anchor = cursor.position(), cursor.anchor()
        first, last = self.span()
        explicit = self._explicit
        start = doc.findBlockByNumber(first - 1).position()
        selected = self._line_text(first, last) if cursor.hasSelection() or explicit else None
        scroll = self.verticalScrollBar().value()
        self.setPlainText(text)
        cursor = self.textCursor()
        restored = None
        if selected is not None and self._contains(first, last) and self._line_text(first, last) == selected:
            delta = doc.findBlockByNumber(first - 1).position() - start
            if max(pos, anchor) + delta < doc.characterCount():
                cursor.setPosition(anchor + delta)
                cursor.setPosition(pos + delta, QTextCursor.MoveMode.KeepAnchor)
                restored = explicit
        if not cursor.hasSelection() and not restored:
            # A UTF-16 offset from the old file can now bisect a character.
            pos = min(pos, doc.characterCount() - 1)
            block = doc.findBlock(pos)
            offset = pos - block.position()
            if not block.layout().isValidCursorPosition(offset):
                pos = block.position() + block.layout().previousCursorPosition(offset)
            cursor.setPosition(pos)
        self.setTextCursor(cursor)
        if restored:
            self._explicit = restored
            self.rangeChanged.emit()
        self.verticalScrollBar().setValue(scroll)

    def _contains(self, first, last):
        # A trailing newline creates a final empty block, not another file line.
        return (type(first) is int and type(last) is int and 1 <= first <= last <= self.blockCount()
                and (last < self.blockCount() or self.document().lastBlock().length() > 1))

    def matches_lines(self, first, last, expected):
        # Use the exact blocks. toPlainText changes non-breaking spaces, and
        # select_lines clamps an out-of-range request to the last block.
        if not self._contains(first, last) or not isinstance(expected, tuple) or last - first + 1 != len(expected):
            return False
        block = self.document().findBlockByNumber(first - 1)
        for line in expected:
            if block.text() != line:
                return False
            block = block.next()
        return True


class _Comment(DraftTextEdit):
    submit = Signal()

    def keyPressEvent(self, event):
        if (event.key() in (Qt.Key.Key_Enter, Qt.Key.Key_Return)
                and event.modifiers() == Qt.KeyboardModifier.ControlModifier):
            if not self.composing and not event.isAutoRepeat():
                self.submit.emit()
            event.accept()
            return
        super().keyPressEvent(event)


def _label(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setProperty("muted", True)
    label.setWordWrap(True)
    return label


def _bar(*items):
    if None in items:
        split = items.index(None)
        return ActionBar(items[:split], items[split:])
    bar = QWidget()
    layout = QHBoxLayout(bar)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(4)
    for item in items:
        layout.addWidget(item)
    return bar


class Editor(QWidget):
    changed = Signal()

    def __init__(self, w, project_id, path):
        super().__init__()
        self.w, self.project_id, self.path = w, project_id, path
        self._workspace = w.s.api, getattr(w.s, "_binding", None)
        self._base = self._incoming = self._version = self._annotation = None
        self._unconfirmed = None
        self._disposed = self._reading = self._saving = self._again = False
        self._target = self._read_scope = None
        self._editing = False
        self._selection_id = 0
        self._held = None
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)
        self.info = _label()
        self.save = labeled(QPushButton, "保存")
        self.save.setProperty("primary", True)
        self.save.clicked.connect(self.save_current)
        self.as_file = tool("download", tr("另存到本机"), self._save_as)
        self.reference = tool("plus", tr("引用文件路径"), None)
        self.search = tool("search", tr("在文件中查找"), self.find_in_panel)
        layout.addWidget(_bar(self.info, None, self.reference, self.search,
                              tool("refresh", tr("刷新文件"), self.reload), self.as_file, self.save))
        self.status = _label()
        self.compare = labeled(QPushButton, "对比版本")
        self.compare.clicked.connect(self._compare)
        self.banner = _bar(self.status, self.compare)
        layout.addWidget(self.banner)
        self.query = SearchField(self._close_find)
        bind(self.query, 'placeholderText', "在文件中查找")
        bind(self.query, 'accessibleName', "在文件中查找")
        self.query.step.connect(lambda delta: self._find(delta < 0))
        self.find_bar = _bar(self.query, tool("up", tr("上一个"), lambda: self._find(True)),
                             tool("down", tr("下一个"), self._find), tool("x", tr("关闭查找"), self._close_find))
        self.find_bar.hide()
        layout.addWidget(self.find_bar)
        self.pages = QStackedWidget()
        self.code = _Code()
        self.code.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.code.customContextMenuRequested.connect(self._menu)
        self.code.rangeChanged.connect(self._range)
        self.code.modificationChanged.connect(self._update)
        self.code.compositionChanged.connect(self._resume_updates)
        self.pages.addWidget(self.code)
        self.image = _label()
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        scroll = QScrollArea()
        scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        scroll.setWidget(self.image)
        self.pages.addWidget(scroll)
        self.other = _label(tr("正在读取文件…"))
        self.other.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pages.addWidget(self.other)
        self.pages.setCurrentWidget(self.other)
        layout.addWidget(self.pages, 1)
        self.jump = ActionButton()
        bind(self.jump, 'toolTip', "跳转到行或选择范围")
        self.jump.setProperty("flat", True)
        self.jump.clicked.connect(self._jump)
        self.quote, self.comment = labeled(ActionButton, "引用代码"), labeled(ActionButton, "评论")
        bind(self.comment, 'toolTip', "对选中内容所在的整行添加评论")
        self.selection = _bar(self.jump, None, self.quote, self.comment)
        layout.addWidget(self.selection)
        self.note = _Comment()
        self.note.setMaximumHeight(82)
        bind(self.note, 'placeholderText', "添加行评论…")
        self.note.textChanged.connect(self._update)
        self.note.compositionChanged.connect(self._update)
        self.note.submit.connect(self._submit)
        self.add, self.cancel = labeled(ActionButton, "添加到对话"), labeled(ActionButton, "取消")
        self.add.setProperty("primary", True)
        for button, action in ((self.quote, self._quote), (self.comment, self._comment),
                               (self.add, self._submit), (self.reference, self._reference_path)):
            self._bind(button, action)
        self._bind(self.cancel, self._cancel)
        self.caption = _label()
        self.comments = _bar(self.caption, None, self.cancel, self.add)
        layout.addWidget(self.note)
        layout.addWidget(self.comments)
        self._range()
        self._update()

    def _range(self):
        self._selection_id += 1
        partial = self.code.textCursor().hasSelection() and self.code._explicit is None
        self.quote.setText(tr("引用选区") if partial else tr("引用代码"))
        if self._reading and self._target and self._target.expected is not None:
            # A selection or edit made during the read takes precedence.
            self._target = None
        self.jump.setText(_lines(*self.code.span()))

    def _update(self):
        text = self.pages.currentWidget() is self.code
        commenting = self._annotation is not None
        self.code.setReadOnly(not self._editing or self._saving)
        self.as_file.setEnabled(self._base is not None)
        self.search.setVisible(text)
        self.save.setVisible(self._editing)
        self.save.setEnabled(self._modified() and not self._saving and not self.code.composing and self._incoming is None)
        self.save.setText(tr("保存中") if self._saving else tr("保存"))
        self.info.setText((tr("已修改") if self._modified() else "UTF-8" if self._editing else tr("只读"))
                          if self._base is not None else "")
        self.selection.setVisible(text and not commenting)
        self.note.setVisible(commenting)
        self.comments.setVisible(commenting)
        self.add.setEnabled(commenting and not self.note.composing and bool(_raw(self.note).strip()))
        self.cancel.setEnabled(not self.note.composing)
        self.compare.setVisible(self._incoming is not None and not commenting and not self.code.composing)
        if self._incoming is not None:
            self.status.setText(tr("文件已有更新，评论保留原文") if commenting else tr("服务器文件已更改，草稿已保留"))
        self.banner.setVisible(bool(self.status.text()))
        self.changed.emit()

    def _modified(self):
        return self._editing and self.code.document().isModified()

    def dirty(self):
        return self._modified() or bool(self._annotation and _raw(self.note)) or self._saving

    def can_close(self):
        if self.code.composing or self.note.composing:
            self.w.notify(tr("请先完成输入法选字"))
            return False
        if self._saving:
            self.w.notify(tr("正在保存，请稍候"))
            return False
        if not self.dirty():
            return True
        projects = getattr(self.w.s, "data", {}).get("projects", ())
        name = next((p["name"] for p in projects if p["id"] == self.project_id), tr("项目"))
        return confirm_action(self, tr("关闭文件"), tr("{} · {}\n放弃未保存的修改和行评论？", name, self.path),
                              tr("放弃并关闭"), cancel=tr("继续编辑"))

    def dispose(self):
        self._disposed = True
        self._target = None

    def hideEvent(self, event):
        self._selection_id += 1
        self._read_scope = None
        if self._target and self._target.expected is not None:
            self._target = None
        super().hideEvent(event)

    def _unavailable(self):
        s = self.w.s
        return (self._disposed or getattr(s, "authorization_lost", False) or getattr(self.w, "_closed", False)
                or getattr(s, "_closed", False) or getattr(self.w, "_locked", False)
                or getattr(s.api, "_closed", False)
                or self._workspace != (s.api, getattr(s, "_binding", None)))

    def _scope(self):
        s = self.w.s
        if self._unavailable() or s.pid != self.project_id or not s.online or s.loading:
            return None
        return s.api, s.cid, getattr(s, "navigation", 0), getattr(s, "_binding", None)

    def load(self, start=None, end=None, expected=None):
        self._target = None
        if expected is not None:
            scope = self._scope()
            if scope is None or self.code.composing:
                if not self.w.s.online:
                    if self._base is None:
                        bind(self.other, 'text', "连接恢复后可刷新文件")
                    self.w.notify(tr("连接中断，请重新连接后再操作"))
                return
            self._target = _Location(start, end, expected, scope)
            if self._modified() or self._annotation or self._saving:
                self._locate()
            elif self._reading:
                if self._read_scope != scope:
                    self._again = True
            else:
                # A clean tab can be older than the change being reviewed.
                self.reload()
            return
        if start:
            self._target = _Location(start, end)
        if self._base is None:
            if not self._reading:
                self.reload()
        else:
            self._locate()

    def _locate(self):
        target, self._target = self._target, None
        if not target:
            return
        start, end, expected, scope = target
        text = self.pages.currentWidget() is self.code
        if expected is not None:
            if scope != self._scope() or self.code.composing:
                return
            origin = isinstance(expected, _CodeTarget)
            if origin and not expected.active(self.w):
                return
            if self._annotation:
                self.w.notify(tr("已保留行评论，完成评论后可重新定位"))
                return
            if origin:
                if not text or not expected.locate(self):
                    self.w.notify(tr("文件内容已变化，无法准确定位原代码"))
                return
            if (start == 1 and self._base.startswith(b"\xef\xbb\xbf") and expected
                    and isinstance(expected[0], str) and expected[0].startswith("\ufeff")):
                expected = (expected[0][1:], *expected[1:])
            if not text or not self.code.matches_lines(start, end, expected):
                self.w.notify(tr("当前文件与审阅内容不一致，未定位到原行"))
                return
        if text:
            if max(start, end or start) > self.code.blockCount():
                self.w.notify(tr("行号超出文件范围"))
                return
            self.code.select_lines(start, end)
            self.code.centerCursor()

    def check_external(self):
        self.reload()

    def reload(self):
        if self._unavailable():
            return
        if self._saving or self._reading:
            self._again = True
            return
        if not self.w.s.online:
            if self._base is None:
                bind(self.other, 'text', "连接恢复后可刷新文件")
            return
        self._reading = True
        if self._base is None:
            bind(self.other, 'text', "正在读取文件…")
            self.status.clear()
            self.banner.hide()
        self._read_scope = self._scope()

        def done(data=None, error=""):
            if self._disposed:
                return
            self._reading = False
            self._read_scope = None
            if self._unavailable():
                self._target = None
                self._again = False
                if self._base is None:
                    bind(self.other, 'text', "连接已变化，请重新读取文件")
                return
            if self._again and self._target and self._target.expected is not None:
                self._again = False
                if self._target.scope == self._scope():
                    self.reload()
                    return
            if error:
                self._target = None
                self.status.setText(error)
                if self._base is None:
                    bind(self.other, 'text', "无法打开文件，请刷新重试")
            else:
                version = hashlib.sha256(data).hexdigest()
                if self._unconfirmed == version:
                    # A lost response can follow a successful write. Only a
                    # byte-exact readback from the original workspace confirms
                    # it. The user may already have edited or undone the draft.
                    clean = _read_text(data) == _raw(self.code)
                    self._rebase(data, clean)
                    if clean and self.isVisible() and self._scope() is not None:
                        self.w.notify(tr("文件已保存"))
                elif version == self._version:
                    # A read may have raced the final rename. Keep the pending
                    # digest until the file changes or the user saves again.
                    self._incoming = None
                    self.status.clear()
                    self._base = data
                elif self._modified() or self._annotation or self.code.composing:
                    self._unconfirmed = None
                    self._incoming = data
                else:
                    self._replace(data)
            self._locate()
            self._update()
            if self._again:
                self._again = False
                self.reload()

        self.w.s.api.get("artifact", {"project": self.project_id, "path": self.path}, done,
                         lambda error: done(error=error), raw=True)

    def _rebase(self, data, clean):
        """Move the server baseline without replacing the document or its undo stack."""
        self._unconfirmed = None
        self._base = data
        self._version = hashlib.sha256(data).hexdigest()
        self._incoming = None
        self.status.clear()
        document = self.code.document()
        with QSignalBlocker(document):
            document.setModified(False)
            if not clean:
                # The previous clean point belongs to an older server version.
                document.setModified(True)

    def _replace(self, data):
        self._unconfirmed = None
        self._base = data
        self._version = hashlib.sha256(data).hexdigest()
        self._incoming = None
        self.status.clear()
        self.image.clear()
        text = _read_text(data)
        self._editing = False
        self.code.replace_text(text or "")
        if text is not None and _raw(self.code) == text:
            self._editing = len(data) <= _MIB
            self.pages.setCurrentWidget(self.code)
            if not self._editing:
                bind(self.status, 'text', "大于 1 MiB 的文件仅可预览")
            return
        self.find_bar.hide()
        pixmap = _preview(data)
        if pixmap and not pixmap.isNull():
            self.image.setPixmap(pixmap)
            self.image.resize(pixmap.size())
            self.pages.setCurrentIndex(1)
        else:
            bind(self.other, 'text', "此文件不支持文本预览，可以另存到本机查看")
            self.pages.setCurrentWidget(self.other)

    def save_current(self):
        if not self._editing:
            return False
        if self.code.composing:
            self.w.notify(tr("请先完成当前输入"))
            return True
        if self._incoming is not None:
            self.w.notify(tr("请先核对服务器版本"))
            return True
        if self._saving or not self._modified():
            return True
        if self._scope() is None:
            self.w.notify(tr("连接中断，请重新连接后再操作") if not self.w.s.online
                          else tr("当前项目已变化，请刷新后核对"))
            return True
        if self._reading:
            self.w.notify(tr("正在检查文件更新，请稍候再保存"))
            return True
        value = _raw(self.code)
        payload = _encode(self._base, value) if len(value) <= _MIB else None
        if payload is None or len(payload) > _MIB or _NO_TEXT.search(value):
            self.w.notify(tr("只能保存不超过 1 MiB 的 UTF-8 文本"))
            return True
        self._saving = True
        self._unconfirmed = None
        version = hashlib.sha256(payload).hexdigest()
        self._update()

        def saved(result):
            if self._disposed:
                return
            if self._unavailable() or not isinstance(result, dict) or result.get("version") != version:
                # A malformed or stale acknowledgement cannot mark this draft clean.
                failed(tr("操作结果未确认，请刷新后核对"))
                return
            self._saving = False
            self._rebase(payload, _raw(self.code) == value)
            self._update()
            self.w.notify(tr("文件已保存"))
            self.w.s.refresh()
            if self._again:
                self._again = False
                self.reload()

        def failed(message):
            if self._disposed:
                return
            self._saving = False
            self._again = False
            self._unconfirmed = version
            self.w.notify(message)
            self._update()
            self.reload()

        self.w.s.api.post("save", {"project": self.project_id, "path": self.path,
                                   "text": value, "version": self._version}, saved, failed)
        return True

    def _save_as(self):
        if self._base is None:
            return
        data = _encode(self._base, _raw(self.code)) if self._modified() else self._base
        filename, _ = QFileDialog.getSaveFileName(self, tr("另存到本机"), PurePosixPath(self.path).name)
        if not filename:
            return
        out = QSaveFile(filename)
        if not out.open(QIODevice.OpenModeFlag.WriteOnly) or out.write(data) != len(data) or not out.commit():
            self.w.notify(tr("未能写入所选位置"))

    def _compare(self):
        incoming = self._incoming
        if incoming is None:
            return
        dialog = QDialog(self)
        bind(dialog, 'windowTitle', "核对服务器更改")
        dialog.resize(830, 520)
        stack = QVBoxLayout(dialog)
        split = QSplitter(Qt.Orientation.Horizontal)
        text = _read_text(incoming)
        for label, value in ((tr("本地草稿"), _raw(self.code)), (tr("服务器版本"), text)):
            panel = QWidget()
            col = QVBoxLayout(panel)
            col.setContentsMargins(0, 0, 0, 0)
            col.addWidget(_label(label))
            preview = QPlainTextEdit()
            preview.setReadOnly(True)
            preview.setFont(self.code.font())
            preview.setPlainText(value if value is not None else tr("当前版本无法预览"))
            col.addWidget(preview)
            split.addWidget(panel)
        stack.addWidget(split)
        close = labeled(QPushButton, "继续编辑")
        close.clicked.connect(dialog.reject)
        replace = labeled(QPushButton, "采用服务器版本")
        replace.clicked.connect(lambda: dialog.done(2))
        merge = labeled(QPushButton, "已手动合并")
        merge.setEnabled(text is not None and len(incoming) <= _MIB)
        merge.clicked.connect(dialog.accept)
        stack.addWidget(_label(tr("可返回文件手动修改。确认合并后，下一次保存会把当前草稿写到服务器。")))
        stack.addWidget(_bar(close, None, replace, merge))
        action = dialog.exec()
        dialog.deleteLater()
        if action == 2 and self._modified():
            if not confirm_action(self, tr("采用服务器版本"), tr("放弃本地修改？"), tr("采用服务器版本"), cancel=tr("继续编辑")):
                return
        if not action:
            return
        if incoming != self._incoming:
            self.w.notify(tr("服务器版本再次变动，请重新核对"))
            return
        if action == 2:
            self._replace(incoming)
        else:
            self._rebase(incoming, text == _raw(self.code))
        self._update()

    def find_in_panel(self):
        if self.pages.currentWidget() is not self.code:
            return False
        self.find_bar.show()
        self.query.setFocus()
        self.query.selectAll()
        return True

    def _close_find(self):
        self.find_bar.hide()
        self.code.setFocus()

    def _find(self, backward=False):
        if not self.query.find_in(self.code, backward):
            self.w.notify(tr("未找到匹配内容"))

    def _jump(self):
        value, ok = QInputDialog.getText(self, tr("选择代码"), tr("行号或范围，例如 4–12"))
        if not ok:
            return
        matched = re.fullmatch(r"(\d{1,8})(?:\s*[-–:]\s*(\d{1,8}))?", value.strip())
        if not matched:
            self.w.notify(tr("请输入有效行号"))
            return
        start, end = int(matched[1]), int(matched[2] or matched[1])
        if min(start, end) < 1 or max(start, end) > self.code.blockCount():
            self.w.notify(tr("行号超出文件范围"))
            return
        self.code.select_lines(start, end)
        self.code.centerCursor()

    def _append(self, text, cid, comment="", alternative=None):
        if self._scope() is None or self.w.s.cid != cid:
            self.w.notify(tr("请回到原来的对话再添加"))
            return False
        if self.code.composing or self.note.composing or self.w.compose.input.composing:
            self.w.notify(tr("请先完成输入法选字"))
            return False
        if comment:
            # If the user first inserted this exact snapshot, only append
            # the new comment. A later version on the same lines is distinct.
            draft = self.w.compose.input
            at_end = draft.textCursor().selectionEnd() == draft.document().characterCount() - 1
            existing = self.w.compose.text().rstrip("\n") if at_end else ""
            same = any(existing == item or existing.endswith("\n\n" + item)
                       for item in (text, alternative) if item)
            text = comment if same else text + "\n\n" + comment
            return self.w.compose.append_text(text, reuse_breaks=True) is not False
        return self.w.compose.append_text(text) is not False

    def _reference_path(self):
        self._append("@" + _path(self.path) + " ", self.w.s.cid)

    def _snapshot(self):
        return (self.w.s.cid, *self.code.selected_code(),
                tr("本地未保存") if self._modified() else tr("工作区文件"))

    def _ticket(self, button=None):
        # Tabs can change and return to this editor without a chat navigation.
        draft = self.w.compose.input
        cursor = draft.textCursor()
        return (button, self._scope(), self._selection_id, self.code.document().revision(), self.code.isReadOnly(),
                self._version, self._modified(),
                self.code.composing, self.note.composing, self.note.document().revision(),
                draft.composing, draft.document().revision(), cursor.anchor(), cursor.position(),
                button.mapToGlobal(QPoint()) if button is not None else None)

    def eventFilter(self, button, event):
        # Leaving and re-entering a pressed button emits pressed a second time.
        if (event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                and event.button() == Qt.MouseButton.LeftButton):
            self._held = self._ticket(button)
        elif event.type() == QEvent.Type.MouseButtonRelease:
            self._held = None
        return False

    def _bind(self, button, action):
        pressed = None

        def arm():
            nonlocal pressed
            pressed = self._held or self._ticket(button)

        def invoke():
            if button.isVisible() and pressed == self._ticket(button):
                action()

        button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        button.installEventFilter(self)
        button.pressed.connect(arm)
        button.clicked.connect(invoke)

    def _menu(self, pos):
        if self.code.composing:
            return
        ticket = self._ticket()

        def invoke(callback):
            if self.isVisible() and ticket == self._ticket():
                callback()

        menu = self.code.createStandardContextMenu(pos)
        # Reuse Qt's actual edit commands, but require the same selection and
        # session even for a delayed Cut, Paste or Delete in a still-open popup.
        for action in menu.actions():
            label = _MENU_LABELS.get(action.objectName())
            if label:
                _, tab, shortcut = action.text().partition("\t")
                item = QAction(action.icon(), label + tab + shortcut, menu)
                item.setObjectName(action.objectName())
                item.setEnabled(action.isEnabled())
                item.triggered.connect(lambda checked=False, original=action: invoke(original.trigger))
                menu.insertAction(action, item)
                menu.removeAction(action)
        if (not self._annotation and self._scope() is not None
                and (self.code._explicit or self.code.textCursor().hasSelection())):
            menu.addSeparator()
            menu.addAction(self.quote.text(), lambda: invoke(self._quote))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(self.code.viewport().mapToGlobal(pos))

    def _quote(self):
        self.w.compose.insert_code(self)

    def _comment(self):
        if self.code.composing or self.w.compose.input.composing:
            self.w.notify(tr("请先完成输入法选字"))
            return
        try:
            self._annotation = self._snapshot()
        except ValueError as error:
            self.w.notify(str(error))
            return
        self.caption.setText(_lines(*self._annotation[1:3]))
        self._update()
        self.note.setFocus()

    def _submit(self):
        if not self._annotation:
            return
        cid, start, end, code, scope = self._annotation
        comment = _raw(self.note).strip()
        if not comment:
            return
        try:
            result = format_reference(self.path, start, end, code, scope)
            selected = format_reference(self.path, start, end, code, scope + tr(" · 选区"))
            if self._append(result, cid, comment, selected):
                self._finish_note()
                if self.w.center.isHidden():
                    self.w.close_panel()
        except ValueError as error:
            self.w.notify(str(error))

    def _cancel(self):
        if self.note.composing:
            return
        if _raw(self.note) and not confirm_action(
                self, tr("取消评论"), tr("放弃这条尚未添加的评论？"), tr("放弃评论"), cancel=tr("继续编辑")):
            return
        self._finish_note()

    def _finish_note(self):
        self._annotation = None
        self.note.clear()
        self._resume_updates()

    def _resume_updates(self):
        # A preedit is visible but isn't part of the document until committed.
        if (self._incoming is not None and not self._modified() and not self._annotation
                and not self.code.composing and not self._unavailable()):
            self._replace(self._incoming)
        self._update()
