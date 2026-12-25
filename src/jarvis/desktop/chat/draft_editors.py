"""Window-local editor state. Draft records always remain plain data."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QTextDocument
from PySide6.QtWidgets import QPlainTextDocumentLayout

from .code_origin import _session


_DOCUMENTS = 12
_UNITS = 2_000_000
_BLOCKS = _STEPS = 32_768
_VIEWS = 32
_QUOTED = 1_000_000


@dataclass
class _View:
    record: dict
    block: int
    offset: int
    bar: bool
    visible: bool
    quotes: tuple
    doc: QTextDocument | None
    revision: int
    units: int

    def release(self):
        if self.doc is not None:
            self.doc.deleteLater()
            self.doc = None


class DraftEditors:
    """Keep recent undo stacks separately from the lightweight viewport state."""

    def __init__(self, composer):
        self.composer = composer
        self._scope = _session(composer.s)
        self._views = {}
        self._units = 0
        composer.quote_links.edited.connect(self._charge)

    def _charge(self, pos, removed, added):
        box = self.composer.input
        if box._ime_formatting:
            return
        doc = box.document()
        if not doc.isUndoAvailable() and not doc.isRedoAvailable():
            self._units = doc.characterCount()
        elif not (removed or added):
            # A compound edit can keep history without a visible text delta.
            self._units = _UNITS + 1
        else:
            self._units += removed + added

    def rebound(self):
        scope = _session(self.composer.s)
        if scope == self._scope:
            return False
        self._scope = scope
        for view in self._views.values():
            view.release()
        self._views.clear()
        return True

    def forget(self, key):
        old = self._views.pop(key, None)
        if old:
            old.release()

    def has_history(self, key):
        view = self._views.get(key)
        doc = view.doc if view else None
        return doc is not None and (doc.isUndoAvailable() or doc.isRedoAvailable())

    def exchange(self, key, target):
        """Move or swap cached documents without copying their undo history."""
        other = self._views.pop(target, None)
        view = self._views.pop(key, None)
        if other:
            self._views[key] = other
        if view:
            self._views[target] = view

    def prune(self):
        s = self.composer.s
        if not self._views or s.loading or not s.online or not s.data.get("projects"):
            return
        projects = {p["id"] for p in s.data["projects"]}
        chats = {(c["project"], c["id"]) for c in s.data.get("chats", ()) if not c["archived"]}
        for key in tuple(self._views):
            if key[0] not in projects or (key[1] and key[:2] not in chats):
                self.forget(key)

    def _limit(self):
        # Count actual text changes, blocks and Qt history steps independently.
        # A tiny current draft can still have large deletions in its undo stack.
        docs = units = blocks = steps = quoted = 0
        for view in reversed(self._views.values()):
            size = sum(link.end - link.start for link, _ in view.quotes)
            if quoted + size > _QUOTED:
                view.quotes = ()
            else:
                quoted += size
            doc = view.doc
            if doc is None:
                continue
            count = doc.availableUndoSteps() + doc.availableRedoSteps() + int(doc.isRedoAvailable())
            if (docs == _DOCUMENTS or units + view.units > _UNITS
                    or blocks + doc.blockCount() > _BLOCKS or steps + count > _STEPS):
                view.release()
                continue
            docs += 1
            units += view.units
            blocks += doc.blockCount()
            steps += count

    def remember(self, key, record):
        c = self.composer
        box = c.input
        doc = box.document()
        if (not record["text"] and not doc.isUndoAvailable() and not doc.isRedoAvailable()):
            return
        doc.setParent(box)
        first = box.firstVisibleBlock()
        doc.documentLayout().blockBoundingRect(first)
        layout = first.layout()
        bar = box.verticalScrollBar()
        offset = min(max(0, bar.value() - first.firstLineNumber()), layout.lineCount() - 1)
        start = layout.lineAt(offset).textStart() if offset >= 0 else 0
        self.forget(key)
        self._views[key] = _View(
            record, first.position(), start, bar.isVisible(), box.viewport().rect().intersects(box.cursorRect()),
            c.quote_links.snapshot(key), doc,
            doc.revision(), max(self._units, doc.characterCount()))

    def load(self, key, record):
        c = self.composer
        box = c.input
        old = box.document()
        view = self._views.pop(key, None)
        while len(self._views) > _VIEWS:
            self.forget(next(iter(self._views)))
        self._limit()
        if view and (view.record is not record or
                     (view.doc is not None and view.revision != view.doc.revision())):
            view.release()
            view = None
        doc = view.doc if view else None
        if doc is None:
            doc = QTextDocument(box)
            doc.setDocumentLayout(QPlainTextDocumentLayout(doc))
            doc.setDefaultTextOption(old.defaultTextOption())
            doc.setDocumentMargin(old.documentMargin())
            doc.setPlainText(record["text"] if record else "")
            doc.setModified(False)
            self._units = doc.characterCount()
        else:
            self._units = view.units
        if doc.defaultFont() != old.defaultFont():
            doc.setDefaultFont(old.defaultFont())
        old.setParent(box)
        c.quote_links.watch(doc)
        with QSignalBlocker(box):
            policy = box.verticalScrollBarPolicy()
            if view and not view.bar and box.verticalScrollBar().isVisible():
                box.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            box.setDocument(doc)
            box.setVerticalScrollBarPolicy(policy)
        if not any(state.doc is old for state in self._views.values()):
            old.deleteLater()
        return view

    def reveal(self, view):
        if not view:
            return
        box = self.composer.input
        self.composer.quote_links.restore(view.quotes)
        doc = box.document()
        first = doc.findBlock(view.block)
        if first.isValid():
            doc.documentLayout().blockBoundingRect(first)
            line = first.layout().lineForTextPosition(view.offset)
            box.verticalScrollBar().setValue(first.firstLineNumber() + max(0, line.lineNumber()))
        # Layout may still show the outgoing single-line draft. Do not scroll
        # to a caret already within the height calculated for the new draft.
        target = box.viewport().rect()
        target.setHeight(box.maximumHeight())
        if view.visible and not target.intersects(box.cursorRect()):
            box.ensureCursorVisible()
