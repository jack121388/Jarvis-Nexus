"""Bounded, display-only highlighting for common Markdown code fences."""
import re
from collections import OrderedDict, deque
from functools import lru_cache
from keyword import kwlist
from time import perf_counter
from weakref import ref

from shiboken6 import isValid
from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor, QTextCharFormat, QTextLayout

from ..design import color


_LANG = {alias: group for group, names in {
    "py": "py python python3",
    "js": "js jsx javascript ts tsx typescript",
    "c": "c cpp c++ cs csharp c# java go golang rust rs",
    "sh": "sh shell bash zsh",
    "ps": "powershell pwsh ps1",
    "json": "json jsonc",
    "sql": "sql sqlite mysql postgresql",
}.items() for alias in names.split()}
_KEYS = {
    "json": "true false null",
    "sh": "if then elif else fi for in do done while until case esac function exit export local return",
    "ps": ("break catch class continue do else elseif exit false finally for foreach function if in "
           "null param process return switch throw true try until while"),
    "js": ("as async await break case catch class const continue default delete else export extends false "
           "finally for from function if import in instanceof interface let new null of return static super "
           "switch this throw true try type typeof undefined var void while yield"),
    "c": ("as async auto await bool break case catch char class const continue default defer double else enum "
          "extern false float fn for func if impl import int let long match mod mut namespace new nil null "
          "nullptr package private public return static string struct switch this throw true try type unsigned "
          "use using var void while"),
    "sql": ("alter and as asc by case create delete desc distinct drop else end false from group having in "
            "insert into is join left like limit not null offset on or order right select set table then "
            "true union update values when where with"),
}
_KEYWORDS = {lang: frozenset(words.split()) for lang, words in _KEYS.items()}
_KEYWORDS["py"] = frozenset(kwlist)
_CMDLET = re.compile(r"-[a-zA-Z]\w*")
_TOKEN = re.compile(r"""//|/\*|--|[#'"`]|[^\W\d]\w*|0[xX][\da-fA-F_]+|\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?""")
_ASTRAL = re.compile(r"[\U00010000-\U0010ffff]")
_JSON_KEY = re.compile(r"\s*:")
_LIGHT = ("#8035a0", "#1757a4", "#0b6b47", "#9e4b0a", "#596578")
_DARK = ("#dda7ff", "#8ec8ff", "#82dbac", "#ffc58a", "#a7b3c4")


@lru_cache(2)
def _palette(dark):
    formats = {}
    for role, value in zip(("keyword", "name", "string", "number", "comment"), _DARK if dark else _LIGHT):
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(value))
        formats[role] = fmt
    return formats


def _close(line, pos, end, escape_char):
    while (stop := line.find(end, pos)) >= 0:
        pos = stop + len(end)
        if end == "*/":
            return pos, ""
        escape = stop
        while escape and line[escape - 1] == escape_char:
            escape -= 1
        if not (stop - escape) % 2:
            return pos, ""
    return len(line), end if len(end) > 1 or end == "`" else ""


def _line(lang, line, end, palette):
    for result in _scan(lang, line, end, palette):
        if result is not None:
            return result


def _scan(lang, line, end, palette):
    # Yield within exceptionally dense lines, without splitting a token.
    checkpoint = 512
    formats = []
    slash = lang in ("js", "c", "json", "sql")
    escape = "`" if lang == "ps" else "\\"
    pos = prev = extra = 0
    astral = _ASTRAL.search(line)
    while pos < len(line):
        if pos >= checkpoint:
            checkpoint = pos + 512
            yield None
        if end:
            start, token = pos, ""
        else:
            m = _TOKEN.search(line, pos)
            if not m:
                break
            start, pos, token = m.start(), m.end(), m.group()
        if ((token == "#" and lang in ("py", "ps"))
                or (token == "#" and lang == "sh" and (not start or line[start - 1].isspace()))
                or (token == "//" and lang in ("js", "c", "json"))
                or (token == "--" and lang == "sql")):
            role, pos = "comment", len(line)
        elif end or token in ("'", '"') or (token == "`" and lang != "ps") or (token == "/*" and slash):
            if not end:
                end = "*/" if token == "/*" else token
                if lang == "py" and line.startswith(token * 3, start):
                    end, pos = token * 3, start + 3
            role = "comment" if end == "*/" else "string"
            pos, end = _close(line, pos, end, escape)
            if lang == "json" and role == "string" and _JSON_KEY.match(line, pos):
                role = "name"
        elif token[0].isdigit():
            role = "number"
        elif lang == "ps" and token.isalpha() and (noun := _CMDLET.match(line, pos)):
            role, pos = "name", noun.end()
        elif (token.lower() if lang in ("sql", "ps") else token) in _KEYWORDS[lang]:
            role = "keyword"
        elif line.startswith("(", pos):
            role = "name"
        else:
            continue
        # Keep scanning even when extra spans on this line would make
        # layout expensive. A later line can still end the comment or string.
        if len(line) > 16384 or len(formats) >= 768:
            continue
        run = QTextLayout.FormatRange()
        # Positions in a Qt block count UTF-16 code units, including both halves of an emoji.
        if astral:
            extra += len(_ASTRAL.findall(line, prev, start))
        run.start = start + extra
        if astral:
            extra += len(_ASTRAL.findall(line, start, pos))
            prev = pos
        run.length = pos + extra - run.start
        run.format = palette[role]
        formats.append(run)
    yield end, formats


