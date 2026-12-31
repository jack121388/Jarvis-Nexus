"""Choose a local lesson without routing a draft or its attachments through an API."""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QScrollArea, QVBoxLayout, QWidget
from shiboken6 import isValid

from ..i18n import tr
from ..tasks._center_view import Button
from ..workflows._editor_fields import label
from . import lesson_files_engine as files
from . import lesson_model as model
from . import teaching
from .lesson_files_command import command
from .lesson_store import Library, identity
from .shell import open_extensions
from .teaching_common import TeachingError


_CHANGED = "对话或本机示范已变化，请重新选择。"
_BUSY = "请先处理扩展窗口中的编辑或未完成的操作，聊天输入已保留。"
_GUIDE = "仅在本机预览，确认后才会执行。请核对步骤，未列出的操作不会执行。"
_NONE = "找不到匹配的本机示范。可打开“教会 Jarvis”核对名称和参数。"
_FILE_REQUEST = re.compile(r"文件夹|目录|多选文件|单个文件|这个文件|这份文件|导入文件|视频|\b(?:videos?|folder|directory|files?)\b|"
                           r"(?<![a-z0-9_])(?:mp4|mov|m4v|txt|md|csv|tsv)\b|\binput\s*=", re.I)


@dataclass(frozen=True)
class _Match:
    items: list
    index: int
    summary: str


def _file_request(text, name):
    phrase = unicodedata.normalize("NFKC", text).casefold()
    if phrase == model.name_of(name):
        return False
    return (_FILE_REQUEST.search(phrase)
            or any(tr(label).casefold() in phrase for label in ("文件夹", "多选文件", "导入文件", "视频")))


def _matches(scope, text):
    # The two libraries each have a 'last lesson'. Do not infer one from the
    # other's order, or treat an unmatched video request as a toolbar action.
    available, issue = {}, ""
    for kind, validate in (("files", files.checked), ("apps", model.checked)):
        try:
            items = Library(kind, scope, validate).read()
            if len({model.name_of(row["name"]) for row in items}) != len(items):
                raise ValueError
        except (ValueError, OSError):
            issue = "无法读取本机示范，请检查文件和目录权限。"
            continue
        try:
            if kind == "files":
                pos, mode, (ext, *values) = command(items, text)
                choices = [tr(names[value]) for (_, names), value in zip(files.options(ext), values)]
                summary = "  ·  ".join([ext, *choices])
                if mode == "folder":
                    summary += "\n" + tr("可导入一个文件，或选择文件夹批量处理其中的 {} 文件。不含子文件夹。", ext)
            else:
                pos, _ = model.resolve(items, text)
                if _file_request(text, items[pos]["name"]):
                    continue
                summary = tr(teaching.APPS[items[pos]["app"]])
            model.safe_labels(items[pos]["name"], items[pos]["steps"])
        except TeachingError as error:
            if not issue and error.key != model.NO_MATCH:
                issue = error.key
            continue
        available[kind] = _Match(items, pos, summary)
    return available, issue


def _origin(composer):
    if not isValid(composer) or not isValid(composer.w) or not isValid(composer.input):
        return None
    w, s, editor = composer.w, composer.s, composer.input
    if (w.compose is not composer or not composer._workflow_ready() or composer._cancelling
            or s.missing_project or s.data.get("extensions") != 1 or not editor.isVisible()
            or not editor.isEnabled() or composer._picking() or s.project().get("id") != s.pid
            or s.cid and (s.chat().get("project"), s.chat().get("id")) != (s.pid, s.cid)):
        return None
    scope = identity(w)
    if scope:
        cursor = editor.textCursor()
        return (scope, composer.attachments.draft_context(), editor.document(), editor.document().revision(),
                cursor.anchor(), cursor.position(), composer._press_target(composer.send_button))


def _occupied(window):
    # Changing tabs hides the previous editor, which can cancel a job or clear
    # transient parameters. Never do this on behalf of a chat invocation.
    tool = window.tool_windows.get("extensions")
    if not tool:
        return False
    page = tool.pages.get("teach")
    if tool.isVisible() and tool.stack.currentWidget() is not page:
        return True
    if not page:
        return False
    a, f = page.apps, page.files
    if (a.job or a._modal or a._dirty or a.phrase.text() or a.batch.toPlainText()
            or a._retry_from is not None or f.job or f.modal or f.documents or f.command.text()
            or f.attempt and f.attempt.retryable):
        return True
    if f.mode == "saved":
        i = f.saved.currentIndex() - 1
        try:
            if (not 0 <= i < len(f.items) or f.name.text() != f.items[i]["name"]
                    or f._actions() != f.items[i]["steps"]):
                return True
        except TeachingError:
            return True
    elif f.mode and f.name.text():
        return True
    return bool(f.source or f.destination or f.base)


