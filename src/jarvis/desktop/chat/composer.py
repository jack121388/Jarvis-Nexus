"""Native prompt editor with a separate local input for each conversation."""
from copy import deepcopy
from os.path import commonprefix
from threading import Event
import json
import re
import time

from PySide6.QtCore import QEvent, QPoint, QRectF, QSettings, QSignalBlocker, QSize, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QDragLeaveEvent, QInputMethodEvent, QPainter, QPen, QTextCursor, QTextDocument
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QPlainTextDocumentLayout, QPlainTextEdit, QSizePolicy, QToolButton, QToolTip, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ...agent_names import MAX_NAME_LENGTH, clean_names, name_key
from .._selection import bind_selection, selected_item, selected_row
from ..i18n import bind, project_name, labels, tr
from ..resources.browser_data import MIME as _RESOURCE_MIME
from .attachments import AttachmentBar
from .code_origin import CodeOrigin
from .delivery import Delivery, supports_fast
from .draft_editors import DraftEditors
from .quote_links import QuoteLinks
from .reasoning import EFFORTS, ReasoningMenu
from ..design import (
    ComposerMenu, ProjectLabels, color, icon, motion_curve, motion_enabled, on_motion_disabled,
    project_text, show_item_tip, tool,
)
from ..services.session import context_usage


_TARGETS = labels({"auto": "自动", "server": "服务器", "windows": "Windows", "mac": "Mac"})
_COMMANDS = labels({
    "plan": ("计划模式", "plan"), "default": ("默认模式", "default"),
    "new": ("新对话", "new"), "files": ("项目文件", "files"), "review": ("审阅改动", "review"),
    "status": ("任务详情", "tasks"), "queue": ("待发消息", "queue"), "recall": ("提问历史", "recall"),
    "compact": ("压缩上下文", "compact"), "fork": ("另起分支", "fork"), "usage": ("使用额度", "limits"),
    "workflow": ("用一句话创建工作流", "workflow"),
    "lesson": ("调用本机示范", "lesson"),
    "search": ("搜索对话", "search"),
    "export": ("导出项目", "export"),
    "commit": ("提交", "commit"), "history": ("提交历史", "history"), "settings": ("设置", "settings"),
})
_ENTER = (Qt.Key.Key_Return, Qt.Key.Key_Enter)
_SHIFT = Qt.KeyboardModifier.ShiftModifier
_CTRL = Qt.KeyboardModifier.ControlModifier
_NAVIGATION = _CTRL | Qt.KeyboardModifier.MetaModifier | Qt.KeyboardModifier.AltModifier
_KEEP = QTextCursor.MoveMode.KeepAnchor
_MAX = 150_000
_PROMPT = "和 Jarvis 一起工作"
# Only a complete, leading command changes the meaning of Send. Match the
# document itself even after Escape, a cursor move or restoring a local draft.
_WORKFLOW = re.compile(r"\A\s*/(?:工作流|(?ai:workflow))(?:[:：]|\s+|\Z)")
_LESSON = re.compile(r"\A\s*/(?:示范|(?ai:lesson))(?:[:：]|\s+|\Z)")
_ADDRESS_CONFLICT = "本机命令不能与员工点名一起发送。请移除点名，或在命令前写明要讨论的内容。"
_AT = ("@", "＠", "﹫")
_NONSPACE = re.compile(r"\S")
_AFTER_NAME = re.compile(r"[\s,，:：、]")
# Only a direct request offers a local choice. Mentions in ordinary conversation stay chat.
_LAST_LESSON = re.compile(
    r"\A\s*(?:(?:请(?:你)?(?:帮我)?)?(?:按(?:照)?|用|照着)\s*上次教给?你的(?:方法|方式|做法|操作|步骤|流程)"
    r"(?=$|[\s,，。.!！:：]|把|将|处理|帮我|来|再|为)|"
    r"(?ai:(?:please\s+)?use\s+(?:(?:the|my)\s+)?last\s+(?:lesson|method|demonstration)\b))"
)
_CONTEXT_HEIGHT = 39
_FILE_WORD = r"""[^\s@"'“”‘’「」《》【】（）()\[\]，。！？、：；,;:!?]*"""
_MENTION = re.compile(r"""(?:^|[\s"'“‘「《【（(\[，。！？、：；,;:!?])@("[^"]*|""" + _FILE_WORD + r")$")


def _file_rows(paths):
    # Put the filename first. Retain enough parent directories to tell namesakes apart.
    parts = [path.replace("\\", "/").split("/") for path in paths]
    rows = []
    for path, current in zip(paths, parts):
        depth = 2
        while depth < len(current) and any(other is not current and other[-depth:] == current[-depth:]
                                            for other in parts):
            depth += 1
        directory = "/".join(current[-depth:-1])
        if depth < len(current):
            directory = "…/" + directory
        rows.append((current[-1] + ("    " + directory if directory else ""), path))
    return rows


def _history_variants(rows):
    # Only qualify prompts when flattening whitespace hides a difference.
    def mark(match):
        ch = match[0]
        if not ch.isspace():
            return f"「{ch}」"  # A literal symbol in the prompt, not a whitespace marker.
        return {" ": "·", "\t": "⇥", "\n": "↵"}.get(ch) or f"U+{ord(ch):04X}"

    groups = {}
    for title, value in rows:
        if isinstance(value, str):
            groups.setdefault(title, set()).add(value)
    variants = {}
    for title, texts in groups.items():
        if len(texts) < 2:
            continue
        pos = len(commonprefix(list(texts)))
        labels = {}
        for text in texts:
            start = len(text[:pos].rstrip())
            end = len(text) - len(text[pos:].lstrip())
            line = text.count("\n", 0, end) + 1
            space = text[start:end].rsplit("\n", 1)[-1]
            if not space:
                detail = tr("无缩进") if not start or text[end - 1:end] == "\n" else tr("无空格")
            elif not space.strip(" "):
                detail = tr("{} 个空格", len(space))
            elif not space.strip("\t"):
                detail = tr("{} 个制表符", len(space))
            else:
                detail = re.sub(r"\s", mark, space[:8])
            labels[text] = tr("第 {} 行 · {}", line, detail)
        if len(set(labels.values())) == len(texts):
            variants.update((text, f"{label}    {title}") for text, label in labels.items())
        else:
            # Several lines can vary independently in the same group.
            variants.update((text, re.sub(r"[\s·⇥↵]", mark, text)) for text in texts)
    return variants


def _short_preview(text):
    # Bound history previews, even when the underlying message spans many lines.
    return text if len(text) <= 180 else text[:90] + "…" + text[-89:]


def _previews(rows, metrics):
    previews = {title: _short_preview(title) for title, value in rows if isinstance(value, str)}
    groups = {}
    for title, preview in previews.items():
        narrow = metrics.elidedText(preview, Qt.ElideMiddle, metrics.height() * 12)
        groups.setdefault(narrow, []).append(title)
    for group in groups.values():
        if len(group) < 2:
            continue
        # Sorted neighbours share the longest prefix. Move the distinguishing
        # characters near the visible end instead of losing them to elision.
        group.sort()
        for i, title in enumerate(group):
            near = group[max(0, i - 1):i + 2]
            offset = max(len(commonprefix((title, peer))) for peer in near if peer != title)
            if offset + 4 < len(title):
                previews[title] = _short_preview(title[:offset + 4] + "…")
    return previews


def _text_issue(text, existing=0):
    if "\x00" in text:
        return tr("含空字符，请移除或改用附件")
    if existing + len(text) > _MAX:
        return tr("超过 15 万字，请分段或改用附件")
    return ""


def _roster(s):
    data = s.data.get("agentNames")
    if isinstance(data, dict):
        try:
            return {name_key(name): name for name in clean_names(data.get("names"))}
        except ValueError:
            pass
    return {}


def _temporary_address(line):
    start, marker, end = tr("请将附件交给「{}」处理。").partition("{}")
    return bool(marker and (start or end) and line.startswith(start) and line.endswith(end))


def _addressed_request(session, text):
    # A pasted or restored address can outlive its employee. Only skip
    # consecutive address lines, never prose, quotes or examples in the body.
    body = 0
    roster = None
    while start := _NONSPACE.search(text, body):
        end = text.find("\n", start.start())
        if end < 0:
            end = len(text)
        line = text[start.start():end].rstrip()
        if not line.startswith(_AT):
            if end == len(text) or not _temporary_address(line):
                break
            body = end + 1
            continue
        name = line[1:].lstrip()
        if not name:
            break
        body = end + 1
        # A name may contain spaces. Prefer the complete name, then the
        # longest known name before inline text such as "请解释下面的命令".
        cuts = list(_AFTER_NAME.finditer(name, 0, MAX_NAME_LENGTH + 1))
        if not cuts:
            continue
        if roster is None:
            roster = _roster(session)
        if name_key(name) in roster:
            continue
        for cut in reversed(cuts):
            tail = name[cut.end():].lstrip()
            if name_key(name[:cut.start()]) in roster or (cut is cuts[0] and tail.startswith("/")):
                if tail.startswith(_AT):
                    break
                return tail + text[end:]
    return text[body:] if body else None


def _address_issue(composer, text, *, assigning=False):
    request = _addressed_request(composer.s, text)
    if request is None and assigning:
        request = text
    if request and (_WORKFLOW.match(request) or _LESSON.match(request) or composer._offer_lesson(request)):
        return _ADDRESS_CONFLICT
    return ""


def _units(text):
    return len(text.encode("utf-16-le")) // 2


def _paragraph_break(before):
    if not before or before.endswith("\n\n"):
        return ""
    return "\n" if before.endswith("\n") else "\n\n"


def _insert_file(cursor, prefix, path, *, menu=False):
    # Complete the whole token even when the caret is in its middle.
    pos = cursor.position()
    cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, _KEEP)
    tail = cursor.selectedText()
    word = prefix.removeprefix('"')
    rendered = json.dumps(path, ensure_ascii=False)
    quoted = prefix.startswith('"') and re.match(r'(?:\\.|[^"\\])*"', tail)
    if menu:
        # Everything beyond the menu's temporary marker predates the lookup.
        end = 0
    elif quoted and (quoted.end() == 1 or
                     (word + quoted[0][:-1]).casefold() in rendered[1:-1].casefold()):
        # A later quote can open unrelated prose. Consume it only when adjacent
        # or when the whole fragment matches the selected path, including escapes.
        end = quoted.end()
    elif path.startswith(word) and tail.startswith(path[len(word):]):
        end = len(path) - len(word)
    else:
        # Unmatched text may be part of a sentence without a word separator.
        suffix = re.match(_FILE_WORD, tail)[0]
        end = len(suffix) if path.startswith(word + suffix) else 0
    cursor.setPosition(pos - _units("@" + prefix))
    cursor.setPosition(pos + _units(tail[:end]), _KEEP)
    space = end == len(tail) or re.match(_FILE_WORD, tail[end:]).end() > 0
    text = "@" + rendered + (" " if space else "")
    if menu:
        # One Undo removes the reference without reopening its lookup.
        cursor.joinPreviousEditBlock()
    cursor.insertText(text)
    if menu:
        cursor.endEditBlock()


def _window_shortcut(key, mods):
    if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
        return bool(mods & _NAVIGATION)
    return key == Qt.Key.Key_Escape and bool(mods)


def _copy_drop(owner, event, commit=False):
    mime = event.mimeData()
    if mime.hasFormat(_RESOURCE_MIME):
        # A browser drag can also offer native URLs. Never fall through to
        # text insertion or direct local reads when authentication fails.
        from ..resources.attachments import resource_drop
        if event.possibleActions() & Qt.DropAction.CopyAction and resource_drop(owner, event, commit):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.setDropAction(Qt.DropAction.IgnoreAction)
            event.ignore()
        return True
    if not owner.attachments.can_accept(mime):
        return False
    if owner.input.isReadOnly() or not event.possibleActions() & Qt.DropAction.CopyAction:
        event.ignore()
        return True
    # Never acknowledge a move, even for a Shift-drag from a file manager.
    if commit:
        # add_mime also consumes invalid files so Qt will not paste their paths.
        if not owner.attachments.add_mime(mime) or owner._paste_issue:
            event.setDropAction(Qt.DropAction.IgnoreAction)
            event.ignore()
            return True
    event.setDropAction(Qt.DropAction.CopyAction)
    event.accept()
    return True


class _Attachments(AttachmentBar):
    def wheelEvent(self, event):
        bar = self.horizontalScrollBar()
        if (bar.isVisible() and event.angleDelta().y() and not event.angleDelta().x()
                and not event.modifiers()):
            # Reuse Qt's wheel steps, acceleration and direction settings.
            QApplication.sendEvent(bar, event)
        else:
            super().wheelEvent(event)


