"""Native service diagnostics with explicit per-run restart approval."""
from __future__ import annotations

import secrets
import time

from PySide6.QtCore import QEvent, QObject, QTimer, Qt
from PySide6.QtWidgets import (
    QApplication, QBoxLayout, QDialog, QFrame, QGridLayout, QHBoxLayout,
    QScrollArea, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ..design import color, confirm_action, tool
from ..i18n import tr
from ..resources.labels import role_name
from ._editor_fields import check_line
from ._maintenance_view import ERRORS, FAULTS, ROLES, UNITS, WIZARD, button, label, status, valid, when


def _target(key):
    return role_name(key) if key in ROLES else key.replace("-", "-\u200b").replace(".", ".\u200b")


def _action(widget, text):
    widget.setText(text.replace("&", "&&"))
    widget.setAccessibleName(text)
    widget.setToolTip(text)


class Page(QWidget):
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.w, self.s = window, window.s
        self._owner = self._epoch = self._ticket = self._data = None
        self._closed = self._modal = self._stale = False
        self._loaded = 0.
        self._message = ""
        self._bindings, self._states, self._approvals = [], {}, {}
        self._history_key = None
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(8)
        bar = QHBoxLayout()
        self.summary = label(heading=True)
        bar.addWidget(self.summary, 1)
        self.refresh = tool("refresh", "", self._refresh)
        self._bindings.extend(((self.refresh.setToolTip, "刷新维护状态"),
                               (self.refresh.setAccessibleName, "刷新维护状态")))
        bar.addWidget(self.refresh)
        root.addLayout(bar)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.panel = QWidget()
        self.panel.setAutoFillBackground(False)
        self.body = QVBoxLayout(self.panel)
        self.body.setContentsMargins(3, 2, 10, 10)
        self.body.setSpacing(8)
        self.scroll.setWidget(self.panel)
        root.addWidget(self.scroll, 1)
        self.controls = QBoxLayout(QBoxLayout.LeftToRight)
        self.check = button(self._check)
        self.check.setProperty("primary", True)
        self.toggle = button(self._configure)
        self.controls.addWidget(self.check)
        self.controls.addWidget(self.toggle)
        self.body.addLayout(self.controls)
        self.times = label()
        self.body.addWidget(self.times)
        self._note("本机在线并授权共享时，每分钟检查一次服务器服务。遇到异常，检查间隔最长延至 15 分钟。")
        self._note("检查只读取状态。不会自动重启，也不会连接外部网站。")
        self.background = button(self._background)
        self.background_note = label(muted=True)
        self.alerts = button(self._alerts)
        self.monitor_actions = QBoxLayout(QBoxLayout.LeftToRight)
        self.monitor_actions.addWidget(self.background)
        self.monitor_actions.addWidget(self.alerts)
        self.body.addLayout(self.monitor_actions)
        self.body.addWidget(self.background_note)
        self._heading("重启授权")
        self._note("仅安装向导创建的 jarvis-server.service 可重启。授权只对指定步骤生效，10 分钟内限用一次。")
        self.cooldown = label(muted=True)
        self.body.addWidget(self.cooldown)
        self.empty = label(muted=True)
        self._bindings.append((self.empty.setText, "暂无等待授权的重启步骤"))
        self.body.addWidget(self.empty)
        self.waiting = QVBoxLayout()
        self.body.addLayout(self.waiting)
        self._heading("设备连接")
        self._grid(ROLES)
        self._heading("服务器服务")
        self._grid((WIZARD,))
        self._note("以下服务由外部管理，仅显示激活状态。未安装的可选服务不影响检查。")
        self._grid(UNITS[1:])
        self._heading("故障与状态变化")
        filter_line, self.filter = check_line("仅显示异常")
        self.filter.setCursor(Qt.PointingHandCursor)
        self.filter.toggled.connect(self._history)
        self.body.addWidget(filter_line)
        self.events = QVBoxLayout()
        self.events.setSpacing(6)
        self.body.addLayout(self.events)
        self.body.addStretch()
        self.feedback = label(muted=True)
        root.insertWidget(1, self.feedback)
        self.scroll.viewport().installEventFilter(self)
        self._timer = QTimer(self, interval=10000)
        self._timer.timeout.connect(self._tick)
        self._connection = self.s.changed.connect(self._sync)
        self.refresh_language()
        self.refresh_theme()
        self._sync()

    def _heading(self, source):
        rule = QFrame()
        rule.setObjectName("maintenanceRule")
        rule.setFixedHeight(1)
        self.body.addSpacing(3)
        self.body.addWidget(rule)
        heading = label(heading=True)
        self._bindings.append((heading.setText, source))
        self.body.addWidget(heading)

    def _note(self, source):
        note = label(muted=True)
        self._bindings.append((note.setText, source))
        self.body.addWidget(note)

    def _grid(self, keys):
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(7)
        grid.setColumnStretch(0, 3)
        grid.setColumnStretch(1, 2)
        for index, key in enumerate(keys):
            name, value = label(), label()
            self._states[key] = name, value
            grid.addWidget(name, index, 0)
            grid.addWidget(value, index, 1)
        self.body.addLayout(grid)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Resize and obj == self.scroll.viewport():
            self._arrange()
        return super().eventFilter(obj, event)

    def _arrange(self):
        need = self.check.sizeHint().width() + self.toggle.sizeHint().width() + 32
        narrow = self.scroll.viewport().width() < need
        self.controls.setDirection(QBoxLayout.TopToBottom if narrow else QBoxLayout.LeftToRight)
        width = self.background.sizeHint().width() + self.alerts.sizeHint().width() + 32
        self.monitor_actions.setDirection(QBoxLayout.TopToBottom if self.scroll.viewport().width() < width
                                          else QBoxLayout.LeftToRight)

    def _history(self):
        entries = (self._data or {}).get("recent", [])
        key = (entries, self.filter.isChecked())
        if self._history_key == key:
            return
        self._history_key = key
        while self.events.count():
            widget = self.events.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        for entry in entries:
            code = entry["code"]
            if self.filter.isChecked() and code not in FAULTS:
                continue
            wrapper = QWidget()
            box = QHBoxLayout(wrapper)
            box.setContentsMargins(0, 0, 0, 0)
            caption, value = label(), label()
            caption.setText(when(entry["at"]) + "   ·   " + _target(entry["target"]))
            status(value, code)
            box.addWidget(caption, 3)
            box.addWidget(value, 2)
            self.events.addWidget(wrapper)
        if not self.events.count():
            empty = label(muted=True)
            empty.setText(tr("暂无异常记录") if self.filter.isChecked() else tr("暂无状态变化记录"))
            self.events.addWidget(empty)

    def _pending(self, ready):
        data = self._data or {}
        entries = data.get("pending", [])
        keys = {item["key"] for item in entries}
        for key in list(self._approvals):
            if key not in keys:
                widget = self._approvals.pop(key)[0]
                self.waiting.removeWidget(widget)
                widget.hide()
                widget.deleteLater()
        granted = any(item["until"] for item in entries)
        self.empty.setVisible(not entries)
        self.cooldown.setVisible(bool(data.get("cooldown")))
        if data.get("cooldown"):
            self.cooldown.setText(tr("重启冷却至 {}", when(data["cooldown"])))
        for item in entries:
            key = item["key"]
            if key not in self._approvals:
                row = QWidget()
                box = QHBoxLayout(row)
                box.setContentsMargins(0, 3, 0, 3)
                caption = label()
                action = button(lambda k=key: self._approve(k))
                go = tool("right", "", lambda k=key: self._open(k))
                self._approvals[key] = row, caption, action, go
                box.addWidget(caption, 1)
                box.addWidget(action)
                box.addWidget(go)
                self.waiting.addWidget(row)
            _, caption, action, go = self._approvals[key]
            caption.setText(self._title(item) + (
                "\n" + tr("授权至 {}，请返回工作流复核", when(item["until"])) if item["until"] else ""))
            text = tr("撤销授权") if item["until"] else tr("授权一次")
            _action(action, text)
            action.setAccessibleName(text + " · " + self._title(item))
            action.setEnabled(ready and bool(item["until"] or (
                data["granted"] and not data["cooldown"] and not granted)))
            go.setToolTip(tr("查看工作流"))
            go.setAccessibleName(tr("查看工作流") + " · " + self._title(item))
            go.setEnabled(ready)

    @staticmethod
    def _title(item):
        return item["name"] + "   ·   " + tr("步骤 {}", item["step"]) + "   ·   " + item["run"][:8]

    def _find(self, key):
        return next((item for item in (self._data or {}).get("pending", []) if item["key"] == key), None)

    def _open(self, key):
        item = self._find(key)
        if item and self._ready():
            self.w.open_workflows(kind="dashboard", workflow=item["workflow"])

    def _scope(self):
        s = self.s
        if (self._closed or s is not self.w.s or s.authorization_lost or getattr(s, "_closed", False)
                or getattr(s.api, "_closed", False) or getattr(self.w, "_locked", False)
                or getattr(self.w, "_closed", False)):
            return None
        device, scope = s.data.get("device"), s.data.get("desktopScope")
        if device in ("mac", "windows") and scope:
            return s.api, s.api.base, device, scope, getattr(s, "_binding", None)
        return None

    def _online(self):
        return bool(self._owner and self._owner == self._scope() and self.s.online
                    and self._epoch == (self.s.connection_epoch, True))

    def _ready(self):
        return bool(self._online() and self._data and not self._ticket and not self._stale and not self._modal)

    def _background_state(self, ready):
        data = self._data or {}
        watch = data.get("background")
        self.background.setVisible(bool(watch))
        self.background_note.setVisible(bool(watch))
        show_alerts = bool(watch and watch["mode"] == "owner" and self.s.data.get("taskCenter") == 1)
        self.alerts.setVisible(show_alerts)
        self.alerts.setEnabled(show_alerts and ready)
        _action(self.alerts, tr("通知设置"))
        if not watch:
            self.background.setEnabled(False)
            self.background_note.clear()
            return
        active = watch["mode"] == "owner"
        other = watch["mode"] == "other"
        _action(self.background, tr("停止后台检查") if active else tr("本机离线后继续检查"))
        stopping = watch["mode"] == "stopping"
        self.background.setVisible(not other and not stopping)
        self.background.setEnabled(bool(ready and not other and not stopping and (
            active or data["enabled"] and data["granted"] and watch["challenge"])))
        if stopping:
            text = tr("后台检查已暂停，服务器正在保存关闭设置。")
        elif other:
            text = tr("另一台设备已开启后台检查。请在原设备上管理。")
        elif not data["enabled"]:
            text = tr("开启定期检查后，可单独允许服务器在本机离线时继续自检。")
        elif not active:
            text = tr("默认仅在本机在线且共享已授权时检查。")
        else:
            text = tr("本机离线后，服务器仍会自行检查服务状态。")
            text += " " + (tr("连续两次检测到异常或恢复正常后，按设备提醒设置通知。") if watch["reports"]
                           else tr("如需提醒，请在任务中心的通知设置中选择接收渠道，并勾选包含服务检查的提醒类型。"))
        self.background_note.setText(text)

    def _render(self):
        data = self._data or {}
        ready, online = self._ready(), self._online()
        enabled = data.get("enabled")
        background = data.get("background", {}).get("mode") == "owner"
        self.summary.setText(tr("定期检查已开启") if enabled else
                             tr("定期检查已关闭") if data else tr("服务与连接"))
        _action(self.toggle, tr("关闭定期检查") if enabled else tr("开启定期检查"))
        _action(self.check, tr("检查一次"))
        fresh = (data.get("checked") and data["now"] - data["checked"] + time.monotonic() - self._loaded < 10)
        self.check.setEnabled(bool(ready and data["granted"] and not fresh))
        if fresh:
            self.check.setToolTip(tr("刚刚检查过，请稍后再试"))
        elif data and not data["granted"]:
            self.check.setToolTip(tr("请等待设备连接并授权"))
        self.toggle.setEnabled(bool(ready and (enabled or data["granted"])))
        self._background_state(ready)
        self.refresh.setEnabled(online and not self._ticket and not self._modal)
        self._arrange()
        times = []
        if data.get("checked"):
            times.append(tr("上次检查 {}", when(data["checked"])))
        if data.get("due") and online and (data["granted"] or background):
            times.append(tr("预计下次检查 {}", when(data["due"])))
        if data.get("failures"):
            times.append(tr("连续 {} 次检查发现异常", data["failures"]))
        self.times.setText("   ·   ".join(times) or tr("尚未检查"))
        for key, (name, value) in self._states.items():
            name.setText(_target(key))
            source = "links" if key in ROLES else "states"
            status(value, data.get(source, {}).get(key))
        self._pending(ready)
        self._history()
        message = self._message
        if not online:
            message = "已离线，以下为上次读取的状态" if data else "连接服务器后可查看维护状态"
        elif self._ticket and self._ticket[1] != "status":
            message = "正在检查…" if self._ticket[1] == "check" else "正在保存…"
        elif self._ticket and not data:
            message = "正在载入…"
        elif not message and data and not data["granted"] and not background:
            message = "共享未授权，检查已暂停"
        stamp = "   ·   " + when(data["now"]) if not online and data else ""
        self.feedback.setText(tr(message) + stamp)
        self.feedback.setVisible(bool(message))

    def _sync(self):
        if self._closed:
            return
        owner, epoch = self._scope(), (self.s.connection_epoch, self.s.online)
        if self._owner == owner and self._epoch == epoch:
            return
        if not owner or self._owner != owner:
            self._data = None
        self._owner, self._epoch = owner, epoch
        self._ticket, self._message, self._stale = None, "", True
        if self._modal:
            for dialog in self.findChildren(QDialog):
                dialog.reject()
        self._render()
        if self._online() and self.isVisible():
            self._refresh()

    def _tick(self):
        if self.isVisible() and not self._modal and not self._ticket and not QApplication.mouseButtons():
            self._refresh()

    def _refresh(self):
        self._request({"action": "maintenance", "op": "status"})

    def _request(self, req):
        if self._ticket or not self._online() or self._modal:
            return
        op = req["op"]
        ticket = self._ticket = (object(), op)
        self._render()

        def received(data, error=None):
            if not isValid(self) or self._closed or ticket is not self._ticket:
                return
            self._ticket = None
            if not self._online():
                self._sync()
                return
            accepted = valid(data)
            if accepted and op == "background":
                desired = "owner" if req["enabled"] else "off"
                accepted = data.get("background", {}).get("mode") == desired
            if accepted:
                self._data, self._stale, self._loaded = data, False, time.monotonic()
                self._message = {"approve": "已授权一次，请返回工作流复核", "revoke": "已撤销重启授权",
                                 "background": "维护设置已保存",
                                 "configure": "维护设置已保存", "check": "已完成检查"}.get(op, "")
            else:
                self._stale = True
                known = next((key for key in ERRORS if error == tr(key)), "")
                self._message = known or ("无法读取维护状态，请刷新后重试" if op == "status"
                                          else "维护操作未确认，请刷新后核对")
            self._render()

        self.s.api.post("workflows", req, received, lambda error: received(None, error))

    def _change(self, op, action, prompt="", **fields):
        if not self._ready():
            return
        context = self._data, self._owner, self._epoch
        if prompt:
            self._modal = True
            accepted = confirm_action(self, action, prompt, action)
            if not isValid(self):
                return
            self._modal = False
            self._render()
            if not accepted or not self._ready() or context != (self._data, self._owner, self._epoch):
                return
        self._request(dict(action="maintenance", op=op, version=self._data["version"],
                           confirm=True, requestId=secrets.token_hex(16), **fields))

    def _check(self):
        if self.check.isEnabled():
            self._change("check", tr("检查一次"))

    def _configure(self):
        if not self.toggle.isEnabled() or not self._ready():
            return
        enabled = not self._data["enabled"]
        prompt = tr(
            "允许本机的工作流检查 Jarvis 服务，并在共享连接有效时定期读取下列服务状态？"
            if enabled else "关闭后将暂停本机的服务检查，并撤销尚未使用的重启授权。")
        if not enabled and self._data.get("background", {}).get("mode") == "owner":
            prompt += "\n\n" + tr("本机授权的后台检查也会关闭。")
        self._change("configure", self.toggle.accessibleName(), prompt, enabled=enabled)

    def _background(self):
        if not self.background.isEnabled() or not self._ready():
            return
        enabled = self._data["background"]["mode"] == "off"
        prompt = tr("本机退出或离线后，允许服务器继续读取下方服务的状态？不会访问其他设备或重启服务。"
                    if enabled else "停止后台检查和相关提醒？本机在线并授权共享时仍会定期检查。")
        if enabled:
            prompt += "\n\n" + tr("提醒沿用任务中心的设备通知设置。服务器收到停用、撤销共享或解绑请求后会停止后台检查。")
        extra = {"challenge": self._data["background"]["challenge"]} if enabled else {}
        self._change("background", self.background.accessibleName(), prompt, enabled=enabled, **extra)

    def _alerts(self):
        if self.alerts.isEnabled() and self._ready():
            self.w.open_tasks(kind="notifications")

    def _approve(self, key):
        item = self._find(key)
        if not item or not self._ready() or not self._approvals[key][2].isEnabled():
            return
        if item["until"]:
            self._change("revoke", tr("撤销授权"), run=item["run"], key=key)
        else:
            prompt = tr("允许以下步骤重启 jarvis-server.service 一次？复核执行时，所有设备会短暂断开连接。")
            self._change("approve", tr("授权一次"), prompt + "\n\n" + self._title(item),
                         run=item["run"], key=key)

    def refresh_language(self):
        for setter, text in self._bindings:
            setter(tr(text))
        self._history_key = None
        self._render()

    def refresh_theme(self):
        self.setStyleSheet("QFrame#maintenanceRule { background: " + color("line") + "; }")
        self._history_key = None
        self._render()

    def showEvent(self, event):
        super().showEvent(event)
        if self._closed:
            return
        self._sync()
        self._timer.start()
        if self._stale or time.monotonic() - self._loaded >= 3:
            self._refresh()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def shutdown(self):
        if not self._closed:
            self._closed = True
            self._timer.stop()
            QObject.disconnect(self._connection)
            self._data = self._ticket = self._owner = None
            for dialog in self.findChildren(QDialog):
                dialog.reject()
            self._render()
