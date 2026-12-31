"""One-shot model questions. Never read a Codex conversation, draft or workspace."""
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

from PySide6.QtCore import QObject, QThreadPool, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut, QTextOption
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QLabel, QPlainTextEdit, QSizePolicy, QSplitter,
    QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ...resources import model_privacy
from ..chat.attachments import _Click
from ..design import confirm_action, protect_ime
from ..i18n import bind, tr
from ..remote.access import scope_of
from ..tasks._center_view import Button, Caption
from ..workflows._flow_panel import control
from ._media import MediaDialog
from .provider_view import AUTO, CAPABILITIES, LIMIT, Editor, Menu, catalog, image_file


_MAX = model_privacy.PROMPT_LIMIT
_BAD = "服务器未返回有效回执"
_CONFLICT = "模型配置已更新，请刷新后重试"
_STOPPED = "已停止等待模型回复，已发送的问题可能仍会计费"
_PROMPT = "请输入不超过 16000 个字符的问题"
_SENSITIVE = "内容中可能含有密钥，请移除后再发送。"
_KEY = "请核对 API 密钥，并确保其他字段不含密钥"
_IMAGE = "请提供一张不超过 3 MiB 的 PNG 或 JPEG 图片"
_CONFIRM = "只发送本次问题和所选图片，不包含 Codex 对话。服务商可能收费。"
_PENDING = "上次提问仍在处理中。请稍后查询，无需再次发送。"
_UNKNOWN = "上次提问结果未知，可能已收费。可再次查询或核实后重新发送。"
_CHECK_FAILED = "未能核实结果，上次提问可能已收费。请稍后再查，本次没有重新发送。"
_REPEAT = "上次提问可能已被处理并收费。再次发送可能重复计费。"
_ERRORS = (
    _CONFLICT, _PROMPT, _SENSITIVE, "当前请求较多，请稍后再试", "设备未获授权或连接已更新，请重新连接",
    "无法连接 Jarvis，请检查网络和设备连接", "请核对模型名称、编号和用途",
    "请填写公共 HTTPS 模型接口，或指定端口的服务器本机 HTTP 接口",
    _KEY, "最多可配置 32 个模型",
    "接口地址已变化，请重新输入或清除密钥", "模型未启用或用途不符，请重新选择",
    _IMAGE, "模型请求较多，请稍后再试",
    "无法访问模型私有配置，请检查服务器存储权限", "已接收或取消过这次提问，请检查结果后再决定是否重新发送",
    _STOPPED, "已有问题等待模型回复，请先停止或等待完成", "无法连接模型服务或请求未完成，请核对接口和网络",
    "模型响应超时，请检查结果后再决定是否重新发送", "模型接口没有解析到安全的公共地址",
    "模型服务已限流，请检查额度或稍后再试", "模型服务拒绝访问，请核对密钥和模型权限",
    "模型服务未接受请求，请核对接口、模型编号和用途", "模型没有返回有效的文本回答",
)


@dataclass(frozen=True)
class _Receipt:
    request: str
    model: str
    draft: tuple


def _editor(title, *, readonly=False):
    field = QPlainTextEdit()
    field.setReadOnly(readonly)
    field.setTabChangesFocus(True)
    field.setAcceptDrops(False)
    field.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
    field.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    field.setMinimumHeight(2 * field.fontMetrics().lineSpacing() + 22)
    bind(field, "accessibleName", title)
    if readonly:
        field.setStyleSheet("QPlainTextEdit:!focus { border-color: transparent; background: transparent; }")
    else:
        protect_ime(field)
    return field


def _destination(profile):
    return "\n".join(profile[field] for field in ("name", "model", "endpoint"))


