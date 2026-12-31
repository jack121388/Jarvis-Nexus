"""A completed reply can be reviewed in a separate, single-use model question."""
import re

from PySide6.QtGui import QTextFormat
from shiboken6 import isValid

from ..design import icon
from ..i18n import bind, tr
from ..tasks._center_view import Caption, _result_sections
from .model_draft import _Question, open_question
from .models import _MAX, _PROMPT
from .provider_view import AUTO, CAPABILITIES, _SECRET


_CAPS = ("text", "code")
_REQUEST = "请复核以下回复，指出错误或遗漏，说明依据并给出修改建议。"
_MANUAL = "建议使用“{}”。请在上方选择本次复核使用的模型。"
_EMPTY = "请在“扩展”中的“模型接入”页面启用支持文本或代码的模型。"
_SENSITIVE = "内容中可能含有密钥，请移除后再发送。"
_PRIVATE = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")


def _binding(s):
    pair = s.data.get("pairedDevice")
    return (s.data.get("desktopScope"), s.data.get("device"),
            pair.get("binding") if isinstance(pair, dict) else None)


def offer(row, menu, choices):
    """Capture a quote ticket. Never expand a partial selection to a whole reply."""
    quotes, s = row.owner.quotes, row.w.s
    cursor = row.answer.textCursor()
    selected = cursor.hasSelection()
    if selected:
        # Restored offsets can cut a surrogate pair or a composed character.
        for position in (cursor.anchor(), cursor.position()):
            block = cursor.document().findBlock(position)
            offset = position - block.position()
            if 0 < offset < block.length() - 1 and not block.layout().isValidCursorPosition(offset):
                return
    ticket = quotes.capture(row.answer, whole=not selected)
    if not ticket or ticket.origin.source != "answer" or not ticket.draft:
        return
    binding = _binding(s)

    def open_review():
        if (s.data.get("extensions") != 1 or _binding(s) != binding
                or quotes._draft() != ticket.draft or not _current(quotes, ticket)):
            row.w.notify(tr("原文或选区已变化，请重新选择"))
            return
        text = quotes._resolve(ticket)
        if not text or "\0" in text:
            row.w.notify(tr("原文或选区已变化，请重新选择"))
            return
        if len(text) > _MAX:
            row.w.notify(tr("回复过长，请选中一段文字再复核。"))
            return
        quotes.hide()
        _, revision, anchor, position = ticket.draft
        open_question(row.w.compose, revision, (anchor, position), page_type=_Review,
                      quotes=quotes, ticket=ticket, text=text)

    label = "用其他模型复核所选文字…" if selected else "用其他模型复核整条回复…"
    choices[menu.addAction(icon("model", 16), tr(label))] = open_review


def _current(quotes, ticket):
    """A completed reply cannot gain even a streaming suffix under an open review."""
    origin, widget = ticket.origin, ticket.widget()
    if not widget or not isValid(widget) or not widget.isVisible() or quotes._session() != ticket.session:
        return False
    row = quotes.view.rows.get(origin.turn)
    if not row or row.answer is not widget or row.record.get("state") != "done":
        return False
    turn = next((t for t in quotes.view.s.data.get("turns", ()) if t["id"] == origin.turn), None)
    if (not turn or turn.get("state") != "done" or turn.get("error") or not widget._source
            or turn.get("answer") != widget._source or row.record.get("answer") != widget._source
            or len(widget._source) != origin.length):
        return False
    cursor = widget.textCursor()
    if origin.start < 0:
        return not cursor.hasSelection()
    return (cursor.anchor(), cursor.position()) == (origin.anchor, origin.position)


def _suggestion(ticket, text):
    # This is a local suggestion. A reply cannot name a provider or grant access.
    if ticket.origin.start >= 0:
        block = ticket.widget().document().findBlock(ticket.origin.start)
        while block.isValid() and block.position() < ticket.origin.end:
            if block.blockFormat().stringProperty(QTextFormat.Property.BlockCodeFence):
                return "code"
            block = block.next()
    return "code" if any(fence and value.strip() for fence, value in _result_sections(text)) else "text"


