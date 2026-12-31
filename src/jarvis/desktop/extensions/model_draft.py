"""An isolated model question with an explicit, undoable return to one draft."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QLabel, QVBoxLayout
from shiboken6 import isValid

from ..chat.attachments import _Click
from ..i18n import bind, tr
from ..tasks._center_view import Button
from .models import Page, _MAX, _PROMPT
from .provider_view import AUTO


_CHANGED = "对话、输入或选区已变化，请重新提问。"
_EMPTY = "请先在“扩展”中的“模型接入”页面添加并启用模型。"
_HINT = "只发送下方的问题和在这里选择的图片。回答可插入原草稿，不会自动发给 Codex。"


def _origin(composer):
    """No text, files or chat data are copied into the question on open."""
    s, w, editor = composer.s, composer.w, composer.input
    chat = s.chat()
    if (not isValid(editor) or w.compose is not composer or w.s is not s or not s.pid
            or not s.online or s.authorization_lost or s.loading or s.switching_editor
            or s.missing_project or s.project().get("id") != s.pid
            or s.cid and (chat.get("project"), chat.get("id")) != (s.pid, s.cid)
            or composer._key != (s.pid, s.cid) or chat.get("archived") or composer._restoring
            or composer._cancelling or composer._resource_read or composer._paste_issue
            or editor.composing or editor.isReadOnly() or not editor.isEnabled() or not editor.isVisible()):
        return None
    doc, cursor = editor.document(), editor.textCursor()
    # Add/remove updates capacity before emitting replaced. Only a whole draft
    # replacement increments draft_context's attachment generation.
    return (composer.attachments.draft_context(), composer.attachments.capacity(), editor, doc, doc.revision(),
            (cursor.anchor(), cursor.position()))


class _Question(Page):
    """Reuse profile validation, destination review, image handling and cancellation."""

    title = "向其他模型提问"
    hint = _HINT

    def __init__(self, composer, origin, dialog):
        self._composer, self._origin, self._dialog = composer, origin, dialog
        self._grant = self._result = None
        self._applying = False
        super().__init__(composer.w, dialog)
        self._grant = self._context
        footer = QHBoxLayout()
        selected = composer.input.textCursor().hasSelection()
        self.load = Button("载入所选文字" if selected else "载入当前输入", "draft")
        self.load.setVisible(not composer.input.document().isEmpty())
        self.insert = Button("将回答插入草稿", "plus")
        close = Button("关闭", "x")
        footer.addWidget(self.load)
        footer.addStretch()
        footer.addWidget(close)
        footer.addWidget(self.insert)
        self.layout().addLayout(footer)
        _Click(self.load, self._question, self._load)
        _Click(self.insert, self._answer_target, self._insert)
        close.clicked.connect(dialog.reject)
        self.prompt.textChanged.connect(self._footer)
        for signal in (composer.input.cursorPositionChanged, composer.input.selectionChanged,
                       composer.input.textChanged, composer.attachments.replaced):
            signal.connect(self._changed)

    def _ready(self):
        return (super()._ready() and self._context == self._grant
                and self._same_source())

    def _same_source(self):
        return self._origin == _origin(self._composer)

    def _changed(self):
        # A connection interruption can outlive the HTTP response. Only rebind
        # an existing dialog to the very same registration and source editor.
        if self.closed or self._applying or not self.isVisible():
            return
        if not self._grant or self._registration() != self._grant[:-1]:
            return self._dialog.reject()
        current = self._session()
        if not current:
            return super()._changed()
        if current != self._grant:
            fresh = _origin(self._composer)
            if fresh and self._origin and fresh[1:] == self._origin[1:]:
                # draft_context also includes the connection epoch at [2].
                # Preserve project, chat, navigation and attachment generation.
                old, new = self._origin[0], fresh[0]
                if old == new or (len(old) == len(new) == 7
                                  and old[:2] == new[:2] and old[3:] == new[3:]):
                    self._origin, self._grant = fresh, current
        if current != self._grant or not self._same_source():
            self._dialog.reject()
            self.w.notify(tr(_CHANGED))
            return
        super()._changed()

    def _choices(self, selected):
        if selected != AUTO and selected not in self._profiles:
            selected = next((key for key, row in self._profiles.items() if row["enabled"]), "")
        super()._choices(selected)

    def _post(self, body, *, resend=False):
        if body["action"] in ("read", "ask", "cancel", "status"):
            super()._post(body, resend=resend)

    def _render(self):
        super()._render()
        for widget in (self.create, self.edit, self.remove, self.media):
            widget.hide()
        if self._revision is not None and not self.empty.isHidden():
            self.empty.setText(tr(_EMPTY))
        if hasattr(self, "insert"):
            self._footer()

    def _footer(self):
        self.load.setEnabled(bool(self._target()) and not self.panel.isHidden()
                             and self.prompt.document().isEmpty())
        self.insert.setEnabled(bool(self._answer_target()))

    def _load(self):
        if not self._target() or not self.prompt.document().isEmpty():
            return
        cursor = self._composer.input.textCursor()
        if cursor.hasSelection():
            text = cursor.selectedText().replace("\u2029", "\n").replace("\u2028", "\n")
        else:
            text = self._composer.text()
        if not text.strip() or len(text) > _MAX or "\0" in text:
            self._notice = _PROMPT
            return self._render()
        self._notice = ""
        self.prompt.insertPlainText(text)
        self.prompt.setFocus()
        self._render()

    def _answered(self, reply, request, key):
        super()._answered(reply, request, key)
        if not self._notice and not self.answer.document().isEmpty():
            self._result = self.answer.document(), self.answer.document().revision()

    def _answer_target(self):
        target = self._target()
        if target and (self.answer.document(), self.answer.document().revision()) == self._result:
            return target, self._result

    def _insert(self):
        if not self._answer_target():
            return
        text = self.answer.document().toRawText().replace("\u2029", "\n").replace("\u2028", "\n")
        self._applying = True
        try:
            if not self._composer.append_text(text, reuse_breaks=True):
                self._notice = "内容过长或包含无效字符"
                return self._render()
            self._dialog.accept()
            self._composer.focus_input()
            self._composer.input.ensureCursorVisible()
        finally:
            self._applying = False


def open_question(composer, revision, selection, *, page_type=_Question, **options):
    if QApplication.activeModalWidget():
        return
    origin = _origin(composer)
    if not origin or origin[-2:] != (revision, selection):
        composer.w.notify(tr(_CHANGED))
        return
    # A restored UTF-16 offset can split an emoji or a composed character.
    for position in selection:
        block = composer.input.document().findBlock(position)
        offset = position - block.position()
        if 0 < offset < block.length() - 1 and not block.layout().isValidCursorPosition(offset):
            composer.w.notify(tr("选区包含不完整的字符，请重新选择"))
            return
    dialog = QDialog(composer.w)
    dialog.setObjectName("modelQuestion")
    dialog.setSizeGripEnabled(True)
    bind(dialog, "windowTitle", page_type.title)
    area = dialog.screen().availableGeometry()
    dialog.resize(min(760, area.width() - 40), min(540, area.height() - 64))
    layout = QVBoxLayout(dialog)
    hint = QLabel()
    hint.setContentsMargins(10, 4, 10, 0)
    hint.setTextFormat(Qt.PlainText)
    hint.setWordWrap(True)
    bind(hint, "text", page_type.hint)
    layout.addWidget(hint)
    page = page_type(composer, origin, dialog, **options)
    layout.addWidget(page, 1)
    dialog.finished.connect(page.shutdown)
    dialog.finished.connect(dialog.deleteLater)
    if not page._grant:
        page.shutdown()
        dialog.deleteLater()
        composer.w.notify(tr("请在连接恢复并解锁后再提问。"))
        return
    dialog.open()
    return page
