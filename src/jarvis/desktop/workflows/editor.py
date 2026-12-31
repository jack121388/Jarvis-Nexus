"""A modal, read-only-RPC workflow editor. Only the dashboard can commit a save."""
from __future__ import annotations

from copy import deepcopy
import json

from PySide6.QtCore import QObject, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QTextCharFormat, QTextCursor, QTextOption
from PySide6.QtWidgets import (
    QDialog, QFrame, QHBoxLayout, QLineEdit, QPlainTextEdit, QScrollArea, QSizePolicy,
    QStackedWidget, QTabBar, QTextEdit, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ..design import color, confirm_action, icon
from ..i18n import bind, tr
from ._editor_fields import Choice, Fields, button, check_line, label, local_offset, local_zone
from ._editor_rules import (
    complete, editable, layers, matches, requires_fetch, requires_large, setup_error, step_error,
    supports_fetch, supports_large,
)
from ._editor_steps import Steps, _drop, new_step
from ._editor_summary import (
    FETCH_NOTE, FETCH_ONLY, FETCH_TRIGGER, FETCH_UPGRADE, LARGE_NOTE, LARGE_UPGRADE,
    NOTES, RECIPES, TRIGGERS, step_summary, trigger_summary,
)


_ERRORS = (
    "工作流内容过长或包含不支持的字符", "步骤之间不能循环依赖", "步骤之间最多可以设置 96 条依赖",
    "步骤依赖必须指向其他已有步骤，且不能重复", "每个工作流需要 1 到 24 个步骤",
    "请检查步骤名称、操作和执行设备", "触发条件无效", "请选择明确的文件路径",
    "请使用有效的公开 GitHub 仓库和分支名称", "当前服务器不支持所选时区",
    "请使用有效的时间和日期", "请选择有效的任务编号", "请检查工作流步骤的参数和执行设备",
    "源路径和目标路径不能重叠", "请选择有效的绝对路径", "请用 1 至 512 个字符描述工作流，不要包含命令、密码或令牌",
    "无法安全识别这项操作，请在编辑器中选择支持的步骤", "请说明一个触发条件，例如每天早上九点，或选择手动触发",
    "请为每个步骤明确选择一台设备", "请用双引号标出绝对路径，或在编辑器中单独填写",
    "请为每个项目写明执行设备、用双引号标出的绝对路径，以及 Python 或 CMake 方案",
    "请用“然后”说明同步后的步骤，或用“同时”分开两台设备上的独立操作",
    "请在接收设备上构建或测试同步的项目。项目路径应为目标目录加上源目录名。",
    "请明确一项资源指标、比较方式和百分比，例如磁盘剩余不足 20%", "请提供公开的 GitHub 仓库，格式为所有者/仓库名",
    "请给出一个明确的时间，例如早上九点或 21:30", "请核对时区，使用 UTC 偏移量或有效的 IANA 时区名",
    "一次性触发请使用有效的未来日期和时间", "每个工作流只能有一个触发条件，请拆开描述",
    "请在仓库名后用“分支 main”这样的格式指定分支", "请填写任务编号，或明确指定任意主任务完成后触发",
    "设备上下线触发仅支持 Windows 和 Mac", "请为构建和测试选择同一种项目类型",
    "该本地时间因夏令时调整而重复或不存在，请换一个时间", "请设置 1 分钟至 365 天之间的执行间隔",
    "请输入 64 位十六进制的 SHA-256 校验值", "请核对工作流时区", FETCH_TRIGGER,
)


def _scope(s):
    if s.authorization_lost or not s.api.token or getattr(s, "_closed", False) or getattr(s.api, "_closed", False):
        return None
    values = (s.api, s.api.base, s.data.get("device"), s.data.get("desktopScope"), s.data.get("initialProject"))
    if all(values) and values[2] in ("mac", "windows"):
        peer = s.data.get("pairedDevice")
        registration = peer.get("binding") if isinstance(peer, dict) else None
        return (*values, getattr(s, "_binding", None), registration)


def _messages(reply):
    result = []
    for key in ("questions", "warnings"):
        rows = reply.get(key, [])
        if not isinstance(rows, list) or len(rows) > 24:
            return None
        for row in rows:
            if not isinstance(row, str) or not 1 <= len(row) <= 256 or not row.isprintable():
                return None
            if row not in result:
                result.append(row)
    return result


class Editor(QDialog):
    def __init__(self, window, value, parent, *, prompt=None):
        super().__init__(parent)
        self.w, self.s = window, window.s
        self._scope = _scope(self.s)
        self._epoch = self.s.connection_epoch
        self._fetch_supported = supports_fetch(self.s.data)
        self._large_supported = supports_large(self.s.data)
        self._pending = self._reviewed = self._accepted = self._trigger_form = None
        self.closed = self._dirty = self._closing = False
        self._editing = bool(value)
        self._messages = []
        self._applied = ""
        self._copied = ""
        self._feedback_key = ""
        self.setModal(True)
        self.setSizeGripEnabled(True)
        self.setMinimumSize(400, 340)
        screen = self.screen().availableGeometry()
        self.resize(min(810, screen.width() - 60), min(685, screen.height() - 90))
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)
        self.tabs = QTabBar()
        self.tabs.setDrawBase(False)
        self.tabs.setDocumentMode(True)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setExpanding(False)
        self.tabs.setElideMode(Qt.ElideRight)
        for _ in range(3):
            self.tabs.addTab("")
        self.tabs.currentChanged.connect(self._tab)
        root.addWidget(self.tabs)
        self.pages = QStackedWidget()
        root.addWidget(self.pages, 1)
        self._setup()
        self.steps = Steps(self)
        self.pages.addWidget(self.steps)
        self.review = QTextEdit()
        self.review.setReadOnly(True)
        self.review.setAcceptRichText(False)
        self.review.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        bind(self.review, "accessibleName", "工作流核对清单")
        self.pages.addWidget(self.review)
        self._consent, self.ack = check_line("已核对草稿提示和实际执行内容")
        self.ack.toggled.connect(self._controls)
        root.addWidget(self._consent)
        self.status = label(muted=True, wrap_long=True)
        bind(self.status, "accessibleName", "编辑状态")
        root.addWidget(self.status)
        controls = QHBoxLayout()
        self.cancel = button("取消", self.reject)
        self.back = button("上一步", self._back)
        self.next = button("下一步", self._next, primary=True)
        controls.addWidget(self.cancel)
        controls.addStretch(1)
        controls.addWidget(self.back)
        controls.addWidget(self.next)
        root.addLayout(controls)
        self.timer = QTimer(self, interval=30000, singleShot=True)
        self.timer.timeout.connect(self._timeout)
        self._connection = self.s.changed.connect(self._sync)
        self.refresh_theme()
        self._captions()
        initial = dict(name="", trigger={"kind": "manual"}, steps=[new_step("s1", [])])
        if self._editing and not complete(value):
            self._load(initial)
            self._scope = None
            self.feedback("无法识别此工作流，请重新载入。")
            self.pages.setEnabled(False)
            self.tabs.setEnabled(False)
        else:
            self._load(deepcopy(value) if self._editing else initial)
        if not self._editing and prompt:
            self.prompt.setPlainText(prompt)
            self._copied = self.prompt.toPlainText()
            self.feedback("已复制聊天中的文字。请核对描述后点击“生成草稿”。")
        self._controls()
        (self.name if self._editing else self.prompt).setFocus()

    def _setup(self):
        self.setup = QScrollArea()
        self.setup.setFrameShape(QFrame.NoFrame)
        self.setup.setWidgetResizable(True)
        panel = QWidget()
        self.form = box = QVBoxLayout(panel)
        box.setContentsMargins(3, 3, 10, 12)
        box.setSpacing(8)
        self.setup.setWidget(panel)
        self.pages.addWidget(self.setup)
        # Put the response above the prompt so it is visible at the smallest
        # dialog size even when the translated instructions wrap over many lines.
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setTabChangesFocus(True)
        self.preview.setFixedHeight(5 * self.fontMetrics().lineSpacing() + 20)
        bind(self.preview, "accessibleName", "工作流解析结果")
        self.preview.hide()
        box.addWidget(self.preview)
        self.notice = label(wrap_long=True)
        self.notice.setObjectName("notice")
        self.notice.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        box.addWidget(self.notice)
        top = QHBoxLayout()
        title = label(heading=True, wrap_long=True)
        bind(title, "text", "用自然语言生成草稿（可选）")
        top.addWidget(title, 1)
        self.counter = label("0 / 512", muted=True)
        self.counter.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        top.addWidget(self.counter)
        box.addLayout(top)
        self.prompt = QPlainTextEdit()
        self.prompt.setTabChangesFocus(True)
        self.prompt.setFixedHeight(3 * self.fontMetrics().lineSpacing() + 20)
        bind(self.prompt, "accessibleName", "描述工作流")
        bind(self.prompt, "placeholderText", "例如，每天早上 9 点检查所有设备的运行情况。")
        self.prompt.textChanged.connect(self._prompt_changed)
        box.addWidget(self.prompt)
        self.generate = button("生成草稿", self._draft)
        box.addWidget(self.generate, 0, Qt.AlignTrailing)
        self.prompt_note = label(muted=True, wrap_long=True)
        box.addWidget(self.prompt_note)
        self.name = QLineEdit()
        self.name.textChanged.connect(self.edited)
        bind(self.name, "placeholderText", "为工作流命名")
        self.trigger = Choice("触发条件", TRIGGERS, "manual")
        self.trigger.currentIndexChanged.connect(self._trigger_changed)
        for control, source in ((self.name, "工作流名称"), (self.trigger, "触发条件")):
            caption = label(heading=True)
            bind(caption, "text", source)
            bind(control, "accessibleName", source)
            caption.setBuddy(control)
            box.addWidget(caption)
            box.addWidget(control)
        box.addStretch(1)

    def _load(self, data, index=0):
        with QSignalBlocker(self.name), QSignalBlocker(self.trigger):
            self.name.setText(data["name"])
            self.trigger.setCurrentIndex(self.trigger.findData(data["trigger"]["kind"]))
        self._triggers = {data["trigger"]["kind"]: data["trigger"]}
        # Eligibility for large archives depends on the incoming steps, not the previous draft.
        self.steps.load(data["steps"], index)
        self._trigger_changed(loading=True)
        self.notice.setText("\n".join("•  " + tr(s) for s in self._messages))
        self.notice.setVisible(bool(self._messages))

    def _trigger_changed(self, _=None, *, loading=False):
        kind = self.trigger.currentData()
        t = self._triggers.setdefault(kind, {"kind": kind})
        if kind == "task":
            t.setdefault("task", "")
        old = self._trigger_form
        if not loading and old is not None:
            old.data.pop("large_archive", None)
        self._trigger_form = Fields(self, t, trigger=True)
        self.form.insertWidget(self.form.count() - 1, self._trigger_form)
        _drop(old)
        if not loading:
            self.steps.fields.refresh_source()
            self.edited()

    def ready(self):
        return (not self.closed and self.w.s is self.s and self._scope is not None and self._scope == _scope(self.s)
                and self.s.online and self.s.connection_epoch == self._epoch
                and not getattr(self.w, "_closed", False) and not getattr(self.w, "_locked", False))

    def _sync(self):
        if self.closed:
            return
        if (not self._scope or self.w.s is not self.s or self._scope != _scope(self.s)
                or getattr(self.w, "_locked", False) or getattr(self.w, "_closed", False)):
            self.shutdown()
            return
        supported = supports_fetch(self.s.data)
        large = supports_large(self.s.data)
        changed = supported != self._fetch_supported or large != self._large_supported
        if changed:
            self._fetch_supported = supported
            self._large_supported = large
            self._captions()
            self._trigger_form.refresh_source()
            self.steps.fields.refresh_source()
        if not self.s.online or self._epoch != self.s.connection_epoch or changed:
            self._epoch = self.s.connection_epoch
            self._pending = self._reviewed = None
            self.timer.stop()
            if self.pages.currentIndex() == 2:
                self._show(1)
            if not large and self._trigger_form.data.get("large_archive") is True:
                self.feedback(LARGE_UPGRADE)
            elif not supported and requires_fetch({"steps": self.steps.rows}):
                self.feedback(FETCH_UPGRADE)
            else:
                self.feedback("连接已变化，请重新校验。")
        self._controls()

    def _controls(self):
        if self.closed:
            return
        index = self.pages.currentIndex()
        free = self._pending is None
        ready = free and self.ready()
        self.tabs.setEnabled(free and bool(self._scope))
        self.pages.setEnabled(free and bool(self._scope))
        self.generate.setEnabled(ready and 0 < len(self._prompt()) <= 512)
        # A generated GitHub recipe needs confirmation even if the draft omitted warnings.
        consent = bool(self._messages or (self._applied and self._reviewed
                       and self._reviewed["trigger"]["kind"] == "github"
                       and any(s["action"] in RECIPES for s in self._reviewed["steps"])))
        self._consent.setVisible(index == 2 and consent)
        self.back.setVisible(index > 0)
        self.back.setEnabled(free)
        self.next.setText(tr(("下一步", "校验并核对", "保存")[index]))
        self.next.setEnabled((free and bool(self._scope)) if index == 0 else ready and (
            index == 1 or (self._reviewed is not None and (not consent or self.ack.isChecked()))))

    def _prompt(self):
        return self.prompt.toPlainText().strip().replace("\n", " ").replace("\t", " ")

    def _prompt_changed(self):
        length = len(self._prompt())
        self.preview.hide()
        self.counter.setText(f"{length} / 512")
        self.feedback("描述不能超过 512 个字符。" if length > 512 else "")
        self._controls()

    def edited(self):
        self._dirty = True
        self._reviewed = None
        self._trigger_form.refresh_large()
        self.preview.hide()
        self.feedback("")

    def feedback(self, source):
        self._feedback_key = source
        self.status.setText(tr(source))
        self.status.setVisible(bool(source))

    def _show(self, index):
        if index != 2:
            self._reviewed = None
            self.review.clear()
        with QSignalBlocker(self.tabs):
            self.tabs.setCurrentIndex(index)
        self.pages.setCurrentIndex(index)
        if index == 2:
            self.feedback("保存后工作流保持停用。请在工作流列表中启用，等待 GitHub 更新。"
                          if requires_fetch(self._reviewed) else "保存后工作流保持停用。请在工作流列表中手动启用或运行。")
        else:
            self.feedback("")
        self._controls()

    def _tab(self, index):
        if index == 2:
            with QSignalBlocker(self.tabs):
                self.tabs.setCurrentIndex(self.pages.currentIndex())
            self._validate()
        else:
            self._show(index)

    def _next(self):
        if self.next.isEnabled():
            (lambda: self._show(1), self._validate, self.accept)[self.pages.currentIndex()]()

    def _back(self):
        if self.pages.currentIndex() > 0:
            self._show(self.pages.currentIndex() - 1)

    def _draft(self):
        text = self._prompt()
        if self.generate.isEnabled() and 0 < len(text) <= 512:
            self._request(dict(action="draft", text=text, offset=local_offset(), zone=local_zone()))

    def _validate(self):
        if not self.ready():
            self.feedback("请等待设备授权和连接恢复")
            return
        if self._prompt() and self._prompt() != self._applied:
            self._show(0)
            self.prompt.setFocus()
            self.feedback("描述尚未生成草稿。请点击生成草稿，或清空描述后使用表单。")
            return
        plan = dict(name=self.name.text().strip(), trigger=deepcopy(self._trigger_form.data), steps=self.steps.value())
        issue = setup_error(plan["name"], plan["trigger"])
        if requires_large(plan) and not supports_large(self.s.data):
            issue = "large_archive", LARGE_UPGRADE
        if issue:
            self._show(0)
            key, message = issue
            control = self.name if key == "name" else self._trigger_form.widgets.get(key, self.trigger)
            control.setFocus()
            self.setup.ensureWidgetVisible(control)
            self.feedback(message)
            return
        for i, row in enumerate(plan["steps"]):
            issue = step_error(row)
            if "fetch" in row["params"]:
                if plan["trigger"]["kind"] != "github":
                    issue = "fetch", FETCH_TRIGGER
                elif not supports_fetch(self.s.data):
                    issue = "fetch", FETCH_UPGRADE
            if issue:
                self._show(1)
                self.steps.focus_field(i, issue[0])
                self.feedback(issue[1])
                return
        if not complete(plan):
            self.feedback("请补全触发条件和步骤参数。")
            return
        if len(json.dumps(plan, ensure_ascii=False, separators=(",", ":")).encode()) > 65536:
            self.feedback("工作流内容过长或包含不支持的字符")
            return
        self._request(dict(action="validate", definition=plan))

    def _timeout(self):
        self._pending = None
        self.feedback("请求超时，请检查连接后重试。")
        self._controls()

    def _request(self, request):
        if not self.ready() or self._pending:
            return
        draft = request["action"] == "draft"
        ticket = self._pending = object()
        self._controls()
        self.timer.start()
        self.feedback("正在生成草稿…" if draft else "正在校验工作流…")

        def received(reply, error=None):
            if not isValid(self) or self.closed or self._pending is not ticket:
                return
            self.timer.stop()
            if (not self.ready() or self._fetch_supported != supports_fetch(self.s.data)
                    or self._large_supported != supports_large(self.s.data)):
                self._sync()
                return
            data = reply.get("definition") if isinstance(reply, dict) else None
            valid = editable(data) if draft else matches(request["definition"], data)
            messages = _messages(reply) if valid else None
            if valid and draft and requires_large(data):
                self.feedback("草稿不能授权下载大型 GitHub ZIP。请在表单中手动设置。")
            elif valid and requires_fetch(data) and not self._fetch_supported:
                self.feedback(FETCH_UPGRADE)
            elif messages is None:
                fallback = ("无法生成草稿，请检查描述和连接。" if draft else
                            "工作流校验失败，请检查参数和连接。")
                self.feedback(next((k for k in _ERRORS if error in (k, tr(k))), fallback))
            elif draft:
                if (not self._dirty and not self._editing) or confirm_action(
                        self, tr("替换草稿"), tr("用新草稿替换当前名称、触发条件和全部步骤？"), tr("替换草稿")):
                    if not isValid(self) or not self.ready() or self._pending is not ticket:
                        return
                    self._apply_draft(deepcopy(data), request["text"], messages)
                elif isValid(self) and not self.closed:
                    self.feedback("已保留当前表单。")
            else:
                self._reviewed = deepcopy(data)
                self.ack.setChecked(False)
                self._render_review()
                self._show(2)
            if isValid(self) and self._pending is ticket:
                self._pending = None
                self._controls()

        self.s.api.post("workflows", deepcopy(request), received, lambda error: received(None, error))

    def _apply_draft(self, plan, text, messages):
        for item in [plan, *plan["steps"]]:
            translated = tr(item["name"])
            if len(translated) <= 80:
                item["name"] = translated
        self._messages = messages
        self._applied = text
        self._dirty = True
        self._load(plan)
        self._render_preview(plan)
        self._show(0)
        self.setup.verticalScrollBar().setValue(0)
        self.feedback("草稿已生成。请核对触发条件和每个步骤。")

    def _render_preview(self, plan):
        # Show only the actual draft response. Missing values remain visible,
        # and any subsequent edit removes this snapshot until regenerated.
        trigger = plan["trigger"]
        lines = [tr("工作流解析结果") + " · " + trigger_summary(trigger)]
        for i, step in enumerate(plan["steps"], 1):
            lines.append(f"{i}. " + step_summary(step, github=trigger["kind"] == "github"))
        self.preview.setPlainText("\n".join(lines))
        self.preview.show()

    def _render_review(self):
        plan = self._reviewed
        self.review.clear()
        cursor = QTextCursor(self.review.document())
        normal, bold = QTextCharFormat(), QTextCharFormat()
        bold.setFontWeight(600)

        def text(line, heading=False):
            cursor.insertText(line + "\n", bold if heading else normal)

        text(plan["name"], True)
        text(trigger_summary(plan["trigger"]))
        if requires_fetch(plan):
            text(tr(FETCH_ONLY))
            text(tr(FETCH_NOTE))
        if requires_large(plan):
            text(tr(LARGE_NOTE), True)
        if self._messages:
            text("\n" + tr("生成草稿时的提示"), True)
            for message in self._messages:
                text("•  " + tr(message))
        text("\n" + tr("步骤与依赖"), True)
        text(tr("只有前置步骤全部完成后才会继续。互不依赖的步骤可并行运行。"))
        positions = {row["id"]: i for i, row in enumerate(plan["steps"], 1)}
        notes = []
        for group in layers(plan["steps"]):
            for row in group:
                text("\n" + str(positions[row["id"]]) + ".  " + row["name"], True)
                text(step_summary(row, github=plan["trigger"]["kind"] == "github"))
                if row["needs"]:
                    refs = ", ".join(str(positions[key]) for key in row["needs"])
                    text(tr("等待步骤 {}", refs))
                else:
                    text(tr("无前置步骤"))
                note = NOTES[row["action"]]
                if note not in notes:
                    notes.append(note)
        text("\n" + tr("运行前须知"), True)
        for note in notes:
            text("•  " + tr(note))
        self.review.moveCursor(QTextCursor.Start)

    def value(self):
        return deepcopy(self._accepted) if self._accepted else {}

    def accept(self):
        if self.pages.currentIndex() == 2 and self.ready() and self.next.isEnabled() and self._reviewed:
            if (requires_fetch(self._reviewed) and not supports_fetch(self.s.data)
                    or requires_large(self._reviewed) and not supports_large(self.s.data)):
                self._sync()
                return
            self._accepted = deepcopy(self._reviewed)
            super().accept()

    def reject(self):
        if self.closed or self._closing:
            return
        if self._dirty or self.prompt.toPlainText() != self._copied:
            self._closing = True
            discard = confirm_action(self, tr("取消编辑"), tr("放弃当前未保存的工作流草稿？"), tr("放弃"))
            self._closing = False
            if not discard or not isValid(self) or self.closed:
                return
        super().reject()

    def done(self, result):
        if not self.closed:
            self.closed = True
            self.timer.stop()
            self._pending = self._reviewed = None
            QObject.disconnect(self._connection)
        super().done(result)

    def shutdown(self):
        if not self.closed:
            self._pending = None
            for dialog in self.findChildren(QDialog):
                if isValid(dialog) and dialog.isVisible():
                    dialog.reject()
            super().reject()

    def _captions(self):
        bind(self.prompt_note, "text",
             "支持中英文描述，也能识别日、韩、德、法、西语的常用日程、设备检查和事件提醒。描述由 Jarvis 服务器解析。请勿输入密码、令牌或命令。"
             if self._fetch_supported else "支持中文和英文描述。描述会发送给 Jarvis 服务器解析。请勿输入密码、令牌或命令。")
        self.setWindowTitle(tr("编辑工作流" if self._editing else "新建工作流") + " · Jarvis")
        self.tabs.setAccessibleName(tr("编辑工作流"))
        for i, key in enumerate(("触发条件", "步骤与依赖", "核对并保存")):
            self.tabs.setTabText(i, tr(key))
            self.tabs.setTabToolTip(i, tr(key))
        for i, source in enumerate(TRIGGERS.values()):
            self.trigger.setItemText(i, tr(source))

    def refresh_language(self):
        if self.closed:
            return
        self._captions()
        data = dict(name=self.name.text(), trigger=self._trigger_form.data, steps=self.steps.rows)
        self._load(data, self.steps.index)
        self.steps.refresh_language()
        if not self.preview.isHidden():
            self._render_preview(data)
        if self._reviewed:
            self._render_review()
        self.feedback(self._feedback_key)
        self._controls()

    def refresh_theme(self):
        for i, glyph in enumerate(("lightning", "branch", "check")):
            self.tabs.setTabIcon(i, icon(glyph, 16, "sideText"))
        self.tabs.setStyleSheet(
            "QTabBar::tab { padding: 8px 10px; border-radius: 7px; margin: 0px 1px; }"
            "QTabBar::tab:hover { background: " + color("hover") + "; }"
            "QTabBar::tab:selected { background: " + color("active") + "; font-weight: 600; }"
            "QTabBar::tab:focus { color: " + color("accent") + "; }")
        self.setStyleSheet(
            "QDateTimeEdit, QTimeEdit { border: 1px solid " + color("border") + "; border-radius: 7px; padding: 5px; }"
            "QDateTimeEdit:focus, QTimeEdit:focus { border-color: " + color("focus") + "; }")
