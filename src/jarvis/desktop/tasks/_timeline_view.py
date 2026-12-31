"""Native timeline rows and selectable, read-only event details."""

from html import escape
import re

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import QStyle, QStyledItemDelegate

from ._center_view import ROLE, STATES, device, stamp, state
from ..design import color, icon
from ..i18n import tr
from ..workflows._editor_summary import ACTIONS
from ..workflows._flow_view import reason


ID = re.compile("[0-9a-f]{32}")
_LIMIT = 60
_LABELS = {
    "accepted": "接收任务", "started": "开始执行", "offline": "设备离线", "online": "设备上线",
    "question": "请求用户回答", "answered": "已结束本次提问", "paused": "暂停任务", "resumed": "继续任务",
    "failed": "任务失败", "completed": "任务完成", "cancelled": "任务取消", "interrupted": "执行中断",
    "uncertain": "结果未确认", "review": "等待核对", "unbound": "设备未绑定",
    "steered": "补充指令", "recovered": "恢复任务状态", "command": "运行命令", "read": "读取文件",
    "list": "列出目录", "search": "搜索", "files": "编辑文件", "mcp": "调用 MCP 工具",
    "tool": "调用工具", "agent": "协作任务", "image": "处理图片", "imageView": "查看图片",
    "imageGeneration": "生成图片", "context": "压缩上下文", "spawnAgent": "启动子任务",
    "sendInput": "补充子任务指令", "resumeAgent": "恢复子任务", "wait": "等待子任务",
    "closeAgent": "关闭子任务", "sendMessage": "发送协作消息", "followupTask": "继续子任务",
    "interruptAgent": "中断子任务", "listAgents": "查看子任务", "submitted": "已进入提交阶段",
    "confirmed": "已收到远端任务编号", "pausing": "请求暂停", "cancelling": "请求取消",
    "checking": "核对执行结果", "continued": "后续工作已转入关联任务",
    "restarted": "已记录恢复检查点", "plan": "更新计划",
}
_OPS = {"add": "新增", "update": "修改", "delete": "删除"}
_GLYPHS = {"status": "activity", "agent": "branch", "checkpoint": "save", "plan": "plan", "workflow": "branch",
           "command": "terminal", "files": "files", "read": "paper", "list": "folder",
           "search": "search", "image": "image", "imageView": "image", "imageGeneration": "image"}


def event_key(item):
    # Workflow rowids can be reused after a deletion. Include the run identity.
    return item.get("run", ""), item["seq"]


def _workflow(item, history):
    fields = {"kind", "at", "seq", "workflow", "run", "action", "role", "code", "task", "chat"}
    if history:
        fields.add("roleAtEvent")
        if type(item.get("roleAtEvent")) is not bool or item["roleAtEvent"] and not item["action"]:
            raise ValueError
    if (item.keys() != fields
            or not ID.fullmatch(item["run"]) or not ID.fullmatch(item["workflow"])
            or item["action"] not in ("", "unknown", *ACTIONS) or not item["action"] and item["role"]
            or not re.fullmatch("[a-z0-9_]{1,80}", item["code"])
            or (item["task"], item["chat"]) != ("", "") and not (
                ID.fullmatch(item["task"]) and ID.fullmatch(item["chat"]))):
        raise ValueError


def _matches(item, query):
    kind = query.get("kind", "")
    if kind == "task":
        if item["kind"] == "workflow":
            return False
    elif kind and item["kind"] != kind:
        return False
    role, chat, task = (query.get(k, "") for k in ("device", "chat", "task"))
    return (query.get("start", 0) <= item["at"] < query.get("end", 253402300800)
            and (not role or (item["role"] or "unknown") == role)
            and (not chat or item["chat"] == chat)
            and (not task or item["task"].startswith(task) or item.get("turn", "").startswith(task)))


def _task(item):
    if ("run" in item or not ID.fullmatch(item["task"]) or not ID.fullmatch(item["chat"])
            or item["turn"] != "" and not ID.fullmatch(item["turn"])
            or item["agent"] != "" and not ID.fullmatch(item["agent"])
            or item["kind"] not in ("status", "tool", "agent", "checkpoint", "plan")
            or not isinstance(item["code"], str) or not isinstance(item["status"], str)
            or not isinstance(item["files"], list) or type(item["fileCount"]) is not int
            or not len(item["files"]) <= item["fileCount"] < 2**31 or len(item["files"]) > 20):
        raise ValueError
    for change in item["files"]:
        if (change["op"] not in _OPS or not re.fullmatch(r"[\w.+/-]{1,200}", change["path"])
                or type(change["shortened"]) is not bool):
            raise ValueError