class _Review(_Question):
    title = "用其他模型复核回复"
    hint = "发送前请核对下方文字并移除敏感信息。复核结果可手动插入草稿。"
    send_detail = "仅发送预览中的文字，不附带其余对话、草稿或文件。服务商可能收费。"

    def __init__(self, composer, origin, dialog, *, quotes, ticket, text):
        self._quotes, self._ticket = quotes, ticket
        self._raw = ticket.widget()._source
        self._preferred = _suggestion(ticket, text)
        self._first_read = True
        super().__init__(composer, origin, dialog)
        self.problem = Caption()
        self.layout().insertWidget(3, self.problem)
        for field in ("text", "toolTip", "accessibleName"):
            bind(self.load, field, "重新载入复核内容")
        self.load.show()
        ticket.widget().selectionChanged.connect(self._changed)
        self._prefill(text)

    def _same_source(self):
        return (super()._same_source() and _current(self._quotes, self._ticket)
                and self._ticket.widget()._source == self._raw)

    def _prefill(self, text):
        self.prompt.setPlainText(tr(_REQUEST) + "\n\n" + text)

    def _load(self):
        if self._target() and self.prompt.document().isEmpty():
            text = self._quotes._resolve(self._ticket)
            if text:
                self._result = None
                self.answer.clear()
                self._prefill(text)
                self._render()
                self.prompt.setFocus()

    def _choices(self, selected):
        rows = [p for p in self._profiles.values() if p["enabled"]
                and any(cap in p["capabilities"] for cap in _CAPS)]
        entries = [("", tr("选择模型"), "")]
        automatic = [p for p in rows if p["automatic"]]
        if automatic:
            entries.append((AUTO, tr("按能力自动选择"), "auto"))
        entries.extend((p["id"], p["name"] + " · " + p["model"], "model") for p in rows)
        if self._revision is not None and (self._first_read or selected == AUTO):
            # A refresh must not silently change an automatic review's capability.
            required = self.capability.currentData() or self._preferred
            selected = AUTO if any(required in p["capabilities"] for p in automatic) else ""
            self._first_read = False
        self.models.fill(entries, selected)
        self._capabilities()

    def _capabilities(self):
        rows = self._eligible() if self.models.currentData() == AUTO else [self._profile()]
        entries = [(cap, tr(CAPABILITIES[cap]), "") for cap in _CAPS
                   if any(p and cap in p["capabilities"] for p in rows)]
        self.capability.fill(entries, self.capability.currentData() or self._preferred)

    def _prompt_text(self):
        # Unlike toPlainText(), preserve non-breaking spaces in code and prose.
        return self.prompt.document().toRawText().replace("\u2029", "\n")

    def _problem(self):
        text = self._prompt_text()
        if len(text) > _MAX or "\0" in text:
            return _PROMPT
        if _SECRET.search(text) or _PRIVATE.search(text):
            return _SENSITIVE
        return ""

    def _can_send(self):
        return (self.capability.currentData() in _CAPS and not self._picture
                and super()._can_send() and not self._problem())

    def _scope(self):
        local = self._profile()["endpoint"].startswith("http://")
        return tr("Jarvis 服务器本机" if local else "云端接口")

    def _confirm(self, title, subject, proceed, detail):
        subject = self._scope() + "\n" + subject + " · " + tr("共 {} 个字符", len(self._prompt_text()))
        return super()._confirm(title, subject, proceed, detail)

    def _typed(self):
        super()._typed()
        if hasattr(self, "problem"):
            self.problem.setText(tr(self._problem()))
            self.problem.setVisible(bool(self.problem.text()))

    def _render(self):
        super()._render()
        self.answer.setVisible(not self.answer.document().isEmpty())
        if self._profile():
            self.destination.setText(self._scope() + " · " + self.destination.text())
        elif self._revision is not None:
            manual = self.models.count() > 1
            self.models.setEnabled(manual and bool(self._target()))
            self.empty.setText(tr(_EMPTY))
            if manual:
                self.empty.hide()
                self.panel.show()
                self.prompt.setEnabled(bool(self._target()))
                if not self._pending and not self._notice:
                    self.notice.setText(tr(_MANUAL, tr(CAPABILITIES[self._preferred])))
                    self.notice.show()
                if hasattr(self, "insert"):
                    self._footer()
