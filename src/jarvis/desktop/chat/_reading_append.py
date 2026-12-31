"""Small verified suffix edits for long answers. Ambiguous Markdown gets a full parse."""

import re

from PySide6.QtGui import QTextCursor, QTextFormat

from .code_color import extend_highlight


_PLAIN = re.compile(r"(?:[^\W_]|[ ，。；：、？！,?!])+")
_FENCE = re.compile(r"(?:`{3,}[^`]*|~{3,}.*)")


def _code_delta(view, previous, added, last):
    header, label, first, body = view._headers[-1]
    # Only a matched, open, top-level fence at the exact end of the
    # document is eligible. A quote, list or possible closer needs Qt.
    if (header.closed or not body or last.blockNumber() != header.last_block
            or any(c in added for c in "\r\t\x00\u2028\u2029\ufdd0\ufdd1")):
        return False
    marker = last.blockFormat().stringProperty(QTextFormat.Property.BlockCodeFence)
    if not marker or marker in added:
        return False
    newline = previous.endswith("\n")
    start = len(previous) - newline - len(body)
    if (start <= 0 or previous[start - 1] != "\n" or not previous.startswith(body, start)
            or not _FENCE.fullmatch(previous, previous.rfind("\n", 0, start - 1) + 1, start - 1)):
        return False
    delta = ("\n" if newline else "") + added.removesuffix("\n")
    if not delta:
        return True
    if first == last and "\n" in delta:
        return False  # The header's first-line top margin must not repeat.
    doc = view.document()
    cursor = QTextCursor(doc)
    cursor.movePosition(QTextCursor.MoveOperation.End)
    number, state = last.blockNumber(), last.userState()
    cursor.insertText(delta, view._code_format)
    header.last_block = doc.blockCount() - 1
    content = body + delta
    view._headers[-1] = (header, label, first, content)
    index, lang, _ = header.copy.target
    header.copy.target = index, lang, content
    if hasattr(header.copy, "_copy_feedback"):
        header.copy._copy_feedback.clear()
    extend_highlight(view, lang, number, state)
    return True


def append_tail(view, previous, text):
    doc = view.document()
    if (view._lists is None or not previous or len(previous) < 4096
            or not 0 < len(text) - len(previous) <= 4096
            or doc.revision() != view._render_revision or not text.startswith(previous)):
        return False
    last = doc.lastBlock()
    added = text[len(previous):]
    fmt = last.blockFormat()
    if fmt.hasProperty(QTextFormat.Property.BlockCodeLanguage):
        return bool(view._headers) and _code_delta(view, previous, added, last)
    # A verbatim paragraph following a blank line contains no Markdown,
    # links, references or tables. Do not infer offsets from styled prose.
    pos = previous.rfind("\n\n")
    start = 0 if pos < 0 else pos + 2
    if (len(text) - start > 4096 or not _PLAIN.fullmatch(text, start)
            or last.textList() or fmt.indent() or fmt.headingLevel()
            or fmt.intProperty(QTextFormat.Property.BlockQuoteLevel)):
        return False
    raw = previous[start:].rstrip(" ")
    if not raw or raw[0] == " " or raw != last.text():
        return False
    cursor = QTextCursor(doc)
    cursor.movePosition(QTextCursor.MoveOperation.End)
    if cursor.currentTable() or cursor.charFormat().isAnchor():
        return False
    delta = text[start + len(raw):].rstrip(" ")
    if delta:
        cursor.insertText(delta)
    return True