class _Prompt(QPlainTextEdit):
    _hint = ""

    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self._drop_target = None
        self.composing = False
        self.ime_until = 0
        self._direct_commit = QTimer(self, singleShot=True, interval=0)
        self._ime_selection = None
        self._ime_formatting = False
        self._edit_menu = None
        self.setObjectName("prompt")
        bind(self, 'accessibleName', "消息")
        self.setAcceptDrops(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(4)
        self.setFixedHeight(46)

    def document(self):
        # External listeners and drafts always refer to the committed document.
        return self._ime_selection[0] if self._ime_selection else super().document()

    def textCursor(self):
        return QTextCursor(self._ime_selection[1]) if self._ime_selection else super().textCursor()

    def setTextCursor(self, cursor):
        if self._ime_selection and cursor.document() is self.document():
            self._interrupt_preview()
        super().setTextCursor(cursor)

    def setPlainText(self, text):
        self._interrupt_preview()
        super().setPlainText(text)

    def _preview(self, cursor):
        doc = self.document()
        doc.setParent(self)
        temp = QTextDocument(self)
        temp.setDocumentLayout(QPlainTextDocumentLayout(temp))
        temp.setUndoRedoEnabled(False)
        temp.setDefaultFont(doc.defaultFont())
        temp.setDocumentMargin(doc.documentMargin())
        temp.setDefaultTextOption(doc.defaultTextOption())
        temp.setPlainText(doc.toRawText())
        scroll = self.verticalScrollBar().value()
        first = self.firstVisibleBlock()
        self._ime_selection = (doc, cursor, first, scroll - first.firstLineNumber(),
                               self.verticalScrollBar().isVisible(), self.viewport().rect().intersects(self.cursorRect()))
        with QSignalBlocker(self):
            self.setDocument(temp)
            copy = QTextCursor(temp)
            copy.setPosition(cursor.anchor())
            copy.setPosition(cursor.position(), _KEEP)
            self.setTextCursor(copy)
            self.verticalScrollBar().setValue(scroll)

    def _clear_preview(self):
        if self._ime_selection:
            doc, cursor, first, offset, visible, caret = self._ime_selection
            self._ime_selection = None
            with QSignalBlocker(self):
                temp = super().document()
                super().inputMethodEvent(QInputMethodEvent())
                policy = self.verticalScrollBarPolicy()
                if not visible and self.verticalScrollBar().isVisible():
                    self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                if doc.defaultFont() != temp.defaultFont():
                    doc.setDefaultFont(temp.defaultFont())
                self.setDocument(doc)
                self.setVerticalScrollBarPolicy(policy)
                self.setTextCursor(cursor)
                self.verticalScrollBar().setValue(first.firstLineNumber() + offset)
                if caret and not self.viewport().rect().intersects(self.cursorRect()):
                    self.ensureCursorVisible()
                temp.deleteLater()
            self.owner.fit()

    def _interrupt_preview(self):
        if self._ime_selection:
            if self.hasFocus():
                QApplication.inputMethod().reset()
            if self._ime_selection:
                self.inputMethodEvent(QInputMethodEvent())

    def _preview_position(self, point):
        selection = self.textCursor()
        first = selection.selectionStart()
        # A preedit extends the visual line beyond the document's offsets.
        # A QTextCursor alone can wrap that hit to the next block or zero.
        block = super().document().findBlock(first)
        rect = self.blockBoundingGeometry(block).translated(self.contentOffset())
        if rect.top() <= point.y() < rect.bottom():
            layout = block.layout()
            for i in range(layout.lineCount()):
                line = layout.lineAt(i)
                if point.y() < rect.top() + line.y() + line.height():
                    pos = block.position() + line.xToCursor(point.x() - rect.left())
                    if pos <= first:
                        return pos
                    return selection.selectionEnd() + max(0, pos - first - _units(layout.preeditAreaText()))
        pos = self.cursorForPosition(point).position()
        return pos if pos <= first else pos + selection.selectionEnd() - first

    def mousePressEvent(self, event):
        if not self._ime_selection or event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        pos = self._preview_position(event.position().toPoint())
        self._interrupt_preview()
        cursor = self.textCursor()
        if pos >= self.document().characterCount():
            return
        cursor.setPosition(pos, _KEEP if event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                           else QTextCursor.MoveMode.MoveAnchor)
        self.setTextCursor(cursor)
        super().mousePressEvent(event)
        self.setTextCursor(cursor)

    def contextMenuEvent(self, event):
        self._interrupt_preview()
        self.dismiss_edit_menu()
        menu = self.createStandardContextMenu(event.pos())
        if menu is None:
            return
        self._edit_menu = menu, self.owner.attachments.draft_context()

        def released():
            if self._edit_menu and self._edit_menu[0] is menu:
                self._edit_menu = None

        menu.aboutToHide.connect(menu.deleteLater)
        menu.destroyed.connect(released)
        menu.popup(event.globalPos())
        event.accept()

    def dismiss_edit_menu(self, *, stale_only=False):
        # Qt's standard actions target the live editor, even after a draft swap.
        if self._edit_menu:
            menu, origin = self._edit_menu
            if stale_only and origin == self.owner.attachments.draft_context():
                return
            self._edit_menu = None
            menu.close()

    def inputMethodEvent(self, event):
        if self.isReadOnly():
            event.ignore()
            return
        preedit = self.composing
        self.composing = True
        self.owner.dismiss()
        editing = bool(event.commitString() or event.replacementStart() or event.replacementLength())
        cursor = self.textCursor()
        if event.preeditString() and not editing and cursor.hasSelection():
            if self._ime_selection is None:
                self._preview(cursor)
            with QSignalBlocker(self):
                super().inputMethodEvent(event)
            self.owner.fit()
        else:
            previous = self._ime_selection
            self._clear_preview()
            if previous is not None and not editing:
                event.accept()
            else:
                if (previous and not event.commitString() and not event.preeditString()
                        and event.replacementLength() < 0):
                    event.setCommitString("", event.replacementStart() + event.replacementLength(),
                                          -event.replacementLength())
                self._ime_formatting = not editing and not cursor.hasSelection()
                try:
                    with self.owner.quote_links.input_method(event):
                        super().inputMethodEvent(event)
                finally:
                    self._ime_formatting = False
                if not editing:
                    self.owner.fit()
        if not event.preeditString():
            self.composing = False
            if preedit and event.commitString():
                # Some input methods also forward the candidate-confirmation key.
                self.ime_until = time.monotonic() + .05
            elif event.commitString():
                # A direct commit has no candidate UI. Only absorb a Return
                # forwarded in this dispatch, not the user's next keystroke.
                self._direct_commit.start()
            self.owner.suggest()
        if not preedit or not self.composing:
            self.owner._buttons()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        # Some IMEs commit on blur without sending a final empty preedit.
        if (self.composing and isValid(self.owner)
                and (not self._ime_selection or isValid(self._ime_selection[0]))):
            self.inputMethodEvent(QInputMethodEvent())

    def event(self, event):
        if (event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress, QEvent.Type.InputMethod)
                and not self.isVisible()):
            # A narrow window can hide the composer behind the file panel
            # while Qt still routes keyboard input to the previous focus.
            event.ignore()
            return False
        if event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress):
            key = event.key()
            if _window_shortcut(key, event.modifiers()):
                event.ignore()
                return False
            if key in _ENTER or key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab, Qt.Key.Key_Escape):
                if self.composing and key == Qt.Key.Key_Escape:
                    if event.type() == QEvent.Type.KeyPress:
                        QApplication.inputMethod().reset()
                        if self.composing:
                            self.inputMethodEvent(QInputMethodEvent())
                    event.accept()
                    return True
                if (self.composing or self.isReadOnly()
                        or key in _ENTER and (self._direct_commit.isActive() or time.monotonic() < self.ime_until)
                        or self.owner.hotkey(key, event.modifiers(), event.isAutoRepeat(),
                                             event.type() == QEvent.Type.ShortcutOverride)):
                    event.accept()
                    return True
        return super().event(event)

    def keyPressEvent(self, event):
        key = event.key()
        # The modifier arrives before Qt resolves the window shortcut.
        # Keep composition active so the window still guards navigation.
        if key in (Qt.Key.Key_Shift, Qt.Key.Key_Control, Qt.Key.Key_Alt, Qt.Key.Key_Meta, Qt.Key.Key_AltGr):
            return super().keyPressEvent(event)
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down) and not event.modifiers():
            if self.composing or self.owner.browse(key == Qt.Key.Key_Up):
                event.accept()
                return
        self._interrupt_preview()
        if key in _ENTER and event.modifiers() in (_SHIFT, _SHIFT | Qt.KeyboardModifier.KeypadModifier):
            # Native Shift+Enter inserts a soft break that merges whole lines into one undo.
            if not self.isReadOnly():
                self.insertPlainText("\n")
            event.accept()
            return
        super().keyPressEvent(event)

    def split_typing(self):
        # Mark a Qt undo boundary without changing text, cursor, or history.
        # Unsent drafts are tracked by their contents, independently of this flag.
        self.document().setModified(False)

    def createMimeDataFromSelection(self):
        mime = super().createMimeDataFromSelection()
        # Qt's plain text normally replaces non-breaking spaces with regular spaces.
        text = super().textCursor().selectedText()
        if mime and "\u00a0" in text:
            text = text.replace("\u2029", "\n").replace("\u2028", "\n")
            if mime.text() == text.replace("\u00a0", " "):
                mime.setText(text)
        return mime

    def canInsertFromMimeData(self, mime):
        if mime.hasFormat(_RESOURCE_MIME):
            return False  # Clipboard MIME has no authenticated drag source.
        return not self.isReadOnly() and (self.owner.attachments.can_accept(mime)
                                          or super().canInsertFromMimeData(mime))

    def dragEnterEvent(self, event):
        self._drop_target = self.owner.attachments.draft_context()
        if not _copy_drop(self.owner, event):
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if self._drop_target != self.owner.attachments.draft_context():
            event.ignore()
        elif not _copy_drop(self.owner, event):
            super().dragMoveEvent(event)

    def dragLeaveEvent(self, event):
        self._drop_target = None
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        # The editor can switch drafts while the OS drag is still in progress.
        target, self._drop_target = self._drop_target, None
        if target is not None and target != self.owner.attachments.draft_context():
            super().dragLeaveEvent(QDragLeaveEvent())
            event.setDropAction(Qt.DropAction.IgnoreAction)
            event.ignore()
            return
        if event.mimeData().hasFormat(_RESOURCE_MIME):
            _copy_drop(self.owner, event, True)
            return
        point = event.position().toPoint()
        pos = self._preview_position(point) if self._ime_selection else None
        self._interrupt_preview()
        if _copy_drop(self.owner, event, True):
            return
        # Qt may remove the dragged selection and emit textChanged even when
        # insertFromMimeData refuses the text. Validate before either happens.
        move = (pos is None and event.source() in (self, self.viewport())
                and event.dropAction() == Qt.DropAction.MoveAction)
        text = event.mimeData().text()
        existing = len(self.owner.text()) - (len(self.textCursor().selectedText()) if move else 0)
        issue = _text_issue(text.replace("\r\n", "\n"), existing)
        if not issue and move and text and not self.isReadOnly():
            super().dropEvent(event)
            return
        # Clear Qt's drop caret and stop auto-scroll on every non-native path.
        super().dragLeaveEvent(QDragLeaveEvent())
        event.setDropAction(Qt.DropAction.IgnoreAction)
        event.ignore()
        if self.isReadOnly() or not text:
            return
        if issue or not event.possibleActions() & Qt.DropAction.CopyAction:
            self._reject_paste(issue or tr("请复制后粘贴"), prefix=tr("未拖入，"))
            return
        cursor = self.cursorForPosition(point)
        if pos is not None:
            if pos >= self.document().characterCount():
                return
            cursor.setPosition(pos)
        self.setTextCursor(cursor)
        self.insertPlainText(text)
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()

    def _reject_paste(self, message, *, prefix=""):
        self.owner.dismiss()
        if prefix:
            message = prefix + ("" if prefix.endswith(("，", "。")) else " ") + message
        self.owner._paste_issue = message + tr(" · Esc 取消")
        self.owner._status()
        if not QApplication.activePopupWidget() and not QApplication.activeModalWidget():
            self.setFocus(Qt.FocusReason.OtherFocusReason)

    def insertFromMimeData(self, mime):
        if mime.hasFormat(_RESOURCE_MIME):
            return
        self._interrupt_preview()
        if self.isReadOnly() or self.owner.attachments.add_mime(mime):
            return
        if mime.hasText():
            text = mime.text()
            if not text:  # Empty clipboard text must not delete a selection.
                return
            existing = len(self.owner.text()) - len(self.textCursor().selectedText())
            issue = _text_issue(text.replace("\r\n", "\n"), existing)
            if issue:
                self._reject_paste(issue, prefix=tr("未粘贴，"))
                return
            # Rich paste can report the whole first paragraph as replaced,
            # including the separator owned by the next quote.
            self.split_typing()
            self.insertPlainText(text)
            self.split_typing()
            return
        super().insertFromMimeData(mime)

    def fit_hint(self, hint=None):
        if hint is not None:
            self._hint = hint
        text = self._hint
        if text:
            # A second placeholder line can fall below the empty editor.
            width = max(0, self.viewport().width() - 2 * int(self.document().documentMargin()) - 6)
            metrics = self.fontMetrics()
            text = metrics.elidedText(text, Qt.TextElideMode.ElideRight, width)
        self.setPlaceholderText(text)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange and hasattr(self, "owner"):
            self.fit_hint()
            self.owner.fit()

    def resizeEvent(self, event):
        visible = 0 <= self.cursorRect().center().y() < event.oldSize().height()
        super().resizeEvent(event)
        self.fit_hint()
        if visible:
            self.ensureCursorVisible()
        self.owner.fit()


