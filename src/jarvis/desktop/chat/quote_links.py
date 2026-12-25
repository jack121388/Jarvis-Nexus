"""Local actions for intact, explicitly inserted quotes in the current draft."""

from contextlib import contextmanager
from dataclasses import dataclass, replace

from PySide6.QtCore import QPoint, QSize, Qt, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QToolButton, QWidget

from ..i18n import tr
from ..design import icon
from .attachments import _Click
from .code_origin import CodeOrigin
from .quotes import _Origin, source_text


@dataclass(eq=False)
class _Quote:
    origin: object
    label: str
    start: int
    end: int
    text: str
    at_end: bool


class _Title(QLabel):
    source = ""
    file = None

    def elide(self):
        metrics, width = self.fontMetrics(), self.width()
        source = self.source
        if self.file and metrics.horizontalAdvance(source) > width:
            # Eliding the whole title can turn "120–235" into a misleading "5".
            name, lines = self.file
            for suffix in (lines, lines.removeprefix(tr("第 "))):
                room = width - metrics.horizontalAdvance(" " + suffix) - 1
                if room >= metrics.horizontalAdvance("A…"):
                    self.setText(metrics.elidedText(name, Qt.TextElideMode.ElideMiddle, room) + " " + suffix)
                    return
            source = name
        self.setText(metrics.elidedText(source, Qt.TextElideMode.ElideRight, width))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.elide()


