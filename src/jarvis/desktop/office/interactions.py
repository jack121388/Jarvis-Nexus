"""Conversation-bound actions and the two objects on the office shelf."""

from dataclasses import dataclass, replace
from hashlib import sha256
from typing import NamedTuple, Optional

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPen

from ..design import color
from ..i18n import tr
from ..services._task_state import turn_badge
from .hardware import _Pixels, _WIDTH
from .model import _public


REMOTE = ("windows", "server", "mac")


class Editor(NamedTuple):
    api: object
    binding: tuple
    scope: Optional[str]
    grant: bytes
    epoch: int
    navigation: int
    project: str
    chat: str
    turn: Optional[str]


def context(session):
    """A press, delayed click or drop must end in the same live editor."""
    api = getattr(session, "api", None)
    binding = getattr(session, "_binding", None)
    token = getattr(api, "token", None)
    if (not session.online or getattr(session, "loading", False) or getattr(session, "switching_editor", False)
            or getattr(session, "authorization_lost", False) or getattr(session, "_closed", False)
            or getattr(session, "missing_project", False) or getattr(api, "_closed", False)
            or not isinstance(token, str) or not token or not binding or binding != session._identity(session.data)):
        return None
    chat = session.chat() if session.cid else {}
    if session.cid and (chat.get("id") != session.cid or chat.get("project") != session.pid):
        return None
    # The transport's sequence advances on every state read. Only an actual
    # grant change should interrupt a gesture in the same editor.
    grant = sha256(token.encode()).digest()
    return Editor(api, binding, session.data.get("desktopScope"), grant, session.connection_epoch,
                  session.navigation, session.pid, session.cid, chat.get("latestTurn"))


@dataclass(frozen=True)
class Objects:
    task: str = ""
    status: str = ""
    delivery: str = ""
    count: int = 0
    task_detail: str = ""

    def description(self, key):
        if key == "delivery":
            return tr("最近交付") + " · " + tr("{} 个文件", self.count)
        return " · ".join(filter(None, (tr("任务看板"), self.task_detail or self.status, tr("打开任务中心"))))


def objects(session, state):
    """Use public state only. A queue count or a finished turn is not proof of files."""
    from . import delivery

    if not state.chat or state.chat != session.cid:
        return Objects()
    chat = session.chat()
    turns = session.data.get("turns")
    current = turns[-1] if turns else {}
    key = state.turn
    status = detail = ""
    if (not key or not _public(current) or current.get("chat", state.chat) != state.chat
            or current.get("id") != key or chat.get("latestTurn") != key):
        key = ""
    elif phase := turn_badge(session, chat, current, state.chat):
        status = {"saving": tr("正在保存"), "stopping": tr("正在停止"),
                  "waiting": tr("等待用户")}.get(phase.key, phase.short)
        detail = phase.detail
    elif current.get("state") == "running":
        status = tr("执行中")
    else:
        label = {"done": "已完成", "error": "失败", "stopped": "已停止"}.get(current.get("state"))
        if label:
            status = tr(label)
    latest = delivery.latest(session)
    count = delivery.count(session, latest) if latest else 0
    return Objects(key, status, latest if count else "", count, detail)


def active_worker(session, state, feed, key):
    # A finished worker may still be delivering a report. Their detail is
    # available until they exit, but they cannot receive a new assignment.
    if (not state.chat or not state.turn or feed.s is not session or not feed.available or feed.error
            or hasattr(feed, "current") and not feed.current(session)):
        return False
    turns = session.data.get("turns")
    chat = session.chat()
    if (not turns or chat.get("status") != "running" or chat.get("latestTurn") != state.turn
            or not _public(turns[-1]) or turns[-1].get("id") != state.turn
            or turns[-1].get("state") != "running" or turns[-1].get("chat", state.chat) != state.chat):
        return False
    return any(row["id"] == key and row["chat"] == state.chat and row["turn"] == state.turn
               and _public(row) and row["status"] in ("pending", "running", "waiting") for row in feed.agents)


def shelf(zones):
    """Keep hardware over its own rug, leaving gaps for the two objects."""
    # With more than three enrolled devices, scale only the chassis. The
    # aisle, actual desk coordinates and the camera's fit remain unchanged.
    if len(zones) <= 3 or zones[0].w >= 222:
        return zones
    result = []
    for zone in zones:
        width = min(zone.w, zone.w * .60 + 12)
        result.append(replace(zone, x=zone.cx - width / 2, w=width))
    return result


def _edge(zone):
    width = _WIDTH.get(zone.device.key, _WIDTH["terminal"])
    return min(width, max(.1, zone.rug_width - 6)) / 2


def _board(d, compact):
    # A cork frame, a dark writing surface and a pinned checklist.
    for x in (10, 71):
        d(x, 68, 9, 17, "#322338")
        d(x + 2, 69, 5, 14, "#b56041")
    d.bevel(0, 4, 90, 73, "#322338")
    d.bevel(2, 6, 86, 68, "#bd6840")
    d(4, 6, 82, 4, "#ffda85")
    d(4, 10, 82, 59, "#ed9955")
    d(7, 11, 76, 57, "#583b39")
    d(8, 13, 74, 54, "#1c514e")
    d(9, 15, 72, 50, "#26605a")
    if not compact:
        d(11, 24, 23, 31, "#174744")
        d(12, 21, 22, 31, "#fff5c6")
        d(19, 18, 8, 5, "#ee725c")
        d(20, 18, 4, 2, "#ffca88")
        for y in (29, 36, 43):
            d(15, y, 4, 4, "#508584")
            d(21, y + 1, 10, 2, "#a28b79")
    d(56, 64, 13, 3, "#fff9e2")
    d(71, 64, 5, 3, "#ffa69a")
    d(4, 69, 82, 2, "#ffbd6d")


