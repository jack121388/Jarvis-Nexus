"""Bind a quote to the exact message and Qt selection the reader chose."""

import re
from dataclasses import dataclass, replace
from hashlib import sha256
from weakref import ref

from PySide6.QtCore import Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from ..i18n import labels, tr
from .attachments import _Click
from .selection_bar import SelectionBar


_NAMES = labels({"prompt": "提问", "answer": "回复", "proposal": "计划",
          "steer": "补充指令", "question": "执行问题", "reply": "执行回答"})


def source_text(turn, source, part):
    if source in ("question", "reply"):
        items = (item for reply in turn.get("replies", []) for item in reply.get("items", []))
        item = next((x for i, x in enumerate(items) if i == part), {})
        return item.get("answer" if source == "reply" else "question", "")
    if source == "steer":
        steers = turn.get("steers", [])
        return steers[part].get("text", "") if 0 <= part < len(steers) else ""
    return turn.get({"prompt": "text", "proposal": "proposed"}.get(source, source)) or ""


def excerpt_text(text, query):
    """Also identify the two display-only ellipses, if any."""
    hit = re.search(re.escape(query), text, re.I) if query else None
    if not hit:
        return "", 0, 0
    start, end = max(0, hit.start() - 48), hit.end() + 70
    left, right = int(start > 0), int(end < len(text))
    return "…" * left + text[start:end] + "…" * right, left, right


def _excerpt_cursor(cursor, left, right):
    last = cursor.document().characterCount() - 1 - right
    trimmed = QTextCursor(cursor)
    trimmed.setPosition(max(left, min(last, cursor.anchor())))
    trimmed.setPosition(max(left, min(last, cursor.position())), QTextCursor.MoveMode.KeepAnchor)
    return trimmed


def _body(row, source, part):
    if source == "steer":
        return row.prompts[part + 1].bubble if 0 <= part < len(row.prompts) - 1 else None
    return {"prompt": row.prompt.bubble, "answer": row.answer, "proposal": row.proposal}.get(source)


def _digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


def _prefix(cursor):
    # Closing a Markdown span can remove its opening marker and place an
    # identical word at the old Qt offset. Check the rendered prefix too.
    rendered = cursor.document().toRawText().encode("utf-16-le")
    return sha256(memoryview(rendered)[:2 * cursor.selectionStart()]).hexdigest()


@dataclass(frozen=True)
class _Origin:
    """No document, message body or widget is retained in a draft."""

    project: str
    chat: str
    navigation: int
    turn: str
    source: str
    part: int
    steer: str
    ordinal: int
    query: str
    length: int
    digest: str
    selected: str
    prefix: str
    # Preserve direction for partial columns in a table. Qt counts UTF-16 units.
    anchor: int
    position: int
    native: str
    ends_item: bool

    @property
    def start(self):
        return min(self.anchor, self.position)

    @property
    def end(self):
        return max(self.anchor, self.position)

    def label(self):
        name = _NAMES[self.source]
        if self.source in ("steer", "question", "reply"):
            name += f" {self.part + 1}"
        return tr("第 {} 轮", self.ordinal) + " · " + name + (tr(" · 搜索片段") if self.query else "")

    def matches(self, text):
        # New tokens may arrive while the menu is open. Never expand a quote.
        if len(text) > self.length and self.source == "answer" and self.start >= 0 and not self.query:
            text = text[:self.length]
        return len(text) == self.length and _digest(text) == self.digest


@dataclass(frozen=True)
class _Ticket:
    widget: ref
    origin: _Origin
    session: tuple
    draft: tuple


class _QuoteClick(_Click):
    def _activate(self):
        # Revalidate the original selection in apply(), allowing a stable
        # streaming prefix and explaining a changed draft instead of dropping it.
        if self.pressed is not None and self.parent().isVisible():
            self.invoke(self.pressed)


