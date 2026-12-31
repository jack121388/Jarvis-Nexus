"""Native controls for a single trigger or action. Bind only the visible schema."""
from __future__ import annotations

from functools import lru_cache
import re

from PySide6.QtCore import QDateTime, QRect, QSignalBlocker, QTime, QTimeZone, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDateTimeEdit, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QSizePolicy, QSpinBox, QStyle, QTimeEdit, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ..design import tool
from ..i18n import bind, tr
from ._editor_picker import Picker
from ._editor_rules import allowed_roles, requires_fetch, supports_fetch, supports_large
from ._editor_summary import (
    DEVICES, FETCH_LABEL, FETCH_NOTE, FETCH_TRIGGER, FETCH_UPGRADE, LARGE_HINT, LARGE_INFO,
    LARGE_LABEL, LARGE_SETUP, LARGE_UPGRADE, METRICS, NOTES, OPS, RECIPES, SERVICES, STATES,
    UNITS, WEEK, interval, zone,
)


_REGION = re.compile(r"(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|Europe|Indian|Pacific|Etc)"
                     r"(?:/[A-Za-z][A-Za-z0-9_+-]{0,31}){1,2}")


def local_offset():
    return min(840, max(-720, QDateTime.currentDateTime().offsetFromUtc() // 60))


def local_zone():
    value = bytes(QTimeZone.systemTimeZoneId()).decode("ascii", errors="ignore")
    return value if value == "UTC" or _REGION.fullmatch(value) else ""


@lru_cache(maxsize=1)
def _zones():
    values = (bytes(name).decode("ascii", errors="ignore") for name in QTimeZone.availableTimeZoneIds())
    return {"UTC", *(value for value in values if _REGION.fullmatch(value))}


class _Wrapped(QLabel):
    """Keep native wrapping except where a translation contains an oversized word."""

    def _flags(self):
        align = QStyle.visualAlignment(self.layoutDirection(), self.alignment())
        return int(align) | int(Qt.TextWordWrap | Qt.TextWrapAnywhere)

    def heightForWidth(self, width):
        if width >= self.minimumSizeHint().width():
            return super().heightForWidth(width)
        margins = self.contentsMargins()
        area = QRect(0, 0, max(1, width - margins.left() - margins.right()), 0)
        height = self.fontMetrics().boundingRect(area, self._flags(), self.text()).height()
        return height + margins.top() + margins.bottom()

    def paintEvent(self, event):
        if self.width() >= self.minimumSizeHint().width():
            return super().paintEvent(event)
        with QPainter(self) as painter:
            painter.setPen(self.palette().windowText().color())
            painter.drawText(self.contentsRect(), self._flags(), self.text())


def label(text="", *, heading=False, muted=False, wrap_long=False):
    view = _Wrapped() if wrap_long else QLabel()
    view.setProperty("heading", heading)
    view.setProperty("muted", muted)
    view.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    view.setTextFormat(Qt.PlainText)
    view.setWordWrap(True)
    view.setText(text)
    return view


def button(caption, clicked, *, primary=False):
    view = QPushButton()
    view.setAutoDefault(False)
    view.setProperty("primary", primary)
    view.setCursor(Qt.PointingHandCursor)
    bind(view, "text", caption)
    view.clicked.connect(lambda checked=False: clicked())
    return view


class _NoWheel:
    """Scrolling a long form must not silently change a schedule or destination."""

    def wheelEvent(self, event):
        event.ignore()


class Choice(_NoWheel, QComboBox):
    def __init__(self, name, choices, value):
        super().__init__()
        bind(self, "accessibleName", name)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(7)
        self.setMaxVisibleItems(12)
        for key, text in choices.items():
            self.addItem(tr(text), key)
        self.setCurrentIndex(self.findData(value))


class _Spin(_NoWheel, QSpinBox):
    pass


class _Time(_NoWheel, QTimeEdit):
    pass


class _Date(_NoWheel, QDateTimeEdit):
    pass


class _Caption(_Wrapped):
    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.buddy().click()
            return
        super().mouseReleaseEvent(event)


def check_line(source):
    item = QWidget()
    layout = QHBoxLayout(item)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(5)
    check, caption = QCheckBox(), _Caption()
    bind(check, "accessibleName", source)
    bind(caption, "text", source)
    caption.setTextFormat(Qt.PlainText)
    caption.setWordWrap(True)
    caption.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    caption.setBuddy(check)
    caption.setCursor(Qt.PointingHandCursor)
    layout.addWidget(check)
    layout.addWidget(caption, 1)
    return item, check


class Fields(QWidget):
    def __init__(self, editor, data, *, trigger):
        super().__init__()
        self.editor, self.data = editor, data
        self.widgets = {}
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(0, 0, 0, 0)
        self.box.setSpacing(7)
        if trigger:
            self._trigger(data)
        else:
            self._action(data)

    def _set(self, obj, key, value):
        if key in ("repo", "branch") and obj.get(key) != value:
            obj.pop("large_archive", None)
        obj[key] = value
        self.editor.edited()

    def _add(self, key, title, control, row=None):
        self.widgets[key] = control
        control.setObjectName("flow_" + key)
        bind(control, "accessibleName", title)
        caption = label(tr(title), heading=True)
        caption.setBuddy(control)
        self.box.addWidget(caption)
        if row is None:
            self.box.addWidget(control)
        else:
            self.box.addLayout(row)

    def _choice(self, obj, key, title, choices, default=""):
        value = obj.setdefault(key, default)
        if not value:
            choices = {"": "请选择", **choices}
        control = Choice(title, choices, value)
        control.setEnabled(len(choices) > 1)
        control.currentIndexChanged.connect(lambda _: self._set(obj, key, control.currentData()))
        self._add(key, title, control)
        return control

    def _text(self, obj, key, title, hint="", *, pick="", on=None):
        field = QLineEdit()
        field.setClearButtonEnabled(True)
        field.setText(obj.get(key, ""))
        field.setCursorPosition(0)
        if hint:
            bind(field, "placeholderText", hint)
        field.textChanged.connect(lambda value: self._set(obj, key, value))
        row = None
        if pick:
            row = QHBoxLayout()
            row.addWidget(field, 1)
            action = "选择任务" if pick == "task" else "选择路径"
            browse = tool("search" if pick == "task" else "folder", tr(action),
                          lambda: self._pick(field, pick, on))
            browse.setAccessibleName(tr(action) + " · " + tr(title))
            row.addWidget(browse)
        self._add(key, title, field, row)
        return field

    def _pick(self, field, kind, on):
        role = on() if on else ""
        if kind != "task" and role not in DEVICES:
            self.editor.feedback("请先选择设备。")
            return
        if not self.editor.ready():
            self.editor.feedback("请等待设备授权和连接恢复")
            return
        if kind == "any" and self.data.get("mode") == "settled":
            kind = "file"
        dialog = Picker(self.editor, self, kind, role, field.text())
        accepted = dialog.exec()
        if isValid(dialog):
            if accepted and isValid(field) and self.editor.ready():
                field.setText(dialog.value)
            dialog.deleteLater()

    def _note(self, text):
        self.box.addWidget(label(tr(text), muted=True))

    def _source(self, params):
        self.fetch_line, check = check_line(FETCH_LABEL)
        self.widgets["fetch"] = check
        check.setObjectName("flow_fetch")
        check.setChecked(params.get("fetch") == "github")
        self.box.addWidget(self.fetch_line)
        self.fetch_note = label(muted=True, wrap_long=True)
        self.box.addWidget(self.fetch_note)
        self.large_hint = label(muted=True, wrap_long=True)
        bind(self.large_hint, "text", LARGE_HINT)
        self.box.addWidget(self.large_hint)

        def changed(checked):
            if checked:
                if not self._can_fetch():
                    with QSignalBlocker(check):
                        check.setChecked(False)
                    return
                params["fetch"] = "github"
            else:
                params.pop("fetch", None)
            self.refresh_source()
            self.editor.edited()

        check.toggled.connect(changed)
        self.refresh_source()

    def _can_fetch(self):
        return self.editor.trigger.currentData() == "github" and supports_fetch(self.editor.s.data)

    def _large(self):
        self.large_line, check = check_line(LARGE_LABEL)
        self.widgets["large_archive"] = check
        check.setObjectName("flow_large_archive")
        self.box.addWidget(self.large_line)
        self.large_note = label(muted=True, wrap_long=True)
        self.box.addWidget(self.large_note)

        def changed(checked):
            if checked:
                if not supports_large(self.editor.s.data) or not self._large_ready():
                    self.refresh_large()
                    return
                self.data["large_archive"] = True
            else:
                self.data.pop("large_archive", None)
            self.editor.edited()

        check.toggled.connect(changed)

    def _large_ready(self):
        return (self.editor.trigger.currentData() == "github" and bool(self.data.get("repo", "").strip())
                and requires_fetch({"steps": self.editor.steps.rows}))

    def refresh_large(self):
        check = self.widgets.get("large_archive")
        if check is None:
            return
        ready = self._large_ready()
        if not ready:
            self.data.pop("large_archive", None)
        selected = self.data.get("large_archive") is True
        supported = supports_large(self.editor.s.data)
        with QSignalBlocker(check):
            check.setChecked(selected)
        # Preserve a saved grant on capability loss, but never submit it to an older server.
        self.large_line.setVisible(supported or selected)
        self.large_line.setEnabled(supported and ready)
        self.large_note.setVisible(supported or selected)
        note = LARGE_UPGRADE if not supported else LARGE_INFO if ready else LARGE_SETUP
        bind(self.large_note, "text", note)
        bind(check, "accessibleDescription", note)

    def refresh_source(self):
        if self.data.get("kind") == "github":
            bind(self.fetch_note, "text", NOTES["github"] if supports_fetch(self.editor.s.data) else
                 "通过 GitHub 查询公开仓库。首次记录提交版本，后续更新才触发。不会拉取代码。")
            self.refresh_large()
            return
        check = self.widgets.get("fetch")
        if check is None:
            return
        github = self.editor.trigger.currentData() == "github"
        # Never discard an explicit choice when the trigger or connection changes.
        # An incompatible selection stays visible until the user resolves it.
        visible = github or check.isChecked()
        self.fetch_line.setVisible(visible)
        self.fetch_note.setVisible(visible)
        available = self._can_fetch()
        self.fetch_line.setEnabled(available or check.isChecked())
        self.large_hint.setVisible(github and check.isChecked() and supports_large(self.editor.s.data))
        note = FETCH_NOTE if available else FETCH_UPGRADE if github else FETCH_TRIGGER
        bind(self.fetch_note, "text", note)
        bind(check, "accessibleDescription", note)

    def _action(self, step):
        a, p = step["action"], step["params"]
        fixed = a in ("service", "notify")
        if fixed:
            step["role"] = "server"
        title = "源设备" if a in ("backup", "sync") else "运行设备"
        self._choice(step, "role", title, allowed_roles(a))
        role = lambda: step["role"]
        if a in ("backup", "sync"):
            self._text(p, "source", "源文件或目录", "绝对路径", pick="any", on=role)
            self._choice(p, "target", "目标设备", DEVICES)
            self._text(p, "destination", "目标目录", "已存在的目录", pick="dir", on=lambda: p["target"])
        elif a == "verify":
            self._text(p, "path", "待校验文件", "绝对路径", pick="file", on=role)
            self._text(p, "sha256", "预期 SHA-256（可选）", "64 位十六进制字符")
        elif a in RECIPES:
            self._choice(p, "recipe", "执行方案", RECIPES[a])
            self._text(p, "root", "项目目录", "已在目标设备批准的目录", pick="dir", on=role)
            self._source(p)
        elif a == "service":
            self._choice(p, "service", "服务", {"jarvis-server": "Jarvis Server"}, "jarvis-server")
            self._choice(p, "operation", "服务操作", SERVICES, "health")
        self._note(NOTES[a])

    def _trigger(self, t):
        kind = t["kind"]
        if kind in ("daily", "weekly", "interval", "once"):
            self._schedule(t)
            return
        if kind in ("device", "file", "metric"):
            devices = {k: DEVICES[k] for k in ("windows", "mac")} if kind == "device" else DEVICES
            self._choice(t, "role", "观察设备", devices)
        if kind == "file":
            self._choice(t, "mode", "监测方式", {"change": "创建、更改或移除", "settled": "等待文件稳定"}, "change")
            self._text(t, "path", "监测路径", "绝对路径", pick="any", on=lambda: t["role"])
            self._note("等待文件稳定会检查普通文件连续两次采样的版本，不能保证下载已完成。")
        elif kind == "device":
            self._choice(t, "state", "设备状态", STATES, "online")
        elif kind == "metric":
            self._choice(t, "metric", "资源指标", METRICS, "cpu")
            self._choice(t, "op", "比较方式", OPS, "gte")
            number = _Spin()
            number.setRange(1, 100)
            number.setSuffix("%")
            number.setValue(t.setdefault("percent", 90))
            number.valueChanged.connect(lambda value: self._set(t, "percent", value))
            self._add("percent", "触发阈值", number)
        elif kind == "task":
            self._text(t, "task", "任务编号（可选）", "留空表示任意主任务", pick="task")
        elif kind == "github":
            self._text(t, "repo", "公开仓库", "owner/repo")
            self._text(t, "branch", "分支（可选）", "默认分支")
            self.fetch_note = label(muted=True, wrap_long=True)
            self.box.addWidget(self.fetch_note)
            self._large()
            self.refresh_source()
            return
        self._note(NOTES[kind])

    def _schedule(self, t):
        if t["kind"] == "once":
            when = _Date()
            when.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
            when.setCalendarPopup(True)
            when.setMinimumDateTime(QDateTime.fromSecsSinceEpoch(0))
            when.setDateTime(QDateTime.fromSecsSinceEpoch(t.setdefault("at", QDateTime.currentSecsSinceEpoch() + 3600)))
            when.dateTimeChanged.connect(lambda dt: self._set(t, "at", dt.toSecsSinceEpoch()))
            self._add("at", "运行时间（本机时区）", when)
            self._note("启用时若已过指定时间，将尽快触发一次。")
            return
        if t["kind"] == "interval":
            row = QHBoxLayout()
            count, multiplier = interval(t.setdefault("seconds", 3600))
            number = _Spin()
            number.setRange(1, 31536000)
            number.setValue(count)
            unit = Choice("间隔单位", UNITS, multiplier)
            row.addWidget(number, 1)
            row.addWidget(unit, 1)

            def changed():
                self._set(t, "seconds", number.value() * unit.currentData())

            number.valueChanged.connect(changed)
            unit.currentIndexChanged.connect(changed)
            self._add("seconds", "运行间隔", number, row)
            self._note("间隔范围为 60 秒至 365 天。启用后等待一个间隔再运行。")
            return
        current = QTime.fromString(t.setdefault("time", "09:00"), "HH:mm")
        if current.isValid():
            when = _Time()
            when.setDisplayFormat("HH:mm")
            when.setTime(current)
            when.timeChanged.connect(lambda value: self._set(t, "time", value.toString("HH:mm")))
            self._add("time", "运行时间", when)
        else:
            self._text(t, "time", "运行时间", "HH:MM")
        offset = t.setdefault("offset", local_offset())
        name = t.get("zone", "")
        zones = {v: zone(v) for v in sorted(set(range(-720, 841, 15)) | {offset})}
        zones.update({v: v for v in sorted(_zones() | ({name} if name else set()))})
        which = Choice("时区", zones, name or offset)

        def update_zone():
            value = which.currentData()
            if type(value) is int:
                t["offset"] = value
                self._set(t, "zone", "")
            else:
                self._set(t, "zone", value)

        which.currentIndexChanged.connect(update_zone)
        self._add("zone", "时区", which)
        self._note("地区时区会遵循当地夏令时。固定 UTC 偏移量全年不变。")
        if t["kind"] == "weekly":
            row = QGridLayout()
            days = t.setdefault("days", [])
            checks = []

            def update_days():
                self._set(t, "days", [i for i, check in enumerate(checks) if check.isChecked()])

            width = max(self.fontMetrics().horizontalAdvance(tr(day)) for day in WEEK)
            cols = 4 if width < 52 else 2 if width < 120 else 1
            for i, source in enumerate(WEEK):
                item, check = check_line(source)
                check.setChecked(i in days)
                check.toggled.connect(update_days)
                checks.append(check)
                row.addWidget(item, i // cols, i % cols)
            self._add("days", "运行日期", checks[0], row)
            bind(checks[0], "accessibleName", WEEK[0])
