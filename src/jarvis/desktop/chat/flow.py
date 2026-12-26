"""Actions scoped to one conversation, question or immutable turn."""
from __future__ import annotations

import re
import uuid

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QVBoxLayout, QWidget,
)

from ..design import confirm_action
from ..i18n import bind, labeled, labels, tr
from .answer_text import EditorActions, PromptTextEdit, TextOnlyEdit, preserves_prompt_text

_PC = {"windows": "Windows", "mac": "Mac"}
_TARGETS = labels({"windows": "未指定时使用 Windows", "mac": "未指定时使用 Mac",
            "server": "未指定时使用服务器", "auto": "自动选择设备"})


def _devices(session, turn):
    """Keep the submitting client, relative terms and target preference separate."""
    return (session.data.get("device"), turn.get("originDevice"),
            turn.get("retryOriginDevice"), turn.get("target"))


def _turn(session, arg=None, *, completed=False):
    turns = session.data.get("turns", [])
    if arg is None:
        if not completed:
            return turns[-1] if turns else None
        # The last completed answer may be outside the loaded history window.
        latest = session.data.get("latestDone")
        if latest:
            return {"id": latest, "state": "done"}
        return next((t for t in reversed(turns) if t.get("state") == "done"), None)
    tid = arg.get("id") if isinstance(arg, dict) else arg
    return next((t for t in turns if t["id"] == tid), None)


def _stop(w, arg):
    s = w.s
    chat = s.chat()
    cid, tid = s.cid, chat.get("latestTurn")
    if not s.online or s.loading:
        return w.notify(tr("请等对话连接恢复后再停止任务"))
    if not tid or chat.get("status") != "running" or chat.get("stopping"):
        return
    turn = _turn(s, arg)
    if not turn or turn["id"] != tid or turn["state"] != "running":
        return w.notify(tr("活动任务已切换，请确认最新进度"))
    return s.request_stop(s.pid, cid, tid)


def _label(text):
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    label.setWordWrap(True)
    label.setProperty("muted", True)
    return label


def _preview(text, name):
    label = _label(text)
    if len(text.splitlines()) <= 1 and label.fontMetrics().horizontalAdvance(text) <= 340:
        return label
    # Long names and line breaks must not push the action buttons off screen.
    box = PromptTextEdit()
    box.setReadOnly(True)
    box.setAccessibleName(name)
    box.setStyleSheet("QPlainTextEdit { border: 0; background: transparent; padding: 0; }")
    box.setPlainText(text)
    box.setFixedHeight(3 * box.fontMetrics().lineSpacing() + 12)
    return box


class _BranchOrigin(QComboBox):
    def wheelEvent(self, event):
        # Scrolling the branch preview must not change the destination.
        event.ignore()


class _BranchText(TextOnlyEdit):
    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.editing_candidate():
                event.accept()
                return
            if event.modifiers() == Qt.KeyboardModifier.ControlModifier:
                if not event.isAutoRepeat():
                    if self.rejected_file():
                        # Don't submit the old message after a refused paste.
                        self._rejected_revision = None
                        self.window().update_controls()
                    else:
                        self.window().submit.click()
                event.accept()
                return
        super().keyPressEvent(event)


