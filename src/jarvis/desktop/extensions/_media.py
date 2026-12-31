"""Session-only OmniGen access. Only an explicit, current review can submit a task."""
from time import monotonic

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (
    QDialog, QFrame, QHBoxLayout, QLineEdit, QScrollArea, QStackedWidget, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ..chat.attachments import _Click
from ..i18n import bind, tr
from ..tasks._center_view import Button
from ..workflows._editor_fields import check_line, label
from . import _media_rules as rules
from ._media_fields import Draft, Review, note, text_area


_TITLE = "OmniGen 图片与视频"
_CHANGED = "OmniGen 工作流、模型或费用已变化，请重新发现并核对"
_MISSING = "无法连接已注册的 OmniGen，请检查服务器配置和登录状态"
_EXPIRED = "本次报价已失效，未提交生成任务。请重新核价。"
_INVALID = "无法核实本次计费条件或选项，未提交生成任务。请重新发现。"
_UNKNOWN = "无法确认是否已提交或收费。请查询任务或到 OmniGen 核实，避免重复提交。"
_ERRORS = (
    _MISSING, _CHANGED, "OmniGen 未返回可写工作流或支持明确计价的模型，请检查画布权限与模型定价",
    "请核对工作流、模型、提示词、参数及本次费用", "媒体预览已失效或已使用，请核实提交情况并重新预览",
    "未找到本机登记身份的媒体任务，请核对请求编号", "无法核验原 OmniGen 连接或工作流，请到 OmniGen 核实任务",
    "媒体请求正在处理，请稍后再试", "设备未获授权或连接已更新，请重新连接",
    "无法连接 Jarvis，请检查网络和设备连接", "当前请求较多，请稍后再试", "等待服务器响应超时",
    "服务暂不可用，请稍后重试", "无法访问模型私有配置，请检查服务器存储权限",
)
_PROGRESS = {
    "discover": "正在查找可编辑画布和可用模型…", "preview": "正在核对选项和费用…",
    "confirm": "正在核对本次确认…", "submit": "正在提交一次生成任务，请勿重复提交。",
    "status": "正在查询任务…",
}
_STATES = {
    "submitted": "任务已提交。请稍后手动查询结果。",
    "running": "正在生成，请稍后查询结果。",
    "succeeded": "生成完成。结果链接可能过期，请妥善保管。",
    "failed": "生成失败，未自动重试。请到 OmniGen 核实原因和费用。",
    "canceled": "任务已取消。请到 OmniGen 核实费用。",
    "unknown": _UNKNOWN,
}
_TITLES = {"connect": "本次访问授权", "draft": "选择画布与生成参数",
           "review": "核对本次生成", "result": "任务与结果"}


def _discard(page, context, version, request):
    # Only an authenticated connection that issued this preview may invalidate it.
    if isValid(page) and page._session() == context and rules.identifier(request):
        page.s.api.post("models", dict(action="media.discard", version=version, requestId=request),
                        None, lambda _: None)


class MediaDialog(QDialog):
    def __init__(self, page, context):
        super().__init__(page)
        self.page, self.context = page, context
        self._closed = False
        self._serial = 0
        self._pending = self._order = None
        self._version = self._message = self._state = ""
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._expire)
        self.setObjectName("omniGenDialog")
        self.setSizeGripEnabled(True)
        self.setMinimumSize(380, 300)
        self.setStyleSheet(
            "QCheckBox::indicator:unchecked { width: 13px; height: 13px; border-radius: 3px;"
            " border: 1px solid palette(dark); }"
            "QCheckBox::indicator:unchecked:focus { border-color: palette(window-text); }")
        bind(self, "windowTitle", _TITLE)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 14, 18, 14)
        outer.setSpacing(10)
        self.heading = label(heading=True, wrap_long=True)
        self.heading.setStyleSheet("font-size: 18px;")
        outer.addWidget(self.heading)
        self.stack = QStackedWidget()
        outer.addWidget(self.stack, 1)
        self.draft, self.review = Draft(), Review()
        self.panes = {}
        for key, content in (("connect", self._intro()), ("draft", self.draft),
                             ("review", self.review), ("result", self._results())):
            pane = QScrollArea()
            pane.setFrameShape(QFrame.NoFrame)
            pane.setWidgetResizable(True)
            pane.setWidget(content)
            self.panes[key] = pane
            self.stack.addWidget(pane)
        self.notice = label(wrap_long=True)
        self.notice.setObjectName("notice")
        outer.addWidget(self.notice)
        row = QHBoxLayout()
        outer.addLayout(row)

        def action(title, glyph, callback, primary=False):
            view = Button(title, glyph, "bg" if primary else "fg")
            view.setProperty("primary", primary)
            _Click(view, self._target, callback)
            row.addWidget(view)
            return view

        self.back = action("返回", "restore", self._back)
        self.edit = action("返回修改", "edit", self._back)
        self.history = action("查询已有任务", "search", self._history)
        row.addStretch()
        self.close_button = Button("关闭", "x")
        self.close_button.clicked.connect(self.reject)
        row.addWidget(self.close_button)
        self.discover = action("发现画布和模型", "search", self._discover, True)
        self.preview = action("核价并预览", "model", self._preview, True)
        self.submit = action("确认生成一次", "check", self._accept, True)
        self.query = action("查询任务", "refresh", self._query, True)
        self.authorize.toggled.connect(self._authorization)
        self.draft.edited.connect(self._edited)
        self.review.agree.toggled.connect(self._consent)
        self.request.textChanged.connect(self._request_changed)
        area = self.screen().availableGeometry()
        self.resize(min(700, area.width() - 44), min(380, area.height() - 68))
        self._move("connect")
        self.authorize.setFocus()

    def _intro(self):
        view = QWidget()
        column = QVBoxLayout(view)
        column.setContentsMargins(2, 4, 8, 6)
        column.setSpacing(13)
        column.addWidget(note("每次用文字生成一张图片或一段静音视频。结果以链接返回。", heading=True))
        column.addWidget(note("Jarvis 服务器上的 Codex 需已启用名为 omnigen 的 MCP 服务，并有有效登录、"
                              "可编辑画布和可核价的模型。客户端不会读取或复制本机的 OmniGen 凭据。", muted=True))
        column.addWidget(note("发现只会查询画布、模型和计费条件。生成可能收费，每次都需单独确认。", muted=True))
        line, self.authorize = check_line("本次允许 Jarvis 访问已连接的 OmniGen。关闭窗口后授权失效。")
        column.addWidget(line)
        column.addStretch()
        return view

    def _results(self):
        view = QWidget()
        column = QVBoxLayout(view)
        column.setContentsMargins(2, 4, 8, 6)
        column.setSpacing(10)
        self.request = QLineEdit()
        self.request.setLayoutDirection(Qt.LeftToRight)
        self.request.setAcceptDrops(False)
        bind(self.request, "accessibleName", "请求编号")
        column.addWidget(note("请求编号", heading=True))
        column.addWidget(self.request)
        column.addWidget(note("关闭窗口不会撤回已提交的任务。请保留请求编号，稍后可用本机当前登记身份查询。", muted=True))
        self.status = label(wrap_long=True, heading=True)
        column.addWidget(self.status)
        self.link_title = note("结果链接", heading=True)
        column.addWidget(self.link_title)
        self.link = text_area("结果链接", readonly=True)
        self.link.setLayoutDirection(Qt.LeftToRight)
        column.addWidget(self.link)
        column.addStretch()
        return view

    def _active(self):
        return (not self._closed and self.isVisible() and isValid(self.page)
                and self.page.isVisible() and self.page._media_dialog is self
                and self.page._context == self.context == self.page._session()
                and self.authorize.isChecked())

    def _target(self):
        if self._active() and self._pending is None:
            return self._stage, self._serial

    def _move(self, stage, message=""):
        self._stage, self._message = stage, message
        self._serial += 1
        if stage in ("connect", "result") and self.draft.models:
            self._version = ""
            self.draft.load({"models": [], "workflows": []})
        for field in ("text", "toolTip", "accessibleName"):
            bind(self.close_button, field, "取消" if stage == "review" else "关闭")
        pane = self.panes[stage]
        self.stack.setCurrentWidget(pane)
        pane.verticalScrollBar().setValue(0)
        if stage in ("draft", "result") and self.height() < 560:
            room = self.screen().availableGeometry()
            self.resize(self.width(), min(670, room.height() - 68))
            self.move(self.x(), max(room.top(), min(self.y(), room.bottom() - self.height() - 50)))
        self._render()

    def _render(self):
        stage, ready = self._stage, self._pending is None
        enabled = ready and self.authorize.isChecked()
        self.heading.setText(tr(_TITLES[stage]))
        self.authorize.setEnabled(ready)
        self.draft.setEnabled(ready and stage == "draft")
        self.review.agree.setEnabled(ready and stage == "review")
        self.request.setReadOnly(not ready)
        self.back.setVisible(stage in ("draft", "result"))
        self.edit.setVisible(stage == "review")
        self.history.setVisible(stage == "connect")
        self.discover.setVisible(stage == "connect")
        self.preview.setVisible(stage == "draft")
        self.submit.setVisible(stage == "review")
        self.query.setVisible(stage == "result")
        for button in (self.back, self.edit, self.history, self.discover):
            button.setEnabled(enabled)
        self.preview.setEnabled(bool(enabled and self.draft.selection()))
        self.submit.setEnabled(bool(enabled and self._order and self.review.agree.isChecked()))
        self.query.setEnabled(enabled and rules.identifier(self.request.text()))
        self.status.setText(tr(self._state))
        self.link_title.setVisible(bool(self.link.toPlainText()))
        self.link.setVisible(bool(self.link.toPlainText()))
        message = _PROGRESS[self._pending[0]] if self._pending else self._message
        self.notice.setVisible(bool(message))
        self.notice.setText(tr(message))

    def refresh_language(self):
        self.draft.refresh_language()
        self._render()

    def _authorization(self, allowed):
        self._serial += 1
        if not allowed:
            self._drop()
            self._clear_result()
            self._move("connect")
        self._render()

    def _edited(self):
        if not self._closed and self._stage in ("review", "draft"):
            self._serial += 1
            if self._order or self._pending:
                self._drop()
                self._move("draft")
            self._render()

    def _consent(self, agreed):
        self._serial += 1
        if not agreed and self._pending and self._pending[0] == "confirm":
            self._drop()
            self._move("draft")
        self._render()

    def _drop(self):
        order, self._order, self._pending = self._order, None, None
        self._serial += 1
        self._timer.stop()
        self.review.clear()
        if order:
            _discard(self.page, self.context, order["version"], order["requestId"])

    def _expire(self):
        if self._order:
            self._drop()
            self._move("draft", _EXPIRED)

    def _back(self):
        if not self._target():
            return
        self._drop()
        if self._stage == "review":
            self._move("draft")
        else:
            self._clear_result()
            self._move("connect")

    def _discover(self):
        if self._stage == "connect":
            self._version = ""
            self._post("discover", {})

    def _preview(self):
        selection = self.draft.selection()
        if self._stage == "draft" and selection and self._version:
            self._post("preview", dict(version=self._version, selection=selection))

    def _review(self, reply, started):
        selection = self.draft.selection()
        if (not selection or not rules.quote(reply, self.draft.chosen_model(), self.draft.workflow.currentText(),
                                             selection)):
            if isinstance(reply, dict):
                _discard(self.page, self.context, self._version, reply.get("requestId"))
            return self._move("connect", _INVALID)
        self._order = dict(version=self._version, selection=selection, requestId=reply["requestId"],
                           price=reply["price"])
        self._until = started + reply["expiresIn"]
        remaining = self._until - monotonic()
        if remaining <= 0:
            return self._expire()
        self._timer.start(int(remaining * 1000))
        self.review.show_quote(reply, self.draft, selection)
        self._move("review")

    def _approved(self):
        return (self._target() and self._stage == "review" and self.review.agree.isChecked()
                and self._order and self._order["version"] == self._version and monotonic() < self._until
                and self._order["selection"] == self.draft.selection())

    def _accept(self):
        if self._approved():
            self._post("confirm", dict(self._order, accepted=True))
        elif self._order and monotonic() >= self._until:
            self._expire()

    def _confirmed(self, reply):
        if (not self._approved() or not isinstance(reply, dict) or set(reply) != {"confirmation", "expiresIn"}
                or not rules.identifier(reply["confirmation"]) or not rules.expires(reply)):
            self._drop()
            return self._move("draft", _EXPIRED)
        order, self._order = self._order, None
        self._timer.stop()
        self.review.clear()
        self._version = ""
        # Save only an opaque receipt before dispatch. A timeout must never cause a second submission.
        request = order["requestId"]
        self.page._media_receipt = self.context[:-1], request
        self.request.setText(request)
        self._move("result")
        self._post("submit", dict(order, confirmation=reply["confirmation"], confirmed=True))

    def _history(self):
        if self._stage != "connect" or not self._target():
            return
        receipt = self.page._media_receipt
        self.request.setText(receipt[1] if receipt and receipt[0] == self.context[:-1] else "")
        self._move("result")
        self.request.setFocus()

    def _clear_result(self):
        self.request.clear()
        self._state = ""
        self.link.clear()

    def _request_changed(self):
        self._serial += 1
        self._state = ""
        self.link.clear()
        self._message = ""
        self._render()

    def _query(self):
        if self._stage == "result" and rules.identifier(self.request.text()):
            self._post("status", dict(requestId=self.request.text()))

    def _result(self, action, reply, request):
        if request != self.request.text():
            return self._render()
        self._state = _UNKNOWN
        self.link.clear()
        if (isinstance(reply, dict) and reply.get("requestId") == request
                and isinstance(reply.get("status"), str) and reply["status"] in _STATES
                and set(reply) <= {"requestId", "status", "url", "asset_id"}
                and (action == "status" or reply["status"] in ("submitted", "unknown"))):
            self._state = _STATES[reply["status"]]
            if reply["status"] == "succeeded":
                if rules.result_url(reply.get("url")):
                    self.link.setPlainText(reply["url"])
                else:
                    self._state = "任务已完成，但没有可验证的结果链接。请到 OmniGen 查看。"
        self._render()

    def _failed(self, action, error):
        if action in ("submit", "status"):
            self._state = _UNKNOWN
            self.link.clear()
        self._drop()
        message = next((key for key in _ERRORS if error in (key, tr(key))), "")
        if action == "discover":
            self._move("connect", message or "无法发现 OmniGen。请检查服务器版本、连接和画布权限。")
        elif action in ("preview", "confirm"):
            self._move("connect" if message == _CHANGED else "draft", message or _INVALID)
        else:
            self._move("result", message)

    def _post(self, action, body):
        if not self._target():
            return
        ticket = self._pending = (action, object())
        page, context, version = self.page, self.context, self._version
        request, started = body.get("requestId"), monotonic()
        delivered = False
        self._message = ""
        self._render()

        def finish(reply=None, error=None):
            nonlocal delivered
            if delivered:
                return
            delivered = True
            if not isValid(self) or self._pending is not ticket or not self._active():
                if action == "preview" and isinstance(reply, dict):
                    _discard(page, context, version, reply.get("requestId"))
                return
            self._pending = None
            if error is not None:
                return self._failed(action, error)
            if action == "discover":
                if not rules.catalog(reply):
                    return self._move("connect", _INVALID)
                self._version = reply["version"]
                self.draft.load(reply)
                self._move("draft")
                self.draft.workflow.setFocus()
            elif action == "preview":
                self._review(reply, started)
            elif action == "confirm":
                self._confirmed(reply)
            else:
                self._result(action, reply, request)

        page.s.api.post("models", dict(action="media." + action, **body), finish, lambda error: finish(error=error))

    def done(self, result):
        if not self._closed:
            self._closed = True
            self._drop()
            self._clear_result()
            self.draft.prompt.clear()
        super().done(result)
