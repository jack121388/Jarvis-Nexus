"""Inline workflow execution details. All mutations stay on the workflow API."""

from copy import deepcopy
import hashlib
from html import escape
import json
import math

from PySide6.QtWidgets import QDialog, QHBoxLayout, QProgressBar, QVBoxLayout, QWidget
from shiboken6 import isValid

from .._selection import selected_item
from ..chat.attachments import _Click
from ..design import color
from ..i18n import bind, tr
from ..remote.access import scope_of
from ..workflows import _flow_model as model
from ..workflows._editor_rules import supports_fetch, supports_large
from ..workflows._editor_summary import ROLES, TRIGGERS
from ..workflows._flow_view import approve, evidence, join
from ._center_view import ROLE, STATES, Button, Caption, Reader, device, elapsed, name, progress, run_state, stamp


def _supports_review(data):
    review = data.get("workflowGithubReview")
    return type(review) is int and review == 1 and supports_fetch(data)


def grant(session):
    data = session.data
    if not all(type(data.get(k)) is int and data[k] == 1 for k in ("workflowTasks", "workflows")):
        return None
    scope, token = scope_of(data), getattr(session.api, "token", None)
    if (scope and type(token) is str and token and data.get("device") in ("windows", "mac")
            and getattr(session, "_binding", None) and callable(getattr(session, "_identity", None))
            and session._binding == session._identity(data)):
        return (scope, data["device"], supports_fetch(data), _supports_review(data), supports_large(data),
                hashlib.sha256(token.encode()).digest())


def valid_summary(row):
    roles, updated, steps = row.get("roles"), row.get("updated"), progress(row)
    return (all(isinstance(row.get(k), str) for k in ("id", "name", "workflow", "version", "status", "trigger"))
            and row["id"].startswith("run:") and model.ID.fullmatch(row["id"][4:])
            and model.ID.fullmatch(row["version"]) and model.ID.fullmatch(row["workflow"])
            and len(row["name"]) <= 160 and row["status"] in STATES and row["trigger"] in TRIGGERS
            and row.get("owner") in ("mac", "windows") and isinstance(roles, list) and 0 < len(roles) <= len(ROLES)
            and all(isinstance(r, str) and r in ROLES for r in roles) and len(roles) == len(set(roles))
            and type(updated) in (float, int) and 0 <= updated <= 253402300799 and math.isfinite(updated)
            and steps is not None and steps[1] <= 24)


def _valid_run(row, workflow):
    if not model.run(row, workflow, detail=True):
        return False
    allowed = {
        "paused": ("resume", "cancel"), "waiting_user": ("review", "cancel"),
        "queued": ("pause", "cancel"), "waiting_device": ("pause", "cancel"),
        "running": ("pause", "cancel"), "failed": ("retry",),
    }.get(row["status"], ())
    if row["status"] == "running":
        if row["reason"] in ("cancelled", "changed"):
            allowed = ()
        elif row["reason"] == "paused":
            allowed = ("cancel",)
    return all(action in allowed for action in row["actions"])


def valid_receipt(reply, run):
    row = reply.get("run") if isinstance(reply, dict) else None
    return (_valid_run(row, run["workflow"]) and row["id"] == run["id"] and row["trigger"] == run["trigger"]
            and row["definition"] == run["definition"] and model.github_revision(row) == model.github_revision(run))


def source_proof(run):
    """Bind a retry to the frozen source definition and commit, independent of newer logs."""
    binding = model.source_binding(run)
    if binding:
        return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).digest()


def error_message(error):
    from ..workflows.dashboard import _safe_error
    return tr(_safe_error(error, "未能提交操作，请刷新后重试。"))