def _button(name, title, callback, *, maximum=190):
    button = tool(name, title, callback) if name else QToolButton()
    if not name:
        button.setToolTip(title)
        button.setAccessibleName(title)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        if callback is not None:
            button.clicked.connect(lambda: callback())
    button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
    button.setIconSize(QSize(16, 16))
    button.setMinimumWidth(1)
    if maximum is not None:
        button.setMaximumWidth(maximum)
    button.setFixedHeight(28)
    button.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
    return button


class _ContextButton(QToolButton):
    """The arc grows as the current conversation fills its context window."""

    def __init__(self, window):
        super().__init__()
        self.used_percent = None
        self._chat = None
        self._arc = QVariantAnimation(self)
        self._arc.setDuration(180)
        self._arc.setEasingCurve(motion_curve("ease"))
        self._arc.valueChanged.connect(self.update)
        on_motion_disabled(self._finish)
        bind(self, 'accessibleName', "上下文使用情况")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.clicked.connect(lambda: window.run("context"))

    def _finish(self):
        self._arc.stop()
        self.update()

    def hideEvent(self, event):
        self._finish()
        super().hideEvent(event)

    def _percent(self):
        return self._arc.currentValue() if self._arc.state() == self._arc.State.Running else self.used_percent

    def set_usage(self, chat, percent):
        if chat == self._chat and percent == self.used_percent:
            return
        previous = self._percent()
        self._arc.stop()
        # A new conversation or missing measurement is a discontinuity.
        animate = (chat == self._chat and previous is not None and percent is not None
                   and abs(percent - previous) >= 1 and self.isVisible() and motion_enabled())
        self._chat, self.used_percent = chat, percent
        if animate:
            self._arc.setStartValue(float(previous))
            self._arc.setEndValue(float(percent))
            self._arc.start()
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            ring = QRectF(self.rect()).adjusted(7, 7, -7, -7)
            pen = QPen(QColor(color("track")), 2)
            pen.setCapStyle(Qt.PenCapStyle.FlatCap)
            if self.used_percent is None:
                # Distinguish an unknown window from a measured zero.
                pen.setColor(QColor(color("muted")))
                pen.setDashPattern([1.75, 1.0])
            painter.setPen(pen)
            painter.drawEllipse(ring)
            percent = self._percent()
            if percent:
                pen.setColor(QColor(color("error" if self.used_percent >= 100 else "fg")))
                painter.setPen(pen)
                painter.drawArc(ring, 90 * 16, -round(360 * 16 * percent / 100))


