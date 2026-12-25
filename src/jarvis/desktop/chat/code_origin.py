"""An in-memory pointer to the exact code selected in a project file."""

from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import PurePosixPath

from PySide6.QtGui import QTextCursor


from ..i18n import tr
def _session(s):
    return id(s.api), sha256(repr(getattr(s, "_binding", None)).encode()).digest()


def _document(code):
    # A neighbouring, identical line can replace a deleted one at the same
    # offset. Retain only the digest of the full text, never the other lines.
    return sha256(code.document().toRawText().encode()).digest()


def _relative(path):
    return (isinstance(path, str) and path.isprintable() and len(path) <= 2048
            and "\\" not in path and ":" not in path and path.count("/") < 60
            and all(part and not part.startswith(".") for part in path.split("/")))


@dataclass(frozen=True)
class CodeOrigin:
    project: str
    chat: str
    navigation: int
    path: str
    first: int
    last: int
    text: str = field(repr=False)
    unsaved: bool
    partial: bool
    anchor: int
    position: int
    document: bytes = field(repr=False)
    session: tuple = field(repr=False)

    @classmethod
    def capture(cls, editor):
        s, code = editor.w.s, editor.code
        if code.composing:
            raise ValueError(tr("请先完成输入法选字，再引用"))
        if (not editor._scope() or editor.pages.currentWidget() is not code
                or editor._annotation or not _relative(editor.path)):
            raise ValueError(tr("请重新选择要引用的代码"))
        cursor = code.textCursor()
        partial = cursor.hasSelection() and code._explicit is None
        if partial:
            first, last = code.span()
            text = cursor.selectedText().replace("\u2029", "\n")
        else:
            first, last, text = code.selected_code()
        if not code._contains(first, last):
            raise ValueError(tr("请先选择文件中的代码"))
        if len(text) > 30000:
            raise ValueError(tr("一次最多引用 30,000 字，请缩小选区"))
        # A restored cursor can fall between the two UTF-16 units of an
        # emoji. PySide silently drops that half from selectedText().
        if partial and len(text.encode("utf-16-le")) != 2 * (cursor.selectionEnd() - cursor.selectionStart()):
            raise ValueError(tr("选区包含不完整的字符，请重新选择"))
        if "\x00" in text:
            raise ValueError(tr("选区含有无效字符"))
        return cls(s.pid, s.cid, s.navigation, editor.path, first, last, text, editor._modified(),
                   partial, cursor.anchor(), cursor.position(), _document(code), _session(s))

    def label(self):
        from ..workspace.editor import _lines
        return f"{PurePosixPath(self.path).name} {_lines(self.first, self.last)}"

    def formatted(self):
        from ..workspace.editor import format_reference
        scope = tr("本地未保存") if self.unsaved else tr("工作区文件")
        if self.partial:
            scope += tr(" · 选区")
        return format_reference(self.path, self.first, self.last, self.text, scope)

    def matches(self, w):
        s = w.s
        return (bool(self.project) and self.project == s.pid and self.chat == s.cid
                and self.navigation == s.navigation and self.session == _session(s)
                and _relative(self.path) and s.online and not s.loading
                and not getattr(s, "authorization_lost", False) and not getattr(s, "missing_project", False)
                and not getattr(s, "switching_editor", False) and not getattr(s, "_closed", False)
                and not getattr(s.api, "_closed", False) and not getattr(w, "_closed", False)
                and not getattr(w, "_locked", False) and not w.compose._archived())

    def active(self, w):
        return self.matches(w) and w.compose.quote_links.tracks(self)

    def reveal(self, w):
        if not self.active(w):
            return False
        w.show_panel("files", self.path, self.first, self.last, self)
        return True

    def locate(self, editor):
        code = editor.code
        if (not self.active(editor.w) or self.path != editor.path or self.project != editor.project_id
                or editor._disposed or editor.pages.currentWidget() is not code
                or editor._annotation or code.composing or not code._contains(self.first, self.last)
                or self.document != _document(code)):
            return False
        # Qt positions are UTF-16 offsets. Preserve backward selections.
        if self.partial:
            cursor = QTextCursor(code.document())
            cursor.setPosition(self.anchor)
            cursor.setPosition(self.position, QTextCursor.MoveMode.KeepAnchor)
            if cursor.selectedText().replace("\u2029", "\n") != self.text:
                return False
            code.setTextCursor(cursor)
        elif self.anchor > self.position:
            code.select_lines(self.last, self.first)
        else:
            code.select_lines(self.first, self.last)
        code.centerCursor()
        return True