class QuoteLinks(QWidget):
    """The editor owns all text. Never infer links by parsing pasted or restored text."""

    edited = Signal(int, int, int)

    def __init__(self, composer):
        super().__init__(composer)
        self.composer = composer
        self._links = []
        self._ime_changes = None
        self._active = None
        self._owner = None
        self._generation = 0
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(2)
        self._title = _Title()
        self._title.setTextFormat(Qt.TextFormat.PlainText)
        self._title.setProperty("muted", True)
        self._title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._row.addWidget(self._title, 1)
        previous = self._button("quotePrevious", "left", tr("上一处引用"), lambda: self._step(-1))
        self._count = QLabel()
        self._count.setProperty("muted", True)
        self._row.addWidget(self._count)
        following = self._button("quoteNext", "right", tr("下一处引用"), lambda: self._step(1))
        self._pager = previous, self._count, following
        self._back = self._button("quoteReveal", "quote", tr("回到原文"), self._reveal)
        self._back.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._button("quoteRemove", "x", tr("移除引用"), self._remove)
        self.hide()
        self._watch = composer.input.document().contentsChange.connect(self._edit)

    def _button(self, name, glyph, text, action):
        button = QToolButton()
        button.setObjectName(name)
        button.setAccessibleName(text)
        button.setToolTip(text)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFixedSize(26, 26)
        button.setIcon(icon(glyph, 15, "muted"))
        button.setIconSize(QSize(15, 15))
        _Click(button, lambda: self._target(button), action)
        self._row.addWidget(button)
        return button

    def _context(self):
        s = self.composer.s
        return getattr(s, "api", None), s.pid, s.cid

    def _available(self):
        c = self.composer
        s = c.s
        return (self._owner == self._context() and c._key == (s.pid, s.cid)
                and s.online and not s.loading and not c._archived()
                and not c.input.composing and not c.input.isReadOnly()
                and not getattr(s, "switching_editor", False) and not getattr(s, "missing_project", False)
                and not getattr(s, "authorization_lost", False)
                and not getattr(c.w, "_locked", False) and not getattr(c.w, "_closed", False))

    def _current(self, origin):
        return not isinstance(origin, CodeOrigin) or origin.matches(self.composer.w)

    def _target(self, button):
        if self._active and self.isEnabled() and self._available() and self._current(self._active.origin):
            return self._generation, self.composer.s.navigation, button.mapToGlobal(QPoint())

    def clear(self):
        self._links.clear()
        self._show(None)

    def snapshot(self, key):
        if self._owner != (self.composer.s.api, *key):
            return ()
        return tuple((link, link is self._active) for link in self._links
                     if self._cursor(link) is not None)

    def attach_chat(self):
        # A first send can only carry local project-file references.
        s = self.composer.s
        entries = self.snapshot((s.pid, ""))
        self.clear()
        self.restore((replace(link, origin=replace(link.origin, chat=s.cid)), active)
                     for link, active in entries if isinstance(link.origin, CodeOrigin)
                     and (link.origin.project, link.origin.chat) == (s.pid, ""))

    def watch(self, doc):
        self.disconnect(self._watch)
        self._watch = doc.contentsChange.connect(self._edit)

    def restore(self, entries):
        if not entries or self.composer._archived():
            return
        s = self.composer.s
        turns = {t["id"]: t for t in s.data.get("turns", ())}
        active = None
        for link, selected in entries:
            source = link.origin
            if (not isinstance(source, (CodeOrigin, _Origin))
                    or (source.project, source.chat) != (s.pid, s.cid)
                    or self._cursor(link) is None):
                continue
            if isinstance(source, _Origin):
                turn = turns.get(source.turn)
                if turn is None:
                    if source.turn not in s.data.get("earlier", ()):
                        continue
                elif not source.matches(source_text(turn, source.source, source.part)):
                    continue
                elif source.source == "steer" and turn["steers"][source.part].get("id") != source.steer:
                    continue
            # A returning editor must never accept a delayed jump from its
            # previous visit. Keep the original source digests and selection.
            restored = replace(link, origin=replace(source, navigation=s.navigation))
            self._links.append(restored)
            if selected:
                active = restored
        if self._links:
            self._owner = self._context()
            self._show(active or self._links[-1])

    def register(self, origin, label, start, end, text):
        # Positions (including the padding just inserted) are in Qt UTF-16 units.
        if self._owner != self._context():
            self.clear()
            self._owner = self._context()
        at_end = end == self.composer.input.document().characterCount() - 1
        link = _Quote(origin, label, start, end, text, at_end)
        if self._available() and self._cursor(link) is not None:
            self._links.append(link)
            del self._links[:-32]
            self._show(link)

    @contextmanager
    def input_method(self, event):
        # Qt reports whole paragraphs for preedit formatting. Only within
        # this native event do we have a more precise replacement range.
        editor = self.composer.input
        cursor = editor.textCursor()
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        before = editor.document().characterCount()
        changes = self._ime_changes = []
        try:
            yield
        finally:
            self._ime_changes = None
        after = editor.document().characterCount()
        anchor = start + event.replacementStart()
        extent = event.replacementLength()
        pos, removed = min(anchor, anchor + extent), abs(extent)
        commit = event.commitString().replace("\r\n", "\n")
        added = len(commit.encode("utf-16-le")) // 2
        if (len(changes) <= 1 and 0 <= pos <= pos + removed < before - (end - start)
                and after - before == added - removed - (end - start)):
            # Qt deletes the selection first, then uses UTF-16 offsets
            # relative to the insertion point in the shorter document.
            if end != start:
                self._edit(start, end - start, 0)
            if removed or added:
                self._edit(pos, removed, added)
        else:
            for change in changes:
                self._edit(*change)

    def _edit(self, pos, removed, added):
        if self._ime_changes is not None:
            self._ime_changes.append((pos, removed, added))
            return
        self.edited.emit(pos, removed, added)
        if not self._links or not (removed or added):
            return
        self._generation += 1
        count = len(self._links)
        for link in self._links[:]:
            if pos + removed <= link.start:
                link.start += added - removed
                link.end += added - removed
            elif pos < link.end:
                self._links.remove(link)
        if count != len(self._links):
            self._show(self._active if self._active in self._links else next(reversed(self._links), None))

    def _step(self, step):
        self._show(self._links[(self._links.index(self._active) + step) % len(self._links)])

    def _show(self, current):
        previous = self._active
        if (previous is not current and previous in self._links
                and isinstance(previous.origin, (CodeOrigin, _Origin))):
            # Paging back to the same quote must not revive an old request.
            previous.origin = replace(previous.origin)
        self._generation += 1
        self._active = current
        if not current:
            self._owner = None
            self.hide()
            self._title.source = ""
            self._title.file = None
            self._title.clear()
            self._title.setToolTip("")
            self._title.setAccessibleName("")
            return
        for widget in self._pager:
            widget.setVisible(len(self._links) > 1)
        self._count.setText(f"{self._links.index(current) + 1}/{len(self._links)}")
        origin = current.origin
        code = isinstance(origin, CodeOrigin)
        action = tr("回到代码") if code else tr("回到原文")
        self._back.setText(action)
        self._back.setAccessibleName(action)
        self._back.setToolTip(action)
        self._back.setIcon(icon("code" if code else "quote", 15, "muted"))
        metrics = self._back.fontMetrics()
        self._back.setFixedSize(metrics.horizontalAdvance(action) + 38, max(26, metrics.height() + 4))
        detail = ""
        self._title.file = None
        if code:
            name = origin.path.rsplit("/", 1)[-1]
            self._title.file = name, current.label.removeprefix(name + " ")
            if name != origin.path:
                detail = origin.path + "\n"
            snippet = " ".join(origin.text[:108].split())
        else:
            sample = current.text[:108].lstrip("\n").partition("\n")[2]
            snippet = " ".join(sample.replace("\n> ", " ").removeprefix("> ").split())
        source = tr("引用  ·  ") + current.label
        self._title.setToolTip(source + "\n" + detail + snippet)
        self._title.setAccessibleName(source)
        if len(self._links) > 1:
            source = current.label + "  ·  " + snippet[:24] + ("…" if len(snippet) > 24 else "")
        self._title.source = source
        self._title.elide()
        self.refresh()
        self.show()

    def refresh(self):
        if self._active:
            if self._owner != self._context() or self.composer._archived():
                self.clear()
                return
            ready = self._available()
            if ready:
                # A batch restore can navigate to the same chat, leaving the
                # draft intact but invalidating its previous file locations.
                valid = [link for link in self._links if self._current(link.origin)]
                if len(valid) != len(self._links):
                    self._links = valid
                    self._show(self._active if self._active in valid else next(reversed(valid), None))
                    return
            if self.isEnabled() != ready:
                self._generation += 1
                self.setEnabled(ready)

    def _cursor(self, link):
        doc = self.composer.input.document()
        if 0 <= link.start < link.end < doc.characterCount():
            cursor = QTextCursor(doc)
            cursor.setPosition(link.start)
            cursor.setPosition(link.end, QTextCursor.MoveMode.KeepAnchor)
            if cursor.selectedText().replace("\u2029", "\n").replace("\u2028", "\n") == link.text:
                return cursor

    def tracks(self, origin):
        # File reads can finish after the user changed or removed the quote.
        link = self._active
        return (link is not None and link.origin is origin
                and self._available() and self._current(origin) and self._cursor(link) is not None)

    def _reveal(self):
        origin = self._active.origin
        if not self.tracks(origin):
            return
        if isinstance(origin, CodeOrigin):
            origin.reveal(self.composer.w)
        else:
            self.composer.w.conversation.quotes.reveal(origin)

    @staticmethod
    def _keep_padding(doc, link, previous):
        # Keep at most two breaks between paragraphs, including user-supplied
        # breaks. Neither end of the deletion may cross the inserted span.
        left, right = link.start, link.end
        last = doc.characterCount() - 1
        while left and link.start - left < 2 and doc.characterAt(left - 1) in ("\u2028", "\u2029"):
            left -= 1
        while right < last and right - link.end < 2 and doc.characterAt(right) in ("\u2028", "\u2029"):
            right += 1
        if not left or (right == last and not previous):
            return 0, 0
        needed = max(0, 2 - (link.start - left) - (right - link.end))
        prefix = min(needed, len(link.text) - len(link.text.lstrip("\n")))
        suffix = min(needed - prefix, len(link.text) - len(link.text.rstrip("\n")))
        return prefix, suffix

    def _remove(self):
        link = self._active
        cursor = self._cursor(link)
        if not cursor:
            return
        # A middle insertion alone must round-trip, even inside a word. At
        # the end of a draft, later text is a new follow-up paragraph.
        previous = next((q for q in self._links if q.end == link.start), None)
        following = next((q for q in self._links if q.start == link.end), None)
        prefix = suffix = 0
        if previous or following or link.at_end:
            prefix, suffix = self._keep_padding(cursor.document(), link, previous)
            cursor.setPosition(link.start + prefix)
            cursor.setPosition(link.end - suffix, QTextCursor.MoveMode.KeepAnchor)
        cursor.beginEditBlock()
        cursor.removeSelectedText()
        cursor.endEditBlock()
        # Only adjacent, still-tracked quotes can inherit retained padding.
        if following and following in self._links:
            following.start -= prefix + suffix
            following.text = "\n" * (prefix + suffix) + following.text
        elif previous and previous in self._links:
            previous.end += prefix + suffix
            previous.text += "\n" * (prefix + suffix)
            previous.at_end |= link.at_end
        self.composer.focus_input()