class _InlineProgress(QLabel):
    """Use the spare room beside the project without moving the office camera."""

    def __init__(self):
        super().__init__()
        self._full = ""
        self.setProperty("muted", True)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAlignment(Qt.AlignmentFlag.AlignTrailing | Qt.AlignmentFlag.AlignVCenter)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(28)
        self.setMinimumWidth(24)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def show_status(self, text):
        if text != self._full:
            self._full = text
            self.setAccessibleName(text)
            self.setToolTip(text)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not text)
        self._fit()

    def _fit(self):
        self.setText(self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, self.width()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()


class Composer(QWidget):
    drafts_changed = Signal()

    def __init__(self, w):
        super().__init__(w)
        self.w, self.s = w, w.s
        self._project_labels = ProjectLabels()
        self._key = None
        self._stored = {}
        self._options = {}
        self._restoring = False
        self._cancelling = False
        self._draft_keys = frozenset(), frozenset()
        self._draft_marker = self._inactive_keys = None
        self._draft_update = QTimer(self, singleShot=True, interval=0)
        self._draft_update.timeout.connect(self._announce_drafts)
        self._choosing_files = None
        self._resource_read = None
        self._drop_target = None
        self._popup = None
        self._presses = {}
        self._cancel_notice = None
        self._send_ready = False
        self._workflow_mode = self._lesson_mode = False
        self._follow_modes = {}
        self._suggestion = None
        self._file_marker = None
        self._lookup_issue = self._paste_issue = self._input_issue = ""
        self._await_project = False
        self._send_glyph = "send"
        self._request = 0
        self._recalling = False
        self._retry_history = None
        self._fetch = QTimer(self, singleShot=True, interval=125)
        self._fetch.timeout.connect(self._files)
        self._resize = QTimer(self, singleShot=True)
        self._resize.timeout.connect(self._fit)
        self.setAcceptDrops(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        col = QVBoxLayout(self)
        col.setContentsMargins(6, 6, 6, 6)
        col.setSpacing(6)
        self.suggestions = QListWidget()
        self.suggestions.setProperty("wrapItemTips", True)
        self.suggestions.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        bind(self.suggestions, 'accessibleName', "命令和建议")
        self.suggestions.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        bind_selection(self.suggestions)
        self.suggestions.itemClicked.connect(self._accept)
        self.suggestions.hide()
        col.addWidget(self.suggestions)
        # Keep account checks separate from delivery receipts.
        self.profile_notice = QWidget()
        profile_row = QHBoxLayout(self.profile_notice)
        profile_row.setContentsMargins(4, 0, 4, 0)
        profile_row.setSpacing(4)
        self.profile_label = QLabel()
        self.profile_label.setProperty("muted", True)
        self.profile_label.setWordWrap(True)
        self.profile_label.setMinimumWidth(1)
        profile_row.addWidget(self.profile_label, 1)
        self.profile_retry = _button("", tr("重新检查 Codex 登录状态"), lambda: self.s.refresh_profile())
        bind(self.profile_retry, 'text', "重新检查")
        self.profile_login = _button("", tr("打开设置以登录 Codex"), lambda: w.run("usage"))
        bind(self.profile_login, 'text', "打开设置")
        for button in (self.profile_retry, self.profile_login):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            profile_row.addWidget(button)
        self.profile_notice.hide()
        col.addWidget(self.profile_notice)
        self._profile_delay = QTimer(self, singleShot=True, interval=900)
        self._profile_delay.timeout.connect(lambda: self._profile_status(delayed=True))
        progress = getattr(self.s, "profileRefreshChanged", None)
        if progress is not None:
            progress.connect(self._profile_status)
        self.message = QWidget()
        status = QHBoxLayout(self.message)
        status.setContentsMargins(4, 0, 4, 0)
        status.setSpacing(3)
        self.note = QLabel()
        self._status_line = ""
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setProperty("muted", True)
        self.note.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        status.addWidget(self.note, 1)
        self.receipt_actions = QHBoxLayout()
        self.receipt_actions.setSpacing(status.spacing())
        self.receipt_actions.addStretch()
        status.addLayout(self.receipt_actions)
        self.delivery = Delivery(self)
        self.reconcile = []
        self.recovery = []
        for group, label, glyph, callback in (
                (self.reconcile, "核对", "check", self.delivery.check),
                (self.reconcile, "重试上条", "refresh", self.delivery.retry),
                (self.reconcile, "放弃核对", "x", self.delivery.discard),
                (self.recovery, "切换输入", "transfer", self.delivery.swap),
                (self.recovery, "保留当前", "check", self.delivery.keep)):
            button = _button("", tr(label), callback, maximum=None)
            bind(button, 'accessibleName', label)
            bind(button, 'toolTip', label)
            button.setIcon(icon(glyph, 16))
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
            button.setMinimumWidth(28)
            button.setText(tr(label))
            group.append(button)
            self.receipt_actions.addWidget(button)
        bind(self.reconcile[1], 'toolTip', "按原内容、原附件和原设置重试，不会发送当前输入")
        col.addWidget(self.message)

        self.box = QFrame()
        self.card = QFrame(self.box)
        self.card.setObjectName("composerBox")
        self.card.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        outer = QVBoxLayout(self.box)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.context = QHBoxLayout()
        self.context.setContentsMargins(22, 6, 22, _CONTEXT_HEIGHT - 34)
        self.context.setSpacing(10)
        outer.addLayout(self.context)
        # Center the actions against the card, excluding the device and project row.
        panel = QHBoxLayout()
        panel.setSpacing(0)
        outer.addLayout(panel)
        self.body = body = QVBoxLayout()
        panel.addLayout(body, 1)
        body.setSpacing(6)
        self.attachments = _Attachments(w)
        body.addWidget(self.attachments)
        self.input = _Prompt(self)
        self.quote_links = QuoteLinks(self)
        self._editors = DraftEditors(self)
        body.addWidget(self.quote_links)
        body.addWidget(self.input)
        self.setFocusProxy(self.input)
        self.box.installEventFilter(self)
        self.input.installEventFilter(self)
        self._stacked = None
        self.top, self.bottom = QHBoxLayout(), QHBoxLayout()
        for row in (self.top, self.bottom):
            row.setSpacing(2)
            body.addLayout(row)
        self.plus = tool("plus", tr("添加附件或使用工具"), self._more)
        self.target = _button("devices", tr("执行设备"), self._targets)
        self.target.setMinimumWidth(30)
        self.project = _button("folder", tr("切换项目"), lambda: w.run("projects"))
        self.project.setProperty("composerStatus", True)
        self.project.setIcon(icon("folder", 16))
        self.project.setMinimumWidth(28)
        self.project.setMaximumWidth(180)
        self.context.addWidget(self.target)
        self.context.addWidget(self.project)
        self.progress = _InlineProgress()
        self.context.addWidget(self.progress, 1)
        self.notice_slot = QWidget()
        self.notice_slot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.notice_slot.setFixedHeight(28)
        self.usage = _ContextButton(w)
        self.plan = _button("", tr("目标"), None, maximum=None)
        bind(self.plan, 'text', "目标")
        self.plan.setIcon(icon("plan", 16))
        self.plan.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.plan.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.plan.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        bind(self.plan, 'toolTip', "切换计划模式")
        self.plan.setAccessibleDescription(self.plan.toolTip())
        self.plan.setCheckable(True)
        # The native accessibility Toggle action changes checked state without clicking.
        self.plan.toggled.connect(self.set_plan)
        self.follow = _button("", tr("切换排队或引导 (Tab)"), self._switch, maximum=None)
        self.follow.installEventFilter(self)
        self.model = _button("", tr("选择模型"), self._models, maximum=240)
        self.model.setIcon(icon("model", 16))
        self.model.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.effort = _button("", tr("推理强度"), self._efforts, maximum=None)
        for button in (self.follow, self.model, self.plan):
            button.setMinimumWidth(28)
        self.effort.setMinimumWidth(30)
        for button in (self.plus, self.usage):
            button.setFixedSize(28, 28)
        for button in (self.target, self.follow, self.model, self.plan):
            button.setProperty("composerTool", True)
        self.effort.setProperty("composerStatus", True)
        self._option_buttons = (self.plus, self.target, self.plan, self.model, self.effort)
        self._receipt_buttons = (*self.reconcile, *self.recovery)
        for button in self._option_buttons + self._receipt_buttons:
            button.installEventFilter(self)
        self.stop_button = tool("stop", tr("停止任务"), self.stop)
        self.stop_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.send_button = tool("send", tr("发送"), self.send)
        self.send_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.send_actions = QHBoxLayout()
        self._align_actions()
        self.send_actions.setSpacing(4)
        for btn, name in ((self.stop_button, "stop"), (self.send_button, "send")):
            btn.setObjectName(name)
            btn.setFixedSize(28, 28)
            btn.setIconSize(QSize(18, 18))
            btn.setIcon(icon(name, 18, "bg"))
            btn.installEventFilter(self)
            self.send_actions.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self._layout_tools()
        panel.addLayout(self.send_actions)
        col.addWidget(self.box)
        self.input.textChanged.connect(self._changed)
        self.input.cursorPositionChanged.connect(self.suggest)
        self.attachments.changed.connect(self._changed)
        self.attachments.rejected.connect(self.input._reject_paste)
        self.refresh()

    def paintEvent(self, event):
        super().paintEvent(event)
        # Draw the shadow behind the frame without compositing the live text editor.
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            rect = QRectF(self.box.geometry())
            # Suggestions, account notices and delivery receipts normally
            # draw on the chat background. Give just those rows a surface.
            if self.w._office:
                painter.setBrush(QColor(color("bg")))
                for row in (self.suggestions, self.profile_notice, self.message):
                    if row.isVisible():
                        painter.drawRoundedRect(QRectF(row.geometry()).adjusted(-3, -2, 3, 2), 9, 9)
            painter.setBrush(QColor(color("soft")))
            painter.drawRoundedRect(QRectF(rect.x() + 14, rect.y(), rect.width() - 28,
                                           _CONTEXT_HEIGHT + 22), 16, 16)
            rect.setTop(rect.top() + _CONTEXT_HEIGHT)
            rect.translate(0, 1)
            for spread, opacity in ((6, 1), (5, 1), (4, 1), (3, 2), (2, 2), (1, 3)):
                painter.setBrush(QColor(0, 0, 0, opacity))
                painter.drawRoundedRect(rect.adjusted(-spread, -spread, spread, spread),
                                        22 + spread, 22 + spread)

    def _align_actions(self):
        rtl = self.isRightToLeft()
        self.body.setContentsMargins(6 if rtl else 10, 11, 10 if rtl else 6, 9)
        self.send_actions.setContentsMargins(9 if rtl else 0, 0, 0 if rtl else 9, 0)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.LayoutDirectionChange and hasattr(self, "send_actions"):
            self._align_actions()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_tools()
        self._layout_receipts()

    def _row_width(self, row):
        margins = row.contentsMargins() + self.layout().contentsMargins()
        return self.width() - margins.left() - margins.right()

    def _project_text(self, room):
        project = self.s.project()
        standalone = project.get("unscoped") is True
        name = tr("不在项目中工作") if standalone else project_name(project, self.s) or tr("项目")
        if bool(self.project.property("unscoped")) != standalone:
            self.project.setProperty("unscoped", standalone)
            self.project.setIcon(icon("chat" if standalone else "folder", 16))
        self._project_labels.update(self.s.data.get("projects", ()))
        metrics = self.project.fontMetrics()
        width = min(self.project.maximumWidth(), room) - 38
        compact = width < min(metrics.horizontalAdvance(name), metrics.horizontalAdvance(tr("项目…")))
        style = Qt.ToolButtonStyle
        self.project.setToolButtonStyle(style.ToolButtonIconOnly if compact else style.ToolButtonTextBesideIcon)
        label = name if compact else project_text(name, self._project_labels, metrics, width)
        self.project.setText(label.replace("&", "&&"))
        self.project.setToolTip(name)
        self.project.setAccessibleDescription(name)

    def _layout_receipts(self):
        # Keep all actions on one line. Move the complete status above them
        # only when the current font and the visible buttons require it.
        row = self.message.layout()
        width = self._row_width(row)
        # Preserve both the operation and its keyboard hint on narrow layouts.
        # The accessible name and tooltip retain the complete explanation.
        self.note.setText(self.note.fontMetrics().elidedText(
            self._status_line, Qt.TextElideMode.ElideMiddle, max(0, width - 2)))
        actions = self.reconcile if self.delivery.uncertain else self.recovery if self.delivery.recovering else ()
        if actions:
            # Reserve short captions first. Keep full labels for keyboard and screen reader users.
            if actions is self.reconcile:
                discard = "放弃" if tr("放弃核对") == tr("核对") else "放弃核对"
                bind(actions[-1], 'accessibleName', discard)
                bind(actions[-1], 'toolTip', discard)
            room = width - (len(actions) - 1) * self.receipt_actions.spacing()
            ordered = sorted(actions, key=lambda b: b.fontMetrics().horizontalAdvance(b.accessibleName()))
            seen = set()
            for index, button in enumerate(ordered):
                button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
                metrics = button.fontMetrics()
                padding = button.sizeHint().width() - metrics.horizontalAdvance(button.text()) + 2
                share = room // (len(actions) - index)
                label = metrics.elidedText(button.accessibleName(), Qt.ElideMiddle, max(0, share - padding))
                button.setText(label)
                if not label or label == "…" or label in seen or button.sizeHint().width() > share:
                    button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
                    button.setText(button.accessibleName())
                seen.add(button.text())
                room -= max(button.minimumWidth(), button.sizeHint().width())
        needed = self.note.sizeHint().width() + row.spacing() + self.receipt_actions.sizeHint().width()
        stack = actions and needed > width
        row.setDirection(QHBoxLayout.Direction.TopToBottom if stack else QHBoxLayout.Direction.LeftToRight)

    def _layout_tools(self):
        style = Qt.ToolButtonStyle
        self.target.setText(_TARGETS.get(self._options.get("target"), tr("自动")))
        context_room = self._row_width(self.context) - 2 * self.context.spacing() - self.progress.minimumWidth()
        self.target.setToolButtonStyle(style.ToolButtonTextBesideIcon)
        if self.target.sizeHint().width() > min(self.target.maximumWidth(), context_room - self.project.minimumWidth()):
            self.target.setToolButtonStyle(style.ToolButtonIconOnly)
        self._project_text(context_room - max(self.target.minimumWidth(), self.target.sizeHint().width()))

        fallback = tr("默认模型") if self.s.profile.get("models") else tr("模型")
        title = self._current_model().get("label") or self._options.get("model") or fallback
        room = self._row_width(self.body) - self.send_actions.sizeHint().width()
        spacing = self.bottom.spacing()
        metrics = self.model.fontMetrics()
        # Use the adjacent text control to include the native style's padding.
        self.follow.setToolButtonStyle(style.ToolButtonTextOnly)
        padding = self.follow.sizeHint().width() - metrics.horizontalAdvance(self.follow.text()) + 2
        desired = min(self.model.maximumWidth() - padding, metrics.horizontalAdvance(title))
        readable = min(desired, metrics.horizontalAdvance(tr("模型名称…")), metrics.height() * 5)
        self.plan.setToolButtonStyle(style.ToolButtonTextOnly)
        self.effort.setToolButtonStyle(style.ToolButtonTextBesideIcon if self._options.get("fast")
                                       else style.ToolButtonTextOnly)

        def width(button):
            return max(button.minimumWidth(), button.sizeHint().width())

        # If the model would be unreadable, move queue and context together
        # to the attachment row before falling back to icons.
        leading = (self.follow, self.usage)
        prefix = self.plus.width() + 2 * spacing + sum(width(b) + spacing for b in leading if not b.isHidden())
        available = room - width(self.effort) - width(self.plan) - 2 * spacing - padding
        stacked = available - prefix < readable
        if stacked:
            if prefix > room:
                self.follow.setToolButtonStyle(style.ToolButtonIconOnly)
            for button in (self.plan, self.effort):
                if available < readable:
                    before = width(button)
                    button.setToolButtonStyle(style.ToolButtonIconOnly)
                    available += before - width(button)
        else:
            available -= prefix
        if stacked != self._stacked:
            self._stacked = stacked
            for row in (self.top, self.bottom):
                while row.count():
                    row.takeAt(0)
            row = self.top if stacked else self.bottom
            row.addWidget(self.plus)
            row.addWidget(self.notice_slot, 1)
            for button in leading:
                row.addWidget(button)
            if stacked:
                self.bottom.addStretch()
            for button in (self.model, self.effort, self.plan):
                self.bottom.addWidget(button)
            self._position_card()
            # Reserve the new row height before the next paint on narrow windows.
            self.updateGeometry()

        available = min(available, self.model.maximumWidth() - padding)
        self.model.setToolTip(self._model_notice() or title)
        self.model.setAccessibleDescription(title)
        label = metrics.elidedText(title, Qt.TextElideMode.ElideRight, max(0, available))
        compact = not label or label == "…"
        self.model.setToolButtonStyle(style.ToolButtonIconOnly if compact else style.ToolButtonTextOnly)
        self.model.setText((title if compact else label).replace("&", "&&"))

    def _position_card(self):
        self.card.setGeometry(self.box.rect().adjusted(0, _CONTEXT_HEIGHT, 0, 0))
        self.update()

    def _model_notice(self):
        profile = self.s.profile
        account = profile.get("account")
        signed_in = isinstance(account, dict) and account.get("loggedIn") is True
        missing = profile.get("modelsUnavailable") or (signed_in and not profile.get("models"))
        if getattr(self.s, "profile_unavailable", False) or not missing:
            return ""
        selected = self._options.get("model")
        return tr("正在重试获取模型列表，将使用") + (tr("已选模型 {}", selected) if selected else tr("服务器默认模型"))

    def text(self):
        return self.input.document().toRawText().replace("\u2029", "\n").replace("\u2028", "\n")

    def focus_input(self):
        self.input.setFocus()

    def set_text(self, text):
        if self._archived():
            return False
        if self.input.composing:
            self.w.notify(tr("请先完成输入法选字"))
            return False
        if len(text) > _MAX or "\x00" in text:
            self.w.notify(tr("内容过长或包含无效字符"))
            return False
        self.quote_links.clear()
        self.input.setPlainText(text)
        self.input.moveCursor(QTextCursor.MoveOperation.End)
        self.dismiss()
        return True

    def append_text(self, text, *, reuse_breaks=False):
        if self._archived():
            self.w.notify(tr("请先恢复已归档的对话"))
            return False
        if self.input.isReadOnly():
            self.w.notify(tr("请等待对话载入后再引用"))
            return False
        if self.input.composing:
            self.w.notify(tr("请先完成输入法选字，再引用"))
            return False
        cursor = self.input.textCursor()
        cursor.setPosition(cursor.selectionEnd())
        draft = self.text()
        prefix = "" if cursor.atStart() else "\n\n"
        if reuse_breaks and cursor.atEnd():
            prefix = _paragraph_break(draft)
        insertion = prefix + text + ("" if cursor.atEnd() else "\n\n")
        if len(draft) + len(insertion) > _MAX or "\x00" in insertion:
            self.w.notify(tr("内容过长或包含无效字符"))
            return False
        cursor.beginEditBlock()
        cursor.insertText(insertion)
        cursor.endEditBlock()
        self.input.setTextCursor(cursor)
        self.input.split_typing()
        self.dismiss()
        return True

    def insert_quote(self, label, text, origin):
        return self._insert_reference(label, text, origin, code=False)

    def insert_code(self, editor):
        if getattr(editor, "w", None) is not self.w:
            self.w.notify(tr("请重新选择要引用的代码"))
            return False
        try:
            origin = CodeOrigin.capture(editor)
            text = origin.formatted()
        except ValueError as error:
            self.w.notify(str(error))
            return False
        if not origin.matches(self.w):
            self.w.notify(tr("请重新选择要引用的代码"))
            return False
        return self._insert_reference(origin.label(), text, origin, code=True)

    def _insert_reference(self, label, text, origin, *, code):
        s = self.s
        if self._archived():
            self.w.notify(tr("请先恢复已归档的对话"))
            return False
        if self.input.composing:
            self.w.notify(tr("请先完成输入法选字，再引用"))
            return False
        if (not s.online or getattr(s, "authorization_lost", False)
                or getattr(self.w, "_locked", False) or getattr(self.w, "_closed", False)):
            self.w.notify(tr("请在连接恢复并解锁后再引用"))
            return False
        if (s.loading or self._restoring or self.input.isReadOnly()
                or getattr(s, "switching_editor", False) or getattr(s, "missing_project", False)):
            self.w.notify(tr("请等待对话载入后再引用"))
            return False
        # A project file can start a new conversation before it has an ID.
        if (not s.pid or (not code and not s.cid) or self._key != (s.pid, s.cid)
                or (origin.project, origin.chat, origin.navigation) != (s.pid, s.cid, s.navigation)):
            self.w.notify(tr("对话已切换，请重新选择引用内容"))
            return False
        if not text.strip():
            self.w.notify(tr("请选择要引用的文字"))
            return False

        # Preserve the selection and reuse up to two line breaks on each side.
        # Qt positions count UTF-16 units, while the draft limit counts characters.
        cursor = self.input.textCursor()
        start = cursor.selectionEnd()
        cursor.setPosition(0)
        cursor.setPosition(start, _KEEP)
        index = len(cursor.selectedText())
        cursor.setPosition(start)
        draft = self.text()
        before, after = draft[max(0, index - 2):index], draft[index:index + 2]
        prefix = _paragraph_break(before)
        reused = 2 if after == "\n\n" else int(after.startswith("\n"))
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u2029", "\n").replace("\u2028", "\n")
        if not code:
            text = label + "\n> " + text.replace("\n", "\n> ")
        insertion = prefix + text + "\n" * (2 - reused)
        issue = _text_issue(insertion, len(draft))
        if issue:
            self.w.notify(tr("无法引用，") + issue)
            return False
        cursor.beginEditBlock()
        cursor.insertText(insertion)
        cursor.endEditBlock()
        end = cursor.position()
        cursor.setPosition(end + reused)
        self.input.setTextCursor(cursor)
        self.dismiss()
        self.quote_links.register(origin, label, start, end, insertion)
        if code and self.w.center.isHidden():
            self.w.close_panel()
        self.focus_input()
        self.input.ensureCursorVisible()
        return True

    def options(self):
        return dict(self._options)

    def payload(self):
        return dict(self._options, text=self.text(), files=self.attachments.files())

    def _carry_options(self, body, accepted_chat, options):
        # A first send creates a new editor. Carry preferences changed during
        # delivery only if that editor hasn't already acquired its own state.
        key = body["project"], accepted_chat
        if (accepted_chat and not body.get("chat") and key != self._key
                and (options.get("fast") or any(body.get(k) != v for k, v in options.items()))):
            self._stored.setdefault(key, dict(text="", files=[], cursor=(0, 0), options=dict(options)))

    def detach_submission(self, item):
        # A fresh document separates subsequent edits, even identical text,
        # from this request, its attachments and its undo history.
        item.other = self._input_record()
        self._editors.remember(item.key, item.other)
        self._editors.exchange(item.key, item.slot)
        self.attachments.set_files([])
        self._show_input(dict(text="", files=[], cursor=(0, 0), options=self.options()), switching=True)

    def has_continuation(self, item):
        if self._local_changes(item.key):
            return True
        if item.key == self._key:
            doc = self.input.document()
            return bool(self._paste_issue or doc.isUndoAvailable() or doc.isRedoAvailable()
                        or self._options != item.other["options"])
        return (bool(self._stored[item.key].get("paste_issue")) or self._editors.has_history(item.key)
                or self._stored[item.key]["options"] != item.other["options"])

    def swap_submission(self, item):
        current = self._input_record()
        if not self.attachments.set_files(item.other["files"]):
            return False
        issue = self._paste_issue
        self._editors.remember(item.key, current)
        self._editors.exchange(item.key, item.slot)
        self._show_input(item.other, switching=True)
        self._paste_issue, item.paste_issue = item.paste_issue, issue
        item.other, item.flipped = current, not item.flipped
        return True

    def attach_chat(self, target):
        """Only adopt the ID after the same project and conversation have loaded."""
        local = getattr(self.w, "local_drafts", None)
        if target in self._stored or target in self.delivery._outbox or local and not local.can_attach(target):
            if self._local_changes():
                self.w.notify(tr("为保留原稿，续写留在本项目的「新对话」中"))
            return
        self.dismiss()
        self._stored[self._key] = dict(text="", files=[], cursor=(0, 0), options=self.options())
        self._key = target
        self.quote_links.attach_chat()
        self._inactive_keys = None

    def settle_stored(self, key):
        """Finish an acknowledged send without changing the open conversation."""
        item = self.delivery._outbox.get(key)
        record = self._stored.get(key)
        if not item or not record:
            return
        if item.phase == "restoring":
            item.phase = "recover"
            if self.has_continuation(item):
                return
            self._stored[key] = item.other
            self._editors.exchange(key, item.slot)
            self._editors.forget(item.slot)
        elif not item.accepted:
            return
        elif "proposalTurn" in item.body:
            # Executing a plan sent no editor text or attachments.
            if not record["text"].strip() and not record["files"]:
                record["options"]["collaboration"] = "default"
        elif not self._local_changes(key):
            self._carry_options(item.body, item.accepted, record["options"])
        del self.delivery._outbox[key]
        self._inactive_keys = None
        self._draft_update.start()

    def _local_changes(self, key=None):
        if key is None or key == self._key:
            return bool(self.text() or self.attachments.files())
        saved = self._stored.get(key)
        return bool(saved and (saved["text"] or saved["files"]))

    def can_archive(self, pid, cid):
        key = pid, cid
        pending = self.delivery._outbox.get(key)
        return not (self._local_changes(key) or (pending and not pending.accepted)
                    or key == self._choosing_files
                    or (key == self._key and (self.input.composing or self._resource_read)))

    def _has_input(self):
        return self._key and self._key[0] and (
            not self.input.document().isEmpty() or not self.attachments.isHidden())

    def pending_draft_keys(self):
        return frozenset(key for key, item in self.delivery._outbox.items() if item.phase != "recover")

    def forget_projects(self, projects):
        self.delivery.forget_projects(projects)
        if self._key and self._key[0] in projects:
            # The following refresh must switch documents without stashing the
            # deleted input, its attachments or its undo stack.
            self._key = None
        self._stored = {k: v for k, v in self._stored.items() if k[0] not in projects}
        self._inactive_keys = None
        self._draft_update.start()

    def local_draft_keys(self):
        if self._inactive_keys is None:
            self._inactive_keys = frozenset(key for key in self._stored if self._local_changes(key))
        keys = self._inactive_keys
        keys = keys.union(key for key, item in self.delivery._outbox.items() if item.phase == "recover")
        if self._has_input():
            keys = keys | {self._key}
        return keys - self.pending_draft_keys()

    def _announce_drafts(self):
        keys = self.local_draft_keys(), self.pending_draft_keys()
        if keys != self._draft_keys:
            self._draft_keys = keys
            self.drafts_changed.emit()

    def has_draft(self):
        return (bool(self._draft_blocker()) or self._local_changes()
                or any(self._local_changes(key) for key in self._stored))

    def _draft_blocker(self):
        if self.input.composing or self._choosing_files is not None or self._restoring:
            return tr("请先完成输入或附件选择")
        if any(item.phase == "recover" for item in self.delivery._outbox.values()):
            return tr("请先回到发送消息的对话，在原消息和续写中选择要保留的输入")
        if self.delivery._outbox:
            return tr("请先返回发送消息的对话，核对发送结果")
        if self._input_issue:
            return tr("当前输入") + self._input_issue
        for (pid, cid), record in self._stored.items():
            issue = _text_issue(record["text"])
            if issue:
                project = next((p["name"] for p in self.s.data["projects"] if p["id"] == pid), tr("原项目"))
                title = next((c["title"] for c in self.s.data["chats"] if c["id"] == cid), tr("新对话"))
                return tr("「{} · {}」的输入{}", project, title, issue)
        return ""

    def _input_record(self):
        cursor = self.input.textCursor()
        return dict(text=self.text(), files=self.attachments.files(),
                    cursor=(cursor.anchor(), cursor.position()), options=self._options)

    def draft_records(self):
        """Collect the inputs that have not been sent."""
        blocker = self._draft_blocker()
        if blocker:
            raise ValueError(blocker)
        records = {key: record for key, record in self._stored.items() if self._local_changes(key)}
        if self._local_changes():
            if not self._key or not self._key[0]:
                raise ValueError(tr("无法确认输入所属项目"))
            records[self._key] = self._input_record()
        # A new app session only requests priority after an explicit opt-in.
        records = deepcopy(records)
        for record in records.values():
            record["options"].pop("fast", None)
            record.pop("paste_issue", None)
        return records

    def restorable_drafts(self, records):
        """Only restore to an empty editor in its original project and chat."""
        # A bound project's new editor accepts typing even during reconnect.
        opening = self.s.loading and not self.s.cid and getattr(self.s, "drafting_new", False)
        if (self.input.composing or self._choosing_files is not None or self._restoring
                or ((self.s.loading or not self.s.online) and not opening)
                or getattr(self.s, "switching_editor", False)
                or getattr(self.s, "authorization_lost", False)
                or self._key != (self.s.pid, self.s.cid)):
            return {}
        projects = {p["id"] for p in self.s.data["projects"]}
        chats = {(c["project"], c["id"]) for c in self.s.data["chats"] if not c["archived"]}
        available = {}
        for key, record in records.items():
            pid, cid = key
            if self.s.loading and key != self._key:
                continue
            if pid not in projects or (cid and key not in chats) or key in self.delivery._outbox:
                continue
            if not self._local_changes(key):
                available[key] = record
        return available

    def restore_drafts(self, records, *, claim=None):
        """Restore validated inputs in place, without navigating or sending."""
        if not records or self.restorable_drafts(records).keys() != records.keys():
            raise ValueError(self._draft_blocker() or tr("对话或输入已变化，请重新核对"))
        pending = deepcopy({key: {k: row[k] for k in ("text", "files", "cursor", "options")}
                            for key, row in records.items()})
        current = pending.pop(self._key, None)
        if current and not self.attachments.set_files(current["files"]):
            raise ValueError(tr("未能恢复附件"))
        try:
            if claim:
                claim()
        except Exception:
            if current:
                self.attachments.set_files([])
            raise
        for key in records:
            self._editors.forget(key)
        self._stored.update(pending)
        self._inactive_keys = None
        self._draft_update.start()
        if current:
            self._close_menu(stale=True)
            self._show_input(current)
            self._buttons()

    def _switch_input(self, key):
        if self._key and self._key[0]:
            record = self._input_record()
            # Keep a failed paste or upload attached to the current draft until an edit or Esc.
            if self._paste_issue:
                record["paste_issue"] = self._paste_issue
            self._stored[self._key] = record
            self._editors.remember(self._key, record)
            self.settle_stored(self._key)
        self._key = key
        saved = self._stored.pop(key, None)
        self._inactive_keys = None
        self.attachments.set_files(saved["files"] if saved else [])
        self._show_input(saved, switching=True)

    def _show_input(self, saved, *, switching=False):
        self.input.dismiss_edit_menu()
        # Suppress text and cursor callbacks, including implicit @ file lookups.
        self._restoring = True
        self._paste_issue = saved.get("paste_issue", "") if saved else ""
        self.dismiss()
        chat, turns = self.s.chat(), self.s.data.get("turns", [])
        last = turns[-1] if turns and chat else {}
        self._options = saved["options"] if saved else dict(
            target=last.get("target") or chat.get("target") or "auto",
            model=last.get("model") or chat.get("model") or "",
            effort=last.get("effort") or chat.get("effort") or "",
            collaboration=last.get("collaboration") or "default")
        self.input.composing = False
        self.input._clear_preview()
        self.quote_links.clear()
        if switching:
            view = self._editors.load(self._key, saved)
        else:
            self.input.setPlainText(saved["text"] if saved else "")
        if saved:
            cursor = self.input.textCursor()
            cursor.setPosition(saved["cursor"][0])
            cursor.setPosition(saved["cursor"][1], _KEEP)
            self.input.setTextCursor(cursor)
        if switching and view:
            self.input.split_typing()
            self._fit()
            self.box.layout().activate()
            self._editors.reveal(view)
        self._restoring = False
        self.fit()

    def cancel_preedit(self):
        """End composition before replacing, closing or making the draft read-only."""
        if not self.input.composing:
            return True
        if self._cancelling:
            return False
        restoring, key = self._restoring, self._key
        self._restoring = self._cancelling = True
        self._committed = False
        try:
            if self.input.hasFocus():
                QApplication.inputMethod().reset()
            if self.input.composing and self._key == key:
                self.input.inputMethodEvent(QInputMethodEvent())
        finally:
            self._restoring, self._cancelling = restoring, False
        if not restoring and self._key == key == (self.s.pid, self.s.cid):
            self.quote_links.refresh()
        self.fit()
        return not self._committed and self._key == key and not self.input.composing

    def refresh(self):
        self.input.dismiss_edit_menu(stale_only=True)
        # Queued work can start a new turn without a visible idle state.
        if self._follow_modes:
            running = {self._follow_key(chat) for chat in self.s.data["chats"]}
            self._follow_modes = {k: v for k, v in self._follow_modes.items() if k in running}
        key = self.s.pid, self.s.cid
        archived = self._archived()
        rebound = self._editors.rebound()
        opening = not rebound and self.delivery.opening(key)
        waiting = (self.s.loading and not getattr(self.s, "drafting_new", False)
                   or getattr(self.s, "switching_editor", False))
        read_only = not self.s.pid or (waiting and not opening) or archived
        if self.input.composing and (rebound or key != self._key or read_only):
            self.cancel_preedit()
        if rebound:
            self.delivery.rebind()
            self._stored.clear()
            self._key = None
        if key != self._key or self.s.loading or archived or not self.s.online:
            self._close_menu(stale=True)
        if key != self._key:
            self._switch_input(key)
        self._editors.prune()
        self.input.setReadOnly(read_only)
        self.attachments.set_read_only(self.input.isReadOnly())
        if self.input.isReadOnly():
            self.input.composing = False
            self.input._clear_preview()
            self.dismiss()
        elif self._suggestion and self._suggestion[0] == "@":
            # Invalidate even an already displayed result if the project
            # disappears. Restart the same lookup when it becomes available.
            if self._await_project != (self.s.loading or getattr(self.s, "missing_project", False)):
                self.suggest(retry=True)
        models = self.s.profile.get("models", [])
        # An empty model on a draft delegates to the server. A late profile
        # response must not change that choice or invalidate a recovery check.
        if (not archived and models and not self.s.profile.get("modelsUnavailable")
                and not self._options["model"] and not self._options["effort"]
                and not self.delivery.busy and not self.delivery.uncertain
                and not self.input.composing and self.input.document().isEmpty()
                and not self.attachments.files()):
            default = next((m for m in models if m.get("default")), models[0])
            self._options.update(model=default["id"], effort=default.get("defaultEffort", ""))
        self.delivery.refresh()
        self._buttons()

    def _changed(self):
        if self._cancelling and not self.input._ime_formatting:
            self._committed = True
            self._draft_update.start()
        if self._restoring or self.input._ime_formatting:
            return
        self._paste_issue = ""
        self.fit()
        self._buttons()
        self.suggest()

    def fit(self):
        self._resize.start(0)

    def _fit(self):
        doc = QPlainTextEdit.document(self.input)
        lines = doc.lineCount()
        height = self.input.fontMetrics().lineSpacing() * min(8, lines) + 10
        if lines <= 8:
            # Fallback fonts and preedit text can raise the actual line height.
            # The last block already includes the bottom document margin.
            layout = doc.documentLayout()
            content = sum(layout.blockBoundingRect(doc.findBlockByNumber(i)).height()
                          for i in range(doc.blockCount()))
            height = max(height, round(content + doc.documentMargin() + 2))
        # Long drafts can scroll when the queue leaves less room than eight lines.
        self.input.setMaximumHeight(max(self.input.minimumHeight(), min(180, height)))

    def _running(self):
        return self.s.chat().get("status") == "running"

    def _archived(self):
        return bool(self.s.chat().get("archived"))

    @staticmethod
    def _follow_key(chat):
        if chat.get("status") != "running":
            return None
        key = chat.get("project"), chat.get("id"), chat.get("latestTurn")
        return key if all(isinstance(value, str) and value.strip() for value in key) else None

    def _mode(self):
        chat = self.s.chat()
        if chat.get("status") != "running":
            return "send"
        if self.s.data.get("question"):
            return "queue"
        return self._follow_modes.get(self._follow_key(chat)) or QSettings().value("follow", "queue")

    def _press_target(self, button):
        chat = self.s.chat()
        if button in self._receipt_buttons:
            # The same controls can represent a different request by release.
            item = self.delivery._current()
            return (item.slot if item else None, item.phase if item else None,
                    self.delivery._draft_state(), button.isEnabled())
        if button in self._option_buttons:
            # A held click can outlive the draft, even when the next chat uses
            # identical choices and puts the button in exactly the same place.
            return (self.s.api, getattr(self.s, "connection_epoch", 0), getattr(self.s, "navigation", 0),
                    self.s.pid, self.s.cid, self.s.loading, self.input.document(), self.options(),
                    button.isEnabled())
        if button is self.follow:
            return self._follow_key(chat), self._mode(), button.isEnabled()
        if button is self.stop_button:
            # An acknowledgement can clear the editor during the press. Only
            # the live turn and its connection determine what will be stopped.
            return (self.s.api, getattr(self.s, "_binding", None), getattr(self.s, "connection_epoch", 0),
                    getattr(self.s, "navigation", 0), self.s.pid, self.s.cid, self._follow_key(chat),
                    button.isEnabled())
        action = self._mode()
        selection = None
        if self._picking():
            selection = (self._request, self.suggestions.isHidden(), selected_row(self.suggestions))
        return (self.s.api, getattr(self.s, "connection_epoch", 0), getattr(self.s, "navigation", 0),
                self.s.pid, self.s.cid, chat.get("latestTurn"), chat.get("status"), action,
                self.input.document(), button.isEnabled(), self.payload(), selection)

    def _check_press(self, only=None):
        for button, (from_mouse, original) in tuple(self._presses.items()):
            if only is not None and button is not only:
                continue
            if original is None or original == self._press_target(button):
                continue
            # Keep the cancellation latched even if the original view reappears.
            self._presses[button] = (from_mouse, None)
            button.setDown(False)
            if button not in (self.send_button, self.stop_button):
                continue
            action = tr("停止") if button is self.stop_button else tr("发送")
            if getattr(self.w, "can_show_feedback", True):
                token = self.w.notify(tr("任务或输入已变化，已取消本次{}。请确认后重试。", action))
                if token is not None:
                    self._cancel_notice = button, token

    def _retried(self, button):
        if self._cancel_notice and self._cancel_notice[0] is button:
            _, token = self._cancel_notice
            self._cancel_notice = None
            self.w.dismiss_notice(token)

    def eventFilter(self, button, event):
        kind = event.type()
        if button is self.box:
            if kind == QEvent.Type.Resize:
                self._position_card()
            # Ignored child events can bubble up, including disabled buttons.
            # Never replay a click into the document or move the existing selection.
            if (kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton
                    and not event.modifiers() and not self.input.isReadOnly()
                    and self.box.childAt(event.position().toPoint()) is None):
                self.input.setFocus(Qt.FocusReason.MouseFocusReason)
                return True
            return False
        if button is self.input:
            if kind in (QEvent.Type.FocusIn, QEvent.Type.FocusOut) and isValid(self.box):
                self.box.setProperty("editing", kind == QEvent.Type.FocusIn)
                self.card.setProperty("editing", kind == QEvent.Type.FocusIn)
                self.card.style().unpolish(self.card)
                self.card.style().polish(self.card)
                self.card.update()
            return False
        mouse = (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick)
        keys = (QEvent.Type.KeyPress, QEvent.Type.KeyRelease)
        if kind in (QEvent.Type.FocusOut, QEvent.Type.WindowDeactivate) and button in self._presses:
            # Disabling a held button can move focus before the usual target check.
            # Keep any outstanding warning and never re-arm the original gesture.
            if kind == QEvent.Type.FocusOut and button in (self.send_button, self.stop_button):
                self._check_press(button)
            self._presses.pop(button, None)
            button.setDown(False)
        if kind == QEvent.Type.MouseMove and event.buttons() & Qt.MouseButton.LeftButton:
            # Qt can re-arm a released button when the old pointer moves back over it.
            held_mouse, target = self._presses.get(button, (False, None))
            return not held_mouse or target is None
        if kind in mouse and event.button() == Qt.MouseButton.LeftButton:
            if kind == QEvent.Type.MouseButtonDblClick:
                button.setDown(False)
                return True
        elif kind not in keys or event.key() != Qt.Key.Key_Space or event.isAutoRepeat():
            return False
        from_mouse = kind in mouse
        if kind in (mouse[0], keys[0]):
            self._presses[button] = (from_mouse, self._press_target(button))
        elif button in self._presses:
            # A release from an older gesture must not finish the newer one.
            if self._presses[button][0] != from_mouse:
                return True
            self._check_press()
            if self._presses.pop(button)[1] is None:
                button.setDown(False)
                return True
        return False

    def _buttons(self):
        c, p = self.s.chat(), self.s.project()
        archived = self._archived()
        busy = self._running()
        compact = c.get("compact") or {}
        blocked = c.get("saving") or c.get("stopping") or compact.get("state") == "running"
        locked = bool(archived or self.s.loading or not self.s.online or not p)
        text = self.text()
        self._workflow_mode = bool(_WORKFLOW.match(text))
        self._lesson_mode = bool(_LESSON.match(text) or self._offer_lesson(text))
        self._input_issue = _text_issue(text) or _address_issue(self, text)
        filled = not self._input_issue and not self.input.composing and bool(text.strip() or self.attachments.files())
        uncertain = self.delivery.uncertain
        turns = self.s.data.get("turns") or []
        latest = turns[-1] if turns else {}
        current = (self._follow_key(c) is not None and c.get("latestTurn") == latest.get("id")
                   and latest.get("state") == "running")
        self.stop_button.setVisible(busy)
        self.stop_button.setEnabled(not locked and not blocked and current)
        label = (tr("正在停止") if c.get("stopping") else
                 tr("等待当前任务状态") if busy and not current else tr("停止任务"))
        self.stop_button.setToolTip(label)
        self.stop_button.setAccessibleName(label)
        self._send_ready = bool(filled and not (blocked or locked or self.delivery.busy or uncertain))
        mode = self._mode()
        question = self.s.data.get("question")
        queued_hint = tr("另发消息会排队…") if question else ""
        can_switch = not archived and not question and self._follow_key(c) is not None
        switch = tr("切换排队或引导 (Tab)")
        self.follow.setText(tr("引导") if mode == "steer" else tr("排队"))
        self.follow.setIcon(icon("transfer" if mode == "steer" else "queue", 16))
        self.follow.setAccessibleName(switch if can_switch else self.follow.text())
        self.follow.setAccessibleDescription(queued_hint or self.follow.text())
        self.follow.setToolTip(self.follow.text() + " · " + switch if can_switch
                               else queued_hint or self.follow.text())
        self.follow.setVisible(busy)
        self.follow.setEnabled(can_switch)
        self.plus.setEnabled(not archived and not self.s.switching_editor)
        self.target.setEnabled(not archived)
        self.plan.setEnabled(not archived and not busy and not blocked and not self.s.switching_editor)
        plan = self._options["collaboration"] == "plan"
        # Restoring another draft only reflects its saved choice.
        with QSignalBlocker(self.plan):
            self.plan.setChecked(plan)
        self.input.fit_hint("" if self.input.composing else tr("恢复对话后可继续输入") if archived else
                            queued_hint if question else
                            tr("补充任务要求…") if busy else tr("一起制定计划…") if plan else
                            tr(_PROMPT) if self.s.cid else tr("随心输入"))
        target = self._options["target"]
        self.target.setIcon(icon({"windows": "desktop", "mac": "laptop", "server": "server"}.get(target, "devices"), 16))
        label = _TARGETS.get(target, tr("自动"))
        self.target.setToolTip(tr("执行设备 · ") + label)
        self.target.setAccessibleDescription(label)
        available = not archived and not self.s.profile.get("modelsUnavailable")
        self.model.setEnabled(available and bool(self.s.profile.get("models")))
        choices = self._reasoning_choices()
        if isinstance(self._popup, ReasoningMenu) and self._popup.choices != choices:
            self._close_menu(stale=True)
        _, levels, _, supported = choices
        fast = self._options.get("fast") is True
        label = EFFORTS.get(self._options["effort"], tr("默认"))
        self.effort.setText(label)
        self.effort.setIcon(icon("lightning", 16, "fg" if supported else "error") if fast else icon("effort", 16))
        detail = tr("加速已开启") if supported else tr("加速不可用，请关闭加速或切换模型")
        self.effort.setToolTip(tr("推理强度 · {} · {}", label, (detail if fast else tr('加速'))))
        self.effort.setAccessibleDescription(self.effort.toolTip())
        self.effort.setEnabled(not archived and bool(levels or supported or fast))
        self._layout_tools()
        self._status()
        self._refresh_usage()
        if not self._restoring:
            self.quote_links.refresh()
        marker = (self._key, bool(self._has_input()), self.pending_draft_keys())
        if marker != self._draft_marker or self._inactive_keys is None:
            self._draft_marker = marker
            self._draft_update.start()

    def _refresh_usage(self):
        percent, label, counts = context_usage(self.s.chat(), self.s.data.get("turns"))
        self.usage.set_usage(self._key, percent)
        detail = label + "\n" + counts if counts else label
        self.usage.setToolTip(detail)
        self.usage.setAccessibleDescription(detail)

    def _signed_out(self):
        account = self.s.profile.get("account")
        return (self.s.online and not getattr(self.s, "profile_unavailable", False)
                and isinstance(account, dict) and account.get("loggedIn") is False)

    def _profile_status(self, delayed=False):
        # A quick first response and routine background refreshes stay quiet.
        waiting = getattr(self.s, "profile_refreshing", False)
        unknown = getattr(self.s, "profile_unavailable", False)
        signed_out = self._signed_out()
        first = waiting and not unknown and not self.s.profile
        if not self.s.online or not (first or unknown or signed_out):
            self._profile_delay.stop()
            self.profile_notice.hide()
            return
        if first and not delayed and self.profile_notice.isHidden():
            if not self._profile_delay.isActive():
                self._profile_delay.start()
            return
        self._profile_delay.stop()
        if first or (unknown and waiting):
            text = tr("正在检查 Codex 登录状态…")
        elif unknown:
            text = tr("暂时无法确认 Codex 登录状态，将自动重试")
        else:
            text = tr("请在设置中登录 Codex")
        self.profile_label.setText(text)
        self.profile_retry.setVisible(unknown)
        self.profile_retry.setEnabled(not waiting)
        self.profile_login.setVisible(signed_out)
        self.profile_notice.show()

    def _status(self):
        if self._resource_read and self._resource_read[0] != self.attachment_context():
            self._clear_attachment_read().set()
        self._profile_status()
        c = self.s.chat()
        uncertain = self.delivery.uncertain
        picking = self._picking()
        workflow = self._workflow_mode and not picking
        lesson = self._lesson_mode and not picking
        account_issue = "" if picking or workflow or lesson else self.delivery.account_issue
        # A local suggestion can be accepted even on an empty draft. While
        # loading, neither a click nor Return may send the underlying draft.
        ready = self._send_ready and not account_issue and not self._resource_read
        if picking:
            ready = (not self.input.composing and not self.input.isReadOnly() and not self.s.loading
                     and not self._archived() and (not self.suggestions.isHidden() or bool(self._lookup_issue)))
        elif workflow or lesson:
            ready = self._workflow_ready()
        self.send_button.setEnabled(ready and not self._paste_issue)
        self._check_press()
        lookup = ""
        if picking and self.suggestions.isHidden():
            lookup = self._lookup_issue or (tr("正在读取提问历史") if self._recalling else tr("正在查找项目文件"))
            label = lookup
        elif picking:
            label = tr("选中当前建议")
        elif workflow:
            label = tr("在工作流编辑器中打开")
        elif lesson:
            label = tr("选择本机示范")
        elif self._input_issue == _ADDRESS_CONFLICT:
            label = self._input_issue
        elif account_issue:
            label = account_issue
        else:
            label = {"queue": tr("加入队列"), "steer": tr("立即引导")}.get(self._mode(), tr("发送"))
        glyph = ("refresh" if self._lookup_issue else "check" if picking and not lookup else
                 "branch" if workflow else "play" if lesson else "send")
        if glyph != self._send_glyph:
            self._send_glyph = glyph
            self.send_button.setIcon(icon(glyph, 18, "bg"))
        if self._retry_history is not None:
            label = tr("重试") + " · " + tr("提问历史")
        elif self._lookup_issue:
            label = tr("重新查找项目文件")
        elif getattr(self.s, "missing_project", False):
            label = tr("原项目已不可用")
        self.send_button.setToolTip(label)
        self.send_button.setAccessibleName(label)
        receipt = self.delivery.status
        note = receipt or self._paste_issue or self._input_issue
        # Only passive updates belong in the context row. Recovery actions,
        # warnings about unsent input and errors keep the full-width surface.
        passive = False
        if self._paste_issue and receipt:
            note = self._paste_issue + " · " + note
        elif receipt and not self.delivery.recovering:
            if self._has_input():
                note += tr(" · 当前输入未发送")
            else:
                passive = self.s.online and not uncertain
        if not note:
            if getattr(self.s, "missing_project", False):
                note = tr("原项目已不可用，可复制输入或切换项目")
            elif self.s.loading and getattr(self.s, "drafting_new", False):
                note = tr("正在连接项目，可继续输入")
            elif self._retry_history is not None:
                note = self._lookup_issue + " · Enter " + tr("重试") + tr(" · Esc 取消")
            elif self._lookup_issue:
                note = self._lookup_issue + tr(" · Enter 重试 · Esc 后可发原文")
            elif lookup and self._recalling:
                note = lookup + tr(" · Esc 取消")
            elif lookup:
                note = lookup + tr("，按 Esc 取消后可发送原文")
            elif workflow:
                note = tr("按 Enter 打开工作流编辑器，聊天输入和附件会保留。")
            elif lesson:
                note = tr("按 Enter 选择本机示范。输入和附件会保留。")
            elif c.get("saving"):
                note = tr("正在保存结果")
                passive = True
            elif (c.get("compact") or {}).get("state") == "running":
                note = tr("正在压缩上下文")
                passive = True
            else:
                note = self._model_notice()
        if self._resource_read:
            note = tr("正在读取附件") + tr(" · Esc 取消") + (" · " + note if note else "")
            passive = False
        stopping = c.get("stopping")
        inline = passive and not stopping
        self.progress.show_status(note if inline else "")
        if inline:
            note = ""
        visible = note
        if stopping:
            # Keep the full advisory accessible while the stop and receipt
            # controls share a single line, even in a narrow conversation.
            if uncertain:
                visible = tr("待核对")
            elif not receipt:
                if self._paste_issue or self._input_issue:
                    visible = tr("请核对输入")
                elif not c.get("saving"):
                    visible = ""
            note = tr("正在停止") + (" · " + note if note else "")
            visible = tr("正在停止") + (" · " + visible if visible else "")
        if self._paste_issue and receipt:
            # Keep the full reason in the tooltip and accessible name.
            state = tr("正在停止") if stopping else receipt
            action = (tr("拖入") if self._paste_issue.startswith(tr("未拖入，")) else
                      tr("粘贴") if self._paste_issue.startswith(tr("未粘贴，")) else tr("添加附件"))
            visible = tr("{} · {}失败，Esc 取消", state, action)
        for button in self.reconcile:
            button.setVisible(bool(uncertain))
            button.setEnabled(not self.delivery.busy and not self._archived()
                              and (button is self.reconcile[0] or not self.input.composing)
                              and not (button is self.reconcile[1] and stopping))
        for button in self.recovery:
            button.setVisible(self.delivery.recovering)
            button.setEnabled(not self.s.loading and not self.s.switching_editor and not self.input.composing)
        self._status_line = visible or ""
        self.note.setAccessibleName(note or "")
        self.note.setToolTip(note or "")
        self._layout_receipts()
        self.message.setVisible(bool(note or uncertain))

    def set_follow(self, mode, *, explicit=False):
        if self._archived():
            return
        key = self._follow_key(self.s.chat())
        if key:
            # Settings writes the default before invoking this callback.
            if not explicit and mode == QSettings().value("follow", "queue"):
                self._follow_modes.pop(key, None)
            else:
                self._follow_modes[key] = mode if mode in ("queue", "steer") else "queue"
        self._buttons()

    def _switch(self):
        if not self.s.data.get("question"):
            self.set_follow("queue" if self._mode() == "steer" else "steer", explicit=True)

    def set_plan(self, enabled=True):
        if self._archived():
            return
        self._options["collaboration"] = "plan" if enabled else "default"
        self._buttons()

    def toggle_plan(self):
        self.set_plan(self._options["collaboration"] != "plan")

    def set_mode(self, mode):
        self.set_plan(mode == "plan")

    def stop(self):
        if self.stop_button.isEnabled() and self._running() and self.w.run("stop") is True:
            self._retried(self.stop_button)

    def send(self, alternate=False):
        if self.input.composing or self.input.isReadOnly() or self._archived() or self._paste_issue:
            return False
        if not self._picking():
            text = self.text()
            if issue := _address_issue(self, text):
                self.w.notify(issue)
                return False
            command = _WORKFLOW.match(text)
            if command:
                self._open_workflow(text[command.end():])
                return False
            command = _LESSON.match(text)
            if command or self._lesson_mode or self._offer_lesson(text):
                # A slash command never falls through to the network. For an ordinary
                # request the chooser returns True only on explicit chat delivery.
                if not self._open_lesson(text, offer=not command) or command:
                    return False
                if (self.input.composing or self.text() != text or not self._send_ready
                        or self.delivery.account_issue or self._picking()):
                    return False
            if (self.delivery.busy or self.delivery.uncertain) and (text.strip() or self.attachments.files()):
                self.delivery.explain_wait()
                return False
        if self.s.loading:
            return False
        if self._picking():
            if self.suggestions.isHidden():
                if self._retry_history is not None:
                    self._recall_page(self._retry_history)
                elif self._lookup_issue:
                    self.suggest(retry=True)
                self.focus_input()
            else:
                self._accept()
            return False
        if not self.send_button.isEnabled():
            if self._send_ready and (issue := self.delivery.account_issue):
                self.w.notify(issue)
            return False
        mode = self._mode()
        if alternate and self._running() and not self.s.data.get("question"):
            mode = "queue" if mode == "steer" else "steer"
        self.dismiss()
        result = self.delivery.send(mode=mode)
        if result:
            self._retried(self.send_button)
        self._buttons()
        return result

    def pick_files(self):
        if self.input.isReadOnly() or self.s.switching_editor:
            return
        self._choosing_files = self._key
        try:
            self.attachments.choose()
        finally:
            self._choosing_files = None

    def attachment_context(self):
        """Only the committed editor for the current project can receive a remote read."""
        s, hub = self.s, self.w.resource_hub
        if (hub is None or not isValid(hub) or getattr(hub, "_closed", False)
                or not s.pid or self._key != (s.pid, s.cid) or s.loading or s.switching_editor
                or s.authorization_lost or s._closed or self.w._closed or self.w._locked
                or s.missing_project or self._archived() or self._restoring or self._cancelling
                or not self.input.isEnabled() or self.input.isReadOnly() or not self.attachments.isEnabled()):
            return None
        return hub, self.attachments.draft_context(), self.input.document()

    def begin_attachment_read(self):
        context = self.attachment_context()
        if not context or self._resource_read:
            return None
        # Shutdown drops outstanding hub callbacks. Release the send guard
        # even if the new connection reuses the same editor and document.
        stop = Event()
        self._resource_read = context, stop, self.w.resource_hub.destroyed.connect(self._status)
        self._status()
        return (context, stop) if self._resource_read else None

    def _clear_attachment_read(self):
        _, stop, connection = self._resource_read
        self._resource_read = None
        self.disconnect(connection)
        return stop

    def end_attachment_read(self, stop):
        if not self._resource_read or self._resource_read[1] is not stop:
            return False
        self._clear_attachment_read()
        self._status()
        return True

    def dragEnterEvent(self, event):
        self._drop_target = self.attachments.draft_context()
        _copy_drop(self, event)

    def dragMoveEvent(self, event):
        if self._drop_target != self.attachments.draft_context():
            event.ignore()
        else:
            _copy_drop(self, event)

    def dragLeaveEvent(self, event):
        self._drop_target = None
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        target, self._drop_target = self._drop_target, None
        if target is not None and target != self.attachments.draft_context():
            event.setDropAction(Qt.DropAction.IgnoreAction)
            event.ignore()
            return
        _copy_drop(self, event, True)

    def _current_model(self):
        return next((m for m in self.s.profile.get("models", []) if m["id"] == self._options.get("model")), {})

    def _close_menu(self, *, stale=False):
        menu, self._popup = self._popup, None
        if menu is not None:
            interrupted = stale and QApplication.activePopupWidget() is menu
            menu.close()
            # Return may already be intended for the displaced menu. Keep
            # focus off the replacement draft until the user selects it.
            if interrupted and not QApplication.activePopupWidget():
                self.box.setFocus(Qt.FocusReason.OtherFocusReason)

    def _menu_guard(self, anchor):
        origin = self.attachments.draft_context()
        document = self.input.document()

        def available():
            return (self.isEnabled() and not getattr(self.s, "authorization_lost", False)
                    and not self.s.loading and not self.input.composing and not self._archived()
                    and self._key == (self.s.pid, self.s.cid)
                    and origin == self.attachments.draft_context() and document is self.input.document())

        if not anchor.isEnabled() or not available():
            return
        self._close_menu()
        return available

    def _show_menu(self, anchor, menu):
        self._popup = menu

        def released():
            if self._popup is menu:
                self._popup = None

        menu.aboutToHide.connect(menu.deleteLater)
        menu.destroyed.connect(released)
        size = menu.sizeHint()
        x = anchor.width() - size.width() if anchor is self.effort else 0
        menu.popup(anchor.mapToGlobal(QPoint(x, -size.height() - 5)))

    def _menu(self, anchor, entries):
        available = self._menu_guard(anchor)
        if not entries or not available:
            return
        menu = ComposerMenu(self)
        choices = {}
        for label, glyph, fn in entries:
            action = menu.addAction(icon(glyph, 15), label) if glyph else menu.addAction(label)
            choices[action] = fn

        def selected(action):
            if self._popup is menu and available():
                self._close_menu()
                choices[action]()

        menu.triggered.connect(selected)
        self._show_menu(anchor, menu)

    def _more(self):
        standalone = self.s.project().get("unscoped") is True
        cursor = self.input.textCursor()
        revision = self.input.document().revision()
        selection = cursor.anchor(), cursor.position()
        caption = ("用所选文字创建工作流" if cursor.hasSelection() else
                   "用当前输入创建工作流" if self.text().strip() else "新建工作流")

        def workflow():
            current = self.input.textCursor()
            if (revision != self.input.document().revision()
                    or selection != (current.anchor(), current.position())):
                self.w.notify(tr("输入或选区已变化，请重新选择工作流。"))
                return
            text = (current.selectedText().replace("\u2029", "\n").replace("\u2028", "\n")
                    if current.hasSelection() else self.text())
            command = _WORKFLOW.match(text)
            self._open_workflow(text[command.end():] if command else text)

        def lesson():
            current = self.input.textCursor()
            if (revision != self.input.document().revision()
                    or selection != (current.anchor(), current.position())):
                self.w.notify(tr("输入或选区已变化，请重新选择示范。"))
                return
            if current.hasSelection():
                # Qt positions use UTF-16 units. A restored selection may cut a
                # surrogate pair or a composed character in a method name.
                for position in selection:
                    block = self.input.document().findBlock(position)
                    offset = position - block.position()
                    if 0 < offset < block.length() - 1 and not block.layout().isValidCursorPosition(offset):
                        self.w.notify(tr("选区包含不完整的字符，请重新选择"))
                        return
            text = current.selectedText() if current.hasSelection() else self.text()
            self._open_lesson(text)

        def question():
            from ..extensions.model_draft import open_question
            open_question(self, revision, selection)

        entries = [
            (tr("添加附件"), "attach", self.pick_files),
            (tr("引用文件") if standalone else tr("引用项目文件"), "files", self._mention_file),
            (tr("提问历史"), "history", self.recall),
            (tr(caption), "branch", workflow),
        ]
        if self.s.data.get("extensions") == 1:
            method = ("用所选文字调用示范" if cursor.hasSelection() else
                      "用当前输入调用示范" if self.text().strip() else "教会 Jarvis")
            entries.append((tr(method), "play", lesson))
            entries.append((tr("向其他模型提问…"), "model", question))
        self._menu(self.plus, entries)

    def _offer_lesson(self, text):
        if not 0 < len(text) <= 512 or "\n" in text or self.s.data.get("extensions") != 1:
            return False
        direct = text.strip().rstrip(".。!！").casefold()
        return bool(_LAST_LESSON.match(text)
                    or direct in ("上次教你的方法", "last lesson", tr("上次教你的方法").casefold()))

    def _open_lesson(self, text, *, offer=False):
        if not self._workflow_ready():
            return False
        if self.s.data.get("extensions") != 1:
            self.w.notify(tr("请先升级 Jarvis 服务器，再使用扩展。"))
            return False
        self.dismiss()
        command = _LESSON.match(text)
        text = (text[command.end():] if command else text).strip()
        if len(text) > 512:
            self.w.notify(tr("描述不能超过 512 个字符。"))
            return False
        from ..extensions.lesson_draft import open_lesson
        return open_lesson(self, text, allow_chat=offer and self._send_ready and not self.delivery.account_issue)

    def _workflow_ready(self):
        return (self.isEnabled() and self.w.s is self.s and self._key == (self.s.pid, self.s.cid)
                and not self.input.isReadOnly() and not self.input.composing and not self._archived()
                and not self._restoring and not self.s.loading and not self.s.switching_editor
                and not self._resource_read and not self._paste_issue)

    def _open_workflow(self, text):
        # Copy text only. The chat still owns the document, undo stack, quotes,
        # attachments and delivery state, including after a successful save.
        if not self._workflow_ready():
            return
        self.dismiss()
        text = text.strip()
        if len(text) > 512:
            self.w.notify(tr("描述不能超过 512 个字符。"))
            return
        from ..workflows.shell import open_workflows
        open_workflows(self.w, prompt=text)

    def _mention_file(self):
        # A menu action inserts a reference beside the selection, like a quote.
        # Never replace selected draft text just to start looking up a file.
        if self.input.isReadOnly() or self.input.composing:
            return
        cursor = self.input.textCursor()
        selection = cursor.anchor(), cursor.position()
        cursor.setPosition(cursor.selectionEnd())
        previous = QTextCursor(cursor)
        previous.movePosition(QTextCursor.MoveOperation.PreviousCharacter, _KEEP)
        marker = "@" if cursor.atBlockStart() or previous.selectedText().isspace() else " @"
        if len(self.text()) + len(marker) > _MAX:
            self.w.notify(tr("内容过长或包含无效字符"))
            return
        self.input.setTextCursor(cursor)
        cursor.beginEditBlock()
        cursor.insertText(marker)
        cursor.endEditBlock()
        self.input.split_typing()
        self.focus_input()
        if self._workflow_mode or self._lesson_mode:
            self.suggest(explicit=True)
        if self._suggestion == ("@", ""):
            self._file_marker = self.input.document().revision(), selection

    def _cancel_marker(self):
        # Escape undoes only an untouched, menu-inserted marker. A typed
        # mention, a later edit or a different draft belongs to the user.
        if self._file_marker:
            revision, (anchor, position) = self._file_marker
            doc = self.input.document()
            if revision == doc.revision() and doc.isUndoAvailable():
                self.input.undo()
                cursor = self.input.textCursor()
                cursor.setPosition(anchor)
                cursor.setPosition(position, _KEEP)
                self.input.setTextCursor(cursor)

    def _choose(self, button, name, options):
        def select(value):
            if self._options[name] == value:
                return
            if name == "model":
                model = next((m for m in self.s.profile.get("models", []) if m["id"] == value), None)
                if not model or self.s.profile.get("modelsUnavailable"):
                    self.w.notify(tr("模型列表已变化，已保留原有选择"))
                    return
                self._options["effort"] = model.get("defaultEffort", "")
                if not supports_fast(self.s, value):
                    self._options.pop("fast", None)
            self._options[name] = value
            self._buttons()
        self._menu(button, [(label, "check" if self._options[name] == value else "",
                             lambda key=value: select(key)) for value, label in options])

    def _targets(self):
        self._choose(self.target, "target", _TARGETS.items())

    def _models(self):
        self._choose(self.model, "model", [(m["id"], (m.get("label") or m["id"]).replace("&", "&&"))
                                         for m in self.s.profile.get("models", [])])

    def _reasoning_choices(self):
        model = self._current_model() if not self.s.profile.get("modelsUnavailable") else {}
        model_id = self._options["model"]
        levels = tuple(dict.fromkeys(e for e in model.get("efforts", []) if e in EFFORTS))
        return model_id, levels, model.get("defaultEffort", ""), supports_fast(self.s, model_id)

    def _efforts(self):
        available = self._menu_guard(self.effort)
        if not available:
            return
        menu = ReasoningMenu(self, self._reasoning_choices(), self._options)

        def select(key, value):
            if self._popup is not menu or not menu.isVisible():
                return
            if not available() or menu.choices != self._reasoning_choices():
                self._close_menu(stale=True)
                return
            if key == "fast" and not value:
                self._options.pop("fast", None)
                if not menu.choices[3]:
                    self._close_menu()
            else:
                self._options[key] = value
            self._buttons()

        menu.changed.connect(select)
        self._show_menu(self.effort, menu)
        (menu.slider if menu.slider.isEnabled() else menu.fast).setFocus()

    def _picking(self):
        return bool(self._suggestion or self._recalling or self._retry_history is not None)

    def dismiss(self):
        if (self._recalling or self._suggestion and self._suggestion[0] == "@") and self.suggestions.isVisible():
            QToolTip.hideText()
        active = self._picking()
        self._request += 1
        self._suggestion = None
        self._file_marker = None
        self._lookup_issue = ""
        self._await_project = False
        self._recalling = False
        self._retry_history = None
        self._fetch.stop()
        self.suggestions.hide()
        if active and not self._restoring:
            self._status()

    def suggest(self, *, retry=False, explicit=False):
        marker = self._file_marker if retry else None
        looking_up = self._suggestion and self._suggestion[0] == "@"
        self.dismiss()
        if (self._restoring or self.input.composing or self.input.isReadOnly()
                or self._input_issue == _ADDRESS_CONFLICT):
            return
        cursor = self.input.textCursor()
        if cursor.hasSelection():
            return
        start = QTextCursor(cursor)
        start.movePosition(QTextCursor.MoveOperation.StartOfBlock, _KEEP)
        before = start.selectedText()
        # Moving into a path or a longer draft must not arm a slash command.
        if cursor.atEnd() and cursor.blockNumber() == 0 and before in ("/工", "/工作"):
            self._suggestion = ("/", len(before))
            self._rows([("/工作流    " + _COMMANDS["workflow"][0], "工作流")])
            return
        if cursor.atEnd() and cursor.blockNumber() == 0 and before == "/示":
            self._suggestion = ("/", len(before))
            self._rows([("/示范    " + _COMMANDS["lesson"][0], "示范")])
            return
        # A description can contain a literal @. Only the file menu opts in
        # to project lookups while preparing a workflow or local lesson.
        if (self._workflow_mode or self._lesson_mode) and not (explicit or looking_up):
            return
        if cursor.atEnd() and cursor.blockNumber() == 0 and re.fullmatch(r"/[A-Za-z]*", before):
            self._suggestion = ("/", len(before))
            standalone = self.s.project().get("unscoped") is True
            labels = {"files": tr("文件")} if standalone else {}
            self._rows([(f"/{key}    {labels.get(key, label)}", key) for key, (label, _) in _COMMANDS.items()
                        if key.startswith(before[1:].lower()) and not (standalone and key == "export")])
            return
        match = _MENTION.search(before)
        if match:
            self._suggestion = ("@", match[1])
            self._file_marker = marker
            if self.s.loading or getattr(self.s, "missing_project", False):
                self._await_project = True
            else:
                self._fetch.start()
            self._status()

    def _rows(self, rows):
        self.suggestions.clear()
        files = self._suggestion and self._suggestion[0] == "@"
        variants = _history_variants(rows) if self._recalling else {}
        if variants:
            rows = [(variants.get(value, title), value) for title, value in rows]
        previews = _previews(rows, self.suggestions.fontMetrics()) if files or self._recalling else {}
        # A literal prompt can match a generated preview or the paging action.
        # Number the whole page only then, so the prefix cannot collide again.
        conflicts = set()
        if self._recalling:
            seen = {}
            for title, value in rows:
                label = previews.get(title, title)
                if seen.setdefault(label, value) != value:
                    conflicts.add(label)
        self.suggestions.setTextElideMode(Qt.ElideMiddle if previews else Qt.ElideRight)
        for number, (title, value) in enumerate(rows, 1):
            label = previews.get(title, title)
            literal = label in conflicts and isinstance(value, str)
            if literal:
                # Quote the original instead of asking users to interpret identical
                # markers. Escape line breaks, tabs and nonstandard spaces in one row.
                raw = json.dumps(_short_preview(value), ensure_ascii=False)
                label = tr("原文 ") + re.sub(r"[^\S ]", lambda m: f"\\u{ord(m[0]):04x}", raw)
            if conflicts and isinstance(value, str):
                label = _short_preview(tr("第 {} 条 · {}", number, label))
            item = QListWidgetItem(label)
            if files:
                item.setToolTip(value)
                item.setData(Qt.ItemDataRole.AccessibleTextRole, value)
            elif literal or value in variants:
                item.setToolTip(item.text())
                item.setData(Qt.ItemDataRole.AccessibleTextRole, item.text())
            item.setData(Qt.ItemDataRole.UserRole, value)
            self.suggestions.addItem(item)
        if not rows:
            self.dismiss()
            return
        self.suggestions.setCurrentRow(0)
        row_height = self.suggestions.sizeHintForRow(0)
        self.suggestions.setMinimumHeight(row_height + 5)
        self.suggestions.setMaximumHeight(min(166, row_height * len(rows) + 5))
        self.suggestions.show()
        self._status()

    def _files(self):
        token = self._request
        if not self._suggestion:
            return
        def issue(message):
            # Keep Enter bound to completion until explicitly dismissed.
            if token == self._request:
                self._lookup_issue = message
                self._status()

        def result(data):
            if token != self._request:
                return
            files = data.get("files") if isinstance(data, dict) else None
            if not isinstance(files, list) or not all(isinstance(path, str) and path for path in files):
                issue(tr("查找失败"))
            elif not files:
                issue(tr("未找到文件"))
            else:
                self._rows(_file_rows(files))
        query = self._suggestion[1].removeprefix('"')
        if getattr(self.s, "missing_project", False):
            return
        if len(query) > 180:
            issue(tr("请缩短文件名"))
            return
        self.s.api.get("suggest", {"project": self.s.pid, "q": query}, result,
                       lambda message: issue(tr("查找失败")))

    def recall(self):
        if self.input.isReadOnly():
            return
        self.dismiss()
        turns = self.s.data.get("turnIds") or [t["id"] for t in self.s.data.get("turns", [])]
        if not turns:
            self.w.notify(tr("本次对话还没有提问"))
            return
        self.focus_input()
        self._history = tuple(turns)
        self._recall_page(len(turns) - 1)

    def _recall_page(self, last):
        self._request += 1
        token = self._request
        self._recalling = True
        self._retry_history = None
        self._lookup_issue = ""
        QToolTip.hideText()
        self.suggestions.hide()
        self._status()

        def result(data):
            if token != self._request:
                return
            rows = []
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, list) or data.get("chat", self.s.cid) != self.s.cid:
                return failed(tr("无法处理服务器数据"))
            for turn in items:
                steers = turn.get("steers", []) if isinstance(turn, dict) else None
                if (not isinstance(steers, list) or not isinstance(turn.get("text"), str)
                        or not all(isinstance(s, str) for s in steers)):
                    return failed(tr("无法处理服务器数据"))
                for text in list(reversed(steers)) + [turn["text"]]:
                    if text.strip():
                        rows.append((" ".join(text.split()), text))
            if items and last >= len(items):
                rows.append((tr("更早的提问"), last - len(items)))
            if not rows:
                return failed(tr("没有可取回的文字提问"))
            self._rows(rows)

        def failed(message):
            if token == self._request:
                # Return was intended for a history item. Keep it bound to
                # this page until the user dismisses the lookup or edits.
                self._recalling = False
                self._retry_history = last
                self._lookup_issue = str(message) or tr("查找失败")
                self._status()

        self.s.api.get("prompts", {"chat": self.s.cid, "last": self._history[last]}, result, failed)

    def _accept(self, item=None):
        if self.input.isReadOnly() or self.suggestions.isHidden():
            return
        selected = selected_item(self.suggestions)
        if selected is None or item is not None and item is not selected:
            return
        value = selected.data(Qt.ItemDataRole.UserRole)
        if self._recalling:
            if isinstance(value, int):
                self._recall_page(value)
                return
            self.append_text(value)
        elif self._suggestion:
            kind, part = self._suggestion
            cursor = self.input.textCursor()
            if kind == "/":
                cursor.setPosition(cursor.position() - part, _KEEP)
                if value in ("workflow", "工作流", "lesson", "示范"):
                    # Let the user finish the description in the composer.
                    cursor.insertText("/" + value + " ")
                    self.input.setTextCursor(cursor)
                    self.dismiss()
                    self.focus_input()
                    return
                cursor.insertText("")
            else:
                _insert_file(cursor, part, value, menu=self._file_marker is not None)
            self.input.setTextCursor(cursor)
            self.dismiss()
            if kind == "/":
                action = _COMMANDS[value][1]
                if action == "plan":
                    self.w.run(action, True)
                else:
                    self.w.run(action)
                return
        self.focus_input()

    def browse(self, up):
        if self.suggestions.isVisible():
            self.suggestions.setCurrentRow((self.suggestions.currentRow() + (-1 if up else 1)) % self.suggestions.count())
            if self.suggestions.currentIndex().data(Qt.ItemDataRole.ToolTipRole):
                # Keys stay with the editor, so expose the same detail as hover.
                point = self.suggestions.mapToGlobal(self.suggestions.rect().bottomLeft())
                show_item_tip(self.suggestions, self.suggestions.currentIndex(), point)
            elif self._recalling:
                QToolTip.hideText()
        elif up and not self.text() and not self.attachments.files() and self.s.cid:
            self.recall()
        else:
            return False
        return True

    def hotkey(self, key, mods, repeat, probe):
        if _window_shortcut(key, mods):
            return False
        picking = self.suggestions.isVisible()
        if key == Qt.Key.Key_Escape:
            if self._resource_read and not self._picking():
                if not probe:
                    self._clear_attachment_read().set()
                    self._status()
                return True
            if not (picking or self._picking() or self._paste_issue):
                return False
            if not probe:
                self._paste_issue = ""
                self._cancel_marker()
                self.dismiss()
                self._status()
            return True
        if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            if self._picking() and not picking:
                return True
            if not picking and not self._running() and not mods & _SHIFT:
                return False
            if not probe and not repeat:
                if picking:
                    self._accept()
                elif mods & _SHIFT:
                    if self.plan.isEnabled():
                        self.toggle_plan()
                else:
                    self._switch()
            return True
        if mods & _SHIFT and not mods & _CTRL:
            return False
        if not probe and not repeat:
            self.send(bool(mods & _CTRL and mods & _SHIFT))
        return True
