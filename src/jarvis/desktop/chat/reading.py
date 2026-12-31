"""Transient reading positions for the desktop conversation."""

import re
from typing import NamedTuple, Optional

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QTextCursor


_CONTEXT_LIMIT = 32_768


def _units(text):
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _corresponding(value, pos, source, target):
    # Require matching counts, including overlaps, up to 256 occurrences.
    a = b = -1
    result = None
    for _ in range(257):
        a = source.find(value, a + 1)
        b = target.find(value, b + 1)
        if a < 0 or b < 0:
            return result if a == b else None
        if a == pos:
            result = b


def _inline_sample(block, cursor, source):
    # A visible paragraph such as "**Windows** is ready" does not occur
    # verbatim in Markdown. Use the nearest distinct run of formatted text,
    # staying in this block and counting cursor positions in UTF-16 units.
    pos = cursor.position()
    it = block.begin()
    samples = []
    while not it.atEnd():
        run = it.fragment()
        it += 1
        start, end = run.position(), run.position() + run.length()
        if start > pos + 96:
            break
        if end <= pos - 96 or run.length() > 192:
            continue
        text = run.text()
        value = text.strip()
        if len(value) < 2:
            continue
        start += _units(text[:text.index(value)])
        end = start + _units(value)
        samples.append((max(start - pos, pos - end, 0), -len(value), value, pos - start))
    for _, _, value, offset in sorted(samples)[:6]:
        index = source.find(value)
        if index < 0 or source.find(value, index + 1) >= 0:
            continue
        raw = cursor.document().toRawText()
        if raw.find(value) == raw.rfind(value) != -1:
            return index, value, offset


class _Fragment(NamedTuple):
    """Keep locations and a fingerprint, never the message or a Qt object."""

    source: int
    start: int
    tail: int
    length: int
    fingerprint: int
    offset: int
    context: tuple = ()

    @classmethod
    def capture(cls, text, cursor):
        # Inline references can collapse when their definition arrives.
        # Prefer visible prose beside the reading point over markup.
        block = cursor.block()
        p = cursor.positionInBlock()
        c = QTextCursor(block)
        start = max(0, p - 96)
        c.setPosition(block.position() + start)
        c.setPosition(cursor.position(), QTextCursor.KeepAnchor)
        left = c.selectedText()
        c.clearSelection()
        c.setPosition(block.position() + min(block.length() - 1, p + 96), QTextCursor.KeepAnchor)
        context = left + c.selectedText()
        source = text._source
        spans, short = [], []
        for match in re.finditer(r"[^\[\]]{2,}", context):
            if context[:match.start()].endswith("]["):
                continue
            value = match.group().strip()
            if len(value) < 2:
                continue
            begin = context.index(value, match.start())
            offset = _units(left) - _units(context[:begin])
            point = max(0, min(offset, _units(value)))
            choices = spans if len(value) >= 8 else short
            choices.append((abs(offset - point), value, point, begin))
        for _, value, point, _ in sorted(spans)[:3]:
            pos = source.find(value)
            if pos >= 0 and source.find(value, pos + 1) < 0:
                return cls(hash(source), pos, pos - len(source), len(value), hash(value), point)
        if context not in source:
            run = _inline_sample(block, cursor, source)
            if run:
                pos, value, offset = run
                return cls(hash(source), pos, pos - len(source), len(value), hash(value), offset)
        spans = spans or short
        if not spans or max(len(source), text.document().characterCount()) > _CONTEXT_LIMIT:
            return
        # A nearby heading can distinguish otherwise identical passages.
        _, value, point, begin = min(spans)
        c = QTextCursor(cursor)
        c.movePosition(QTextCursor.Start, QTextCursor.KeepAnchor)
        at = len(c.selectedText()) - len(left) + begin
        pos = _corresponding(value, at, text.document().toRawText(), source)
        if pos is None:
            return
        for radius in (128, 512, 2048):
            lo, hi = max(0, pos - radius), min(len(source), pos + len(value) + radius)
            window = source[lo:hi]
            if source.find(window) == source.rfind(window):
                return cls(hash(source), pos, pos - len(source), len(value), hash(value), point,
                           (pos - lo, hi - pos, hash(window)))

    def prepare(self, previous, incoming):
        # A single snapshot can prepend a heading and append new paragraphs.
        # Resolve that case while the old text is still available, without
        # retaining it in a saved reading position.
        # Only the repeated-text fallback needs the context limit. A
        # unique short sample takes at most two linear searches during a
        # rewrite. Ordinary streaming appends still skip both searches.
        if self.context or self.source != hash(previous) or incoming.startswith(previous):
            return self
        value = previous[self.start:self.start + self.length]
        if hash(value) == self.fingerprint:
            index = incoming.find(value)
            if index >= 0 and incoming.find(value, index + 1) < 0:
                return self._replace(start=index)
        return self

    def _moved_prefix(self, source, index, progress):
        # A distinguishing heading can itself move into progress. Require the
        # whole old answer, allowing only new text beyond its previous end.
        end = index - self.tail
        moved = self.start - index
        if moved <= 0 or end > len(source):
            return False
        prefix = ""
        for entry in reversed((progress or [])[-4:]):
            part = entry.get("text", "")
            if not part or len(part) + len(prefix) > moved:
                return False
            prefix = part + prefix
            gap = moved - len(prefix)
            if gap <= 2:
                return hash(prefix + "\n" * gap + source[:end]) == self.source
            prefix = "\n\n" + prefix
        return False

    def seek(self, text, position, progress):
        source = text._source
        # Streaming can append to the original source, or move its prefix
        # into task progress. A rewritten plan may gain a new introduction.
        indices = [self.start]
        after = self.start
        for entry in reversed((progress or [])[-4:]):
            after -= len(entry.get("text", ""))
            indices.extend((after, after - 1, after - 2))
            after -= 2
        # Progress gives a stronger hint than a repeated copy at the end.
        indices.append(len(source) + self.tail)
        for index in indices:
            if index < 0:
                continue
            sample = source[index:index + self.length]
            if hash(sample) != self.fingerprint:
                continue
            doc = text.document()
            if self.context:
                if max(len(source), doc.characterCount()) > _CONTEXT_LIMIT:
                    return
                before, after, stamp = self.context
                window = source[max(0, index - before):index + after]
                if hash(window) != stamp or source.find(window) != source.rfind(window):
                    if not self._moved_prefix(source, index, progress):
                        continue
                raw = doc.toRawText()
                pos = _corresponding(sample, index, source, raw)
                if pos is not None:
                    return _units(raw[:pos]) + self.offset, index
                break
            start = position - self.offset
            end = start + _units(sample)
            if 0 <= start <= end < doc.characterCount():
                cur = QTextCursor(doc)
                cur.setPosition(start)
                cur.setPosition(end, QTextCursor.KeepAnchor)
                if cur.selectedText() == sample:
                    return position, index
            raw = doc.toRawText()
            pos = raw.find(sample)
            if pos >= 0 and raw.find(sample, pos + 1) < 0:
                base = _units(raw[:pos])
                point = base + self.offset
                if (0 <= point < doc.characterCount()
                        and doc.findBlock(point) == doc.findBlock(base)):
                    return point, index
            break