class RunDetail(QWidget):
    def __init__(self, page):
        super().__init__()
        self.page = page
        self.run = self._proof = self._row = self._now = None
        self._actions = ()
        box = QVBoxLayout(self)
        box.setSpacing(7)
        self.title = Caption()
        self.title.setStyleSheet("font-size:17px; font-weight:600")
        self.status = Caption()
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(6)
        bind(self.progress, "accessibleName", "计划进度")
        self.reader = Reader("运行详情与日志")
        self.reader.anchorClicked.connect(self._link)
        for widget in (self.title, self.status, self.progress, self.reader):
            box.addWidget(widget, int(widget is self.reader))
        actions = QHBoxLayout()
        actions.setSpacing(4)
        self.buttons = {}
        for key, (label, glyph) in model.RUN.items():
            button = Button(label, glyph, "error" if key == "cancel" else "fg")
            _Click(button, self._target, lambda k=key: self._act(k))
            self.buttons[key] = button
            actions.addWidget(button)
        actions.addStretch()
        self.open = Button("在工作流中查看", "branch")
        _Click(self.open, self._target, self._open)
        actions.addWidget(self.open)
        box.addLayout(actions)
        self.refresh_language()

    def _target(self):
        p = self.page
        item = selected_item(p.rows)
        if (self.run and item and self.isVisible() and not p._writing and p._fresh and
                p._context and p._context[-1] and p._context == p._session() and
                item.data(ROLE)["id"] == p._selected == self._row["id"]):
            return p._context, p._generation, p._selected, self._proof, self._actions

    def _act(self, key):
        p, target = self.page, self._target()
        if not target or p._confirming or key not in self._actions:
            return
        run = deepcopy(self.run)
        p._confirming = True
        try:
            approved = approve(self, key, None, run)
        finally:
            p._confirming = False
        if not approved or not isValid(self) or p.closed:
            return
        if target != self._target() or run != self.run:
            p._warning = tr("工作流或连接已变化，请重新核对。")
            p._render()
            return
        p._submit(key, target, run, workflow=True)

    def _open(self):
        from ..workflows.shell import open_workflows

        if self._target() and not self.page._confirming:
            open_workflows(self.page.w, workflow=self.run["workflow"], run=self.run["id"])

    def _link(self, url):
        if not self._target() or self.page._confirming or url.scheme() != "flow":
            return
        if url.path() in ("placement", "maintenance", "recipes"):
            self.page.w.open_workflows(kind=url.path())
        elif url.path() == "history":
            self._open()
        elif url.path() == "notifications":
            self.page.w.open_tasks(kind="notifications", task="")
        elif url.path() == "task":
            trigger = self.run["definition"]["trigger"]
            if trigger["kind"] == "task":
                self.page.focus_task(trigger.get("task"))

    def clear(self):
        self.run = self._proof = self._row = self._now = None
        self._actions = ()
        self.reader.show_text("", "")
        self.status.clear()
        self.title.clear()
        self.progress.reset()
        for dialog in self.findChildren(QDialog):
            if dialog.isVisible():
                dialog.reject()

    def inspect(self, reply, row):
        run = reply.get("run") if isinstance(reply, dict) else None
        now = reply.get("now") if isinstance(reply, dict) else None
        if (not _valid_run(run, row["workflow"]) or "run:" + run["id"] != row["id"]
                or row["trigger"] != run["trigger"]
                or type(now) not in (int, float) or not 0 <= now <= 253402300799 or not math.isfinite(now)):
            return False
        # Bind a held button or confirmation to the actual plan, step evidence
        # and GitHub revision. Elapsed wall time alone does not change the target.
        self._proof = hashlib.sha256(json.dumps(run, sort_keys=True).encode()).digest()
        self.run, self._row, self._now = run, row, now
        data = self.page.s.data
        self._actions = (model.actions(run, supports_fetch(data), supports_large(data))
                         if row["owner"] == data["device"] else ())
        self._content()
        return True

    def render(self):
        if not self.run:
            return
        ready = bool(self._target())
        for key, button in self.buttons.items():
            button.setVisible(key in self._actions)
            button.setEnabled(ready)
        self.open.setEnabled(ready)

    def refresh_language(self):
        rtl = self.isRightToLeft()
        self.layout().setContentsMargins(0 if rtl else 12, 4, 12 if rtl else 0, 0)
        self.refresh_theme()

    def refresh_theme(self):
        self.progress.setStyleSheet(
            "QProgressBar {border:none; border-radius:3px; background:" + color("soft") + "}"
            "QProgressBar::chunk {border-radius:3px; background:" + color("accent") + "}")
        if self.run:
            self._content()

    def _content(self):
        row = self.run
        title = name(self._row)
        self.title.setText(title)
        self.title.setToolTip("<qt>" + escape(title) + "</qt>")
        label, _, tone = run_state(row)
        units = f'{row["done"]} / {row["total"]}'
        start = row.get("started")
        stop = row.get("ended") if row.get("ended") is not None else self._now
        duration = elapsed(stop - start) if start is not None else ""
        self.status.setText(join(label, units, tr("耗时 {}", duration) if duration else ""))
        self.status.setStyleSheet(f'color:{color(tone)}; font-weight:600')
        self.progress.setRange(0, row["total"])
        self.progress.setValue(row["done"])
        self.progress.setAccessibleDescription(units)
        meta = [tr("创建端") + " " + device(self._row["owner"]),
                tr("创建时间") + " " + stamp(row["created"]), tr("更新时间") + " " + stamp(row["updated"])]
        if not self._actions:
            meta.append(tr("当前仅可查看"))
        html = "<p>" + escape(join(*meta)) + "</p>"
        trigger = row["definition"]["trigger"]
        if trigger["kind"] == "task" and trigger.get("task"):
            html += '<p><a href="flow:task">' + escape(tr("查看关联任务")) + "</a></p>"
        upgrade = model.source_upgrade(row["definition"], self.page.s.data)
        if upgrade:
            html += "<p>" + escape(tr(upgrade)) + "</p>"
        elif row["status"] == "waiting_user" and model.github_revision(row) and _supports_review(self.page.s.data):
            pending = {s["id"] for s in row["steps"] if s["status"] == "waiting_user"
                       and s["reason"] in ("recipe_approval", "github_source_mismatch")
                       and s.get("report", {}).get("source_files", 0) > 0 and "source_bytes" in s["report"]}
            if any(s["id"] in pending and s["params"].get("fetch") == "github"
                   for s in row["definition"]["steps"]):
                html += '<p><a href="flow:history">' + escape(tr("在工作流中查看源码审核步骤")) + "</a></p>"
        self.reader.show_text(row["id"], html + evidence(row, self.page.s.data["device"]), formatted=True)