class QuoteActions:
    def __init__(self, view):
        self.view = view
        self.bar = SelectionBar(view)
        self._pending = None

    def bind(self, widget, row, source, part=0, *, excerpt=False):
        widget.quote_actions = self
        widget._quote_source = self.view.s.pid, row.cid, row.tid, source, part, excerpt

    def bind_button(self, button, widget, whole=True):
        # A mouse press must not end the composer's pending IME composition.
        button.setFocusPolicy(Qt.FocusPolicy.TabFocus)

        def activate(ticket):
            if ticket:
                self.apply(ticket)
            elif self._active(*widget._quote_source[:2]):
                self.view.w.notify(tr("请选择要引用的文字"))

        # None means no mouse press in _Click. Keep a failed press invalid on re-entry.
        _QuoteClick(button, lambda: self.capture(widget, whole=whole) or False, activate)

    def _active(self, project, chat):
        view = self.view
        w, s = view.w, view.s
        return (isValid(view) and project and chat and (project, chat) == (s.pid, s.cid)
                and chat == view.cid and not s.loading and not getattr(s, "authorization_lost", False)
                and not getattr(s, "_closed", False) and not getattr(w, "_closed", False)
                and not getattr(w, "_locked", False))

    def _session(self):
        s = self.view.s
        return id(s.api), getattr(s, "_binding", None), s.navigation

    def _draft(self):
        editor = getattr(self.view.w.compose, "input", None)
        if editor is None:
            return ()
        cursor = editor.textCursor()
        # A rejected send can restore a different document at the same revision and cursor.
        doc = editor.document()
        return doc, doc.revision(), cursor.anchor(), cursor.position()

    def _message(self, tid, source, part):
        row = self.view.rows.get(tid)
        turn = next((t for t in self.view.s.data.get("turns", ()) if t["id"] == tid), None)
        if not turn or not row or row.cid != self.view.cid:
            return "", ""
        text = source_text(turn, source, part)
        if not text or text != source_text(row.record, source, part):
            return "", ""
        if source == "steer":
            steer = turn["steers"][part].get("id")
            if not steer or steer != row.record["steers"][part].get("id"):
                return "", ""
            return text, steer
        return text, ""

    def _read(self, widget, whole):
        if (widget is None or not isValid(widget) or getattr(widget, "quote_actions", None) is not self
                or not widget.isVisible()):
            return None
        project, chat, tid, source, part, excerpt = widget._quote_source
        if not self._active(project, chat):
            return None
        raw, steer = self._message(tid, source, part)
        if not raw:
            return None
        row = self.view.rows[tid]
        query = ""
        if excerpt:
            hit = self.view._result
            if not hit or hit[2] is not widget or hit[0] != tid or tuple(hit[1][:2]) != (source, part):
                return None
            query = hit[1][2]
            preview, left, right = excerpt_text(raw, query)
            if not preview or widget._source != preview:
                return None
        elif _body(row, source, part) is not widget or widget._source != raw:
            return None
        cursor = widget.textCursor()
        if cursor.hasSelection() and not (whole and self.view.search_selection(widget)):
            selected = _excerpt_cursor(cursor, left, right) if excerpt else cursor
            ends_item = widget.ends_list_item(selected)
            text = widget.selected_text(selected, ends_item=ends_item)
            native = _digest(selected.selectedText())
            anchor, position = cursor.anchor(), cursor.position()
        elif whole and not excerpt:
            text, anchor, position = raw, -1, -1
            native, ends_item = "", False
        else:
            return None
        if not text.strip():
            return None
        prefix = _prefix(cursor) if source == "answer" and not excerpt and anchor >= 0 else ""
        origin = _Origin(project, chat, self.view.s.navigation, tid, source, part, steer, row.ordinal,
                         query, len(raw), _digest(raw), _digest(text), prefix, anchor, position,
                         native, ends_item)
        return origin, text, raw

    def capture(self, widget, whole=False):
        current = self._read(widget, whole)
        if current:
            return _Ticket(ref(widget), current[0], self._session(), self._draft())

    def _resolve(self, ticket):
        if not ticket or ticket.session != self._session():
            return None
        origin = ticket.origin
        current = self._read(ticket.widget(), origin.start < 0)
        if current:
            actual, text, raw = current
            if actual == origin or (origin.matches(raw) and
                                    replace(actual, digest=origin.digest, length=origin.length) == origin):
                return text

    def valid(self, ticket):
        return self._resolve(ticket) is not None

    def hide(self):
        self.bar.hide()

    def remember_selection(self, widget):
        project, chat, tid, *_ = widget._quote_source
        if self._active(project, chat) and widget.isVisible():
            self.view.remember_selection(widget, tid)

    def present(self, widget):
        ticket = self.capture(widget)
        if not ticket:
            self.hide()
            return
        self.view.remember_selection(widget, ticket.origin.turn)
        self.bar.show_for(widget, ticket, lambda: self.apply(ticket), lambda: self.copy(ticket))

    def copy(self, ticket):
        text = self._resolve(ticket)
        if text is None:
            return self._changed(ticket)
        self.hide()
        QApplication.clipboard().setText(text)
        self.view.finish_selection(ticket.widget())
        self.view.w.notify(tr("已复制"))
        return True

    def _changed(self, ticket):
        if (ticket and ticket.session == self._session()
                and self._active(ticket.origin.project, ticket.origin.chat)):
            self.view.w.notify(tr("原文或选区已变化，请重新选择"))
        return False

    def apply(self, ticket):
        text = self._resolve(ticket)
        if text is None:
            return self._changed(ticket)
        if ticket.draft != self._draft():
            self.view.w.notify(tr("草稿或光标位置已变化，请确认后重新引用"))
            return False
        self.hide()
        origin = ticket.origin
        inserted = self.view.w.compose.insert_quote(origin.label(), text, origin)
        if inserted:
            self.view.finish_selection(ticket.widget())
        return inserted

    def reveal(self, origin):
        if not isinstance(origin, _Origin) or not self._active(origin.project, origin.chat):
            return False
        view, s = self.view, self.view.s
        self._pending = None
        if (origin.turn not in view.rows and origin.turn in s.data.get("earlier", ())
                and s.online and not s.paging):
            view._reading_changed()
            view._pause_find()
            self._pending = origin, self._session(), view._reading_revision
            s.load_older(origin.turn)
            return True
        return self._reveal(origin)

    def refreshed(self):
        if not self._pending:
            return
        origin, session, revision = self._pending
        view = self.view
        if (session != self._session() or revision != view._reading_revision
                or not self._active(origin.project, origin.chat)
                or not view.w.compose.quote_links.tracks(origin)):
            self._pending = None
        elif not view.s.paging:
            self._pending = None
            self._reveal(origin)

    def _reveal(self, origin):
        view, tid = self.view, origin.turn
        view._ensure_target(tid)
        raw, steer = self._message(tid, origin.source, origin.part)
        if not raw or steer != origin.steer or not origin.matches(raw):
            view.w.notify(tr("原文已变化，无法准确定位"))
            return False
        row = view.rows[tid]
        if origin.query:
            view._clear_result()
            view._show_result(row, (origin.source, origin.part, origin.query), track=False)
            widget = view._result[2]
            widget.mark_match("")
        else:
            widget = _body(row, origin.source, origin.part)
            if not widget or widget._source != raw:
                return False
        cursor = QTextCursor(widget.document())
        if origin.start < 0:
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.setPosition(0, QTextCursor.MoveMode.KeepAnchor)
        else:
            if origin.end >= widget.document().characterCount():
                return False
            cursor.setPosition(origin.anchor)
            cursor.setPosition(origin.position, QTextCursor.MoveMode.KeepAnchor)
            if origin.query:
                _, left, right = excerpt_text(raw, origin.query)
                cursor = _excerpt_cursor(cursor, left, right)
            if (_digest(cursor.selectedText()) != origin.native
                    or _digest(widget.selected_text(cursor, ends_item=origin.ends_item)) != origin.selected
                    or origin.prefix and _prefix(cursor) != origin.prefix):
                view.w.notify(tr("原文排版已变化，无法准确定位"))
                return False
        self.hide()
        view._reading_changed()
        view._pause_find()
        view._clear_match()
        if not origin.query:
            view._clear_result()
        widget.restore_selection(cursor, ends_item=origin.ends_item)
        view._track_hit(tid, widget)
        return True
