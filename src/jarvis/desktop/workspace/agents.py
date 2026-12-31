"""Floating list of active workers and independent, read-only activity tabs."""

import re
from collections import Counter
from datetime import datetime
from html import escape
from time import monotonic, time

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QFont, QFontMetrics, QPainter, QTextBlockFormat, QTextCharFormat, QTextCursor, QTextOption,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QFrame, QGraphicsDropShadowEffect, QLabel, QListWidget,
    QListWidgetItem, QPushButton, QSizePolicy, QStyle, QStyledItemDelegate,
    QTextBrowser, QVBoxLayout, QWidget,
)

from .. import i18n
from ..chat.markdown import read_only_fragment
from .._selection import bind_selection, selected_item
from ..i18n import bind, labeled, labels, tr
from ..design import color, icon, motion_enabled, on_motion_disabled, tool
from ..services.agents import AgentFeed


_STATUS = labels({
    "pending": ("启动中", "permission"), "running": ("处理中", "sideText"),
    "waiting": ("等待中", "permission"), "done": ("已完成", "ok"),
    "error": ("失败", "error"), "stopped": ("已停止", "muted"),
    "unknown": ("状态未知", "muted"),
})
_ACTIVE = {"pending", "running", "waiting"}
_KEY = Qt.ItemDataRole.UserRole
_ROW = _KEY + 1
_COLORS = ("#e8ad24", "#e974aa", "#f09548", "#5396e7", "#9f7ae6", "#35ae9b")
_GENERIC_ROLES = {"default", "worker", "explorer", "agent", "subagent", "assistant", "子智能体", "子 agent"}
_ACTIVITIES = {
    "正在启动", "正在执行", "等待输入或批准", "已完成", "执行失败", "已停止", "状态未知",
    "运行命令", "编辑文件", "搜索网页", "调用工具", "查看图片", "生成图片", "压缩上下文",
    "读取文件", "搜索内容", "列出目录", "主任务已停止", "服务已重启，跟踪已停止", "主任务已结束，结果未确认",
}


def _display_text(text):
    # Translate the server's redaction marker without translating user prose.
    return tr("含敏感信息，已隐藏") if text == "含敏感信息，已隐藏" else text


def _activity_label(text):
    # Older servers send generated UI labels and user prose in the same
    # summary field. Translate only the known status and operation vocabulary.
    if text in _ACTIVITIES:
        return tr(text)
    if count := re.fullmatch(r"编辑 ([0-9]+) 个文件", text):
        return tr("编辑 {} 个文件", count[1])
    return text


def _line(text):
    return " ".join(text.split())


def _role(a):
    role = _line(_display_text(a["role"]))
    return "" if role.casefold() in _GENERIC_ROLES else role


def _task(a):
    return _display_text(a["task"])


def _name(a):
    if a.get("alias"):
        return a["alias"]
    if a.get("id") and a["name"] == "子 Agent " + a["id"][:6]:
        return tr("子 Agent") + " " + a["id"][:6]
    return _line(_display_text(a["name"])) or _role(a) or tr("子 Agent")


def _assignment(a):
    task = _line(_task(a)).rstrip("。.!！")
    title = re.sub(r"^(?:请你负责|你负责|请负责|请你|任务[：:])\s*", "", task) or task
    clause = re.split(r"[。；，,;！？]", title, 1)[0].strip()
    return clause if len(clause) >= 4 else title


def _title(a):
    if a.get("alias"):
        return a["alias"]
    # Prefer a short assignment. For long instructions, use an explicit
    # responsibility or the named task instead of a generic worker label.
    title = _assignment(a)
    role = _role(a)
    if len(title) > 12:
        if role and len(role) <= 12:
            return role
        name = _line(a["name"])
        if re.fullmatch(r"[A-Za-z][\w-]{1,19}", name) and re.search(r"[_\d-]", name):
            return name
    return title or role or _name(a)


def _activity(a, title):
    current = _activity_label(_line(_display_text(a["activity"])).rstrip("。"))
    if current in (tr("正在启动"), tr("正在执行"), tr("已完成"), tr("执行失败"), tr("已停止"),
                   tr("状态未知"), _STATUS[a["status"]][0], title):
        return ""
    return current


def _stamp(when):
    if not when:
        return ""
    try:
        stamp = datetime.fromtimestamp(when)
        return stamp.strftime("%H:%M" if stamp.date() == datetime.now().date() else "%m-%d %H:%M")
    except (ValueError, OSError, OverflowError):
        return ""


