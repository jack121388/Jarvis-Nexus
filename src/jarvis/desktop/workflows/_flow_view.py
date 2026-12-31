"""Localized workflow summaries, execution evidence and explicit approvals."""
from html import escape

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QStyle, QStyledItemDelegate, QVBoxLayout,
)
from shiboken6 import isValid

from ..design import color, icon
from ..i18n import tr
from ..tasks._center_view import Reader, STATES, stamp, state
from ._editor_rules import requires_fetch, requires_large
from ._editor_summary import (
    FETCH_NOTE, FETCH_ONLY, LARGE_NOTE, NOTES, role_name, step_summary, trigger_name, trigger_summary,
)
from ._flow_model import FLOW, RUN, github_revision


_REASON = {
    "offline": "等待设备上线", "denied": "设备授权已失效", "changed": "设备身份已变化，请重新核对工作流",
    "uncertain": "结果待核实，未重复执行", "unavailable": "暂时无法执行", "blocked": "前置步骤尚未完成",
    "invalid": "步骤配置无效", "limits": "已达到执行上限", "waiting": "等待执行条件",
    "checking": "正在核对执行结果", "interrupted": "上次运行中断", "expired": "已过期",
    "unsupported": "设备不支持此操作", "trigger_offline": "触发设备离线",
    "trigger_unavailable": "暂时无法检查触发条件", "trigger_denied": "无权检查触发条件",
    "trigger_changed": "触发设备身份已变化", "trigger_rate_limit": "查询过于频繁，稍后重试",
    "trigger_expired": "触发时间已过", "trigger_invalid": "触发条件无效",
    "health_ok": "设备状态已采集", "health_unavailable": "无法读取设备状态",
    "backup_ok": "备份已完成并校验", "sync_ok": "单向同步已完成并校验", "verify_ok": "文件校验通过",
    "checksum": "文件校验未通过", "file_conflict": "目标文件已被修改或同名文件已存在",
    "file_changed": "源文件或目录在传输期间发生变化", "file_unavailable": "文件或目录不存在",
    "file_unsupported": "包含受保护、不可读取或不支持的文件", "file_limit": "文件数量、目录深度或大小超过限制",
    "file_io": "文件读写失败", "recipe_approval": "需要在目标设备上批准当前版本",
    "recipe_running": "正在运行已批准的操作", "recipe_failed": "构建或测试未通过", "recipe_ok": "构建或测试通过",
    "recipe_timeout": "执行设备已报告超时，结果待复核。未重复运行。",
    "recipe_unverified": "执行设备已停止此操作，结果仍待复核。未重复运行。",
    "recipe_absent": "执行设备上没有这次操作的记录。可复核结果，或取消运行以阻止迟到的请求启动。",
    "recipe_cancel_upgrade": "请更新执行设备上的 Jarvis。升级后会自动核对取消结果，核对前使用同一目录的其他任务会等待。",
    "github_event_required": "缺少触发本次运行的 GitHub 提交，无法执行此步骤。",
    "github_fetch_unavailable": "暂时无法获取本次 GitHub 提交的源码。",
    "github_fetch_limited": "GitHub 限制了源码下载请求，请稍后重试。",
    "github_archive_optin": "仓库超过常规下载限制。请编辑工作流，按需允许大仓库下载，再等待新的分支更新。",
    "github_archive_limit": "仓库超过大仓库限制。压缩包最多 256 MiB，解压总量最多 320 MiB。",
    "github_archive_budget": "大仓库下载已达到每小时 8 次的限制，请稍后重试。",
    "github_archive_busy": "已有两个大仓库正在下载，请稍后重试。",
    "github_source_invalid": "本次提交的源码无效、超出限制或不受支持。",
    "github_source_mismatch": "本地源码与本次提交不一致。请在运行设备上核对并批准相同版本，再复核此步骤。",
    "github_recipe_unsupported": "运行设备不支持核对 GitHub 提交，请更新该设备上的 Jarvis。",
    "notice_pending": "工作流结束时按通知设置处理", "notice_unavailable": "通知服务不可用",
    "service_disabled": "请先在维护页启用服务检查", "service_approval": "请在维护页单独授权本次重启，再复核此步骤",
    "service_busy": "仍有其他工作正在运行", "service_backoff": "服务处于冷却期",
    "service_unverified": "未能核验安装向导创建的服务", "service_pending": "正在核对重启结果",
    "service_uncertain": "未能确认服务重启，请人工核对", "service_restarted": "已确认服务重新启动",
    "service_healthy": "服务运行正常", "service_revoked": "服务授权已失效",
}
_METRICS = {
    "files": "校验文件", "directories": "目录", "unchanged": "内容相同", "bytes": "校验字节数",
    "cpu": "CPU 使用率", "memory": "内存使用率", "disk": "磁盘使用率", "checks": "检查项",
    "source_files": "参与核对的源码文件数", "source_bytes": "参与核对的源码字节数",
}
_CONFIRM = {
    "run": "立即执行下列步骤。本次手动运行不改变自动触发设置。",
    "enable": "启用后，服务器会在满足触发条件时自动执行这些步骤。",
    "disable": "停用后不再自动触发。需要时仍可手动运行。",
    "delete": "此工作流及其运行历史将被永久删除。已经执行的操作不会撤销。",
    "pause": "暂停后不再启动后续步骤。正在执行的操作可能仍会完成。",
    "resume": "从保存的进度继续执行。请先核对已完成的步骤。",
    "review": "将重新检查上次操作的结果。确认可以安全继续时，后续步骤可能开始执行。",
    "retry": "将先核验之前的结果，再尝试完成失败的步骤。请先核对执行记录。",
    "cancel": "取消运行会停用此工作流并停止后续步骤。正在执行的操作可能仍会完成，已完成的操作不会撤销。",
}