# Incoming lexical state for the last line of a streaming fence.
_STATES = ('', '*/', "'''", '"""', '`')


def extend_highlight(view, label, number, state):
    lang = _LANG.get(label.lower())
    if lang is None:
        return
    doc = view.document()
    limit = doc.blockCount()
    tail = view._code_tail
    if tail is not None and tail.spans and tail.number <= number:
        # Keep the original queue position and the work on preceding lines.
        first, _, _ = tail.spans[-1]
        tail.spans[-1] = (first, limit, lang)
        if tail.number == number:
            tail.scan = None
        return
    block = doc.findBlockByNumber(number)
    block.layout().setFormats([])
    palette = _palette(QColor(color("code")).lightness() < 128)
    end = _STATES[state] if 0 <= state < len(_STATES) else ""
    view._code_tail = _Tail([], number, end, palette)
    view._code_tail.spans.append((number, limit, lang))


def highlight(blocks, previous):
    """Color only the layout. Keep original text, spans and undo history untouched."""
    if not blocks:
        return {}, None
    dark = QColor(color("code")).lightness() < 128
    palette = _palette(dark)
    # Limit work per message. Preserve the colored prefix as a reply grows,
    # stopping at a line boundary instead of repainting the entire code block.
    budget = 384
    current = {}
    for index, (block, label, lines, _, _) in enumerate(blocks):
        lang = _LANG.get(label.lower())
        if not lang:
            continue
        end = ""
        for line in lines:
            budget -= 1 + len(line) // 64
            if budget < 0 or len(line) > 1536:
                return current, _Tail(blocks[index:], block.blockNumber(), end, palette)
            # Reuse lines only within this message, matching the opening lexical state.
            key = lang, dark, end, line
            result = previous.get(key) or current.get(key) or _line(lang, line, end, palette)
            budget -= len(result[1])
            if budget < 0:
                return current, _Tail(blocks[index:], block.blockNumber(), end, palette)
            if not block.next().isValid():
                block.setUserState(_STATES.index(end))
            end, formats = result
            current[key] = result
            if formats:
                block.layout().setFormats(formats)
            block = block.next()
    return current, None


class _Tail:
    """Continue in document order without retaining the document or more cached lines."""

    def __init__(self, blocks, number, end, palette):
        self.spans = deque((b.blockNumber(), b.blockNumber() + len(lines), _LANG.get(label.lower()))
                           for b, label, lines, _, _ in blocks)
        self.number = number
        self.end, self.palette = end, palette
        self.scan = None

    def advance(self, view):
        doc = view.document()
        # Qt still needs to lay out the changed lines after this slice.
        deadline = perf_counter() + .0009
        start = stop = None
        for _ in range(64):
            if not self.spans:
                break
            first, limit, lang = self.spans[0]
            if not lang or self.number >= limit:
                self.spans.popleft()
                self.end = ""
            else:
                self.number = max(self.number, first)
                block = doc.findBlockByNumber(self.number)
                if start is not None and block.length() > 16384:
                    break
                if self.scan is None:
                    if self.number == doc.blockCount() - 1:
                        block.setUserState(_STATES.index(self.end))
                    self.scan = _scan(lang, block.text(), self.end, self.palette)
                result = next(self.scan)
                if result is not None:
                    self.end, formats = result
                    if formats:
                        if start is None:
                            start = block.position()
                        stop = block.position() + block.length()
                        block.layout().setFormats(formats)
                    self.number += 1
                    self.scan = None
            if perf_counter() >= deadline:
                break
        if start is not None:
            doc.markContentsDirty(start, stop - start)
        return bool(self.spans)


class _Pump(QTimer):
    """One visible message per tick, at most one entry per message in this window."""

    def __init__(self, window):
        super().__init__(window, interval=8, singleShot=True)
        self.queue = OrderedDict()
        self.timeout.connect(self.step)

    def submit(self, view):
        self.queue[id(view)] = ref(view), ref(view._code_tail)
        if not self.isActive():
            self.start()

    def step(self):
        # Discard stale entries in one pass after switching a conversation.
        while self.queue:
            _, (weak, token) = self.queue.popitem(last=False)
            view, tail = weak(), token()
            if (tail is None or view is None or not isValid(view) or view._code_tail is not tail
                    or not view.isVisible() or view.window().isMinimized() or view.visibleRegion().isEmpty()
                    or view._updating or view.document().revision() != view._render_revision):
                continue
            if tail.advance(view):
                self.submit(view)
            else:
                view._code_tail = None
            view.viewport().update()
            break
        if self.queue and not self.isActive():
            self.start()


def resume(view):
    window = view.window()
    if not hasattr(window, "_code_pump"):
        window._code_pump = _Pump(window)
    window._code_pump.submit(view)
