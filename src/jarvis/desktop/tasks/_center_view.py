"""Presentation of a server task. No UI estimates of execution state or progress."""
from datetime import datetime
from html import escape
import math
import re

from PySide6.QtCore import QRect, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor, QFont, QFontDatabase, QFontMetrics, QPainter, QTextBlockFormat, QTextCharFormat,
    QTextCursor, QTextOption,
)
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QProgressBar, QPushButton, QSizePolicy, QStyle, QStyledItemDelegate,
    QStyleOptionButton, QTabWidget, QTextBrowser, QVBoxLayout, QWidget,
)

from ..chat.attachments import _Click
from ..design import color, icon, tool
from ..i18n import bind, tr
from ..workflows._editor_summary import trigger_name


STATES = {
    "queued": ("排队中", "queue", "muted"),
    "running": ("执行中", "activity", "accent"),
    "waiting_device": ("等待设备", "devices", "permission"),
    "waiting_user": ("等待用户", "chat", "permission"),
    "paused": ("已暂停", "pause", "muted"),
    "failed": ("失败", "alert", "error"),
    "completed": ("已完成", "check", "ok"),
    "cancelled": ("已取消", "x", "muted"),
}
ACTIVE = ("queued", "running", "waiting_device", "waiting_user", "paused")
KINDS = {"turn": ("对话任务", "chat"), "queued": ("待发消息", "queue"), "agent": ("员工任务", "branch"),
         "workflow": ("工作流运行", "activity")}
DEVICES = {
    "server": "服务器", "mac": "Mac", "windows": "Windows",
    "weixin": "微信", "dingtalk": "钉钉", "auto": "自动", "dev": "本机",
}
ACTIONS = {
    "pause": ("暂停", "pause"), "continue": ("继续", "play"),
    "retry": ("重试", "retry"), "cancel": ("取消任务", "stop"),
}
ROLE = Qt.ItemDataRole.UserRole


def line(text):
    return " ".join(text.split())


def state(value):
    label, glyph, tone = STATES.get(value, ("状态未知", "info", "muted"))
    return tr(label), glyph, tone


def device(value):
    return tr(DEVICES.get(value, "未确认"))


def public(text):
    return tr(text) if text == "含敏感信息，已隐藏" else text


def _title(value):
    if value in ("附件任务", "未命名任务"):
        return tr(value)
    if re.fullmatch(r"子 Agent [0-9a-f]{6}", value):
        return tr("子 Agent") + " " + value[-6:]
    return line(public(value))


def name(task):
    if task["kind"] == "workflow":
        return line(public(task["name"])) or tr(KINDS["workflow"][0]) + " · " + task["id"][4:12]
    return _title(task["name"]) or tr(KINDS[task["kind"]][0]) + " · " + task["id"][:8]


def _context(task):
    if task["kind"] == "workflow":
        return " · ".join((tr(KINDS["workflow"][0]), trigger_name(task["trigger"]), task["id"][4:12]))
    chat = line(public(task["chatTitle"]))
    if task["kind"] == "agent" and task["staff"]:
        return " · ".join(filter(None, (_title(task["staff"][0]["name"]), chat)))
    return chat


def _devices(task):
    if task["kind"] == "workflow":
        return " / ".join(device(r) for r in task["roles"])
    return device(task["role"]) if task["role"] else ""


def run_state(task):
    if task["status"] == "running":
        if task.get("reason") == "cancelled":
            return tr("正在取消任务"), "stop", "permission"
        if task.get("reason") == "paused":
            return tr("正在暂停任务"), "pause", "permission"
    return state(task["status"])


def stamp(value, short=False):
    if type(value) not in (float, int):
        return ""
    try:
        when = datetime.fromtimestamp(value)
    except (ValueError, OSError, OverflowError):
        return ""
    if short:
        return when.strftime("%H:%M" if when.date() == datetime.now().date() else "%m-%d")
    return when.strftime("%Y-%m-%d %H:%M:%S")