def reason(code):
    if not code:
        return ""
    if code in STATES:
        return state(code)[0]
    if code in RUN or code in FLOW:
        return tr((RUN.get(code) or FLOW.get(code))[0])
    return tr(_REASON.get(code, "未提供详细原因"))


def enabled(row):
    return tr("已启用" if row["enabled"] else "已停用")


def join(*parts):
    return "  ·  ".join(filter(None, parts))


def run_label(run):
    return join(stamp(run["created"]), state(run["status"])[0], f'{run["done"]}/{run["total"]}', run["id"][:8])


def _run_reason(run):
    if run["status"] == "running" and run["reason"] == "cancelled":
        return tr("正在取消，等待确认已提交的操作停止。")
    if run["status"] == "running" and run["reason"] == "paused":
        return tr("正在暂停…")
    return reason(run["reason"])


def describe(row):
    latest = row.get("latest")
    status = reason(row["reason"]) or (run_label(latest) if latest else tr("尚未运行"))
    return "\n".join((row["name"], join(enabled(row), trigger_name(row["trigger"]), tr("{} 个步骤", row["count"])),
                      status))


def _plain(text):
    return escape(text, quote=True).replace("\n", "<br>")


class Delegate(QStyledItemDelegate):
    """Leave the complete three-line summary accessible on narrow lists."""

    def sizeHint(self, option, index):
        return QSize(100, 3 * max(18, option.fontMetrics.height()) + 22)

    def paint(self, painter, option, index):
        row = index.data(Qt.UserRole)
        if not row:
            return
        rect, direction = option.rect, option.direction
        painter.save()
        painter.setClipRect(rect)
        painter.setRenderHint(QPainter.Antialiasing)
        selected = bool(option.state & QStyle.State_Selected)
        if selected or option.state & QStyle.State_MouseOver:
            focus = selected and option.state & QStyle.State_HasFocus
            painter.setPen(QColor(color("focus")) if focus else Qt.NoPen)
            painter.setBrush(QColor(color("active" if selected else "hover")))
            painter.drawRoundedRect(rect.adjusted(1, 2, -1, -2), 9, 9)
        h = max(18, option.fontMetrics.height())

        def area(x, y, w, height):
            return QStyle.visualRect(direction, rect, QRect(rect.left() + x, rect.top() + y, w, height))

        def line(i, value, tone, glyph=""):
            y = 9 + i * (h + 2)
            font = QFont(option.font)
            if i == 0:
                font.setWeight(QFont.DemiBold if selected else QFont.Medium)
            else:
                font.setPixelSize(12)
            if glyph:
                icon(glyph, 15, tone).paint(painter, area(11, y + (h - 15) // 2, 15, 15))
            x = 32 if glyph else 11
            width = max(0, rect.width() - x - 10)
            painter.setPen(QColor(color(tone)))
            painter.setFont(font)
            painter.drawText(area(x, y, width, h), QStyle.visualAlignment(direction, Qt.AlignLeft) | Qt.AlignVCenter,
                             QFontMetrics(font).elidedText(value, Qt.ElideRight, width))

        line(0, row["name"], "fg")
        line(1, join(enabled(row), trigger_name(row["trigger"]), tr("{} 个步骤", row["count"])), "muted",
             "branch" if row["enabled"] else "pause")
        latest = row.get("latest")
        if row["reason"]:
            line(2, reason(row["reason"]), "permission", "alert")
        elif latest:
            label, glyph, tone = state(latest["status"])
            line(2, join(label, f'{latest["done"]}/{latest["total"]}', stamp(latest["created"], True)), tone, glyph)
        else:
            line(2, tr("尚未运行"), "muted", "history")
        painter.restore()


def _block(text, tone="fg", *, heading=False, link=""):
    if not text:
        return ""
    body = _plain(text)
    if link:
        body = f'<a style="color:{color("accent")}" href="flow:{link}">{body}</a>'
    weight = "font-weight:600;" if heading else ""
    top = 12 if heading else 4
    return f'<p style="margin:{top}px 0 2px 0;white-space:pre-wrap;{weight}color:{color(tone)}">{body}</p>'


def _times(row):
    return join(*(tr(label) + " " + stamp(row.get(key)) for key, label in (
        ("started", "开始"), ("ended", "结束")) if stamp(row.get(key))))


def _report(step):
    report = step.get("report", {})
    values = []
    for key, label in _METRICS.items():
        if key in report:
            unit = "%" if key in ("cpu", "memory", "disk") else ""
            values.append(f"{tr(label)} {report[key]:,}{unit}")
    return join(*values)


def source_link(run, step):
    return f"source/{run['id']}/{run['version']}/{step['id']}"


def _review(run, step, device):
    if not device or step["status"] != "waiting_user":
        return ""
    from ...resources._workflow_source import can_review

    role = step["role"]
    if not can_review(run, step, role):
        return ""
    if role == device:
        return _block(tr("审核此提交的源码"), link=source_link(run, step))
    if role == "server":
        return (_block(tr("在服务器的 Jarvis 运行目录中审核此提交"), "sideText")
                + _block(f"python3 -BEs -m jarvis.server.recipe_grants review-source {run['id']} {step['id']}"))
    return _block(tr("请在 {} 上打开这条运行记录，审核此提交的源码。", role_name(role)), "sideText")


def _steps(plan, run=None, approval=False, builds=(), source_device=""):
    html = []
    if requires_fetch(plan):
        if not run:
            html.append(_block(tr(FETCH_ONLY), "permission"))
        html.append(_block(tr(FETCH_NOTE), "sideText"))
        if requires_large(plan):
            html.append(_block(tr(LARGE_NOTE), "permission"))
    outcomes = {s["id"]: s for s in run["steps"]} if run else {}
    links = {build.step: build.link for build in builds}
    for step in plan["steps"]:
        sid = step["id"]
        html.append(_block(join(step["name"], sid), heading=True))
        if run:
            record = outcomes[sid]
            status, _, tone = state(record["status"])
            detail = reason(record["reason"])
            html.append(_block(join(status, role_name(record["role"]), tr("尝试 {} 次", record["attempts"])),
                               tone))
            if detail and detail != status:
                html.append(_block(detail, tone))
            html.append(_block(_report(record)))
            html.append(_review(run, record, source_device))
            if sid in links:
                label = ("查看测试报告" if step["action"] == "test" else
                         "查看编译报告" if step["params"]["recipe"] == "python-build" else "查看构建产物")
                html.append(_block(tr(label), link=links[sid]))
            html.append(_block(_times(record), "muted"))
        html.append(_block(step_summary(step, github=plan["trigger"]["kind"] == "github"), "sideText"))
        if step["needs"]:
            html.append(_block(tr("前置步骤") + "  " + " · ".join(step["needs"]), "muted"))
        elif not run:
            html.append(_block(tr("无前置步骤"), "muted"))
        if approval and step["action"] in NOTES:
            html.append(_block(tr(NOTES[step["action"]]), "permission"))
    return "".join(html)


def _links(plan, device):
    html = []
    steps = plan["steps"]
    if any(s["role"] == "auto" for s in steps):
        html.append(_block(tr("查看设备调度"), link="placement"))
    if any(s["action"] == "service" for s in steps):
        html.append(_block(tr("查看服务维护"), link="maintenance"))
    if any(s["action"] in ("build", "test") and s["role"] == device for s in steps):
        html.append(_block(tr("查看本机构建和测试授权"), link="recipes"))
    if any(s["action"] == "notify" for s in steps):
        html.append(_block(tr("查看通知设置"), link="notifications"))
    return "".join(html)


def summary(row, device):
    latest = row.get("latest")
    plan = row["definition"]
    html = [_block(join(enabled(row), tr("创建端") + " " + role_name(row["owner"]), tr("{} 个步骤", row["count"])),
                   "sideText"),
            _block(reason(row["reason"]), "permission")]
    if not row["actions"] and not (latest and latest["actions"]):
        html.append(_block(tr("当前仅可查看"), "muted"))
    html.append(_block(tr("最近运行"), heading=True))
    html.append(_block(run_label(latest), link="latest") if latest else _block(tr("尚未运行"), "muted"))
    if latest:
        html.append(_block(_run_reason(latest), state(latest["status"])[2]))
    html.extend((_block(tr("触发条件"), heading=True), _block(trigger_summary(plan["trigger"]))))
    if row["enabled"] and row.get("next") is not None:
        label = "下次触发时间" if row["trigger"] in ("daily", "weekly", "interval", "once") else "下次检查时间"
        html.append(_block(tr(label) + "  " + stamp(row["next"]), "muted"))
    if row["trigger"] == "task" and plan["trigger"].get("task"):
        html.append(_block(tr("查看关联任务"), link="task"))
    html.append(_links(plan, device))
    html.append(_steps(plan))
    html.append(_block(tr("创建时间") + "  " + stamp(row["created"]), "muted", heading=True))
    html.append(_block(tr("更新时间") + "  " + stamp(row["updated"]), "muted"))
    html.append(_block(tr("工作流编号") + "  " + row["id"], "muted"))
    return "".join(html)


def evidence(run, device="", builds=(), source_device=""):
    plan = run["definition"]
    label, _, tone = state(run["status"])
    html = [_block(join(label, tr("已完成 {} 个步骤，共 {} 个", run["done"], run["total"])), tone, heading=True),
            _block(_run_reason(run), tone), _block(join(run["name"], trigger_name(run["trigger"]))),
            _block(_times(run), "muted"), _block(tr("运行编号") + "  " + run["id"], "muted")]
    revision = github_revision(run)
    if revision:
        html.append(_block(join(tr("触发提交"), revision), "sideText"))
    elif requires_fetch(plan):
        html.append(_block(reason("github_event_required"), "permission"))
    if device:
        html.append(_links(plan, device))
    html.extend((_block(tr("本次运行的配置"), heading=True), _block(trigger_summary(plan["trigger"])),
                 _steps(plan, run, builds=builds, source_device=source_device), _block(tr("最近执行日志"), heading=True)))
    if not run["logs"]:
        html.append(_block(tr("暂无执行日志"), "muted"))
    for entry in run["logs"]:
        html.append(_block(join(stamp(entry["at"]), entry["step"], reason(entry["code"])), "sideText"))
    return "".join(html)


def approve(parent, key, workflow, run):
    """Show the actual planned or recorded parameters in a scrollable native dialog."""
    title = tr((RUN.get(key) or FLOW[key])[0])
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    screen = dialog.screen().availableGeometry()
    dialog.resize(min(560, screen.width() - 40), min(510, screen.height() - 70))
    box = QVBoxLayout(dialog)
    box.setContentsMargins(16, 12, 16, 12)
    note = QLabel()
    note.setTextFormat(Qt.PlainText)
    note.setWordWrap(True)
    note.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    note.setText(tr("停用后不再监听 GitHub 更新。" if key == "disable" and
                    requires_fetch(workflow["definition"]) else _CONFIRM[key]))
    note.setProperty("heading", True)
    box.addWidget(note)
    viewer = Reader("核对工作流")
    row = run if key in RUN else workflow
    plan = row["definition"]
    text = _block(row["name"], heading=True) + _block(row["id"], "muted")
    if key in RUN:
        text += evidence(row)
    else:
        text += _block(trigger_summary(plan["trigger"]))
        if key == "enable" and workflow["trigger"] == "task" and plan["trigger"].get("task"):
            text += _block(tr("如果所选主任务已经完成，启用后可能立即运行一次。"), "permission")
        elif key == "enable" and workflow["trigger"] in NOTES:
            text += _block(tr(NOTES[workflow["trigger"]]), "permission")
        text += _steps(plan, approval=key in ("enable", "run"))
    viewer.show_text(row["id"], text, formatted=True)
    box.addWidget(viewer, 1)
    actions = QHBoxLayout()
    actions.addStretch()
    cancel = QPushButton(tr("返回"))
    proceed = QPushButton(title)
    for button in (cancel, proceed):
        button.setAutoDefault(False)
        button.setCursor(Qt.PointingHandCursor)
        actions.addWidget(button)
    cancel.setDefault(True)
    cancel.clicked.connect(dialog.reject)
    proceed.clicked.connect(dialog.accept)
    box.addLayout(actions)
    cancel.setFocus()
    accepted = dialog.exec() == QDialog.Accepted
    if isValid(dialog):
        dialog.deleteLater()
    return accepted
