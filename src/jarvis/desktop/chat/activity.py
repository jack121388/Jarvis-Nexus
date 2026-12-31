"""Compact turn progress, with the full record available in the task inspector."""

from time import time

from PySide6.QtCore import QAbstractAnimation, QEasingCurve, QEvent, QPointF, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QTextDocumentFragment
from PySide6.QtWidgets import QAbstractButton, QApplication, QLabel, QSizePolicy, QToolTip, QVBoxLayout, QWidget

from ..i18n import labels, tr
from ..design import color, icon, motion_enabled, on_motion_disabled
from ..services._task_state import run_start, turn_badge
from ..workspace.tasks import REPLY_ISSUES, REPLY_STATES, activity_entries, entry_identity, reply_warning


_STATES = labels({"running": "执行中", "done": "已完成", "stopped": "已停止",
           "error": "失败", "unknown": "未确认", "inProgress": "进行中"})
_ISSUES = {"error", "stopped", "unknown"} | REPLY_ISSUES


def _elapsed(seconds):
    if seconds is None:
        return ""
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    if minutes:
        return tr("{} 分 {} 秒", minutes, seconds)
    return tr("{} 秒", seconds) if seconds else tr("不到 1 秒")


def _compact(text):
    return " ".join(text.split())


def _recent(events, limit=8, *, replies=False):
    # Keep a direct path to an earlier, still-running command or failure,
    # even after many shorter operations have completed.
    important = set()
    # One later multi-question answer must not hide a different delivery issue.
    groups = ({status} for status in REPLY_ISSUES) if replies else ({"running"}, _ISSUES)
    for group in groups:
        for index in reversed(range(len(events))):
            if events[index][3] in group:
                important.add(index)
                break
    for index in reversed(range(len(events))):
        if len(important) == limit:
            break
        important.add(index)
    return [events[index] for index in sorted(important)]


