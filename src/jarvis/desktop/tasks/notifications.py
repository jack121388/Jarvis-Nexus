"""Notification preferences and recent events for the native task dialog."""
from __future__ import annotations

import time

from PySide6.QtCore import QDateTime, QEvent, QObject, QTime, Qt
from PySide6.QtWidgets import (
    QBoxLayout, QCheckBox, QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QSizePolicy, QTimeEdit, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ..design import color, confirm_action, tool
from ..i18n import tr
from ._notification_tray import CHANNELS, EVENTS, FREQUENCY, Controller, message, scope, supported, valid


_DELIVERY = {
    "queued": "已排队，等待有效的手机会话", "accepted": "平台已接收", "failed": "平台拒绝发送",
    "uncertain": "发送结果未确认，不会重发", "full": "渠道队列已满", "expired": "提醒已失效",
    "unbound": "未绑定",
}
_REJECTIONS = (
    "通知设置或渠道绑定已变化，请重新载入", "请等待设备连接并授权", "设备授权已失效",
    "请先完成手机渠道绑定", "请至少选择一类提醒", "免打扰的开始和结束时间不能相同",
)


def _caption(muted=False, heading=False):
    label = QLabel()
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setProperty("muted", muted)
    label.setProperty("heading", heading)
    label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    return label


class _Text(QLabel):
    """A wrapping, clickable label for the adjacent native check box."""
    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.buddy().click()
            return
        super().mouseReleaseEvent(event)


class Page(QWidget):
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.w, self.s = window, window.s
        self._closed = self._loading = self._stale = False
        self._snapshot = self._pending = self._scope = self._epoch = None
        self._loaded_at = 0
        self._status = ""
        self._captions = []
        self._labels = {}
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(10)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.panel = QWidget()
        self.panel.setAutoFillBackground(False)
        self.body = QVBoxLayout(self.panel)
        self.body.setContentsMargins(3, 2, 9, 10)
        self.body.setSpacing(9)
        self.scroll.setWidget(self.panel)
        root.addWidget(self.scroll, 1)

        self._heading("接收渠道")
        self._note("桌面开关只影响本机。手机渠道、频率、免打扰和提醒类型由所有设备共享。")
        self.channels, self.delivery, self.connectors = {}, {}, {}
        for key, source in CHANNELS.items():
            row, check = self._option(source)
            self.channels[key] = check
            self.delivery[key] = info = _caption(muted=True)
            info.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            row.layout().addWidget(info, 1)
            if key != "desktop":
                button = self.connectors[key] = QPushButton()
                button.setAutoDefault(False)
                button.setCursor(Qt.PointingHandCursor)
                button.clicked.connect(lambda checked=False, channel=key: self._connect(channel))
                self._captions.extend(((button.setText, "绑定"),
                                       (button.setAccessibleName, "绑定微信" if key == "weixin" else "绑定钉钉")))
                row.layout().addWidget(button)
            self.body.addWidget(row)
        self._note("通知只含事件类型、设备和数量。手机提醒需要绑定账号和有效会话，平台接收不代表已读。")

        self._heading("提醒频率")
        self.frequency = QComboBox()
        self.frequency.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.frequency.setMinimumContentsLength(9)
        self.frequency.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        for key in FREQUENCY:
            self.frequency.addItem("", key)
        self._captions.append((self.frequency.setAccessibleName, "提醒频率"))
        self.frequency.currentIndexChanged.connect(self._edited)
        self.body.addWidget(self.frequency)
        option, self.quiet = self._option("免打扰")
        self.body.addWidget(option)
        self._zone_row = QBoxLayout(QBoxLayout.LeftToRight)
        self._times = times = QHBoxLayout()
        times.setSpacing(8)
        self.start, self.end = QTimeEdit(), QTimeEdit()
        for edit, source in ((self.start, "开始时间"), (self.end, "结束时间")):
            if edit is self.end:
                join = QLabel()
                self._captions.append((join.setText, "至"))
                times.addWidget(join)
            edit.setDisplayFormat("HH:mm")
            edit.timeChanged.connect(self._edited)
            self._captions.append((edit.setAccessibleName, source))
            times.addWidget(edit)
        self.offset = QComboBox()
        self._captions.append((self.offset.setAccessibleName, "免打扰时区"))
        for minutes in range(-720, 841, 15):
            h, m = divmod(abs(minutes), 60)
            self.offset.addItem(f"UTC{'+' if minutes >= 0 else '-'}{h:02d}:{m:02d}", minutes)
        self.offset.currentIndexChanged.connect(self._edited)
        times.addStretch()
        self.offset.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self._zone_row.addLayout(times)
        self._zone_row.addWidget(self.offset)
        self.body.addLayout(self._zone_row)
        self._note("按所选 UTC 偏移量计时。免打扰结束后，过去 24 小时内仍有效的提醒会合并发送。")

        self._heading("提醒类型")
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(16)
        self.grid.setVerticalSpacing(9)
        self.events, self._rows = {}, []
        for key, source in EVENTS.items():
            row, check = self._option(source)
            self._rows.append(row)
            self.events[key] = check
        self._columns = 0
        self.body.addLayout(self.grid)
        self._arrange()
        self.scroll.viewport().installEventFilter(self)
        self._note("任务运行 15 分钟后可提醒计划变化，运行中每 30 分钟提醒一次。")
        self._note("连续两次采样显示磁盘剩余不足 5% 或可用内存不足 10% 时提醒。只检查已授权的在线设备。")
        self._heading("近期提醒")
        self.recent = QVBoxLayout()
        self.recent.setSpacing(7)
        self.body.addLayout(self.recent)
        self.body.addStretch()
        bottom = QHBoxLayout()
        self.feedback = _caption(muted=True)
        bottom.addWidget(self.feedback, 1)
        self.reload = tool("refresh", "", self._reload)
        self._captions.extend(((self.reload.setAccessibleName, "重新载入"), (self.reload.setToolTip, "重新载入")))
        bottom.addWidget(self.reload)
        self.save = QPushButton()
        self.save.setProperty("primary", True)
        self.save.setCursor(Qt.PointingHandCursor)
        self.save.setAutoDefault(False)
        self.save.clicked.connect(self._save)
        self._captions.append((self.save.setText, "保存"))
        bottom.addWidget(self.save)
        root.addLayout(bottom)
        self._connection = self.s.changed.connect(self._sync)
        self.refresh_theme()
        self.refresh_language()
        self._sync()

    def _heading(self, text):
        if self.body.count():
            line = QFrame()
            line.setObjectName("notificationSeparator")
            line.setFixedHeight(1)
            self.body.addSpacing(3)
            self.body.addWidget(line)
            self.body.addSpacing(3)
        label = _caption(heading=True)
        self._captions.append((label.setText, text))
        self.body.addWidget(label)

    def _note(self, text):
        label = _caption(muted=True)
        self._captions.append((label.setText, text))
        self.body.addWidget(label)

    def _option(self, source):
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        check = QCheckBox()
        check.setCursor(Qt.PointingHandCursor)
        check.toggled.connect(self._edited)
        label = _Text()
        label.setTextFormat(Qt.PlainText)
        label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        label.setCursor(Qt.PointingHandCursor)
        label.setBuddy(check)
        label.setWordWrap(True)
        self._labels[check] = label
        self._captions.extend(((label.setText, source), (check.setAccessibleName, source)))
        layout.addWidget(check)
        layout.addWidget(label, 2)
        return row, check

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Resize and obj == self.scroll.viewport():
            self._arrange()
        return super().eventFilter(obj, event)

    def _arrange(self):
        width = self.scroll.viewport().width()
        needed = self._times.minimumSize().width() + self.offset.minimumSizeHint().width() + 24
        self._zone_row.setDirection(QBoxLayout.TopToBottom if width < needed else QBoxLayout.LeftToRight)
        columns = 2 if width >= 415 else 1
        if self._columns != columns:
            self._columns = columns
            for i, widget in enumerate(self._rows):
                self.grid.removeWidget(widget)
                self.grid.addWidget(widget, i // columns, i % columns)
            self.grid.setColumnStretch(0, 1)
            self.grid.setColumnStretch(1, int(columns == 2))

    def refresh_language(self):
        for setter, source in self._captions:
            setter(tr(source))
        for index, label in enumerate(FREQUENCY.values()):
            self.frequency.setItemText(index, tr(label))
        self._arrange()
        self._history()
        self._render()

    def refresh_theme(self):
        self.setStyleSheet(
            "QFrame#notificationSeparator { background: " + color("line") + "; }"
            "QTimeEdit { border: 1px solid " + color("border") + "; border-radius: 7px; padding: 5px; }"
            "QTimeEdit:focus { border-color: " + color("focus") + "; }"
        )

    def _history(self):
        while self.recent.count():
            widget = self.recent.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        rows = (self._snapshot or {}).get("recent")
        if isinstance(rows, list):
            for item in rows[:16]:
                text = message(item)
                at = item.get("at") if text else None
                if type(at) not in (float, int) or not 0 < at < 2**35:
                    continue
                row = QWidget()
                line = QHBoxLayout(row)
                line.setContentsMargins(0, 0, 0, 0)
                when = QLabel(QDateTime.fromSecsSinceEpoch(int(at)).toString("MM-dd  HH:mm"))
                when.setProperty("muted", True)
                line.addWidget(when)
                caption = _caption()
                caption.setText(text)
                line.addWidget(caption, 1)
                task = item["task"]
                if task:
                    tip = tr("查看任务") + " · " + text
                    line.addWidget(tool("right", tip, lambda key=task: self.w.open_tasks(kind="center", task=key)))
                elif item["kind"] in ("service_attention", "service_clear") and self.s.data.get("workflows") == 1:
                    tip = tr("查看服务维护") + " · " + text
                    line.addWidget(tool("right", tip, lambda: self.w.open_workflows(kind="maintenance")))
                self.recent.addWidget(row)
        if self.recent.count() == 0:
            empty = _caption(muted=True)
            empty.setText(tr("暂无提醒"))
            self.recent.addWidget(empty)

    def _read(self):
        def minute(edit):
            return edit.time().msecsSinceStartOfDay() // 60000

        return dict(channels={k: v.isChecked() for k, v in self.channels.items()},
                    options=dict(events=[k for k, v in self.events.items() if v.isChecked()],
                                 interval=self.frequency.currentData(), quiet=self.quiet.isChecked(),
                                 start=minute(self.start), end=minute(self.end), offset=self.offset.currentData()))

    def _dirty(self):
        return self._snapshot is not None and any(
            self._snapshot[k] != value for k, value in self._read().items())

    def _edited(self):
        if not self._loading and not self._closed:
            self._status = ""
            self._render()

    def _render(self):
        loaded = self._snapshot is not None
        online = bool(self._scope and self.s.online and not self._closed)
        ready = online and not self._pending
        self.panel.setEnabled(loaded and not self._pending and not self._closed)
        self.reload.setEnabled(ready)
        self.save.setEnabled(ready and loaded and not self._stale and self._dirty())
        for edit in (self.start, self.end, self.offset):
            edit.setEnabled(self.quiet.isChecked())
        for key, check in self.channels.items():
            state = ""
            enabled = loaded and self._snapshot["bound"][key]
            if loaded:
                if key == "desktop":
                    if not supported():
                        state = "系统托盘通知不可用"
                        enabled = self._snapshot["channels"][key]
                elif not enabled:
                    state = "未绑定"
                else:
                    states = self._snapshot.get("delivery", {})
                    code = states.get(key) if isinstance(states, dict) else None
                    state = _DELIVERY.get(code, "已绑定") if isinstance(code, str) else "已绑定"
            check.setEnabled(enabled)
            self._labels[check].setEnabled(enabled)
            if key in self.connectors:
                self.connectors[key].setVisible(loaded and not enabled)
                self.connectors[key].setEnabled(ready)
            self.delivery[key].setText(tr(state))
        status = self._status
        if not online:
            status = "请等待设备授权和连接恢复"
        elif self._pending:
            status = "正在保存…" if self._pending[1] else "正在载入…"
        elif self._stale and not status:
            status = "连接或设置已变化，请重新载入"
        elif not status and self._dirty():
            status = "有未保存的更改"
        self.feedback.setText(tr(status))

    def _apply(self, data):
        self._loading = True
        self._snapshot = data
        self._loaded_at = time.monotonic()
        settings = data["options"]
        if data.get("configured") is False:
            offset = QDateTime.currentDateTime().offsetFromUtc() // 60
            if self.offset.findData(offset) >= 0:
                settings["offset"] = offset
        for key, check in self.channels.items():
            check.setChecked(data["channels"][key])
        for key, check in self.events.items():
            check.setChecked(key in settings["events"])
        self.frequency.setCurrentIndex(self.frequency.findData(settings["interval"]))
        self.quiet.setChecked(settings["quiet"])
        for edit, key in ((self.start, "start"), (self.end, "end")):
            edit.setTime(QTime(*divmod(settings[key], 60)))
        self.offset.setCurrentIndex(self.offset.findData(settings["offset"]))
        self._loading = self._stale = False
        self._history()

    def _sync(self):
        if self._closed:
            return
        identity = scope(self.s)
        epoch = (self.s.connection_epoch, self.s.online)
        if identity == self._scope and epoch == self._epoch:
            return
        if identity != self._scope:
            self._snapshot = None
            self._scope = identity
            self._history()
        self._epoch = epoch
        self._pending = None
        self._status = ""
        self._stale = True
        if self.s.online and identity and not self._dirty():
            self._request({"action": "settings"})
        else:
            self._render()

    def _reload(self):
        if self._dirty() and not confirm_action(self, tr("重新载入"), tr("放弃未保存的通知设置？"), tr("重新载入")):
            return
        if isValid(self) and not self._closed:
            self._request({"action": "settings"})

    def _connect(self, channel):
        if self._dirty() and not confirm_action(self, tr("绑定"), tr("放弃未保存的通知设置？"), tr("绑定")):
            return
        if not isValid(self) or self._closed or self._scope != scope(self.s) or not self.s.online:
            return
        from ..shell.actions import dispatch
        dispatch(self.w, "channel", channel, self.window())
        if isValid(self) and not self._closed:
            self._request({"action": "settings"})

    def showEvent(self, event):
        super().showEvent(event)
        if self._snapshot and time.monotonic() - self._loaded_at >= 5 and not self._dirty():
            self._request({"action": "settings"})

    def _save(self):
        if not self.save.isEnabled() or not self._snapshot:
            return
        data = self._read()
        prefs = data["options"]
        if prefs["quiet"] and prefs["start"] == prefs["end"]:
            self._status = "免打扰的开始和结束时间不能相同"
        elif not prefs["events"] and any(data["channels"].values()):
            self._status = "请至少选择一类提醒"
        else:
            return self._request(dict(action="save", version=self._snapshot["version"], **data))
        self._render()

    def _request(self, req):
        if self._pending or self._closed or not self._scope or self._scope != scope(self.s) or not self.s.online:
            return
        saving = req["action"] == "save"
        ticket = self._pending = (object(), saving)
        self._render()

        def received(data, error=None):
            if not isValid(self) or self._closed or self._pending is not ticket or self._scope != scope(self.s):
                return
            self._pending = None
            if valid(data):
                self._apply(data)
                self._status = "已保存" if saving else ""
                if saving and getattr(self.w, "notifications", None) is not None:
                    self.w.notifications.saved(data)
            else:
                self._stale = True
                safe = next((source for source in _REJECTIONS if error == tr(source)), "")
                self._status = safe or ("未能确认保存结果，请重新载入后核对" if saving else
                                        "无法读取通知设置，请检查连接和授权")
            self._render()

        self.s.api.post("notifications", req, received, lambda error: received(None, error))

    def shutdown(self):
        if not self._closed:
            self._closed = True
            self._pending = self._snapshot = None
            QObject.disconnect(self._connection)