def _elapsed(status, started, updated, now):
    # Old servers only report the last update. Never treat it as the start.
    if status in _ACTIVE and started and 0 < started <= min(now, updated):
        minutes, seconds = divmod(int(now - started), 60)
        if not minutes:
            return f"{seconds}s"
        hours, minutes = divmod(minutes, 60)
        return (f"{hours}h " if hours else "") + f"{minutes}m {seconds:02d}s"
    if not updated or updated > now:
        return _stamp(updated)
    minutes = int((now - updated) / 60)
    prefix = tr("更新于 ") if status in _ACTIVE else ""
    if not minutes:
        return tr("刚刚更新") if prefix else tr("刚刚")
    if minutes < 60:
        return prefix + tr("{}分钟前", minutes)
    if minutes < 1440:
        return prefix + tr("{}小时前", minutes // 60)
    days = minutes // 1440
    if days == 1 and i18n._active == "en-US":
        return prefix + "1 day ago"
    return prefix + tr("{}天前", days)


def _fit(metrics, text, width):
    # A CJK fallback font can be wider than Qt's initial elision estimate.
    room = width
    while room > 0:
        value = metrics.elidedText(text, Qt.ElideRight, room)
        extra = metrics.horizontalAdvance(value) - width
        if extra <= 0:
            return value
        room -= extra + 1
    return ""


def _mark(painter, x, y, ident, rotation=0):
    # Use the worker's ID so that changing status or sort order keeps its symbol.
    seed = int(ident[-6:], 16)
    petals = (6, 8, 5, 7)[seed % 4]
    painter.save()
    painter.translate(x, y)
    painter.rotate(rotation)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(_COLORS[seed % len(_COLORS)]))
    for i in range(petals):
        painter.rotate(360 / petals)
        painter.setOpacity(0.62 + 0.38 * i / (petals - 1))
        width = 22 / petals
        painter.drawRoundedRect(QRectF(-width / 2, -9, width, 8), 2, 2)
    painter.restore()


class _Row(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(100, 2 * max(18, option.fontMetrics.height()) + 18)

    def paint(self, painter, option, index):
        rect = option.rect
        # Mirror the scrollbar gutter so the selected row and its title
        # stay centered on the card, even when the viewport narrows.
        view = self.parent()
        center = view.width() // 2 - view.viewport().x()
        half = min(center - rect.x(), rect.x() + rect.width() - center)
        rect = QRect(center - half, rect.y(), 2 * half, rect.height())
        title, assignment, activity, status, started, updated = index.data(_ROW)
        painter.save()
        painter.setRenderHint(painter.RenderHint.Antialiasing)
        if option.state & (QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_MouseOver):
            tone = "active" if option.state & QStyle.StateFlag.State_Selected else "hover"
            painter.setBrush(QColor(color(tone)))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect.adjusted(0, 1, 0, -1), 8, 8)

        font = QFont(option.font)
        small = QFont(font)
        small.setPixelSize(12)
        line = max(18, option.fontMetrics.height())
        x, y, width = rect.x() + 8, rect.y() + 8, rect.width() - 16

        def label(text, area, ink="fg", face=small, align=Qt.AlignLeft | Qt.AlignVCenter):
            if area.width() <= 0:
                return
            painter.setFont(face)
            painter.setPen(QColor(color(ink)))
            metrics = QFontMetrics(face)
            painter.drawText(QStyle.visualRect(option.direction, rect, area), align,
                             _fit(metrics, text, area.width() - 1))

        marker = QStyle.visualPos(option.direction, rect, QPoint(x + 9, y + line + 1))
        _mark(painter, marker.x(), marker.y(), index.data(_KEY)[1],
              view.rotation if status in ("running", "pending") else 0)
        x, width = x + 26, width - 26
        half = min(center - x, x + width - center)
        heading = QRect(center - half, y, 2 * half, line)
        metrics = QFontMetrics(small)
        if assignment:
            # Keep the worker's name intact before spending any space on
            # the task. Measure both scripts with their actual display fonts.
            name_width = option.fontMetrics.horizontalAdvance(title) + 2
            note = "·  " + assignment
            natural = metrics.horizontalAdvance(note) + 2
            available = min(natural, heading.width() - name_width - 6)
            if available >= min(natural, 4 * small.pixelSize()):
                left = center - (name_width + 6 + available) // 2
                heading = QRect(left, y, name_width, line)
                label(note, QRect(left + name_width + 6, y, available, line), "muted")
                if activity == assignment:
                    activity = ""
            elif not activity:
                activity = assignment
        label(title, heading, "fg", font, Qt.AlignCenter)
        y += line + 2
        state, tone = _STATUS[status]
        stamp = _elapsed(status, started, updated, time())
        start = metrics.horizontalAdvance(state) + 6
        when = min(metrics.horizontalAdvance(stamp) + 2, width - start)
        label(state, QRect(x, y, start, line), tone)
        label(stamp, QRect(x + width - when, y, when, line), "muted")
        if activity:
            label("·  " + activity, QRect(x + start, y, width - start - when - 6, line), "sideText")
        painter.restore()