class _Branch(QDialog):
    """Freeze one pending request per source chat until its outcome is known."""

    def __init__(self, w, action, turn):
        super().__init__(w)
        self.host = w
        self.s = w.s
        self.cid, self.pid = self.s.cid, self.s.pid
        self.tid, self.action = turn["id"], action
        self.busy = self.hidden_by_user = False
        self.request = None
        self.setWindowTitle({"fork": tr("另起分支"), "edit": tr("编辑消息"), "retry": tr("重新生成")}[action])
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setMinimumWidth(420)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 20, 22, 20)
        outer.setSpacing(12)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        scroll.setWidget(content)
        outer.addWidget(scroll)
        self.submit_text = {"fork": tr("另起分支"), "edit": tr("在分支中发送"), "retry": tr("重新生成")}[action]
        self.field = self.keep = None
        self.keep_origin = None
        self.devices = _devices(self.s, turn)
        self.api, self.workspace = self.s.api, self.s.data.get("initialProject")
        self.server = getattr(self.api, "base", "")
        if action == "edit":
            self.field = _BranchText()
            self.field.setObjectName("branchText")
            self.field.setPlainText(turn.get("text", ""))
            self.original = self.field.message_text()
            bind(self.field, 'placeholderText', "输入修改后的消息")
            bind(self.field, 'accessibleName', "编辑消息内容")
            self.trim_hint = _label(tr("当前服务器会移除消息首尾的空白和换行。"))
            self.file_hint = _label(tr("这里只能发文字。请在对话输入框添加附件。"))
            self._has_edges = False
            self.s.changed.connect(self._show_format_hint)
            self.field.textChanged.connect(self.update_controls)
            self.field.compositionChanged.connect(self.update_controls)
            self.field.fileRejected.connect(self.update_controls)
            self.field.commit_guard.timeout.connect(self.update_controls)
            layout.addWidget(self.field)
            layout.addWidget(self.file_hint)
            layout.addWidget(self.trim_hint)
            files = turn.get("files", [])
            if files:
                self.keep = QCheckBox(tr("保留 {} 个原附件", len(files)))
                self.keep.setChecked(True)
                self.keep.toggled.connect(self.update_controls)
                layout.addWidget(self.keep)
                layout.addWidget(_preview("\n".join(f["name"] for f in files), tr("原附件名称")))
        elif action == "retry":
            preview = (turn.get("text") or "").strip() or "\n".join(f["name"] for f in turn.get("files", []))
            layout.addWidget(_preview(preview[:220] + ("…" if len(preview) > 220 else ""), tr("原消息预览")))
        if action == "fork":
            hint = tr("新分支保留截至此轮的历史，与原对话共享文件。")
        else:
            sender, origin, replay, target = self.devices
            self.source = replay if replay is not None else origin
            if (self.field and self.source in _PC and sender in _PC and self.source != sender):
                caption = _label(tr("“本机”指"))
                caption.setWordWrap(False)
                bind(caption, 'accessibleName', "这条消息里的“本机”")
                self.keep_origin = _BranchOrigin()
                self.keep_origin.setObjectName("keepOrigin")
                self.keep_origin.setAccessibleName(caption.accessibleName())
                caption.setBuddy(self.keep_origin)
                source = tr("原消息") if origin else tr("原发送端")
                self.keep_origin.addItem(f"{_PC[self.source]}（{source}）", self.source)
                self.keep_origin.addItem(tr("{}（当前设备）", _PC[sender]), sender)
                self.keep_origin.currentIndexChanged.connect(self.update_controls)
                width = caption.fontMetrics().horizontalAdvance(caption.text()) + self.keep_origin.sizeHint().width()
                stacked = width + 36 > self.minimumWidth() - 44
                choice = QVBoxLayout() if stacked else QHBoxLayout()
                choice.addWidget(caption)
                choice.addWidget(self.keep_origin, 0 if stacked else 1)
                layout.addLayout(choice)
            submitted = _PC.get(sender, tr("当前设备"))
            preference = _TARGETS.get(target, tr("沿用原设置"))
            layout.addWidget(_label(tr("{} 提交  ·  {}", submitted, preference)))
            self.meaning = _label("")
            self.meaning.setObjectName("branchOrigin")
            layout.addWidget(self.meaning)
            hint = tr("原对话保留，分支与原对话共享文件。重复执行可能改动文件或操作设备。")
            if turn.get("steers"):
                hint += "\n" + tr("本轮后续补充的指令和附件不会重新发送。")
        layout.addWidget(_label(hint))
        self.status = _label("")
        self.status.hide()
        outer.addWidget(self.status)
        self.discard = labeled(QPushButton, "放弃核对")
        self.cancel = labeled(QPushButton, "取消")
        self.submit = QPushButton(self.submit_text)
        if self.field:
            self.submit.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.submit.setProperty("primary", True)
        for button in (self.discard, self.cancel, self.submit):
            button.setAutoDefault(False)
        self.discard.clicked.connect(self.forget)
        self.cancel.clicked.connect(self.reject)
        self._pressed = self._mouse_press = None
        self.submit.installEventFilter(self)
        self.submit.pressed.connect(self._press)
        self.submit.clicked.connect(self._confirm)
        outer.addWidget(EditorActions(self.discard, self.cancel, self.submit))
        self.update_controls()
        screen = self.screen().availableGeometry()
        width = min(510, screen.width() - 32)
        # Keep room for a receipt notice without obscuring the last warning.
        notice = self.status.fontMetrics().lineSpacing() + outer.spacing()
        self.resize(width, min(screen.height() - 64, layout.totalHeightForWidth(width - 44) + 104 + notice))

    def present(self):
        self.hidden_by_user = False
        self.show()
        self.raise_()
        self.activateWindow()
        if self.field and not self.request:
            self.field.setFocus()

    def _show_format_hint(self):
        self.trim_hint.setVisible(self._has_edges and not preserves_prompt_text(self.s.data))

    def update_controls(self):
        pending = bool(self.request)
        valid = True
        if self.field:
            self.field.setReadOnly(pending)
            self.file_hint.setVisible(self.field.rejected_file() and not pending)
            text = self.field.message_text()
            body = text.strip()
            self._has_edges = bool(body and text != body)
            self._show_format_hint()
            valid = not self.field.editing_candidate() and bool(body or self.keep and self.keep.isChecked())
        if self.keep:
            self.keep.setEnabled(not pending)
        if self.keep_origin:
            self.keep_origin.setEnabled(not pending)
            valid = valid and self.keep_origin.currentIndex() >= 0
        if self.action != "fork":
            sender, origin, replay, _ = self.devices
            here = sender if self.field else self.source
            if self.keep_origin:
                here = self.keep_origin.currentData()
            if here in _PC:
                other = "Mac" if here == "windows" else "Windows"
                detail = tr("“另一台电脑”指 {}。", other)
                if not self.keep_origin:
                    detail = tr("“本机”指 {}，", _PC[here]) + detail
                if not origin and not replay and self.field:
                    detail = tr("原消息中的“本机”指向未知。编辑后") + detail
                self.meaning.setText(detail + " " + tr("明确指定的设备和方向优先。"))
            else:
                bind(self.meaning, 'text', "无法确认“本机”对应的设备。涉及跨设备操作时，请在消息中写明设备名称。")
        self.cancel.setText(tr("收起") if pending else tr("取消"))
        self.submit.setText(tr("正在处理…") if self.busy else tr("核对并重试") if pending else self.submit_text)
        self.submit.setEnabled(valid and not self.busy)
        self.discard.setVisible(pending and not self.busy)

    def reject(self):
        if self.request:
            self.visit = None
            self.hidden_by_user = True
            self.hide()
        elif self._may_discard():
            self.close_task()

    def _may_discard(self):
        # The edited branch has no other draft, including after a lost receipt.
        if not self.field or self.field.message_text() == self.original:
            return True
        context = self._gesture()
        pending = bool(self.request)
        detail = tr("分支结果尚未确认。重试将沿用这次请求编号，放弃核对不会撤销操作。") if pending else ""
        return (confirm_action(self, self.windowTitle(), tr("放弃这条消息尚未保存的编辑？"),
                               tr("放弃核对") if pending else tr("放弃编辑"),
                               cancel=tr("取消") if pending else tr("继续编辑"), detail=detail)
                and not self.busy and pending == bool(self.request) and context == self._gesture())

    def close_task(self):
        self.host._branch_tasks.pop(self.cid, None)
        self.hide()
        self.deleteLater()

    def forget(self):
        if not self.busy and self.request and self._may_discard():
            self.close_task()
            self.host.notify(tr("已放弃核对，请在侧栏确认分支。已执行的操作不会撤销。"))

    def inform(self, message):
        self.status.setText(str(message))
        self.status.setVisible(bool(message))

    def _same_context(self):
        turn = _turn(self.s, self.tid)
        return (self.s.pid == self.pid and self.s.cid == self.cid
                and self._same_sender() and turn is not None and _devices(self.s, turn) == self.devices)

    def _same_sender(self):
        return (not self.s.authorization_lost and self.api is self.s.api
                and getattr(self.api, "base", "") == self.server
                and self.s.data.get("initialProject") == self.workspace
                and self.s.data.get("device") == self.devices[0])

    def _same_visit(self):
        return (self.visit == (self.s.connection_epoch, self.s.navigation)
                and self.s.online and not self.s.loading and self._same_sender()
                and self.s.pid == self.pid and self.s.cid == self.cid)

    def _gesture(self):
        # A mouse press or held Space can span a reconnect or a round trip
        # to another chat, even if the dialog looks unchanged at release.
        s = self.s
        return (s.connection_epoch, s.navigation, s.online, s.loading, s.pid, s.cid,
                self.field.document().revision() if self.field else None,
                preserves_prompt_text(s.data) if self.field else None,
                self.keep_origin.currentData() if self.keep_origin else None,
                self.keep.isChecked() if self.keep else None)

    def eventFilter(self, watched, event):
        # Qt emits pressed again if the held pointer leaves and re-enters
        # the button. Only a new physical press may start a new gesture.
        if watched is self.submit:
            kind = event.type()
            if kind == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
                self._mouse_press = self._pressed = None
                watched.setDown(False)
                return True
            if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._mouse_press = self._gesture()
            elif (kind in (QEvent.Type.Hide, QEvent.Type.UngrabMouse)
                    or kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton):
                self._mouse_press = None
        return super().eventFilter(watched, event)

    def _press(self):
        self._pressed = self._mouse_press or self._gesture()

    def _confirm(self):
        pressed, self._pressed = self._pressed, None
        if pressed != self._gesture():
            return self.inform(tr("连接、对话或消息已变化，请核对后再试。"))
        self.send()

    def send(self):
        if self.busy or (self.field and self.field.editing_candidate()):
            return
        s = self.s
        if not s.online or s.loading or self.cid != s.cid or self.pid != s.pid:
            return self.inform(tr("请重新连接并回到原对话后再试"))
        if s.chat().get("saving") or (s.chat().get("compact") or {}).get("state") == "running":
            return self.inform(tr("请等结果保存或上下文压缩完成"))
        retrying = self.request is not None
        # A lost acknowledgement can still be looked up on the same device,
        # even after the original turn has left the loaded history.
        if not self._same_sender() or (not retrying and self.action != "fork" and not self._same_context()):
            return self.inform(tr("原消息或设备信息已变化。请先复制需要的内容，再重新打开消息核对。"))
        if not retrying:
            body = dict(chat=self.cid, turn=self.tid, action=self.action, requestId=uuid.uuid4().hex)
            if self.field:
                text = self.field.message_text()
                keep = bool(self.keep and self.keep.isChecked())
                if len(text) > 150000 or "\x00" in text or not (text.strip() or keep):
                    return self.inform(tr("请输入不超过 150,000 字的消息，或保留原附件"))
                body.update(text=text, keepFiles=keep)
                self._needs_edges = self._has_edges and preserves_prompt_text(s.data)
                if self.keep_origin and self.keep_origin.currentData() == self.source:
                    # Older servers reject this action instead of silently
                    # applying the current device to the edited message.
                    body.update(action="editSource", expectedOrigin=self.source)
            self.request = body
        self.visit = s.connection_epoch, s.navigation
        self.busy = True
        self.update_controls()
        self.inform(tr("正在创建分支…"))
        if retrying:
            # A manual retry must not replay work accepted since our last check.
            self.inform(tr("正在核对分支回执…"))
            self.api.get("receipt", {"id": self.request["requestId"]}, self.retry, self.uncertain)
        else:
            s.api.post("fork", self.request, self.received, self.failed)

    def retry(self, response):
        if not isinstance(response, dict) or response.get("id") != "":
            return self.received(response)
        if (not self._same_visit() or (self.action != "fork" and not self._same_context())
                or self.s.chat().get("saving")
                or (self.s.chat().get("compact") or {}).get("state") == "running"):
            return self.uncertain()
        if self.field and self._needs_edges and not preserves_prompt_text(self.s.data):
            return self.uncertain(reason=tr("当前服务器无法保留首尾空白，未重新发送"))
        self.inform(tr("正在创建分支…"))

        def rejected(error):
            # A missing receipt alone cannot exclude an in-flight original.
            conflict = getattr(error, "status", 0) in (400, 403, 409) and getattr(error, "sent", True)
            self.uncertain(reason=error if conflict and self._same_sender() else "")

        self.api.post("fork", self.request, self.received, rejected)

    def received(self, result):
        branch = result.get("id") if isinstance(result, dict) else None
        if (not self._same_sender() or not isinstance(branch, str)
                or not re.fullmatch("[0-9a-f]{32}", branch) or branch == self.cid):
            return self.uncertain()
        self.close_task()
        if self._same_visit():
            self.s.select(branch, self.pid)
        else:
            self.s.refresh()
            self.host.notify(tr("新分支已创建，可在侧栏打开"))

    def failed(self, error):
        if not getattr(error, "sent", True) or getattr(error, "status", 0) in (400, 403, 409):
            self.busy = False
            if getattr(error, "status", 0) == 400 and (self.request or {}).get("action") == "editSource":
                error = tr("{}。请核对服务器版本和原消息中“本机”对应的设备。", error)
            self.request = None
            self.update_controls()
            self.inform(error)
            if self.s.cid == self.cid and not self.hidden_by_user:
                self.present()
            else:
                if self.field:
                    self.host.notify(str(error) + tr("。编辑内容已保留，回到原对话点击分支操作可继续。"))
                else:
                    self.host.notify(str(error))
                    self.close_task()
            self.s.refresh()
            return
        # A transport failure can follow a successful write. Read the receipt
        # without creating a new request or replaying an instruction.
        if self._same_sender():
            self.api.get("receipt", {"id": self.request["requestId"]}, self.received, self.uncertain)
        else:
            self.uncertain()

    def uncertain(self, *_, reason=""):
        self.busy = False
        self.update_controls()
        message = tr("分支结果尚未确认。重试将沿用这次请求编号，放弃核对不会撤销操作。")
        if reason:
            message = tr("本次重试未通过。{}。原请求结果尚未确认，请稍后点击“核对并重试”。", reason)
        self.inform(message)
        if self.s.cid == self.cid and not self.hidden_by_user:
            self.present()
        else:
            self.host.notify(tr("分支结果待确认，回到原对话再点击分支操作即可核对"))