class ReadingLine(NamedTuple):
    """An in-memory text position that can outlive the mounted conversation."""

    part: int
    block: int
    offset: int
    top: int
    selected: bool = False
    fragment: Optional[_Fragment] = None

    @classmethod
    def capture(cls, row, text, cursor, top, *, selected=False):
        # As in Find, prompts can be appended ahead of the answer and plan.
        if text is row.answer:
            part = -2
        elif text is row.proposal:
            part = -1
        else:
            part = next((i for i, p in enumerate(row.prompts) if p.bubble is text), None)
            if part is None:  # A temporary search excerpt.
                return None
        # Closing a Markdown reference can change the length of an earlier block.
        return cls(part, cursor.blockNumber(), cursor.positionInBlock(), top, selected)

    def widget(self, row):
        if self.part == -2:
            return row.answer
        if self.part == -1:
            return row.proposal
        if self.part < len(row.prompts):
            return row.prompts[self.part].bubble

    def refreshed(self, row):
        if not self.fragment:
            return self
        text = self.widget(row)
        if not text or hash(text._source) == self.fragment.source:
            return self
        doc = text.document()
        block = doc.findBlockByNumber(self.block)
        marker = block.position() + self.offset if block.isValid() else -1
        match = self.fragment.seek(text, marker, row.record.get("progress") if self.part == -2 else None)
        if not match:
            return self._replace(fragment=None)
        position, index = match
        block = doc.findBlock(position)
        # A moved passage can lose its distinguishing heading. Resample it
        # before the next update instead of following a later copy.
        fragment = None
        if not self.fragment.context or index == self.fragment.start:
            fragment = self.fragment._replace(source=hash(text._source), start=index, tail=index - len(text._source))
        return self._replace(block=block.blockNumber(), offset=position - block.position(), fragment=fragment)

    def locate(self, view, row):
        text = self.widget(row)
        if not text or not text.isVisible():
            return None
        block = text.document().findBlockByNumber(self.block)
        if not block.isValid() or self.offset >= block.length():
            return None
        cursor = QTextCursor(block)
        cursor.setPosition(block.position() + self.offset)
        rect = text.cursorRect(cursor)
        y = text.viewport().mapTo(view.page, rect.topLeft()).y()
        top = self.top
        if self.selected:
            top = min(top, max(0, view.scroll.viewport().height() - rect.height()))
        return y - top