class _Overview(QListWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName("agentList")
        bind_selection(self, guard_click=True)
        bind(self, 'accessibleName', "子 Agent 列表")
        self.setMouseTracking(True)
        self.setProperty("wrapItemTips", True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFrameShape(QFrame.NoFrame)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.setUniformItemSizes(True)
        self.setItemDelegate(_Row(self))
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._order = []
        self._active = None
        self.rotation = 0
        self._working = False
        self._clock = QTimer(self, interval=1000)
        self._clock.timeout.connect(self._tick)
        on_motion_disabled(self._tick)

    def _tick(self):
        # One timer for the visible rows. Background windows and reduced
        # motion still update elapsed times, without continuous repainting.
        moving = self._working and self.isActiveWindow() and motion_enabled()
        interval = 80 if moving else 1000
        if self._clock.interval() != interval:
            self._clock.setInterval(interval)
        self.rotation = (monotonic() % 4) * 90 if moving else 0
        self.viewport().update()

    def showEvent(self, event):
        super().showEvent(event)
        self._tick()
        self._clock.start()

    def hideEvent(self, event):
        self._clock.stop()
        super().hideEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.ActivationChange and hasattr(self, "_clock"):
            self._tick()

    def _select_row(self, row):
        item = self.item(row)
        if item:
            self.setCurrentItem(item)
            item.setSelected(True)
            self.scrollToItem(item)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        if event.reason() in (Qt.TabFocusReason, Qt.BacktabFocusReason):
            self._select_row(max(0, self.currentRow()))

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Home, Qt.Key_End) and event.modifiers() == Qt.NoModifier:
            event.accept()
            self._select_row(0 if event.key() == Qt.Key_Home else self.count() - 1)
            return
        if event.key() not in (Qt.Key_Return, Qt.Key_Enter):
            return super().keyPressEvent(event)
        # macOS can treat Return as an edit request instead of activating the row.
        event.accept()
        if event.isAutoRepeat() or event.modifiers() not in (Qt.NoModifier, Qt.KeypadModifier):
            return
        item = selected_item(self)
        if item:
            self.itemActivated.emit(item)

    def select_key(self, key):
        self._active = key
        if key not in self._order:
            self.clearSelection()
            return
        self._select_row(self._order.index(key))

    def populate(self, agents, chats):
        # Server order follows activity. Keep existing rows in place and
        # append new workers in launch order, independent of tool updates.
        rank = {key: i for i, key in enumerate(self._order)}
        self._working = any(a["status"] in ("running", "pending") for a in agents)

        def position(a):
            return rank.get((a["chat"], a["id"]), len(rank)), a.get("started") or a["updated"]

        entries = [(_title(a), _name(a), a) for a in sorted(agents, key=position)]
        titles = Counter(title for title, _, _ in entries)
        names = Counter((title, name) for title, name, _ in entries)
        records = []
        for title, name, a in entries:
            key = a["chat"], a["id"]
            source = chats.get(a["chat"]) or tr("未命名对话")
            status = a["status"]
            activity = _activity(a, title)
            assignment = _assignment(a) if a.get("alias") else ""
            if titles[title] > 1 and not a.get("alias"):
                prefix = a["id"][:6] if names[title, name] > 1 or name == title or len(name) > 12 else name
                title = prefix + " · " + title
            row = (title, assignment if assignment != title else "", activity, status,
                   a.get("started"), a["updated"])
            fields = (title, name, _role(a), _STATUS[status][0], activity, source, _stamp(a["updated"]), _task(a))
            summary = "  ·  ".join(dict.fromkeys(filter(None, fields)))
            records.append((key, row, summary))

        # Preserve the source row across reordering, including while a detail tab is open.
        order = [key for key, _, _ in records]
        changed = self._order != order
        if changed:
            bar = self.verticalScrollBar()
            scroll, top, current = bar.value(), self.itemAt(QPoint(4, 1)), selected_item(self)
            anchor = top.data(_KEY) if top else None
            offset = self.visualItemRect(top).y() if anchor else 0
            # clearSelection leaves Qt's current item in place. Only an
            # actual selection or the open detail may restore a highlight.
            selected = current.data(_KEY) if current else self._active
            self.clear()
            self._order = order
        for i, (key, row, summary) in enumerate(records):
            item = self.item(i)
            if item is None:
                item = QListWidgetItem()
                item.setData(_KEY, key)
                item.setData(_ROW, row)
                item.setTextAlignment(Qt.AlignCenter)
                self.addItem(item)
            elif item.data(_ROW) != row:
                item.setData(_ROW, row)
            if item.text() != summary:
                item.setText(summary)
                item.setToolTip(summary)
        if changed:
            if selected in order:
                self.setCurrentRow(order.index(selected))
            self.doItemsLayout()
            if scroll and anchor in order:
                rect = self.visualItemRect(self.item(order.index(anchor)))
                scroll = bar.value() + rect.top() - offset
            bar.setValue(scroll)
        self._tick()


def _document(a, source, parent):
    """Only locally authored formatting is rich text. Agent content is inert."""
    state, tone = _STATUS.get(a["status"], _STATUS["unknown"])

    def block(text, ink="fg", *, size=14, bold=False, gap=8):
        style = (f"color:{color(ink)};font-size:{size}px;font-weight:{600 if bold else 400};"
                 f"margin: {gap}px 0 0 0;white-space:pre-wrap;line-height:140%")
        return f'<p style="{style}">{escape(text)}</p>'

    meta = "  ·  ".join(filter(None, (_role(a), _display_text(a["model"]), _stamp(a["updated"]))))
    body = [block(_name(a), size=17, bold=True, gap=0),
            block("  ·  ".join(filter(None, (state, meta))), tone, size=13, gap=3),
            block(source, "muted", size=13, gap=3)]
    if parent:
        body.append(block(tr("上级  ") + parent, "muted", size=13, gap=3))
    if a["task"]:
        body.extend((block(tr("任务"), bold=True, gap=20), block(_task(a))))
    steps, last_activity = [], ""
    for event in a["events"]:
        text = event["text"]
        if event["kind"] in ("status", "tool", "message"):
            last_activity = text
        if event["kind"] in ("status", "tool"):
            text = _activity_label(text)
        # The activity log clips long results earlier than the detail response.
        if event["kind"] == "result" and a["result"].startswith(text):
            continue
        if not text or text in (a["task"], a["result"]) or steps and text == steps[-1][0]:
            continue
        steps.append((text, event["status"]))
    activity = a["activity"]
    if activity and activity not in (a["result"], a["task"]) and not last_activity.startswith(activity):
        steps.append((_activity_label(activity), a["status"]))
    if steps:
        body.append(block(tr("活动"), bold=True, gap=20))
        for i, (text, status) in enumerate(steps):
            ink = "error" if status == "error" else "fg" if i == len(steps) - 1 else "muted"
            body.append(block("·  " + _display_text(text), ink))
    if a["result"]:
        body.append(block(tr("结果"), bold=True, gap=20))
    return "".join(body)


class _Detail(QTextBrowser):
    def __init__(self):
        super().__init__()
        self.setObjectName("agentDetail")
        bind(self, 'accessibleName', "子 Agent 详情")
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setTextInteractionFlags(Qt.TextSelectableByKeyboard | Qt.TextSelectableByMouse)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.document().setDocumentMargin(8)
        self._body = None

    def position(self):
        bar = self.verticalScrollBar()
        cursor = self.textCursor()
        rect = self.cursorRect()
        y = rect.top() if cursor.hasSelection() and self.viewport().rect().intersects(rect) else None
        return bar.value(), cursor.anchor(), cursor.position(), cursor.selectedText(), y

    def render(self, body, restore=None, *, result=""):
        content = (body, result) if body else None
        if self._body == content:
            return
        updating = bool(self._body)
        self._body = content
        if not body:
            self.clear()
            return
        bar = self.verticalScrollBar()
        scroll, anchor, pos, selected, y = restore or self.position()
        # A short activity log fits without scrolling. A long final answer
        # should begin at the top instead of jumping to its last paragraph.
        follow = (updating and not restore and anchor == pos and scroll == bar.maximum()
                  and (not result or scroll > 0))
        self.setHtml(body)
        cursor = self.textCursor()
        if result:
            cursor.movePosition(QTextCursor.MoveOperation.End)
            paragraph = QTextBlockFormat()
            paragraph.setTopMargin(8)
            cursor.insertBlock(paragraph, QTextCharFormat())
            cursor.insertFragment(read_only_fragment(result))
        end = self.document().characterCount() - 1
        cursor.setPosition(min(anchor, end))
        cursor.setPosition(min(pos, end), QTextCursor.MoveMode.KeepAnchor)
        # A rolling event history can move the selection, even in a background tab.
        # Only restore a moved selection if its source is unambiguous.
        if selected and cursor.selectedText() != selected:
            text = self.document().toRawText()
            at = text.find(selected)
            if at >= 0 and text.rfind(selected) == at:
                start = len(text[:at].encode("utf-16-le")) // 2
                delta = start - min(anchor, pos)
                cursor.setPosition(anchor + delta)
                cursor.setPosition(pos + delta, QTextCursor.MoveMode.KeepAnchor)
            else:
                cursor.clearSelection()
        self.setTextCursor(cursor)
        bar.setValue(bar.maximum() if follow else scroll)
        if y is not None and cursor.hasSelection():
            bar.setValue(bar.value() + self.cursorRect().top() - y)


class _DetailPage(QWidget):
    """One workspace page shared by all open worker tabs."""

    title_changed = Signal(str, str, str, str)

    def __init__(self, rail):
        super().__init__()
        self.rail = rail
        self.feed = rail.feed
        self.message = QLabel()
        self.message.setTextFormat(Qt.PlainText)
        self.message.setWordWrap(True)
        self.message.setAlignment(Qt.AlignCenter)
        self.message.setProperty("muted", True)
        self.message.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.retry = labeled(QPushButton, "重试")
        self.retry.setObjectName("agentRetry")
        self.retry.setCursor(Qt.PointingHandCursor)
        self.retry.clicked.connect(self.feed.retry)
        self.notice = QWidget()
        note = QVBoxLayout(self.notice)
        note.setContentsMargins(0, 6, 0, 6)
        note.setSpacing(12)
        note.setAlignment(Qt.AlignVCenter)
        note.addWidget(self.message)
        note.addWidget(self.retry, 0, Qt.AlignHCenter)

        self.setObjectName("agentDetailPage")
        bind(self, 'accessibleName', "子 Agent 详情")
        self._key = self._title = None
        self._positions = {}
        self.detail = _Detail()
        self.setFocusProxy(self.detail)
        self.copy = tool("copy", tr("复制结果"), self._copy)
        self.copy.setIcon(icon("copy", 16, "muted"))
        self.copy.hide()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 8)
        layout.setSpacing(4)
        layout.addWidget(self.notice)
        layout.addWidget(self.detail, 1)
        layout.addWidget(self.copy, 0, Qt.AlignRight)

    def showEvent(self, event):
        super().showEvent(event)
        # Let the tab switch finish before reading the newly selected worker.
        QTimer.singleShot(0, self, self.rail.sync_views)

    def hideEvent(self, event):
        super().hideEvent(event)
        self._remember()
        QTimer.singleShot(0, self, self.rail.sync_views)

    def _remember(self):
        if self._key and self.detail._body:
            self._positions[self._key] = self.detail.position()
        self.detail.render("")
        self.copy.hide()

    def activate(self, chat, agent_id):
        key = (chat, agent_id)
        if key != self._key:
            self._remember()
            self._key, self._title = key, None
        self.rail.list.select_key(key)
        self.rail.sync_views()

    def deactivate(self):
        if self._key:
            self._remember()
            self._key = self._title = None
            self.rail.list.select_key(None)
            self.rail.sync_views()

    def forget(self, chat, agent_id):
        key = (chat, agent_id)
        if self._key == key:
            self.deactivate()
        self._positions.pop(key, None)

    def reset(self):
        self._key = self._title = None
        self._positions.clear()
        self.detail.render("")
        self.copy.hide()

    def _copy(self):
        a = self.feed.agent
        if a and self._key == (a["chat"], a["id"]) and a["result"]:
            QApplication.clipboard().setText(a["result"])
            self.rail.w.notify(tr("已复制"))

    def _set_title(self, a, source):
        name = _title(a)
        tip = "\n".join(dict.fromkeys(filter(None, (name, _name(a), _task(a), source))))
        if (name, tip) != self._title:
            self._title = name, tip
            self.title_changed.emit(*self._key, name, tip)

    def refresh(self):
        self.rail.refresh()

    def find_in_panel(self):
        return False

    def render(self, chats):
        if not self._key or not self.isVisible():
            return
        feed, key = self.feed, self._key
        a = feed.agent
        if a and (a["chat"], a["id"]) != key:
            a = None
        row = a or next((r for r in feed.agents if (r["chat"], r["id"]) == key), None)
        source = chats.get(key[0]) or tr("未命名对话")
        if row:
            self._set_title(row, source)
        message, retry = feed.error, bool(feed.error and feed.available)
        if a:
            parent = next((_name(p) for p in feed.agents
                           if p["id"] == a["parentId"] and p["chat"] == a["chat"]), "")
            self.detail.render(_document(a, source, parent), self._positions.pop(key, None),
                               result=_display_text(a["result"]))
        else:
            self.detail.render("")
            if feed.ready:
                message, retry = message or tr("找不到这个子 Agent"), True
            elif feed.loading:
                message = message or tr("正在读取子 Agent…")
        self.message.setText(message)
        self.notice.setVisible(bool(message))
        self.retry.setVisible(retry and not feed.loading)
        self.detail.setVisible(bool(a))
        self.copy.setVisible(bool(a and a["result"]))


