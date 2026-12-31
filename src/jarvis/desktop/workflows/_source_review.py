"""Approve one verified build input on its execution device, without starting a run."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from threading import Event

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QHBoxLayout, QProgressBar, QSizePolicy, QStyle, QStyleOptionButton,
    QTabWidget, QVBoxLayout,
)
from shiboken6 import isValid

from ...resources import _workflow_source as wire, protocol
from ..chat.attachments import _Click
from ..i18n import bind, tr
from ..resources.browser_view import size_text
from ..resources.labels import error_text
from ..tasks._center_view import Button, Reader
from ._editor_summary import RECIPES, role_name
from ._flow_model import ID
from ._flow_view import _block, join, reason, source_link
from ._source_files import Files, compare


_MESSAGES = {
    "changed": "源码、工具或设备登记已变化。请重新核对。",
    "not_found": "工作流或运行记录已不存在，请刷新列表",
    "invalid": "无法核对这次提交的源码，请刷新运行记录。",
    "unsupported": "文件格式不受支持，或本机缺少所需的构建工具。",
    "limit": "请检查源码大小和本机批准记录。最多保留 64 项授权和 256 MiB 提交源码。",
    "rate_limit": "GitHub 限制了源码下载请求，请稍后重试。",
    "unavailable": "暂时无法获取本次 GitHub 提交的源码。",
}


@dataclass(frozen=True)
class _Target:
    hub: object
    service: object
    epoch: int
    role: str
    creator: str
    local: str
    server: str
    auth: bytes
    cancellable: bool
    selection: tuple


def _cancellable(data):
    version = data.get("workflowSourceCancel")
    return type(version) is int and version == 1


def target(page, link):
    role = page._source_device()
    if not role:
        return
    run, flow = page.detail.run, page.detail.flow
    step = next((s for s in run["steps"] if source_link(run, s) == link), None)
    if not step or not wire.can_review(run, step, role):
        return
    s, hub = page.s, getattr(page.w, "resource_hub", None)
    if (not hub or not isValid(hub) or getattr(hub, "_closed", False) or hub.role != role
            or hub.scope != page._owner[3] or not hub.host.enabled or not isinstance(s.api.token, str)
            or not getattr(s, "_binding", None) or not callable(getattr(s, "_identity", None))
            or s._binding != s._identity(s.data)):
        return
    local, server = hub.binding(role), hub.binding("server")
    service = hub.host.services.get("recipes")
    if service is None or not protocol.valid_binding(server) or local != protocol.binding(hub.scope):
        return
    selection = (page._context, page._generation, flow["id"], flow["version"], run["id"], run["version"],
                 run["github_revision"], run["definition"], step)
    return _Target(hub, service, hub.host.epoch, role, flow["owner"], local, server,
                   sha256(s.api.token.encode()).digest(), _cancellable(s.data), selection)


def _summary(proposal, rows):
    source = proposal.review
    recipe = tr(RECIPES[source.recipe.split("-")[1]][source.recipe])
    parts = [
        _block(join(source.repo, source.branch or tr("默认分支")), heading=True),
        _block(join(tr("触发提交"), source.commit)),
        _block(join(tr("执行平台"), role_name(source.role), recipe), heading=True),
        _block(join(tr("本机项目目录"), source.root)),
        _block(tr("本机将单独保存这份源码，不修改项目文件。已登记的服务器可按此方案重复运行这个版本，直到你撤销授权。"),
               "permission"),
        _block(tr("测试和构建脚本可使用当前账户的权限并访问网络。请先审核全部源码与依赖。"), "permission"),
        _block(join(tr("{} 个文件", len(source.files)), size_text(source.size)), heading=True),
        _block(join(tr("源码 SHA-256"), source.digest)),
    ]
    if proposal.baseline:
        parts.extend((
            _block(join(tr("与本机上次批准的提交比较"), proposal.baseline[0]), "sideText"),
            _block(join(tr("源码 SHA-256"), proposal.baseline[1]), "sideText"),
            _block(join(*(tr(label) + " " + str(sum(r[0] == key for r in rows.values())) for key, label in
                          (("added", "新增"), ("modified", "已修改"), ("removed", "已移除"))))),
        ))
    if proposal.previous:
        parts.append(_block(tr("重新批准会清除上次授权保留的成果。已下载的副本不受影响。"), "permission"))
    parts.append(_block(tr("执行工具"), heading=True))
    for path, version in proposal.tools:
        parts.append(_block(path))
        parts.append(_block(version, "muted"))
    what = ("仅保留已验证的 CMake 二进制文件。" if source.recipe == "cmake-build"
            else "仅保留编译检查或测试汇总报告，不含源码和日志。")
    parts.extend((
        _block(tr("在本机保留成果，允许已登记的服务器读取"), heading=True),
        _block(tr(what) + " " + tr(
            "每次最多 32 项、128 MiB。7 天后不可读取，访问时清理过期数据。本机超过 64 组或 512 MiB 时会提前清理最早的成果。")),
        _block(join(tr("运行编号"), source.run, source.step), "muted"),
    ))
    return "".join(parts)


class _Choice(QCheckBox):
    """Keep the native indicator and accessible label at narrow widths."""

    def __init__(self, label):
        super().__init__()
        for field in ("text", "accessibleName", "toolTip"):
            bind(self, field, label)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)

    def paintEvent(self, event):
        if self.width() >= self.sizeHint().width():
            return super().paintEvent(event)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        region = self.style().subElementRect(QStyle.SE_CheckBoxContents, option, self)
        option.text = self.fontMetrics().elidedText(self.text(), Qt.ElideRight, region.width())
        with QPainter(self) as painter:
            self.style().drawControl(QStyle.CE_CheckBox, option, painter, self)


class Review(QDialog):
    def __init__(self, owner, link, choice):
        super().__init__(owner)
        self.owner, self.link, self.choice = owner, link, choice
        self.run = deepcopy(owner.detail.run)
        self._sender = owner._identity(), owner.s.connection_epoch
        self.closed = False
        self._stop = Event()
        self._ticket = self._transfer = self.proposal = None
        self._phase, self._failure = "loading", ""
        self.setObjectName("workflowSourceReview")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowFlag(Qt.WindowMaximizeButtonHint)
        bind(self, "windowTitle", "审核此提交的源码")
        box = QVBoxLayout(self)
        box.setContentsMargins(14, 12, 14, 12)
        box.setSpacing(8)
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.ElideRight)
        self.tabs.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.summary = Reader("提交概览")
        self.files = Files()
        self.tabs.addTab(self.summary, "")
        self.tabs.addTab(self.files, "")
        box.addWidget(self.tabs, 1)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(7)
        bind(self.progress, "accessibleName", "下载进度")
        box.addWidget(self.progress)
        self.replace = _Choice("重新批准会清除上次授权保留的成果。已下载的副本不受影响。")
        self.retain = _Choice("在本机保留成果，允许已登记的服务器读取")
        self.trust = _Choice("我已审核并信任这些源码和依赖")
        self.replace.toggled.connect(self._replacement)
        self.retain.toggled.connect(lambda: self.trust.setChecked(False))
        self.trust.toggled.connect(self._ready)
        box.addWidget(self.replace)
        box.addWidget(self.retain)
        box.addWidget(self.trust)
        footer = QHBoxLayout()
        footer.addStretch()
        self.cancel = Button("取消", "x")
        self.cancel.clicked.connect(self.reject)
        self.close_button = Button("关闭", "x")
        self.close_button.clicked.connect(self.reject)
        self.approve = Button("批准此版本", "shield", "bg")
        self.approve.setProperty("primary", True)
        _Click(self.approve, self._decision, self._approve)
        for button in (self.cancel, self.close_button, self.approve):
            footer.addWidget(button)
        box.addLayout(footer)
        self._wait = QTimer(self, singleShot=True)
        self._wait.timeout.connect(self._pull)
        self._deadline = QTimer(self, singleShot=True)
        self._deadline.timeout.connect(self._timeout)
        self.clock = QTimer(self, interval=650)
        self.clock.timeout.connect(self.check)
        self.finished.connect(self._closed)
        self.destroyed.connect(self._stop.set)
        self.clock.start()
        self.refresh_language()
        self.resize(QSize(820, 632).boundedTo(self.screen().availableGeometry().size() - QSize(44, 78)))

    def refresh_language(self):
        for index, text in enumerate(("提交概览", "源码文件")):
            self.tabs.setTabText(index, tr(text))
            self.tabs.setTabToolTip(index, tr(text))
        self.files.refresh_language()
        self.refresh_theme()

    def refresh_theme(self):
        active = self._phase == "review"
        finished = self._phase in ("error", "done")
        self.tabs.setTabVisible(1, active)
        self.progress.setVisible(self._phase == "loading")
        self.replace.setVisible(active and bool(self.proposal.previous))
        self.trust.setEnabled(active and (not self.proposal.previous or self.replace.isChecked()))
        self.retain.setVisible(active)
        self.trust.setVisible(active)
        self.approve.setVisible(active)
        self.cancel.setVisible(not finished)
        self.cancel.setEnabled(self._phase != "saving")
        self.close_button.setVisible(finished)
        self._ready()
        if active:
            text = _summary(self.proposal, self.files.rows)
        else:
            tone = "sideText"
            if self._phase == "error":
                tone = "error"
                if self._failure.startswith("github_archive_"):
                    note = reason(self._failure)
                else:
                    note = tr(_MESSAGES[self._failure]) if self._failure in _MESSAGES else error_text(self._failure)
            elif self._phase == "done":
                tone = "ok"
                note = tr("已在本机批准此提交。请在创建工作流的 {} 上点击“复核结果”继续。",
                          role_name(self.choice.creator))
            elif self._phase == "loading":
                note = tr("正在获取并校验提交源码…")
                got, size = (self._transfer.received, self._transfer.size) if self._transfer else (0, 0)
                self.progress.setRange(0, size)
                self.progress.setValue(got)
                if size:
                    note += f"  {got * 100 // size}%  ·  {size_text(got)} / {size_text(size)}"
                self.progress.setAccessibleDescription(note)
            else:
                note = tr("正在复核源码…")
            text = _block(note, tone, heading=True) + _block(self.run["name"])
            text += _block(join(tr("触发提交"), self.run["github_revision"]), "sideText")
        self.summary.show_text(self._phase, text, formatted=True)

    def _replacement(self, checked):
        self.trust.setChecked(False)
        self.trust.setEnabled(checked)

    def _ready(self):
        self.approve.setEnabled(self._decision() is not None)

    def _decision(self):
        if (self._phase == "review" and self.trust.isChecked() and self._ticket is None
                and (not self.proposal.previous or self.replace.isChecked())):
            return self.choice, id(self.proposal), self.retain.isChecked()

    def check(self):
        if not isValid(self) or self.closed:
            return False
        if (not isValid(self.owner) or self.owner._source is not self
                or self.choice != target(self.owner, self.link) or self.owner.detail.run != self.run):
            self.shutdown()
            return False
        return True

    def _closed(self):
        self.closed = True
        self._stop.set()
        self.clock.stop()
        self._wait.stop()
        self._discard()

    def _release(self, transfer):
        # Release only through the original enrollment. If credentials or the
        # route changed, leave cleanup to the bounded server lease.
        page, choice = self.owner, self.choice
        if (not choice.cancellable or not isValid(page) or not isValid(page.w)
                or page.w.s is not page.s or self._sender != (page._identity(), page.s.connection_epoch)):
            return
        s, hub = page.s, choice.hub
        if (not s.online or s.authorization_lost or getattr(s, "_closed", False)
                or getattr(s.api, "_closed", False) or not _cancellable(s.data)
                or not isinstance(s.api.token, str) or sha256(s.api.token.encode()).digest() != choice.auth
                or s._binding != s._identity(s.data) or getattr(page.w, "resource_hub", None) is not hub
                or not isValid(hub) or getattr(hub, "_closed", False) or hub.host.epoch != choice.epoch
                or hub.binding(choice.role) != choice.local or hub.binding("server") != choice.server):
            return
        body = transfer.cancel_request()
        if body:
            s.api.post("workflows", body, lambda _: None, lambda _: None)

    def _discard(self):
        self._deadline.stop()
        transfer = self._transfer
        self._ticket = self._transfer = self.proposal = None
        if transfer:
            self._release(transfer)
        self.files.display({})
        self.trust.setChecked(False)
        self.retain.setChecked(False)
        self.replace.setChecked(False)
        self.summary.show_text("", "")

    def shutdown(self):
        if not self.closed:
            super().reject()

    def reject(self):
        # A grant that is already being written cannot truthfully be cancelled.
        if not self.closed and self._phase != "saving":
            super().reject()

    def _timeout(self):
        if self.check() and self._phase in ("loading", "confirming"):
            self._fail("timeout")

    def _fail(self, code):
        self._wait.stop()
        self._phase, self._failure = "error", code
        self._discard()
        self.refresh_theme()
        self.close_button.setFocus()

    def _guard(self, deliver):
        ticket = self._ticket = object()

        def finish(value):
            if not isValid(self) or self._ticket is not ticket or not self.check():
                return
            self._ticket = None
            deliver(value)

        return finish

    def _request(self, body, apply):
        def result(pair):
            value, error = pair
            if error is None:
                apply(value)
            else:
                self._fail("denied" if getattr(error, "status", 0) == 403 else "offline")

        resolve = self._guard(result)
        self.owner.s.api.post("workflows", body, lambda value: resolve((value, None)),
                              lambda error: resolve((None, error)))

    def _local(self, work, apply):
        choice, cancelled, host = self.choice, self._stop, self.choice.hub.host

        def run():
            with protocol.guarded(lambda: not cancelled.is_set() and host.enabled and host.epoch == choice.epoch):
                if not protocol.authorized():
                    raise protocol.ResourceError("denied")
                return work(choice.service)

        def result(pair):
            value, code = pair
            if code:
                self._fail(code)
            else:
                apply(value)

        resolve = self._guard(result)
        choice.hub.submit(self, run, lambda value: resolve((value, "")), lambda code: resolve((None, code)))

    def load(self):
        if not self.check() or self._transfer is not None:
            return
        step = next(s for s in self.run["steps"] if source_link(self.run, s) == self.link)
        try:
            self._transfer = wire.SourceTransfer(self.run, step, self.choice.role,
                                                 self.choice.local, self.choice.server,
                                                 cancellable=self.choice.cancellable)
        except protocol.ResourceError as error:
            return self._fail(error.code)
        self._deadline.start(5 * 60_000)
        self._pull()

    def _pull(self):
        if not self.check() or not self._transfer:
            return
        try:
            body = self._transfer.request()
        except protocol.ResourceError as error:
            return self._fail(error.code)
        self._request(body, self._received)

    def _received(self, reply):
        transfer = self._transfer

        def read(service):
            review = transfer.accept(reply)
            if review is None:
                return None
            proposal = service.inspect_source(review)
            return proposal, compare(proposal)

        self._local(read, self._loaded)

    def _loaded(self, result):
        if result is None:
            self.refresh_theme()
            self._wait.start(self._transfer.wait_ms)
            return
        self._deadline.stop()
        self.proposal, rows = result
        self.files.display(rows)
        self._phase = "review"
        self.refresh_theme()
        self.cancel.setFocus()

    def _approve(self):
        decision = self._decision()
        if decision is None or not self.check():
            return
        self._phase = "confirming"
        self.refresh_theme()
        try:
            body = self._transfer.confirm_request()
        except protocol.ResourceError as error:
            return self._fail(error.code)
        self._deadline.start(60_000)
        self._request(body, lambda reply: self._confirmed(reply, decision[-1]))

    def _confirmed(self, reply, retain):
        try:
            if self._transfer.confirm(reply) is not True:
                raise protocol.ResourceError("changed")
        except protocol.ResourceError as error:
            return self._fail(error.code)
        self._deadline.stop()
        self._phase = "saving"
        self.refresh_theme()
        proposal = self.proposal
        self._local(lambda service: service.approve_source(proposal, retain=retain), self._saved)

    def _saved(self, grant):
        if not isinstance(grant, str) or not ID.fullmatch(grant):
            return self._fail("uncertain")
        self._phase = "done"
        self._discard()
        self.refresh_theme()
        self.close_button.setFocus()