class Page(QWidget):
    _image_ready = Signal(object, object, str)
    send_detail = _CONFIRM

    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.w, self.s = window, window.s
        self.closed = self._modal = False
        self._context = self._session()
        self._revision = self._pending = self._picture = self._loading = None
        self._resume = self._receipt = None
        self._running = False
        self._profiles = {}
        self._media_dialog = self._media_receipt = None
        self._notice = self._issue = ""
        self._generation = 0

        column = QVBoxLayout(self)
        column.setContentsMargins(10, 8, 10, 8)
        column.setSpacing(7)
        header = QHBoxLayout()
        self.models = Menu("选择模型")
        self.models.currentIndexChanged.connect(self._select)
        self.edit = control("edit", "编辑模型")
        self.remove = control("trash", "删除模型")
        self.reload = control("refresh", "刷新", self.refresh)
        self.create = Button("添加模型", "plus")
        self.media = Button("OmniGen 图片与视频", "image")
        _Click(self.media, self._media_target, self._open_media)
        _Click(self.edit, self._manual, lambda: self._edit(True))
        _Click(self.remove, self._manual, self._remove)
        _Click(self.create, self._target, self._edit)
        header.addWidget(self.models, 1)
        for button in (self.edit, self.remove, self.reload, self.create, self.media):
            header.addWidget(button)
        column.addLayout(header)
        self.destination = Caption(muted=True)
        column.addWidget(self.destination)
        self.notice = Caption()
        self.notice.setObjectName("notice")
        column.addWidget(self.notice)
        self.problem = Caption()
        column.addWidget(self.problem)

        self.empty = QLabel()
        self.empty.setTextFormat(Qt.PlainText)
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setContentsMargins(26, 8, 26, 8)
        self.empty.setProperty("muted", True)
        self.empty.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        column.addWidget(self.empty, 1)
        self.panel = QSplitter(Qt.Vertical)
        self.panel.setChildrenCollapsible(False)
        self.answer = _editor("回答", readonly=True)
        self.prompt = _editor("提问")
        bind(self.prompt, "placeholderText", _PROMPT)
        self.prompt.textChanged.connect(self._typed)
        self.panel.addWidget(self.answer)
        self.panel.addWidget(self.prompt)
        self.panel.setSizes([400, 85])
        self.panel.setStretchFactor(0, 1)
        self.panel.setStretchFactor(1, 0)
        column.addWidget(self.panel, 1)

        self.actions = QWidget()
        actions = QHBoxLayout(self.actions)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(6)
        self.capability = Menu("模型能力")
        self.capability.setMaximumWidth(230)
        self.capability.currentIndexChanged.connect(self._switch)
        self.attach = Button("添加图片", "image")
        self.filename = Caption(muted=True)
        self.detach = control("x", "移除图片")
        self.count = Caption(muted=True)
        self.count.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self.clear = control("restore", "清空", self._clear)
        self.send = Button("发送", "send", "bg")
        self.send.setProperty("primary", True)
        self.query = Button("查询结果", "refresh")
        self.resend = Button("重新发送", "send")
        self.stop = Button("取消", "stop", "error")
        _Click(self.attach, self._question, self._attach)
        _Click(self.detach, self._question, self._detach)
        _Click(self.send, self._question, self._ask)
        _Click(self.query, self._question, self._query)
        _Click(self.resend, self._question, lambda: self._query(resend=True))
        _Click(self.stop, self._active_ask, self._cancel)
        actions.addWidget(self.capability, 2)
        actions.addWidget(self.attach)
        actions.addWidget(self.filename, 3)
        for widget in (self.detach, self.count, self.clear, self.send, self.query, self.resend, self.stop):
            actions.addWidget(widget)
        column.addWidget(self.actions)
        shortcut = QShortcut(QKeySequence(QKeySequence.Refresh), self)
        shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        shortcut.activated.connect(self.refresh)
        self._connection = self.s.changed.connect(self._changed)
        self._image_ready.connect(self._prepared, Qt.QueuedConnection)
        self.refresh_language()

    def _registration(self):
        s = self.s
        if (self.closed or self.w.s is not s or s.authorization_lost
                or not isinstance(s.api.token, str) or not s.api.token
                or getattr(s.api, "_closed", False) or getattr(s, "_closed", False)
                or getattr(self.w, "_closed", False) or getattr(self.w, "_locked", False)):
            return None
        data = s.data
        scope, device = scope_of(data), data.get("device")
        identity = s.api.base, device, data.get("initialProject")
        if (scope and data.get("extensions") == 1 and all(identity) and device in ("windows", "mac")
                and getattr(s, "_binding", identity) == identity):
            pair = data.get("pairedDevice")
            registration = pair.get("binding") if isinstance(pair, dict) else None
            return s.api, identity, scope, registration, sha256(s.api.token.encode()).digest()

    def _session(self):
        grant = self._registration()
        if grant and self.s.online:
            return (*grant, self.s.connection_epoch)

    def showEvent(self, event):
        super().showEvent(event)
        if not event.spontaneous():
            self.refresh()

    def hideEvent(self, event):
        if not self.closed and not event.spontaneous():
            self._forget()
        super().hideEvent(event)

    def _changed(self):
        if not self.closed and (self._session() != self._context
                                or self._resume and self._resume != self._registration()):
            self.refresh()

    def _forget(self):
        ask = self._active_ask()
        current = self._session()
        if (self.s.authorization_lost or self.w.s is not self.s
                or self._media_receipt and current and self._media_receipt[0] != current[:-1]):
            self._media_receipt = None
        self._context = self._revision = self._pending = self._resume = None
        self._profiles.clear()
        self._clear()
        self._choices("")
        self._render()
        self._dismiss()
        if ask:
            self.s.api.post("models", dict(action="cancel", requestId=ask), None, lambda _: None)

    def _dismiss(self):
        if self._modal:
            for dialog in self.findChildren(QDialog):
                if isValid(dialog) and dialog.isVisible():
                    dialog.reject()

    def _transition(self, current):
        grant = self._context[:-1] if self._context else self._resume
        if grant and grant == self._registration() and self.isVisible():
            # A transport epoch ended. Drop the callbacks, not the draft or
            # receipt. Never carry these across an enrollment or token change.
            self._resume = grant
            self._pending = self._context = self._loading = None
            self.answer.clear()
            self._dismiss()
        else:
            self._forget()
        self._context = current
        if current:
            self._resume = None

    def shutdown(self):
        if not self.closed:
            QObject.disconnect(self._connection)
            self._forget()
            self._media_receipt = None
            self.closed = True

    def _ready(self):
        return bool(self._context and self._context == self._session()
                    and self.isVisible() and not self._pending and not self._modal)

    def _target(self):
        if self._ready() and self._revision is not None:
            return self._context, self._revision, self.models.currentData()

    def _media_target(self):
        if self._ready():
            return self._context

    def _open_media(self):
        context = self._media_target()
        if not context:
            return
        self._modal = True
        self._render()
        dialog = self._media_dialog = MediaDialog(self, context)

        def finished():
            if isValid(self) and self._media_dialog is dialog:
                self._media_dialog = None
                # A disappearing page already invalidated its context. Do not refresh it.
                if self._context is None:
                    self._modal = False
                else:
                    self._end_modal()
            if isValid(dialog):
                dialog.deleteLater()

        dialog.finished.connect(finished)
        dialog.open()

    def _question(self):
        target = self._target()
        if target:
            return target, self._draft(), self._receipt, self._running

    def _draft(self):
        return self._generation, self.capability.currentData(), self.prompt.document().revision()

    def _manual(self):
        if self.models.currentData() in self._profiles:
            return self._target()

    def _active_ask(self):
        if (self._pending and self._pending[0] == "ask" and self._context == self._session()):
            return self._pending[1]
        if self._running and self._receipt and self._ready():
            return self._receipt.request

    def _eligible(self):
        return [row for row in self._profiles.values() if row["enabled"] and row["automatic"]]

    def _profile(self):
        key = self.models.currentData()
        if key == AUTO:
            cap = self.capability.currentData()
            return next((row for row in self._eligible() if cap in row["capabilities"]), None)
        return self._profiles.get(key)

    def _choices(self, selected):
        items = []
        for key, row in self._profiles.items():
            text = " · ".join((row["name"], row["model"]))
            if not row["enabled"]:
                text = tr("已停用") + " · " + text
            items.append((key, text, "model"))
        if self._eligible():
            items.append((AUTO, tr("按能力自动选择"), "auto"))
        self.models.fill(items or [("", tr("选择模型"), "")], selected)
        self._capabilities()

    def _capabilities(self):
        rows = self._eligible() if self.models.currentData() == AUTO else [self._profile()]
        supported = {cap for row in rows if row for cap in row["capabilities"]}
        entries = [(key, tr(label), "") for key, label in CAPABILITIES.items() if key in supported]
        self.capability.fill(entries, self.capability.currentData())

    def refresh_language(self):
        self._choices(self.models.currentData())
        if self._media_dialog is not None:
            self._media_dialog.refresh_language()
        self._render()

    def refresh_theme(self):
        self.answer.viewport().update()
        self.prompt.viewport().update()

    def _select(self):
        self._capabilities()
        self._switch()

    def _switch(self):
        self.answer.clear()
        self._detach()

    def _detach(self):
        self._generation += 1
        self._loading = self._picture = None
        if not self._receipt:
            self._notice = ""
        self._render()

    def _clear(self):
        self._receipt = None
        self._issue = ""
        self._running = False
        self.answer.clear()
        self.prompt.clear()
        self._detach()

    def _prompt_text(self):
        return self.prompt.toPlainText()

    def _sensitive(self, text):
        token = self.s.api.token
        return model_privacy.sensitive(text) or isinstance(token, str) and model_privacy.contains_key(token, text)

    def _problem(self):
        text = self._prompt_text()
        if model_privacy.malformed(text):
            return _PROMPT
        if self._sensitive(text):
            return _SENSITIVE
        if self._picture and not model_privacy.image_shape(self._picture[1]):
            return _IMAGE
        return ""

    def _typed(self):
        self.count.setText(f"{len(self._prompt_text())} / {_MAX}")
        ready = self._can_send()
        self.problem.setText("" if ready else tr(self._problem()))
        self.problem.setVisible(bool(self.problem.text()))
        self.send.setEnabled(ready and not self._receipt)
        self.resend.setEnabled(ready and bool(self._receipt) and not self._running)
        self.clear.setEnabled(bool(self._target()) and not self._running and (
            not self.prompt.document().isEmpty() or not self.answer.document().isEmpty()
            or bool(self._picture or self._loading or self._receipt)))

    def _can_send(self):
        row, cap = self._profile(), self.capability.currentData()
        if (not self._target() or not row or not row["enabled"] or cap not in row["capabilities"]
                or self._loading or bool(self._picture) != (cap == "vision")):
            return False
        return bool(self._prompt_text().strip()) and not self._problem()

    def _render(self):
        row = self._profile()
        active = bool(self._target())
        usable = bool(self._context and row and row["enabled"])
        loading = bool(self._loading)
        vision = self.capability.currentData() == "vision"
        operation = self._pending[0] if self._pending else ""
        self.panel.setVisible(usable)
        self.actions.setVisible(usable)
        self.empty.setVisible(not usable)
        self.reload.setEnabled(self._ready())
        self.media.setEnabled(bool(self._media_target()))
        self.create.setEnabled(active and len(self._profiles) < LIMIT)
        self.models.setEnabled(active and bool(self._profiles) and not self._receipt)
        self.edit.setVisible(bool(self._profiles))
        self.remove.setVisible(bool(self._profiles))
        self.edit.setEnabled(bool(self._manual()))
        self.remove.setEnabled(bool(self._manual()))
        self.capability.setEnabled(active and usable and not self._receipt and self.capability.count() > 1)
        self.prompt.setEnabled(active and usable)
        self.attach.setVisible(vision and not self._picture)
        self.attach.setEnabled(active and usable and not loading)
        self.filename.setText((self._picture[0] or tr("图片")) if self._picture else "")
        self.detach.setVisible(bool(self._picture or loading))
        self.detach.setEnabled(active)
        waiting = operation in ("ask", "cancel")
        unresolved = bool(self._receipt and not waiting)
        self.send.setVisible(not self._receipt and not waiting)
        self.query.setVisible(unresolved)
        self.query.setEnabled(active and unresolved)
        self.resend.setVisible(unresolved and not self._running)
        self.stop.setVisible(waiting or self._running)
        self.stop.setEnabled(bool(self._active_ask()))
        self._typed()
        message = self._notice
        if self._receipt and not message:
            message = _PENDING if self._running else _UNKNOWN
        if not self._context:
            message = "等待服务器连接"
        elif operation:
            message = {"read": "刷新中…", "ask": "等待模型回答…", "cancel": "正在取消…",
                       "status": "正在查询上次提问的结果…",
                       "save": "正在保存…", "remove": "正在确认操作结果…"}[operation]
        elif loading:
            message = "正在读取图片…"
        self.notice.setVisible(bool(message))
        description = tr(message)
        if message in (_UNKNOWN, _CHECK_FAILED) and self._issue:
            description += " · " + tr(self._issue)
        self.notice.setText(description)
        if row and self._context:
            details = row["endpoint"]
            if self.models.currentData() == AUTO:
                details = " · ".join((row["name"], row["model"], details))
            self.destination.setText(details)
        else:
            self.destination.clear()
        self.destination.setVisible(bool(row and self._context))
        if self._revision is None or not self._context:
            hint = ""
        elif not row:
            hint = "添加兼容 OpenAI 的云端或本地模型。此处的提问独立于 Codex 对话。"
        elif not usable:
            hint = "此模型已停用。编辑模型并启用后即可提问。"
        elif vision and not self._picture:
            hint = _IMAGE
        else:
            hint = self.send_detail
        self.empty.setText(tr(hint) if not usable else "")
        self.answer.setPlaceholderText(tr(hint) if usable else "")

    def refresh(self):
        if self.closed:
            return
        current = self._session()
        if self._context != current or self._resume and self._resume != self._registration():
            self._transition(current)
        if self._modal:
            return
        if self._ready():
            self._post({"action": "read"})
        else:
            self._render()

    def _end_modal(self):
        self._modal = False
        if isValid(self) and not self.closed and self.isVisible():
            if self._context != self._session():
                self.refresh()
            else:
                self._render()

    def _edit(self, existing=False):
        target = self._manual() if existing else self._target()
        if not target or not existing and len(self._profiles) >= LIMIT:
            return
        self._modal = True
        try:
            dialog = Editor(self, self._profile() if existing else {})
            accepted = dialog.exec() == QDialog.Accepted
        finally:
            self._end_modal()
        if not isValid(dialog):
            return
        try:
            if accepted and isValid(self) and target == self._target():
                self._post(dict(action="save", revision=self._revision, **dialog.take_changes()))
        finally:
            if isValid(dialog):
                dialog.secret.setText("")
                dialog.deleteLater()

    def _confirm(self, title, subject, proceed, detail):
        self._modal = True
        try:
            approved = confirm_action(self, tr(title), subject, tr(proceed), detail=tr(detail))
        finally:
            self._end_modal()
        return approved and isValid(self)

    def _remove(self):
        target = self._manual()
        row = self._profile()
        if (target and self._confirm("删除模型", _destination(row), "删除",
                                     "将从 Jarvis 服务器删除此模型配置及其密钥。")
                and target == self._manual()):
            self._post(dict(action="remove", revision=self._revision, id=row["id"]))

    def _attach(self):
        target = self._question()
        if not target or self.capability.currentData() != "vision" or self._loading:
            return
        self._modal = True
        try:
            path, _ = QFileDialog.getOpenFileName(self, tr("添加图片"), "", "PNG / JPEG (*.png *.jpg *.jpeg)")
        finally:
            self._end_modal()
        if not path or not isValid(self) or target != self._question():
            return
        ticket = self._loading = object()
        self._render()

        def prepare():
            result, message = None, ""
            try:
                result = image_file(path)
            except (OSError, ValueError, TypeError, RuntimeError, MemoryError) as exc:
                message = next((k for k in ("附件只支持普通文件，请勿选择文件夹或链接", "图片内容无效",
                                           _IMAGE, "当前请求较多，请稍后再试")
                                if str(exc) == k), "无法读取图片")
            try:
                self._image_ready.emit(ticket, result, message)
            except RuntimeError:
                pass  # The session window may already be gone.

        QThreadPool.globalInstance().start(prepare)

    def _prepared(self, ticket, picture, message):
        if self.closed or self._loading is not ticket:
            return
        if self._context != self._session():
            return self._changed()
        self._loading = None
        if picture and not model_privacy.clean_image(picture[1]):
            picture, message = None, _IMAGE
        elif picture and self._sensitive(picture[0]):
            # Filenames are local display hints and never part of a model request.
            picture = "", picture[1]
        self._picture, self._notice = picture, message
        self._generation += 1
        self._render()

    def _ask(self, *, resend=False):
        if self._receipt and not resend:
            return self._query()
        if resend and (not self._receipt or self._running):
            return
        if not self._can_send():
            return
        target, row = self._question(), self._profile()
        subject = _destination(row) + "\n" + self.capability.currentText()
        if self._picture:
            subject += " · " + (self._picture[0] or tr("图片"))
        if resend:
            subject += "\n\n" + tr(_REPEAT)
        if (not self._confirm("确认重新发送" if resend else "确认本次发送", subject,
                              "仍要重新发送" if resend else "发送", self.send_detail)
                or target != self._question() or not self._can_send()):
            return
        body = dict(action="ask", revision=self._revision, id=row["id"], automatic=self.models.currentData() == AUTO,
                    capability=self.capability.currentData(), requestId=uuid4().hex,
                    prompt=self._prompt_text(), confirmed=True)
        if self._picture:
            body["image"] = dict(self._picture[1])
        self.answer.clear()
        self._post(body)

    def _query(self, *, resend=False):
        if self._receipt and self._ready() and (not resend or self._can_send()):
            self._post(dict(action="status", requestId=self._receipt.request), resend=resend)

    def _cancel(self):
        request = self._active_ask()
        if request:
            self._pending = None  # A late answer must not replace a cancellation.
            self._post(dict(action="cancel", requestId=request))

    def _post(self, body, *, resend=False):
        """Callbacks retain identifiers, never the request body or credentials."""
        if not self._ready():
            return
        action, request = body["action"], body.get("requestId")
        key = body.get("id", body.get("profile", {}).get("id"))
        previous = self._receipt if action == "ask" else None
        if action == "ask":
            # Check the actual outbound snapshot before creating a receipt.
            # Keep binary parsing off the per-keystroke validation path.
            if not self._can_send() or body.get("prompt") != self._prompt_text():
                return
            if (("image" in body) != bool(self._picture) or self._picture
                    and (body["image"] != self._picture[1] or not model_privacy.clean_image(body["image"]))):
                self._notice = _IMAGE
                return self._render()
            self._issue = ""
            self._receipt = _Receipt(request, key, self._draft())
        target = self._question() if resend else None
        ticket = self._pending = (action, request, object())
        self._notice = ""
        self._render()

        def finish(reply=None, error=None):
            if not isValid(self) or self.closed or self._pending is not ticket:
                return
            if self._context != self._session():
                return self._changed()
            self._pending = None
            if getattr(error, "status", None) == 403:
                self._running = False
                return self._forget()
            if action == "cancel":
                self._running = False
                if isinstance(reply, dict) and reply.get("cancelled") is True:
                    self._receipt = None
                    self._notice = _STOPPED
                else:
                    self._notice = "停止请求未获确认，服务商仍可能处理并收费。"
            elif action == "status":
                self._checked(reply, request, target, error)
            elif action == "ask":
                if error is None:
                    self._answered(reply, request, key)
                else:
                    self._failed(action, error)
                    if getattr(error, "status", None) == 400 and self._notice in (_KEY, _SENSITIVE, _IMAGE):
                        # These validation failures precede reservation. A rejected
                        # retry must not discard a still-unresolved earlier receipt.
                        self._receipt = previous
                        if self._notice == _KEY:
                            self._notice = _SENSITIVE
                        return self._render()
                    if self._notice in _ERRORS:
                        self._issue = self._notice
                    if getattr(error, "sent", None) is False:
                        self._receipt = previous
                if self._receipt:
                    return self._query()
            elif error is not None:
                self._failed(action, error)
            elif not self._listed(action, reply, key):
                self._revision = None
                self._notice = _BAD
            elif self._receipt:
                return self._query()
            self._render()

        self.s.api.post("models", body, finish, lambda error: finish(error=error))

    def _checked(self, reply, request, target, error):
        receipt = self._receipt
        if not receipt or receipt.request != request:
            return
        if isinstance(reply, dict) and reply.get("requestId") == request:
            if (reply.get("status") == "completed"
                    and set(reply) == {"requestId", "status", "id", "answer"}):
                self._answered(reply, request, receipt.model)
                if not self._receipt:
                    return
            elif reply == dict(requestId=request, status="pending", id=receipt.model):
                self._running = True
                self._notice = _PENDING
                return
        # A dedicated resend click checks once more before asking for new
        # approval. A normal send, reconnect or refresh can never get here
        # with a target. Older servers reject the read-only status verb.
        if reply != dict(requestId=request, status="unknown") and getattr(error, "status", None) != 400:
            self._notice = _CHECK_FAILED
            return
        self._running = False
        self._notice = _UNKNOWN
        if target and target == self._question():
            self._ask(resend=True)

    def _failed(self, action, error):
        fallback = "请重新核对发送结果" if action == "ask" else "未能确认操作结果，请先核对最新状态"
        self._notice = next((key for key in _ERRORS if error in (key, tr(key))), fallback)
        if action != "ask" or self._notice == _CONFLICT:
            self._revision = None
        if action == "ask" and error in ("等待服务器响应超时", tr("等待服务器响应超时")):
            self._notice = "模型响应超时，请检查结果后再决定是否重新发送"

    def _answered(self, reply, request, key):
        text = reply.get("answer") if isinstance(reply, dict) else None
        if (isinstance(text, str) and 0 < len(text) <= 65536 and text.strip() and "\0" not in text
                and not any("\ud800" <= c <= "\udfff" for c in text)
                and reply.get("requestId") == request and reply.get("id") == key
                and self._receipt and (request, key) == (self._receipt.request, self._receipt.model)):
            if self._receipt.draft == self._draft():
                self.prompt.clear()
                self._picture = None
                self._generation += 1
            self._receipt = None
            self._running = False
            self._notice = self._issue = ""
            self.answer.setPlainText(text)
            self.answer.setFocus()
        else:
            self._notice = _BAD

    def _listed(self, action, reply, key):
        if not catalog(reply):
            return False
        profiles = {row["id"]: row for row in reply["models"]}
        revision = reply["revision"]
        if action != "read" and revision != self._revision + 1:
            return False
        selected = self.models.currentData()
        previous = self._profile()
        if action == "save":
            selected = reply.get("id")
            if not isinstance(selected, str) or selected not in profiles or key and key != selected:
                return False
            self._notice = "已保存"
        elif action == "remove":
            if key in profiles:
                return False
            self._notice = "已删除"
        if profiles != self._profiles or revision != self._revision:
            self._loading = None
            self.answer.clear()
        self._profiles, self._revision = profiles, revision
        self._choices(selected)
        row = self._profile()
        if not row or not row["enabled"] or self._receipt and row["id"] != self._receipt.model:
            self._receipt = None
            self._running = False
        if self._picture and (not row or not previous or self.capability.currentData() != "vision"
                              or any(row[k] != previous[k] for k in ("id", "model", "endpoint"))):
            self._generation += 1
            self._picture = None
        return True