class Agents(QWidget):
    cleared = Signal()
    geometry_changed = Signal()

    def __init__(self, w):
        super().__init__()
        self.feed = AgentFeed(w.s, self)
        self.w, self.s = w, w.s
        bind(self, 'accessibleName', "子 Agent")
        self._overview = None
        self._size = QSize()
        self.list = _Overview()
        self.list.itemClicked.connect(self._open)
        self.list.itemActivated.connect(self._open)
        self.setFocusProxy(self.list)
        self.detail_page = _DetailPage(self)

        self.heading = labeled(QLabel, "子 Agent")
        self.heading.setProperty("heading", True)
        self.heading.setAlignment(Qt.AlignCenter)
        self.heading.setFixedHeight(32)
        layout = QVBoxLayout(self)
        layout.setSpacing(0)
        layout.setContentsMargins(6, 5, 6, 5)
        layout.addWidget(self.heading)
        layout.addWidget(self.list, 1)
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(20)
        shadow.setOffset(0, 3)
        shadow.setColor(QColor(0, 0, 0, 32))
        self.setGraphicsEffect(shadow)

        self.feed.cleared.connect(self._clear)
        self.feed.changed.connect(self._render)
        self._render()

    @property
    def active_count(self):
        return self.list.count()

    def sizeHint(self):
        return QSize(272, self.fitting_height())

    def fitting_height(self, limit=None):
        count = self.active_count
        if not count:
            return 0
        margins = self.layout().contentsMargins()
        top = margins.top() + self.heading.height() + margins.bottom()
        row = self.list.sizeHintForRow(0)
        # Fit whole rows initially, while allowing smooth pixel scrolling.
        if limit is not None:
            count = min(count, max(1, (limit - top) // row))
        return top + count * row

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QColor(color("border")))
            painter.setBrush(QColor(color("bg")))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 14, 14)
            painter.setPen(QColor(color("line")))
            y = self.heading.geometry().bottom()
            painter.drawLine(12, y, self.width() - 12, y)

    def sync_views(self):
        # An empty card is hidden, but the window must still receive the
        # next worker's arrival and any updates to an open detail.
        page = self.detail_page
        visible = self.w.isVisible() and not self.w._locked
        if visible:
            self.feed.select(*(page._key if page.isVisible() and page._key else ()))
        self.feed.set_visible(visible)
        self._render()

    def _open(self, item):
        if not item or item is not selected_item(self.list):
            return
        key = item.data(_KEY)
        if key:
            self.w.show_panel("agents", *key)

    def refresh(self):
        self.feed.refresh()
        self._render()

    def _clear(self):
        self.list.select_key(None)
        self.detail_page.reset()
        self.cleared.emit()

    def _render(self):
        feed = self.feed
        chats = {c["id"]: _line(c.get("title") or "") for c in self.s.data.get("chats", [])}
        active = () if feed.error else tuple(a for a in feed.agents if a["status"] in _ACTIVE)
        overview = active, chats, tuple(_STATUS.values()), tr("子 Agent")
        if self._overview != overview:
            self._overview = overview
            self.list.populate(active, chats)
        size = self.sizeHint()
        if self._size != size:
            self._size = size
            self.geometry_changed.emit()
        self.detail_page.render(chats)
