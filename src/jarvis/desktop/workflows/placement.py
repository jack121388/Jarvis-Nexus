"""Native placement preview, live resource inventory and actual scheduling decisions."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QScrollArea,
    QSizePolicy, QStyledItemDelegate, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ..chat.attachments import _Click
from ..design import color, icon, tool
from ..i18n import tr
from ..tasks._center_view import Button, device, stamp
from . import _placement_view as view


_TARGETS = {"auto": "自动", "server": "服务器", "windows": "Windows", "mac": "Mac"}
_SOURCES = {"": "未指定", **{k: _TARGETS[k] for k in view.ROLES}}
_ENVIRONMENT = ("build", "gpu", "cuda")
_GLYPHS = {"server": "server", "windows": "desktop", "mac": "laptop"}
_FAILED = "无法获取设备状态，请检查连接和共享授权。"
_OFFLINE = "请等待连接和设备授权恢复。"


def _label(muted=False, heading=False):
    widget = QLabel()
    widget.setTextFormat(Qt.PlainText)
    widget.setWordWrap(True)
    widget.setProperty("muted", muted)
    widget.setProperty("heading", heading)
    widget.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    return widget


def _tip(button, value):
    button.setToolTip(value)
    button.setAccessibleName(value)


class _Row(QFrame):
    """Keep rows and their keyboard focus stable during live refreshes."""
    def __init__(self, role="", owner=None):
        super().__init__()
        self.setObjectName("dispatchRow")
        self.role = role
        self.owner, self.task = owner, ""
        box = QVBoxLayout(self)
        box.setContentsMargins(11, 6, 11, 9)
        box.setSpacing(3)
        header = QHBoxLayout()
        self.symbol = QLabel()
        self.symbol.setFixedSize(18, 18)
        self.title = _label(heading=True)
        header.addWidget(self.symbol)
        header.addWidget(self.title, 1)
        self.expand = tool("down", "", self._toggle)
        self.expand.setCheckable(True)
        header.addWidget(self.expand)
        if not role:
            self.open = tool("right", "", None)
            _Click(self.open, self._target, self._visit)
            header.addWidget(self.open)
        box.addLayout(header)
        self.metrics = _label(muted=True)
        self.details = _label()
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        box.addWidget(self.metrics)
        box.addWidget(self.details)
        self.details.hide()
        self.hide()

    def _target(self):
        if self.task and self.owner._ready():
            return self.task, self.owner._session()

    def _visit(self):
        if self._target():
            self.owner.w.open_tasks(kind="center", task=self.task)

    def _toggle(self):
        self.details.setVisible(self.expand.isChecked())
        self.expand.setIcon(icon("up" if self.expand.isChecked() else "down"))
        action = tr("收起详情") if self.expand.isChecked() else tr("展开详情")
        _tip(self.expand, action + " · " + self.title.text())

    def update_row(self, item=None, selected=""):
        if not item:
            self.task = ""
            self.hide()
            self.title.clear()
            self.metrics.clear()
            self.details.clear()
            self.expand.setChecked(False)
            self._toggle()
            if not self.role:
                _tip(self.open, "")
            return
        if self.role:
            title, summary = view.summary(item, selected)
            details = view.inventory(item)
            tone = "ok" if not item["reason"] else "muted"
            glyph = _GLYPHS[self.role]
        else:
            if self.task != item["task"]:
                self.expand.setChecked(False)
            self.task = item["task"]
            title, details = view.history(item)
            summary = view.outcome(item)
            details = details.partition("\n")[2]
            glyph, tone = "history", "muted"
            _tip(self.open, tr("查看任务") + " · " + title)
        self.title.setText(title)
        self.symbol.setPixmap(icon(glyph, 18, tone).pixmap(18, 18))
        self.metrics.setText(summary)
        self.details.setText(details)
        self.expand.setVisible(bool(details))
        self._toggle()
        self.show()


class Page(QWidget):
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.w, self.s = window, window.s
        self._closed = False
        self._scope = self._pending = self._snapshot = None
        self._notice = ""
        self._fields = []
        self._columns = 0
        frame = QVBoxLayout(self)
        frame.setContentsMargins(10, 8, 10, 8)
        frame.setSpacing(7)
        title = QHBoxLayout()
        self.heading = _label(heading=True)
        self.feedback = _label(muted=True)
        self.feedback.setAlignment(Qt.AlignTrailing | Qt.AlignVCenter)
        self.refresh = tool("refresh", "", self._reload)
        title.addWidget(self.heading, 2)
        title.addWidget(self.feedback, 3)
        title.addWidget(self.refresh)
        frame.addLayout(title)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.panel = QWidget()
        self.scroll.setWidget(self.panel)
        self.panel.setAutoFillBackground(False)
        frame.addWidget(self.scroll, 1)
        body = QVBoxLayout(self.panel)
        body.setContentsMargins(2, 3, 6, 10)
        body.setSpacing(8)
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(10)
        self.grid.setVerticalSpacing(6)
        body.addLayout(self.grid)
        self.profile = self._field("任务类型", view.PROFILES)
        self.environment = self._field("所需环境", view.ENVIRONMENTS)
        self.source = self._field("文件所在设备", _SOURCES)
        self.target = self._field("目标设备", _TARGETS)
        line = QHBoxLayout()
        self.decision = _label(heading=True)
        self.apply = Button("应用到输入框", "check")
        _Click(self.apply, self._draft, self._apply)
        line.addWidget(self.decision, 1)
        line.addWidget(self.apply)
        body.addLayout(line)
        self.reason = _label()
        self.hint = _label(muted=True)
        body.addWidget(self.reason)
        body.addWidget(self.hint)
        self.devices = {role: _Row(role, self) for role in view.ROLES}
        for card in self.devices.values():
            body.addWidget(card)
        self.legend = _label(muted=True)
        body.addWidget(self.legend)
        self.history = _label(heading=True)
        self.history.setContentsMargins(0, 8, 0, 0)
        body.addWidget(self.history)
        self.explanation = _label(muted=True)
        body.addWidget(self.explanation)
        self.records = [_Row(owner=self) for _ in range(10)]
        for record in self.records:
            body.addWidget(record)
        body.addStretch(1)
        self._timer = QTimer(self, interval=10000)
        self._timer.timeout.connect(self._reload)
        self._change = QTimer(self, interval=160, singleShot=True)
        self._change.timeout.connect(self._reload)
        shortcut = QShortcut(QKeySequence.Refresh, self)
        shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        shortcut.activated.connect(self._reload)
        self.scroll.viewport().installEventFilter(self)
        self._connection = self.s.changed.connect(self._sync)
        self.refresh_theme()
        self.refresh_language()
        self._sync()

    def _field(self, title, options):
        field = QWidget()
        layout = QVBoxLayout(field)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        label = _label(muted=True)
        combo = QComboBox()
        combo.setMinimumWidth(80)
        combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        combo.setItemDelegate(QStyledItemDelegate(combo))
        combo.setLabelDrawingMode(QComboBox.LabelDrawingMode.UseDelegate)
        combo.view().setMinimumWidth(210)
        combo.currentTextChanged.connect(combo.setToolTip)
        for key in options:
            combo.addItem("", key)
        combo.currentIndexChanged.connect(self._edited)
        label.setBuddy(combo)
        layout.addWidget(label)
        layout.addWidget(combo)
        self._fields.append((field, label, combo, title, options))
        return combo

    def _arrange(self):
        width = self.scroll.viewport().width()
        columns = 4 if width >= 800 else 2 if width >= 315 else 1
        if columns != self._columns:
            self._columns = columns
            for index, (field, *_) in enumerate(self._fields):
                self.grid.removeWidget(field)
                self.grid.addWidget(field, index // columns, index % columns)
            for index in range(4):
                self.grid.setColumnStretch(index, int(index < columns))

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Resize and obj == self.scroll.viewport():
            self._arrange()
        return super().eventFilter(obj, event)

    def refresh_language(self):
        self.heading.setText(tr("设备调度预览"))
        _tip(self.refresh, tr("刷新设备状态"))
        for _, label, combo, title, options in self._fields:
            label.setText(tr(title))
            combo.setAccessibleName(tr(title))
            with QSignalBlocker(combo):
                for index, source in enumerate(options.values()):
                    combo.setItemText(index, tr(source))
                    combo.setItemData(index, tr(source), Qt.ToolTipRole)
            combo.setToolTip(combo.currentText())
        self.apply.setText(tr("应用到输入框"))
        _tip(self.apply, tr("仅设置当前输入框的目标设备，不会发送消息。"))
        self.hint.setText(tr("预览不执行任务。应用时只设置当前输入框的目标设备，自动模式会在任务开始时重新评估。"))
        self.legend.setText(tr("— 表示未取得数据。待处理数含排队、执行中和等待设备的任务与工作流步骤。工具检测不代表已授权执行。"))
        self.history.setText(tr("最近的对话调度"))
        self._arrange()
        self._render()

    def refresh_theme(self):
        self.setStyleSheet("QFrame#dispatchRow { border: 1px solid " + color("line") + "; border-radius: 9px; }")
        self.decision.setStyleSheet("color:" + color("accent") + ";")
        self._render()

    def _session(self):
        if (self._closed or self.w.s is not self.s or not self.s.online or self.s.authorization_lost
                or getattr(self.w, "_locked", False) or getattr(self.s, "_closed", False)
                or getattr(self.w, "_closed", False) or getattr(self.s.api, "_closed", False)):
            return None
        data = self.s.data
        if data.get("device") not in ("windows", "mac") or not data.get("desktopScope"):
            return None
        return (self.s.api, getattr(self.s, "_binding", None), self.s.connection_epoch,
                data["desktopScope"], data["device"], data.get("initialProject"))

    def _ready(self):
        return bool(self._snapshot and self._scope and self._scope == self._session())

    def _sync(self):
        if self._closed:
            return
        scope = self._session()
        if scope == self._scope:
            self.apply.setEnabled(self._draft() is not None)
            return
        self._scope, self._pending, self._snapshot = scope, None, None
        self._notice = ""
        self._change.stop()
        for _, _, combo, _, _ in self._fields:
            with QSignalBlocker(combo):
                combo.setCurrentIndex(0)
        self._render()
        if scope and self.isVisible():
            self._reload()

    def _draft(self):
        composer = getattr(self.w, "compose", None)
        if (not self._ready() or composer is None or not composer.target.isEnabled()
                or getattr(self.s, "loading", False) or getattr(self.s, "switching_editor", False)):
            return None
        target = self.target.currentData()
        if target not in _TARGETS:
            return None
        if target != "auto":
            row = next(item for item in self._snapshot["devices"] if item["role"] == target)
            if row["route"] not in ("local", "direct", "relay", "connected", "offline"):
                return None
        return self._scope, target, composer._press_target(composer.target)

    def _apply(self):
        draft = self._draft()
        if draft:
            # Same local preference and refresh as the composer's native device menu.
            self.w.compose._options["target"] = draft[1]
            self.w.compose._buttons()
            self._notice = "已更新输入框的目标设备"
            self._render()

    def _request(self):
        profile = self.profile.currentData()
        return dict(action="placement", profile=profile, target=self.target.currentData(),
                    source=self.source.currentData() if profile != "health" else "",
                    environment=self.environment.currentData() if profile in _ENVIRONMENT else "")

    def _edited(self):
        self._notice = ""
        self._snapshot = None
        self._change.start()
        self._render()

    def _reload(self):
        if self._closed or not self.isVisible():
            return
        if self._scope != self._session():
            self._sync()
            return
        if not self._scope or self._pending:
            return
        request = self._request()
        ticket = self._pending = object()
        self._notice = ""
        self._render()

        def received(value=None):
            if not isValid(self) or self._closed or self._pending is not ticket:
                return
            self._pending = None
            if self._scope != self._session():
                self._sync()
                return
            if request != self._request():
                self._reload()
                return
            self._snapshot = value if view.valid(value) else None
            if not self._snapshot:
                self._notice = _FAILED
            self._render()

        self.s.api.post("workflows", request, received, lambda error: received())

    def _render(self):
        data = self._snapshot if self._ready() else None
        self.environment.setEnabled(self.profile.currentData() in _ENVIRONMENT)
        self.source.setEnabled(self.profile.currentData() != "health")
        self.apply.setEnabled(self._draft() is not None)
        self.refresh.setEnabled(bool(self._scope and not self._pending))
        status = self._notice
        if not self._scope:
            status = _OFFLINE
        elif self._pending or self._change.isActive():
            status = "正在读取设备状态…"
        self.feedback.setText(tr(status) if status else stamp(data["now"]) if data else "")
        decision = data["decision"] if data else None
        role = decision["role"] if decision else ""
        automatic = self.target.currentData() == "auto"
        self.apply.setText(tr("使用自动调度") if automatic else tr("应用到输入框"))
        caption = "自动建议 · {}" if automatic else "目标设备 · {}"
        self.decision.setText(tr(caption, device(role)) if role else tr("未分配") if decision else "")
        self.reason.setText(view.outcome(decision) if decision else "")
        self.reason.setVisible(bool(decision))
        indexed = {item["role"]: item for item in data["devices"]} if data else {}
        for key, card in self.devices.items():
            card.update_row(indexed.get(key), role)
        recent = data["recent"] if data else []
        self.legend.setVisible(bool(data))
        self.history.setVisible(bool(data))
        self.explanation.setVisible(bool(data))
        self.explanation.setText(tr("记录显示选定的工作设备。对话引擎在服务器运行，实际工具活动请查看任务详情。")
                                 if recent else tr("暂无调度记录"))
        for index, record in enumerate(self.records):
            record.update_row(recent[index] if index < len(recent) else None)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._closed:
            self._timer.start()
            self._reload()

    def hideEvent(self, event):
        self._timer.stop()
        self._change.stop()
        self._pending = self._snapshot = None
        super().hideEvent(event)

    def shutdown(self):
        if not self._closed:
            self._closed = True
            self._scope = self._pending = self._snapshot = None
            self._timer.stop()
            self._change.stop()
            QObject.disconnect(self._connection)
            self._render()