def _cursor_at(text, y):
    width = text.viewport().width()
    inset = min(96, width // 2)
    cursor = text.cursorForPosition(QPoint(inset, y))
    # Follow the paragraph's leading edge even in a mixed-language chat.
    if cursor.block().textDirection() == Qt.LayoutDirection.RightToLeft and inset < width // 2:
        cursor = text.cursorForPosition(QPoint(width - inset, y))
    rect = text.cursorRect(cursor)
    # A short cell in a tall table row can point many lines off screen.
    # Only probe adjacent columns if the initial hit missed the reading line.
    if abs(rect.center().y() - y) > rect.height() and cursor.currentTable():
        for x in (width // 2, width // 4, width * 3 // 4, width * 7 // 8):
            other = text.cursorForPosition(QPoint(x, y))
            candidate = text.cursorRect(other)
            if abs(candidate.center().y() - y) < abs(rect.center().y() - y):
                cursor, rect = other, candidate
                if abs(rect.center().y() - y) <= rect.height():
                    break
    return cursor, rect.top()


class Anchor(NamedTuple):
    turn: str
    offset: int
    reply: bool = False
    line: Optional[ReadingLine] = None

    def prepare(self, row, incoming=None):
        # Only sample a live reply immediately before an update or unmount.
        # Scrolling and painting a settled message never inspect its body.
        line = self.line
        if (not line or line.part >= 0 or row is None
                or row.record.get("state") != "running"):
            return self
        text = line.widget(row)
        if text:
            fragment = line.fragment
            if not fragment:
                block = text.document().findBlockByNumber(line.block)
                if block.isValid() and line.offset < block.length():
                    cursor = QTextCursor(block)
                    cursor.setPosition(block.position() + line.offset)
                    fragment = _Fragment.capture(text, cursor)
            if fragment and incoming:
                key = "answer" if line.part == -2 else "proposed"
                fragment = fragment.prepare(text._source, incoming.get(key) or "")
            if fragment is not line.fragment:
                return self._replace(line=line._replace(fragment=fragment))
        return self

    @classmethod
    def selection(cls, view, row, text):
        cursor = text.textCursor()
        if not cursor.hasSelection():
            return None
        # Only a visible active end is a new reading position. A manual
        # scroll supersedes it even if the selection stays highlighted.
        rect = text.cursorRect(cursor)
        top = text.viewport().mapTo(view.scroll.viewport(), rect.topLeft()).y()
        if top + rect.height() <= 0 or top >= view.scroll.viewport().height():
            return None
        line = ReadingLine.capture(row, text, cursor, max(0, top), selected=True)
        if line:
            return cls(row.tid, view.bar.value() - row.y(), line=line)

    @classmethod
    def read(cls, view):
        top, height = view.bar.value(), view.scroll.viewport().height()
        focus = height // 3 if top else 0
        fallback = None
        for key in view._order:
            row = view.rows.get(key)
            if not row or row.y() + row.height() <= top + focus:
                continue
            delta = top - row.y()
            reply = delta >= row.body.y()
            line = cls._reading_line(view, row, delta, focus)
            anchor = cls(key, delta - row.body.y() if reply else delta, reply, line)
            if line or not top:
                return anchor
            # A turn can still have empty space after its text while the
            # layout settles. Prefer the next visible prompt in that gap.
            fallback = fallback or anchor
            focus = height // 2
            if row.y() + row.height() >= top + focus:
                break
        return fallback

    @staticmethod
    def _reading_line(view, row, delta, focus):
        # The viewport can begin between two messages. Prefer text at the
        # reading line, then the last visible line immediately above it.
        for text in reversed(view._bodies(row)):
            if not text or not text.isVisible():
                continue
            area = text.viewport()
            start = area.mapTo(row, QPoint()).y() - delta
            if start <= focus and start + area.height() > 0:
                y = min(focus - start, area.height() - 1)
                cursor, top = _cursor_at(text, y)
                return ReadingLine.capture(row, text, cursor, start + top)