def _folder(d, compact):
    # Tabbed file jacket, paper edges, folded corner and brass label holder.
    d.bevel(5, 13, 37, 17, "#342b42")
    d.bevel(5, 19, 80, 56, "#342b42")
    d.bevel(7, 15, 33, 16, "#ffc964")
    d(7, 21, 76, 50, "#c97132")
    d(11, 17, 20, 2, "#fff2aa")
    d(12, 25, 63, 24, "#81404b")
    d(13, 23, 63, 24, "#f1e2b9")
    d(17, 17, 54, 24, "#2e3e5d")
    d(18, 14, 52, 24, "#f8fbf5")
    d(60, 14, 10, 9, "#9cc7eb")
    for y, width in ((20, 32), (25, 40)):
        d(23, y, width, 2, "#70a8c5")
    d.poly("#342b42", (0, 34), (90, 34), (85, 79), (5, 79))
    d.poly("#ffb645", (2, 36), (88, 36), (83, 76), (7, 76))
    d(4, 36, 82, 3, "#ffea94")
    d(8, 72, 74, 4, "#e88037")
    extra = 5 if compact else 0
    d.bevel(19, 44 - extra, 52, 23 + 2 * extra, "#a05730")
    d.bevel(21, 46 - extra, 48, 18 + 2 * extra, "#fff5c6")


def _label(p, rect, text, ink, size):
    if not text or rect.height() < 5 or rect.width() < 8:
        return
    font = p.font()
    font.setFamilies(["Microsoft YaHei UI", "PingFang SC"])
    font.setWeight(QFont.Weight.Bold)
    pixels = max(6, round(size))
    font.setPixelSize(pixels)
    metrics = QFontMetricsF(font, p.device())
    width = metrics.horizontalAdvance(text)
    if width > rect.width():
        # Fit short translations such as a four-character status before
        # resorting to an ellipsis. Hover and keyboard expose the full text.
        fitted = max(6, round(.72 * pixels), int(pixels * rect.width() / width))
        font.setPixelSize(fitted)
        metrics = QFontMetricsF(font, p.device())
    p.save()
    p.setClipRect(rect, Qt.IntersectClip)
    p.setFont(font)
    p.setPen(QColor(ink))
    p.drawText(rect, Qt.AlignCenter, metrics.elidedText(text, Qt.ElideRight, rect.width()))
    p.restore()


def draw_objects(p, area, projection, zones, data, rects, selected):
    """Publish only the visible part of the same world-space objects we paint."""
    for key, left, right in zip(("task", "delivery"), zones, zones[1:]):
        if key == "delivery" and not data.delivery:
            continue
        lo, hi = left.cx + _edge(left), right.cx - _edge(right)
        width = min(126., (hi - lo) * .88)
        height = min(104., width * 1.28)
        if width <= 0:
            continue
        box = projection.mapRect(QRectF((lo + hi - width) / 2, 117 - height, width, height))
        visible = box.intersected(area)
        if visible.width() < 2 or visible.height() < 2:
            continue
        rects[key] = visible
        focus = selected == key
        compact = box.height() < 68 or box.width() < 60
        strip = min(box.height() * .38, max(16., box.height() * 25 / 104))
        x, y = box.width() / 90, (box.height() - strip) / 79
        p.save()
        p.setClipRect(visible, Qt.IntersectClip)
        p.setRenderHint(QPainter.Antialiasing, False)
        p.save()
        p.translate(box.topLeft())
        p.scale(x, y)
        d = _Pixels(p)
        (_board if key == "task" else _folder)(d, compact)
        p.translate(0, 79)
        p.scale(1, strip / (25 * y))
        d.bevel(3, 5, 84, 20, "#632d243a")
        d.bevel(0, 0, 90, 23, "#292339")
        d(2, 2, 86, 2, "#ffe598" if focus else "#b8a2aa")
        p.restore()
        body = box.adjusted(0, 0, 0, -strip)
        if key == "task":
            space = body.adjusted((10 if compact else 35) * x, 16 * y, -9 * x, -18 * y)
            _label(p, space, data.status or tr("任务"), "#fff4c7",
                   min(21 * x, 30 * y) if compact else min(14 * x, 18 * y))
        else:
            _label(p, body.adjusted(21 * x, 39 * y, -21 * x, -8 * y),
                   str(data.count), "#572b29", (23 if compact else 13) * y)
        title = tr("任务看板") if key == "task" else tr("最近交付")
        _label(p, box.adjusted(3 * x, body.height() + .1 * strip, -3 * x, -.04 * strip),
               title, "#ffe598" if focus else "#fcfaff", min(18 * x, .54 * strip))
        if focus:
            p.setPen(QPen(QColor("#ffe598"), 2))
            p.setBrush(Qt.NoBrush)
            p.drawRect(box.adjusted(1, 1, -1, -1))
        p.restore()


def draw_recipient(p, box):
    """Show the exact employee or occupied workstation accepting a copy."""
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    fill = QColor(color("accent"))
    fill.setAlpha(50)
    p.setBrush(fill)
    p.setPen(QPen(QColor(color("bg")), 4))
    p.drawRoundedRect(box, 5, 5)
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QColor(color("focus")), 2))
    p.drawRoundedRect(box, 5, 5)
    p.restore()