def elapsed(value):
    if type(value) not in (float, int) or not 0 <= value < 10**12 or not math.isfinite(value):
        return ""
    hours, rest = divmod(int(value), 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def progress(task):
    value = task.get("progress")
    if isinstance(value, dict):
        done, total = value.get("done"), value.get("total")
        if type(done) is type(total) is int and 0 <= done <= total and 0 < total < 2**31:
            return done, total
    return None


def describe(task):
    status = run_state(task)[0] if task["kind"] == "workflow" else state(task["status"])[0]
    kind = tr(KINDS[task["kind"]][0])
    location = _devices(task)
    steps = progress(task)
    units = f"{steps[0]} / {steps[1]}" if steps else ""
    context = _context(task) if task["kind"] == "workflow" else " · ".join(filter(None, (kind, _context(task))))
    detail = " · ".join(filter(None, (status, location, units, stamp(task["updated"]))))
    return "\n".join((name(task), context, detail))


class TaskDelegate(QStyledItemDelegate):
    """Paint a stable three-line summary. Keep full native text for screen readers."""

    def sizeHint(self, option, index):
        return QSize(100, max(18, option.fontMetrics.height()) * 3 + 19)

    def paint(self, painter, option, index):
        task = index.data(ROLE)
        if not task:
            return
        rect = option.rect
        height = max(18, option.fontMetrics.height())
        painter.save()
        painter.setClipRect(rect)
        painter.setRenderHint(QPainter.Antialiasing)
        selected = bool(option.state & QStyle.State_Selected)
        if selected or option.state & QStyle.State_MouseOver:
            focus = selected and option.state & QStyle.State_HasFocus
            painter.setPen(QColor(color("focus")) if focus else Qt.NoPen)
            painter.setBrush(QColor(color("active" if selected else "hover")))
            painter.drawRoundedRect(rect.adjusted(1, 2, -1, -2), 9, 9)

        def area(x, y, width, h=height):
            box = QRect(rect.left() + x, rect.top() + y, max(0, width), h)
            return QStyle.visualRect(option.direction, rect, box)

        def text(value, box, font, ink, end=False):
            if box.width() <= 0:
                return
            side = Qt.AlignRight if end else Qt.AlignLeft
            align = QStyle.visualAlignment(option.direction, side) | Qt.AlignVCenter
            painter.setFont(font)
            painter.setPen(QColor(color(ink)))
            label = QFontMetrics(font).elidedText(value, Qt.ElideRight, box.width() - 1)
            painter.drawText(box, align, label)

        width = rect.width() - 22
        heading = QFont(option.font)
        heading.setWeight(QFont.Weight.DemiBold if selected else QFont.Weight.Medium)
        small = QFont(option.font)
        small.setPixelSize(12)
        metrics = QFontMetrics(small)
        time = stamp(task["updated"], short=True)
        tail = metrics.horizontalAdvance(time) + 2 if time and width > 155 else 0
        text(name(task), area(11, 8, width - tail - 6), heading, "fg")
        text(time, area(11 + width - tail, 8, tail), small, "muted", True)
        mid = 9 + height
        glyph = KINDS[task["kind"]][1]
        icon(glyph, 15, "muted").paint(painter, area(10, mid + (height - 15) // 2, 15, 15))
        text(_context(task) or tr(KINDS[task["kind"]][0]),
             area(31, mid, width - 20), small, "muted")
        bottom = mid + height + 1
        label, glyph, tone = run_state(task) if task["kind"] == "workflow" else state(task["status"])
        icon(glyph, 15, tone).paint(painter, area(10, bottom + (height - 15) // 2, 15, 15))
        steps = progress(task)
        suffix = f"{steps[0]} / {steps[1]}" if steps else ""
        location = _devices(task)
        meta = "  ·  ".join(filter(None, (location, suffix)))
        space = width - 20
        extra = min(metrics.horizontalAdvance(meta) + 2, space - metrics.horizontalAdvance(label) - 12)
        if not meta or extra < 30:
            extra = 0
        text(label, area(31, bottom, space - extra - 5), small, tone)
        text(meta, area(11 + width - extra, bottom, extra), small, "sideText", True)
        painter.restore()


class Caption(QLabel):
    """Elide the painted text only, including after a locale or direction change."""

    def __init__(self, muted=False):
        super().__init__()
        self.setTextFormat(Qt.PlainText)
        self.setProperty("muted", muted)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def setText(self, text):
        super().setText(text)
        self.setToolTip(text)

    def clear(self):
        self.setText("")

    def paintEvent(self, event):
        if self.fontMetrics().horizontalAdvance(self.text()) <= self.contentsRect().width():
            return super().paintEvent(event)
        with QPainter(self) as painter:
            area = self.contentsRect()
            painter.setPen(self.palette().windowText().color())
            painter.drawText(area, QStyle.visualAlignment(self.layoutDirection(), self.alignment()),
                             self.fontMetrics().elidedText(self.text(), Qt.ElideRight, area.width()))


class Button(QPushButton):
    """Retain a labelled keyboard target even if only its icon fits."""

    def __init__(self, text, glyph, tone="fg"):
        super().__init__()
        self.setAutoDefault(False)
        self.setIcon(icon(glyph, 16, tone))
        self.setIconSize(QSize(16, 16))
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        for field in ("text", "toolTip", "accessibleName"):
            bind(self, field, text)

    def minimumSizeHint(self):
        return QSize(42, super().minimumSizeHint().height())

    def paintEvent(self, event):
        if self.width() >= self.sizeHint().width():
            return super().paintEvent(event)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = ""
        with QPainter(self) as painter:
            self.style().drawControl(QStyle.CE_PushButton, option, painter, self)


class Reader(QTextBrowser):
    """Preserve a selection and viewport across updates to the same task."""

    def __init__(self, title):
        super().__init__()
        bind(self, "accessibleName", title)
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setUndoRedoEnabled(False)
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self._key, self._text = "", ""

    def _plain(self, text):
        self.setPlainText(text)

    def show_text(self, key, text, *, formatted=False, follow=False):
        if (key, text) == (self._key, self._text):
            return
        same = key and key == self._key
        bar = self.verticalScrollBar()
        top = bar.value()
        old = self.textCursor()
        pos, anchor, selection = old.position(), old.anchor(), old.selectedText()
        at_end = same and follow and not selection and top == bar.maximum()
        self._key, self._text = key, text
        if formatted:
            self.setHtml(text)
        else:
            self._plain(text)
        if same:
            cursor = self.textCursor()
            end = self.document().characterCount() - 1
            cursor.setPosition(min(anchor, end))
            cursor.setPosition(min(pos, end), QTextCursor.KeepAnchor)
            if cursor.selectedText() != selection:
                cursor.clearSelection()
            self.setTextCursor(cursor)
        self.document().size()
        bar.setValue(bar.maximum() if at_end else top if same else 0)


class _DetailReader(Reader):
    def showEvent(self, event):
        # QTextBrowser tries to reveal the cursor before the split pane has
        # a height. Keep the position chosen by show_text or by the reader.
        bar = self.verticalScrollBar()
        top = bar.value()
        super().showEvent(event)
        bar.setValue(top)


def _result_sections(text):
    """Only remove matching, whole-line fences. Keep truncated answers literal."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    start, opening, fence = 0, 0, ""
    for i, line in enumerate(lines):
        match = re.fullmatch(r" {0,3}(`{3,}|~{3,})(.*)", line)
        if not match:
            continue
        edge, info = match.groups()
        if not fence:
            if edge[0] != "`" or "`" not in info:
                opening, fence = i, edge
        elif edge.startswith(fence) and not info.strip():
            if start < opening:
                yield False, "\n".join(lines[start:opening])
            yield True, "\n".join(lines[opening + 1:i])
            start, fence = i + 1, ""
    if start < len(lines):
        yield False, "\n".join(lines[start:])


class _Result(_DetailReader):
    def _plain(self, text):
        sections = ((False, text),)
        if len(text) <= 16384 and ("```" in text or "~~~" in text):
            sections = _result_sections(text)
        # Insert literals only. Neither HTML nor Markdown links or images are parsed.
        self.clear()
        cursor = QTextCursor(self.document())
        mono = QTextCharFormat()
        mono.setFontFamilies(QFontDatabase.systemFont(QFontDatabase.FixedFont).families())
        mono.setFontStyleHint(QFont.Monospace)
        mono.setFontFixedPitch(True)
        code = QTextBlockFormat()
        code.setLayoutDirection(Qt.LeftToRight)
        code.setLeftMargin(8)
        code.setRightMargin(8)
        for index, (fenced, content) in enumerate(sections):
            block = code if fenced else QTextBlockFormat()
            if index:
                cursor.insertBlock(block)
            else:
                cursor.setBlockFormat(block)
            cursor.insertText(content, mono if fenced else QTextCharFormat())
        self.moveCursor(QTextCursor.Start)


def overview(task, rtl=False):
    """Only local task IDs can be links. All server values are literal text."""
    entries = []
    direction = "rtl" if rtl else "ltr"
    align = "right" if rtl else "left"

    def plain(value):
        return escape(value, quote=True).replace("\n", "<br>")

    def entry(label, value, *, tone="fg", target=""):
        if not value:
            return
        body = plain(value)
        if target:
            body = f'<a style="color:{color("accent")}" href="task:{escape(target, quote=True)}">{body}</a>'
        entries.append(
            f'<tr><td width="31%" valign="top"><div dir="{direction}" align="{align}" '
            f'style="color:{color("muted")}">{plain(tr(label))}</div></td>'
            f'<td valign="top"><div dir="{direction}" align="{align}" style="color:{color(tone)}">'
            f'{body}</div></td></tr>')

    links = {item["id"]: item for item in task["links"]}

    def staff():
        people = task["staff"]
        agents = [row for row in links.values() if row["kind"] == "agent"]
        # A staff ID identifies a person, a link ID identifies this turn's
        # assignment. Pair only when the service provides the matching sequence.
        paired = people and [p["name"] for p in people] == [a["title"] for a in agents]
        if not people:
            entry("参与员工", tr("暂无记录"))
        for i, person in enumerate(people):
            parts = (_title(person["name"]) or person["id"][:8], public(person["role"]),
                     state(person["status"])[0], device(person["device"]) if person["device"] else "")
            target = agents[i]["id"] if paired else ""
            if target:
                links.pop(target)
            entry("参与员工" if not i else "", " · ".join(filter(None, parts)), target=target)

    entry("任务名称", name(task))
    entry("任务类型", tr(KINDS[task["kind"]][0]))
    if task.get("deliveryCount"):
        entry("交付文件", tr("{} 个文件", task["deliveryCount"]))
    if task["kind"] == "agent":
        staff()
    if task.get("reason"):
        entry("当前状态", tr(task["reason"]), tone=state(task["status"])[2])
    if task.get("checkpoint"):
        entry("检查点", tr(task["checkpoint"]))
    if task.get("review"):
        entry("待核对", tr("先核对上次执行的结果，避免重复操作。"), tone="permission")
    if task.get("parent"):
        parent = task["parent"]
        title = _title(links.pop(parent, {}).get("title", ""))
        entry("主任务" if task["kind"] == "agent" else "原任务",
              " · ".join(filter(None, (title, parent[:8]))), target=parent)
    entry("所属对话", public(task["chatTitle"]) or task["chat"])
    project = public(task["projectName"])
    entry("项目", tr(project) if project == "不在项目中工作" else project)
    entry("等待设备" if task["status"] == "waiting_device" else "执行设备", device(task["role"]))
    if task["target"]:
        entry("指定设备", device(task["target"]))
    if task["device"]:
        entry("发起端", device(task["device"]))
    if task["kind"] != "agent":
        staff()
    for key, label in (("created", "创建时间"), ("started", "开始时间"),
                       ("updated", "更新时间"), ("ended", "结束时间")):
        entry(label, stamp(task.get(key)))
    entry("耗时", elapsed(task.get("elapsed")))
    entry("任务编号", task["id"])
    for item in links.values():
        if item["id"] != task["id"]:
            target = item["id"]
            label = "员工任务" if item["kind"] == "agent" else "关联任务"
            entry(label, _title(item["title"]) or target[:8], target=target)
    return f'<table dir="{direction}" width="100%" cellspacing="1" cellpadding="4">{"".join(entries)}</table>'


class Detail(QWidget):
    """Stable controls are bound to the version visible at press time."""

    action = Signal(str)
    linked = Signal(str)

    def __init__(self, target):
        super().__init__()
        self.task = None
        self.target = target
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 4, 0, 0)
        layout.setSpacing(7)
        self.title = Caption()
        self.title.setStyleSheet("font-size:17px; font-weight:600")
        layout.addWidget(self.title)
        meta = QHBoxLayout()
        meta.setSpacing(5)
        self.badge = QLabel()
        self.status = Caption()
        self.elapsed = Caption(muted=True)
        self.elapsed.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        meta.addWidget(self.badge)
        meta.addWidget(self.status, 3)
        meta.addWidget(self.elapsed, 2)
        layout.addLayout(meta)
        self.plan = QWidget()
        row = QHBoxLayout(self.plan)
        row.setContentsMargins(0, 0, 0, 0)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(6)
        bind(self.progress, "accessibleName", "计划进度")
        bind(self.progress, "toolTip", "计划进度")
        self.plan_label = Caption(muted=True)
        bind(self.plan_label, "text", "计划进度")
        self.steps = QLabel()
        self.steps.setProperty("muted", True)
        row.addWidget(self.plan_label, 1)
        row.addWidget(self.progress, 3)
        row.addWidget(self.steps)
        layout.addWidget(self.plan)
        self.tabs = QTabWidget()
        # A macOS document tab bar draws a full-width native gray base.
        bar = self.tabs.tabBar()
        bar.setDrawBase(False)
        bar.setExpanding(False)
        bar.setFocusPolicy(Qt.StrongFocus)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.ElideRight)
        self.tabs.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.info = _DetailReader("任务概览")
        self.logs = Reader("执行日志")
        self.result = _Result("结果预览")
        self.info.anchorClicked.connect(self._link)
        bind(self.logs, "placeholderText", "暂无执行日志")
        bind(self.result, "placeholderText", "暂无结果")
        for reader in (self.info, self.logs, self.result):
            self.tabs.addTab(reader, "")
        layout.addWidget(self.tabs, 1)
        actions = QHBoxLayout()
        actions.setSpacing(4)
        self.buttons = {}
        for key, (label, glyph) in (*ACTIONS.items(), ("chat", ("前往对话", "chat")),
                                    ("delivery", ("交付文件", "download")),
                                    ("timeline", ("任务时间线", "history")),
                                    ("snapshots", ("任务快照", "archive"))):
            if key in ("timeline", "snapshots"):
                button = tool(glyph, tr(label), None)
                for field in ("toolTip", "accessibleName"):
                    bind(button, field, label)
            else:
                button = Button(label, glyph, "error" if key == "cancel" else "fg")
            if key == "chat":
                actions.addStretch()
            self.buttons[key] = button
            _Click(button, self.target, lambda k=key: self.action.emit(k))
            actions.addWidget(button)
        self.buttons["delivery"].hide()
        layout.addLayout(actions)
        self.refresh_theme()
        self.refresh_language()

    def _link(self, url):
        if self.task and self.target() and url.scheme() == "task":
            target = url.path()
            if target and (target == self.task["parent"] or any(
                    target == item["id"] for item in self.task["links"])):
                self.linked.emit(target)

    def refresh_language(self):
        rtl = self.isRightToLeft()
        self.layout().setContentsMargins(0 if rtl else 12, 4, 12 if rtl else 0, 0)
        for i, title in enumerate(("概览", "执行日志", "结果预览")):
            self.tabs.setTabText(i, tr(title))
            self.tabs.setTabToolTip(i, tr(title))
        if self.task:
            self.display(self.task)

    def refresh_theme(self):
        self.tabs.setStyleSheet(
            "QTabWidget::pane { border: none; }"
            "QTabBar { background: transparent; border: none; }"
            "QTabBar::tab { background: transparent; border: 1px solid transparent;"
            " border-radius: 7px; padding: 5px 10px; margin: 2px 1px;"
            " color: " + color("sideText") + "; }"
            "QTabBar::tab:hover { background: " + color("hover") + "; }"
            "QTabBar::tab:selected { background: " + color("active") + ";"
            " color: " + color("fg") + "; font-weight: 600; }"
            "QTabBar::tab:selected:focus { border-color: " + color("focus") + "; }")
        self.progress.setStyleSheet(
            "QProgressBar {border:none; border-radius:3px; background:" + color("soft") + "}"
            "QProgressBar::chunk {border-radius:3px; background:" + color("accent") + "}")
        if self.task:
            self.display(self.task)

    def clear(self):
        self.task = None
        self.buttons["delivery"].hide()
        self.title.clear()
        self.status.clear()
        self.elapsed.clear()
        self.plan.hide()
        self.steps.clear()
        self.progress.setAccessibleDescription("")
        for reader in (self.info, self.logs, self.result):
            reader.show_text("", "")

    def display(self, task):
        tid = task["id"]
        if self.task is None or self.task["id"] != tid:
            self.tabs.setCurrentIndex(0)
        self.task = task
        self.title.setText(name(task))
        label, glyph, tone = state(task["status"])
        self.badge.setPixmap(icon(glyph, 17, tone).pixmap(17, 17))
        self.status.setText(label)
        self.status.setStyleSheet(f'color:{color(tone)}; font-weight:600')
        duration = elapsed(task.get("elapsed"))
        self.elapsed.setText(tr("耗时 {}", duration) if duration else "")
        steps = progress(task)
        self.plan.setVisible(bool(steps))
        if steps:
            self.progress.setRange(0, steps[1])
            self.progress.setValue(steps[0])
            self.steps.setText(f"{steps[0]} / {steps[1]}")
            self.progress.setAccessibleDescription(self.steps.text())
        self.info.show_text(tid, overview(task, self.isRightToLeft()), formatted=True)
        logs = "\n\n".join("  ".join(filter(None, (stamp(row.get("at")), tr(row["text"]),
                                                    tr(row.get("outcome", "")))))
                           for row in task["logs"])
        self.logs.show_text(tid, logs, follow=True)
        self.result.show_text(tid, public(task["result"]))
        for key in ACTIONS:
            self.buttons[key].setVisible(task["kind"] != "agent" and key in task["actions"])
        self.buttons["snapshots"].setVisible(bool(task["turn"]))
        self.buttons["delivery"].setVisible(bool(task["turn"] and task.get("deliveryCount")))