def dispatch(w, action, *args):
    s = w.s
    arg = args[0] if args else None
    if not s.cid or s.loading:
        return w.notify(tr("请先打开对话"))
    if action == "queue":
        from .pending import show_queue
        return show_queue(w)
    if s.chat().get("saving"):
        return w.notify(tr("正在保存本轮结果，请稍后再试"))
    if action == "stop":
        return _stop(w, arg)
    if action in ("answer", "question"):
        from .questions import show_questions
        return show_questions(w, arg if arg is not None else s.data.get("question"))
    if not s.online:
        return w.notify(tr("当前离线，请重新连接"))
    if (s.chat().get("compact") or {}).get("state") == "running":
        return w.notify(tr("请等上下文压缩完成"))
    turn = _turn(s, arg, completed=action == "fork")
    if action in ("implement", "modify"):
        if (not turn or turn.get("state") != "done" or not turn.get("proposed")
                or turn["id"] != s.chat().get("latestTurn") or s.chat().get("status") != "done"):
            return w.notify(tr("计划已变更，请核对最新对话"))
        if action == "implement":
            return w.compose.delivery.send(proposal=turn)
        w.compose.set_mode("plan")
        if not w.compose.text():
            w.compose.set_text(tr("请修改计划，"))
        return w.compose.focus_input()
    if action in ("fork", "edit", "retry"):
        tasks = vars(w).setdefault("_branch_tasks", {})
        if s.cid in tasks:
            return tasks[s.cid].present()
        if not turn or turn.get("state") not in ("done", "stopped", "error"):
            return w.notify(tr("请选择已结束的消息"))
        if action == "fork" and turn["state"] != "done":
            return w.notify(tr("请选择已完成的回复"))
        task = tasks[s.cid] = _Branch(w, action, turn)
        if action == "fork":
            w.notify(tr("正在创建分支…"))
            task.send()
        else:
            task.present()