def rows(data, before, *, query=None):
    """Reject malformed replies before replacing the visible page."""
    items, more = data["items"], data["more"]
    if type(more) is not bool or not isinstance(items, list) or len(items) > _LIMIT or (more and not items):
        raise ValueError
    query = query or {}
    mixed = query.get("includeRuns") is True
    upper = before or 2**53
    if mixed:
        upper = tuple(before[:3]) if before else (253402300800,)
    seen = set()
    for item in items:
        if (not isinstance(item, dict) or type(item["seq"]) is not int or not 0 < item["seq"] < 2**53
                or not stamp(item["at"]) or not 0 <= item["at"] <= 253402300799
                or item["role"] not in ("", "mac", "windows", "server")):
            raise ValueError
        flow = item["kind"] == "workflow"
        if flow:
            if not mixed:
                raise ValueError
            _workflow(item, query.get("eventRoles") is True)
        else:
            _task(item)
        key = (item["at"], int(flow), item["seq"]) if mixed else item["seq"]
        if (key >= upper or (flow, item["seq"]) in seen or not _matches(item, query)
                or mixed and before and item["seq"] > before[3 + int(flow)]):
            raise ValueError
        seen.add((flow, item["seq"]))
        upper = key
    if mixed:
        cursor = data["cursor"]
        if more:
            if (not isinstance(cursor, list) or len(cursor) != 5 or type(cursor[0]) not in (int, float)
                    or not all(type(x) is int and 0 <= x < 2**53 for x in cursor[1:])
                    or tuple(cursor[:3]) != upper or before and cursor[3:] != before[3:]
                    or any(seq > cursor[3 + int(flow)] for flow, seq in seen)):
                raise ValueError
        elif cursor is not None:
            raise ValueError
    return items, more


def _operation(item):
    if item["kind"] == "workflow":
        return tr(ACTIONS.get(item["action"], "工作流步骤" if item["action"] else "工作流运行"))
    if item["kind"] == "agent":
        return tr("员工任务")
    if item["code"] == "files" and item["fileCount"]:
        if item["fileCount"] == 1 and item["files"]:
            change = item["files"][0]
            return tr(_OPS[change["op"]]) + " · " + change["path"].rsplit("/", 1)[-1]
        return tr("编辑 {} 个文件", item["fileCount"])
    return tr(_LABELS.get(item["code"], "任务状态更新"))


def _device_label(item):
    return "当时分派设备" if item.get("roleAtEvent") else "当前登记设备"


def _context(item):
    if item["kind"] == "workflow":
        assignment = tr(_device_label(item)) + " " + device(item["role"]) if item["action"] else ""
        return "  ·  ".join(filter(None, (assignment, tr("工作流") + " " + item["workflow"][:8],
                                         tr("运行编号") + " " + item["run"][:8])))
    agent = tr("子 Agent") + " " + item["agent"][:8] if item["agent"] else ""
    return "  ·  ".join(filter(None, (device(item["role"]), agent, tr("任务") + " " + item["task"][:8],
                                    tr("对话") + " " + item["chat"][:8])))


def _result(item):
    if item["kind"] == "workflow":
        code = item["code"]
        if code in STATES:
            return state(code)
        return reason(code), "branch", "muted"
    return state(item["status"])


def describe(item):
    return "  ·  ".join((stamp(item["at"]), _operation(item), _result(item)[0], _context(item)))


class EventDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(100, max(18, option.fontMetrics.height()) * 2 + 24)

    def paint(self, painter, option, index):
        item = index.data(ROLE)
        if not item:
            return
        rect = option.rect
        center = rect.height() // 2
        line = max(18, option.fontMetrics.height())
        painter.save()
        painter.setClipRect(rect)
        painter.setRenderHint(QPainter.Antialiasing)
        selected = bool(option.state & QStyle.State_Selected)
        if selected or option.state & QStyle.State_MouseOver:
            focus = selected and option.state & QStyle.State_HasFocus
            painter.setPen(QColor(color("focus")) if focus else Qt.NoPen)
            painter.setBrush(QColor(color("active" if selected else "hover")))
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 8, 8)

        def area(x, y, w, h=line):
            box = QRect(rect.x() + x, rect.y() + y, max(0, w), h)
            return QStyle.visualRect(option.direction, rect, box)

        def label(value, box, font, tone, end=False):
            if box.width() <= 0:
                return
            painter.setFont(font)
            painter.setPen(QColor(color(tone)))
            align = QStyle.visualAlignment(option.direction, Qt.AlignRight if end else Qt.AlignLeft)
            text = QFontMetrics(font).elidedText(value, Qt.ElideRight, box.width() - 1)
            painter.drawText(box, align | Qt.AlignVCenter, text)

        heading = QFont(option.font)
        heading.setWeight(QFont.DemiBold if selected else QFont.Medium)
        small = QFont(option.font)
        small.setPixelSize(12)
        metrics = QFontMetrics(small)
        status, _, tone = _result(item)
        date, clock = stamp(item["at"]).split()
        rail = max(metrics.horizontalAdvance(clock), metrics.horizontalAdvance(date)) + 26
        label(clock, area(6, center - line - 1, rail - 24), small, "sideText", True)
        label(date, area(6, center + 1, rail - 24), small, "muted", True)
        glyph = _GLYPHS.get(item["code"] if item["kind"] == "tool" else item["kind"], "effort")
        if index.row():
            painter.fillRect(area(rail, 0, 1, center - 13), QColor(color("border")))
        if index.row() + 1 < index.model().rowCount():
            painter.fillRect(area(rail, center + 13, 1, center - 12), QColor(color("border")))
        icon(glyph, 18, tone).paint(painter, area(rail - 9, center - 9, 18, 18))
        start = rail + 20
        width = rect.width() - start - 12
        tail = min(width // 2, metrics.horizontalAdvance(status) + 3)
        label(_operation(item), area(start, center - line - 1, width - tail - 7), heading, "fg")
        label(status, area(start + width - tail, center - line - 1, tail), small, tone, True)
        label(_context(item), area(start, center + 1, width), small, "muted")
        painter.restore()


def details(item, rtl):
    """Only localized labels and escaped, typed metadata. No links or resources."""
    direction, align = ("rtl", "right") if rtl else ("ltr", "left")
    content = []

    def line(label, value, tone="fg"):
        content.append(f'<p style="margin:5px 0"><span style="color:{color("muted")}">'
                       f'{escape(tr(label))}</span> &nbsp; <span style="color:{color(tone)}">'
                       f'{escape(value)}</span></p>')

    result, _, tone = _result(item)
    content.append(f'<h3 style="margin:0">{escape(_operation(item))}</h3>')
    line("操作时间", stamp(item["at"]))
    if item["kind"] == "workflow":
        line("运行记录", result, tone)
        if item["action"]:
            line(_device_label(item), device(item["role"]))
            if not item.get("roleAtEvent"):
                note = tr("步骤日志未记录当时的执行设备。")
                content.append(f'<p style="margin:5px 0;color:{color("muted")}">{escape(note)}</p>')
        line("工作流编号", item["workflow"])
        line("运行编号", item["run"])
        if item["task"]:
            line("所属对话", item["chat"][:8])
            line("关联任务", item["task"])
        return f'<div dir="{direction}" align="{align}">{"".join(content)}</div>'
    line("结果" if item["status"] in ("completed", "failed", "cancelled") else "当时状态", result, tone)
    line("等待设备" if item["status"] == "waiting_device" else "执行设备", device(item["role"]))
    if item["agent"]:
        line("子 Agent", item["agent"][:8])
    line("所属对话", item["chat"][:8])
    if item["turn"] and item["turn"] != item["task"]:
        line("主任务", item["turn"][:8])
    line("任务编号", item["task"])
    if item["code"] == "files" and item["status"] == "completed":
        content.append(f'<h4 style="margin-bottom:4px">{escape(tr("文件改动"))}</h4>')
        for change in item["files"]:
            path = ("…/" if change["shortened"] else "") + change["path"]
            line(_OPS[change["op"]], path)
        omitted = item["fileCount"] - len(item["files"])
        if omitted:
            content.append(escape(tr("另有 {} 项未显示路径", omitted)))
        elif not item["files"]:
            content.append(escape(tr("未收到可显示的文件路径")))
    return f'<div dir="{direction}" align="{align}">{"".join(content)}</div>'