class _Choice(QDialog):
    def __init__(self, composer, origin, matches, issue, allow_chat):
        super().__init__(composer.w)
        self.setObjectName("lessonChoice")
        self.setWindowTitle(tr("选择本机示范"))
        self.setSizeGripEnabled(True)
        self.choice = None
        self.composer, self.origin = composer, origin
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(12)
        scroll = QScrollArea()
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        contents = QWidget()
        body = QVBoxLayout(contents)
        body.setContentsMargins(0, 0, 8, 0)
        body.setSpacing(8)
        body.addWidget(label(tr(_GUIDE if matches else issue or _NONE), muted=True, wrap_long=True))
        for kind, match in matches.items():
            name = match.items[match.index]["name"]
            heading = tr("文件示范" if kind == "files" else "应用示范") + "  ·  " + name
            body.addSpacing(4)
            body.addWidget(label(heading, heading=True, wrap_long=True))
            body.addWidget(label(match.summary, muted=True, wrap_long=True))
            go = self._action(kind, "预览示范", "play")
            go.setAccessibleName(tr("预览示范") + "  ·  " + heading)
            body.addWidget(go)
        if not matches:
            body.addWidget(self._action("teach", "教会 Jarvis", "play"))
        if allow_chat:
            body.addSpacing(4)
            body.addWidget(label(tr("选择发送给 Codex 时，原消息和附件会按当前对话设置发送。"),
                                 muted=True, wrap_long=True))
        body.addStretch()
        scroll.setWidget(contents)
        layout.addWidget(scroll, 1)
        footer = QHBoxLayout()
        if allow_chat:
            footer.addWidget(self._action("chat", "发送给 Codex", "send"))
        footer.addStretch()
        close = Button("取消", "x")
        close.setDefault(True)
        close.clicked.connect(self.reject)
        footer.addWidget(close)
        layout.addLayout(footer)
        close.setFocus()
        area = self.screen().availableGeometry()
        self.setMinimumSize(300, 170)
        width = min(504, area.width() - 40)
        height = body.minimumHeightForWidth(width - 54) + footer.sizeHint().height() + 50
        self.resize(width, min(max(185, height), area.height() - 70))
        for signal in (composer.s.changed, composer.input.textChanged, composer.input.selectionChanged,
                       composer.input.cursorPositionChanged, composer.attachments.replaced):
            signal.connect(self._changed)

    def _action(self, kind, text, glyph):
        button = Button(text, glyph)
        button.setObjectName("lesson_" + kind)
        button.clicked.connect(lambda: self._choose(kind))
        return button

    def _changed(self):
        if self.isVisible() and self.origin != _origin(self.composer):
            self.reject()
            w = self.composer.w
            if isValid(w) and not w._closed and not w._locked:
                w.notify(tr(_CHANGED))

    def _choose(self, kind):
        if self.isVisible() and self.origin == _origin(self.composer):
            self.choice = kind
            self.accept()
        else:
            self.reject()


def open_lesson(composer, text, *, allow_chat=False):
    """Return True only for an explicit request to send the unchanged ordinary chat."""
    if QApplication.activeModalWidget():
        return False
    w = composer.w
    origin = _origin(composer)
    if not origin:
        w.notify(tr("请等待设备授权和连接恢复"))
        return False
    kind = "teach"
    if text:
        matches, issue = _matches(origin[0], text)
        dialog = _Choice(composer, origin, matches, issue, allow_chat)
        accepted = dialog.exec() == QDialog.Accepted
        if not isValid(dialog):
            return False
        kind = dialog.choice
        dialog.deleteLater()
        if not accepted or not kind:
            return False
        if origin != _origin(composer):
            if isValid(w):
                w.notify(tr(_CHANGED))
            return False
        if kind == "chat":
            return bool(allow_chat)
    if _occupied(w):
        w.notify(tr(_BUSY))
        return False
    page = open_extensions(w)
    if not page or kind == "teach":
        return False
    if origin != _origin(composer) or _occupied(w):
        if isValid(w):
            w.notify(tr(_CHANGED))
        return False
    current, _ = _matches(origin[0], text)
    if not current.get(kind) or current[kind] != matches[kind]:
        w.notify(tr(_CHANGED))
        return False
    target = page.files if kind == "files" else page.apps
    page.tabs.setCurrentWidget(target)
    if kind == "files":
        ready = target._target() and target.items == current[kind].items and target._current()
    else:
        ready = target._ready() and target._items == current[kind].items
    if not ready or origin != _origin(composer):
        w.notify(tr(_CHANGED))
        return False
    target._invoke(prompt=text)
    return False