class _WaitingDot(QAbstractAnimation):
    """A pulse for the latest turn, started only when its icon actually paints."""

    def __init__(self, button):
        super().__init__(button)
        self.setLoopCount(-1)
        self.curve = QEasingCurve(QEasingCurve.Type.BezierSpline)
        self.curve.addCubicBezierSegment(QPointF(.42, 0), QPointF(.58, 1), QPointF(1, 1))
        window = button.owner.row.w
        if isinstance(window, QWidget):
            window.installEventFilter(self)
        on_motion_disabled(self.reset)

    def duration(self):
        return 1250

    def _visible(self):
        button = self.parent()
        w = button.owner.row.w
        return (button.isVisible() and button.isActiveWindow() and not button.window().isMinimized()
                and w.s.online and not w.s.loading and w.s.cid == button.owner.row.cid
                and not getattr(w.s, "authorization_lost", False) and not getattr(w, "_locked", False)
                and not getattr(w, "_closed", False) and motion_enabled()
                and button.visibleRegion().intersects(button.icon_rect()))

    def reset(self):
        self.stop()
        self.parent().update(self.parent().icon_rect())

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.ActivationChange, QEvent.Type.WindowStateChange):
            self.reset()
        return False

    def updateCurrentTime(self, _):
        if not self._visible():
            self.stop()
        self.parent().update(self.parent().icon_rect())

    def paint(self, painter, tone):
        if self.state() == self.State.Stopped and self._visible():
            self.start()
        phase = self.currentLoopTime() / self.duration() if self.state() == self.State.Running else 0.
        radius = 4. + self.curve.valueForProgress(1 - abs(2 * phase - 1))
        painter.setBrush(QColor(color(tone)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(12, self.parent().height() / 2), radius, radius)


class _Action(QAbstractButton):
    """Keep trailing status legible even when the command name needs elision."""

    def __init__(self, owner, *, full=False):
        super().__init__()
        self.owner = owner
        self.key = self._held = self._pressed = None
        self._parts = None
        self.pulse = None
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding if full else QSizePolicy.Policy.Maximum,
                           QSizePolicy.Policy.Fixed)
        self.pressed.connect(self._capture)
        self.clicked.connect(self._activate)

    def bind(self, key, glyph, title, meta="", tone="muted"):
        self.key = key
        parts = glyph, _compact(title), meta, tone
        if self._parts == parts:
            return
        # A title may have been redacted mid-operation. hideText alone
        # leaves the old tooltip on screen for another fraction of a second.
        tip = self.toolTip()
        if tip and QToolTip.isVisible():
            if "<" in tip or "&" in tip:
                tip = QTextDocumentFragment.fromPlainText(tip).toHtml()
            if QToolTip.text() == tip:
                QToolTip.hideText()
                for widget in QApplication.topLevelWidgets():
                    if (isinstance(widget, QLabel) and widget.windowType() == Qt.WindowType.ToolTip
                            and widget.text() == tip):
                        widget.clear()
                        widget.hide()
        self._parts = parts
        if glyph == "waiting" and self.pulse is None:
            self.pulse = _WaitingDot(self)
        elif glyph != "waiting" and self.pulse is not None:
            self.pulse.stop()
            self.pulse.deleteLater()
            self.pulse = None
        text = "  ·  ".join(filter(None, parts[1:3]))
        self.setText(text.replace("&", "&&"))
        self.setAccessibleName(text)
        self.setToolTip(text)
        self.updateGeometry()
        self.update()

    def clear(self):
        self.hide()
        self.bind(None, "", "")
        self._held = self._pressed = None

    def _target(self):
        row = self.owner.row
        identity = entry_identity(row.record, self.key) if self.key else None
        return row.cid, row.tid, self.key, identity

    def mousePressEvent(self, event):
        # Re-entering the button while held can send a second pressed signal.
        if event.button() == Qt.MouseButton.LeftButton:
            self._held = self._target()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self._held = None

    def _capture(self):
        self._pressed = self._held or self._target()

    def _activate(self):
        row = self.owner.row
        if (self._pressed != self._target() or not self.isVisible()
                or row.w.s.cid != row.cid or row.w.s.loading):
            return
        if self is self.owner.summary and self.owner.has_log:
            self.owner.toggle()
            return
        target = dict(id=row.tid, chat=row.cid)
        if self.key:
            target.update(entry=self.key, identity=self._pressed[-1])
        row.w.show_panel("tasks", target)

    def minimumSizeHint(self):
        return QSize(42, max(27, self.fontMetrics().height() + 10))

    def sizeHint(self):
        return QSize(48 + self.fontMetrics().horizontalAdvance(self.text()),
                     self.minimumSizeHint().height())

    def icon_rect(self):
        return QRect(4, (self.height() - 16) // 2, 16, 16)

    def hideEvent(self, event):
        if self.pulse is not None:
            self.pulse.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        if not self._parts:
            return
        glyph, title, meta, tone = self._parts
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.underMouse() or self.hasFocus() or self.isDown():
            painter.setBrush(QColor(color("active" if self.isDown() else "hover")))
            painter.setPen(QColor(color("accent")) if self.hasFocus() else Qt.PenStyle.NoPen)
            painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 6, 6)
        if self.pulse is not None:
            self.pulse.paint(painter, tone)
        else:
            icon(glyph, 16, tone).paint(painter, self.icon_rect())
        rect = self.rect().adjusted(27, 0, -8, 0)
        if not event.rect().intersects(rect):
            return
        metrics = self.fontMetrics()
        trailing = metrics.horizontalAdvance(meta)
        align = Qt.AlignmentFlag.AlignVCenter
        if meta and trailing + 70 < rect.width():
            painter.setPen(QColor(color(tone)))
            painter.drawText(rect, align | Qt.AlignmentFlag.AlignRight, meta)
            rect.adjust(0, 0, -trailing - 14, 0)
        painter.setPen(QColor(color("fg" if self.underMouse() or tone == "accent" else tone)))
        path = self.key and self.key.startswith("tool") and ("/" in title or "\\" in title)
        mode = Qt.TextElideMode.ElideMiddle if path else Qt.TextElideMode.ElideRight
        painter.drawText(rect, align | Qt.AlignmentFlag.AlignLeft,
                         metrics.elidedText(title, mode, rect.width()))


