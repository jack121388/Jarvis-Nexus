"""Plain-text preflight, progress and verification views."""
from __future__ import annotations

from datetime import datetime
from time import monotonic

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QVBoxLayout, QWidget
from shiboken6 import isValid

from ..design import color
from ..i18n import tr
from ..tasks._center_view import Button, Reader
from ..workflows._editor_fields import label
from . import teaching
from .lesson_editor import describe
from .teaching_common import MAX_SECONDS


def target(app):
    return tr(teaching.APPS.get(app, ""))


def guide(app, recording):
    if app == "calculator":
        if recording:
            return tr("请在标准计算器中按 C 清零。开始示范后切换到该窗口，用两个整数运算并按等号。")
        return tr("请打开标准计算器。执行时会先按 C 清零，逐组覆盖当前显示。")
    if recording:
        return tr("先选中文字，显示中文或英文工具栏。开始示范后切回原窗口，切换粗体、斜体或下划线，再点停止。")
    return tr("请先在正文中选中一段连续文字。每组都会更改同一选区的格式。若无法核对选区或工具栏状态，操作会停止。")


def outcome(app, expected):
    if app == "calculator":
        return expected
    states = [pair.split("=", 1) for pair in expected.split(", ")]
    return "   ".join(describe(app, dict(action=key, value=value)) for key, value in states)


def preview(app, name, steps, rows, *, references=()):
    lines = ["  ·  ".join(filter(None, (target(app), name))), guide(app, False),
             tr("确认后请在 15 秒内切换到目标窗口。切换到其他窗口或核对失败将停止，已完成的操作不会撤销。"),
             "", tr("工作流步骤")]
    for i, step in enumerate(steps, 1):
        lines.append(f"{i}.   " + describe(app, step))
    lines.extend(("", tr("预期结果")))
    for number, (params, expected) in enumerate(rows, 1):
        args = ", ".join(k + "=" + v for k, v in params.items())
        result = outcome(app, expected)
        if app == "calculator":
            left, operator, right, _ = teaching._bind(app, steps, params)
            symbol = next(mark for mark, action in teaching._OPERATORS.items() if action == operator["action"])
            result = f"{left['value']} {symbol} {right['value']} = {expected}"
            if references and references[number - 1]:
                args += "   (" + ", ".join(key + " ← @prev" for key in references[number - 1]) + ")"
        lines.append(f"{number}.   " + (args + "   →   " if args else "") + result)
    if any(references):
        lines.extend(("", tr("@prev 已按上一组结果换算。每组核对通过后才会继续。")))
    return "\n".join(lines)


def history_text(latest, records):
    lines = [latest] if latest else []
    if records:
        if latest:
            lines.append("")
        lines.append(tr("运行历史"))
        states = {"done": "已完成", "failed": "失败", "cancelled": "已取消"}
        for stamp, verified, total, status in records:
            when = datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")
            lines.append("  ·  ".join((when, tr(states[status]), tr("已核对 {} / {} 组", verified, total))))
    return "\n".join(lines)


def review(parent, title, text, *, run=False):
    dialog = QDialog(parent)
    dialog.setWindowTitle(tr(title))
    dialog.setSizeGripEnabled(True)
    dialog.resize(625, 460)
    dialog.resize(dialog.size().boundedTo(parent.screen().availableGeometry().size()))
    box = QVBoxLayout(dialog)
    box.setContentsMargins(16, 16, 16, 12)
    reader = Reader(title)
    reader.show_text("review", text)
    box.addWidget(reader, 1)
    bottom = QHBoxLayout()
    bottom.addStretch()
    back = Button("取消" if run else "关闭", "x")
    back.clicked.connect(dialog.reject)
    back.setDefault(True)
    bottom.addWidget(back)
    if run:
        proceed = Button("确认并执行", "play", "bg")
        proceed.setProperty("primary", True)
        proceed.clicked.connect(dialog.accept)
        bottom.addWidget(proceed)
    box.addLayout(bottom)
    dialog.setMinimumSize(320, 240)
    back.setFocus()
    accepted = dialog.exec() == QDialog.Accepted
    if not isValid(dialog):
        return False
    dialog.deleteLater()
    return accepted


class Indicator(QWidget):
    """Loss of the stop surface revokes the operation, including on minimization."""

    def __init__(self, parent, job):
        super().__init__(parent, Qt.Window | Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint)
        self.job = job
        self.ready = False
        self.step = self.row = 0
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setObjectName("lessonIndicator")
        self.refresh_theme()
        box = QVBoxLayout(self)
        box.setContentsMargins(12, 10, 12, 10)
        self.title = label(heading=True)
        self.status = label()
        box.addWidget(self.title)
        box.addWidget(self.status)
        controls = QHBoxLayout()
        self.elapsed = label(muted=True)
        controls.addWidget(self.elapsed, 1)
        self.stop = Button("停止", "stop", "error")
        self.stop.setVisible(job.recording)
        self.stop.clicked.connect(job.stop.set)
        self.cancel = Button("取消", "x")
        self.cancel.clicked.connect(job.cancel.set)
        controls.addWidget(self.stop)
        controls.addWidget(self.cancel)
        box.addLayout(controls)
        self.refresh()
        area = parent.screen().availableGeometry()
        width = min(415, max(250, area.width() - 24))
        self.setFixedWidth(width)
        self.setMinimumHeight(126)
        self.resize(width, max(126, self.heightForWidth(width)))
        self.move(area.right() - width - 12, area.top() + 12)

    def refresh_theme(self):
        self.setStyleSheet("#lessonIndicator { background: " + color("bg") +
                           "; border: 2px solid " + color("permission") + "; }")

    def refresh(self):
        job = self.job
        title = tr("应用示范" if job.recording else "执行中") + "  ·  " + target(job.app)
        self.setWindowTitle(title + " · Jarvis")
        self.title.setText(title)
        self.stop.setEnabled(self.ready and not job.stop.is_set())
        self.elapsed.setText(f"{int(monotonic() - job.started)} / {MAX_SECONDS} s")
        if job.cancel.is_set() or job.stop.is_set():
            message = tr("正在停止")
        elif not self.ready:
            message = tr("请在 15 秒内切换到目标窗口。")
        elif job.recording:
            message = tr("示范中，已识别 {} 个步骤", self.step)
        else:
            message = f"{self.row}/{len(job.rows)}   ·   " + tr("步骤 {} / {}", self.step, len(job.steps))
            if 0 < self.step <= len(job.steps):
                message += "   ·   " + tr(teaching.ACTIONS[job.app][job.steps[self.step - 1]["action"]])
        self.status.setText(message)
        return message

    def hideEvent(self, event):
        self.job.cancel.set()
        super().hideEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.job.cancel.set()
            event.accept()
            return
        super().keyPressEvent(event)