class Activity(QWidget):
    """A turn's disclosure and current action. Only active turns need a clock."""

    def __init__(self, row):
        super().__init__(row)
        self.row = row
        self.summary = _Action(self)
        self.current = _Action(self)
        self.live = _Action(self)  # Installed below a streaming answer by the turn.
        self.timeline = QWidget()
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(1)
        for item in (self.summary, self.current, self.timeline):
            box.addWidget(item)
        details = QVBoxLayout(self.timeline)
        details.setContentsMargins(21, 0, 0, 4)
        details.setSpacing(0)
        self.entries = {}
        self.has_log = False
        self._timer = self._snapshot = None

    def toggle(self):
        if self.has_log:
            self.row.toggle_details(self.timeline.isHidden())
            self.sync()

    def sync(self):
        row, turn = self.row, self.row.record
        s = row.w.s
        running = turn.get("state") == "running"
        expanded = row.tid in row.owner.expanded
        chat = s.chat() if running or getattr(row, "_latest", True) else {}
        self.phase = turn_badge(s, chat, turn, row.cid) if chat else None
        self._started = run_start(chat, turn, self.phase) if s.online else None
        state = self.phase.detail if self.phase else ""
        waiting = (running and not self.phase and s.online and chat.get("latestTurn") == row.tid
                   and chat.get("status") == "running" and row.cid == s.cid
                   and not (s.loading or turn.get("error") or turn.get("diff")))
        plan = turn.get("plan") or {}
        tools = turn.get("tools") or []
        notes = turn.get("progress") or []
        replies = turn.get("replies") or []
        streaming = running and bool(turn.get("answer") or turn.get("proposed"))
        snapshot = (row.language, self.phase, self._started, expanded, streaming, waiting,
                    turn.get("state"), turn.get("duration"),
                    turn.get("created"), plan, tools, notes, replies)
        if snapshot == self._snapshot:
            return
        self._snapshot = snapshot
        steps = plan.get("steps") or []
        self.has_log = bool(steps or plan.get("explanation") or tools or notes or replies)
        self._waiting = waiting and not (streaming or self.has_log)
        self.setVisible(self.has_log or (bool(running or self.phase) and not streaming))
        if not streaming:
            self.live.clear()
        self.timeline.setVisible(expanded and self.has_log)
        if expanded and self.has_log:
            self._render(turn)
        else:
            self._discard(set())
        if not running and self._timer:
            self._timer.stop()
        if not running and not self.has_log and not self.phase:
            self.summary.bind(None, "", "")
            self.current.clear()
            self._caption = None
            return

        active = [i for i, tool in enumerate(tools) if tool.get("status") == "running"]
        step = next((i for i, item in enumerate(steps) if item.get("status") == "inProgress"), None)
        current = None
        if running and not state:
            if active:
                i = active[-1]
                _, glyph, label, _, _ = next(activity_entries({"tools": [tools[i]]}))
                current = f"tool{i}", glyph, label
            elif step is not None:
                current = f"step{step}", "plan", steps[step]["step"]
            elif notes and notes[-1].get("position") == len(tools):
                current = f"note{len(notes)-1}", "chat", notes[-1]["text"]
        if current and not expanded:
            self.current.bind(*current, tone="accent")
            self.current.show()
        else:
            self.current.clear()
        issues = sum(item.get("status", "unknown") in _ISSUES for item in tools)
        parts = []
        if running:
            state = state or (tr("{} 项操作执行中", len(active)) if len(active) > 1 else
                              tr("正在执行") if active else tr("正在生成回复") if streaming else
                              tr("正在处理") if self.has_log else tr("正在思考…"))
        elif not state:
            state = _STATES.get(turn.get("state"), tr("执行过程"))
        warning = reply_warning(turn)
        if warning:
            if turn.get("state") == "done":
                state = tr("本轮已结束")
            state = f"{warning}  ·  {state}"
        if issues:
            parts.append(tr("{} 项操作异常", issues) if warning else tr("{} 项异常", issues))
        if steps:
            done = sum(item.get("status") == "completed" for item in steps)
            parts.append(tr("计划 {}/{}", done, len(steps)))
        answered = sum(len(reply.get("items") or ()) for reply in replies
                       if reply.get("delivery") == "written")
        if answered:
            parts.append(tr("已回答 1 个问题") if answered == 1 else tr("已回答 {} 个问题", answered))
        if tools:
            parts.append(tr("{} 次操作", len(tools)))
        self._caption = state, parts, current
        if streaming and not self.has_log:
            self.live.show()
        self._tick()
        if self._started:
            if not self._timer:
                self._timer = QTimer(self, interval=1000)
                self._timer.timeout.connect(self._tick)
            if not self._timer.isActive():
                self._timer.start()
        elif self._timer:
            self._timer.stop()

    def fit_live(self):
        """Called after layout, so wrapping and expanded history count toward height."""
        row, turn = self.row, self.row.record
        if turn.get("state") != "running" or not (turn.get("answer") or turn.get("proposed")):
            return
        # Measure up to the end of the text, excluding the footer itself.
        height = row.body.y() + row.body.height() - self.y()
        shown = not self.live.isHidden()
        if shown:
            height -= self.live.height() + row.body.layout().spacing()
        threshold = row.owner.scroll.viewport().height() // 2
        need = not self.has_log or height > threshold + (-8 if shown else 8)
        if shown != need:
            if need:
                self.live.show()
                self._tick()
            else:
                self.live.clear()

    def _tick(self):
        state, parts, current = self._caption
        turn = self.row.record
        seconds = None if self.phase else turn.get("duration")
        if self._started and self.row.w.s.online:
            seconds = time() - self._started
        duration = _elapsed(seconds)
        text = "  ·  ".join(filter(None, (state, duration, *parts)))
        glyph = "down" if not self.timeline.isHidden() else "right" if self.has_log else "activity"
        if self._waiting:
            glyph = "waiting"
        elif self.phase and not self.has_log:
            glyph = self.phase.icon
        self.summary.bind(None, glyph, text)
        if not self.live.isHidden():
            key, glyph, title = current or (None, "activity", state)
            self.live.bind(key, glyph, title, duration)

    def _discard(self, keep):
        for key in self.entries.keys() - keep:
            old = self.entries.pop(key)
            old.clear()
            old.deleteLater()

    def _render(self, turn):
        steps, events, answers = [], [], []
        for entry in activity_entries(turn):
            key = entry[0]
            if key.startswith("step") or key == "plan":
                steps.append(entry)
            elif key.startswith("reply"):
                answers.append(entry)
            elif key != "error":
                events.append(entry)
        # Bound the amount of work done on each tool update. The inspector
        # still has every event, including those before the visible window.
        index = next((i for i, step in enumerate(steps) if step[3] == "inProgress"), len(steps))
        start = max(0, min(index - 2, len(steps) - 6))
        visible = steps[start:start+6] + _recent(events) + _recent(answers, 3, replies=True)
        omitted = len(steps) + len(events) + len(answers) - len(visible)
        more = tr("另有 {} 条", omitted) if omitted else ""
        visible.append(("", "panel", tr("查看完整执行记录"), "", more))
        self._discard({entry[0] for entry in visible})
        layout = self.timeline.layout()
        for i, (key, glyph, label, status, duration) in enumerate(visible):
            if key.startswith("reply"):
                group, item = map(int, key[5:].split("-"))
                label += "  ·  " + turn["replies"][group]["items"][item]["answer"]
            if turn.get("state") != "running" and status in ("running", "inProgress"):
                glyph, status = "dot", "unknown" if status == "running" else "pending"
            tone = ("error" if status in _ISSUES else "accent" if status in ("running", "inProgress")
                    else "ok" if status == "completed" else "muted")
            caption = REPLY_STATES.get(status) or _STATES.get(status)
            meta = "  ·  ".join(filter(None, (caption, duration)))
            if key not in self.entries:
                self.entries[key] = _Action(self, full=True)
            button = self.entries[key]
            button.bind(key, glyph, label, meta, tone)
            if layout.indexOf(button) != i:
                layout.insertWidget(i, button)
