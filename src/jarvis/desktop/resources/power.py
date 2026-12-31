"""Native device power controls. All probes and writes travel through the hub."""
from __future__ import annotations

import math
import re
import time

from PySide6.QtCore import QDateTime, QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import QCheckBox, QComboBox, QDateTimeEdit, QHBoxLayout, QPushButton, QVBoxLayout, QWidget
from shiboken6 import isValid

from ...resources import protocol
from ...resources.power import GRACE, MAX_DELAY
from ..design import confirm_action, icon, tool
from ..i18n import tr
from ..shell.setting_controls import Page as SettingsPage, caption, rule
from .labels import error_text, role_name


_OPERATIONS = {"sleep": "睡眠", "restart": "重启", "shutdown": "关机"}
_CONFIG = {
    "windows": "请检查固件和网卡的电源管理设置，并开启魔术包唤醒。",
    "mac": "请在系统设置中开启“唤醒以供网络访问”，并保持接通电源。",
    "server": "请检查固件和网卡驱动是否允许魔术包唤醒。",
}
_FLAGS = {
    "on": "已检测到网络唤醒设置",
    "off": "网络唤醒已关闭",
    "unsupported": "网卡不支持魔术包唤醒",
    "unknown": "无法确认网卡的唤醒设置",
}
_STATES = {
    "missing": "请在两台设备都在线时登记网卡。",
    "wrong_lan": "无法验证两台设备在同一局域网。请检查网段和默认网关。",
    "expired": "登记已过期，请在目标设备上线后重新登记。",
    "wake_off": "登记时未启用网络唤醒，请调整设置后重新登记。",
    "power_time": "请指定 10 秒后至 30 天内的本机时间。",
    "wake_expiry": "唤醒时间超出网卡登记有效期，请更新登记或提前唤醒。",
    "already_online": "设备已经在线，未发送唤醒包。",
    "rate_limited": "请至少间隔 15 秒再发送唤醒包。",
    "submitting": "正在请求系统执行…",
    "submitted": "请求已交给系统",
    "power_failed": "系统未接受电源请求",
    "missed": "错过执行时间，操作已取消",
    "cancelled": "电源计划已取消",
    "denied": "没有系统电源权限",
    "changed": "设备登记或权限已变化，操作已取消",
    "uncertain": "请求结果未知，请先核对设备状态。",
    "sent": "唤醒包已发出。请等待设备上线。",
}
_RECEIPTS = {
    "schedule": "已安排电源操作",
    "cancel": "电源计划已取消",
    "enroll": "唤醒网卡已登记",
    "forget": "已移除网卡登记",
    "wake": "唤醒包已发出。请等待设备上线。",
    "schedule_wake": "已安排定时唤醒",
    "cancel_wake": "已取消定时唤醒",
    "automatic": "自动唤醒设置已更新",
}


def _message(code):
    return tr(_STATES[code]) if code in _STATES else error_text(code)


def _stamp(value):
    return QDateTime.fromSecsSinceEpoch(value).toString("yyyy-MM-dd HH:mm:ss")


def _id(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value)


def _job(value, wake=False):
    return (type(value) is dict and value.get("operation") in (("wake",) if wake else tuple(_OPERATIONS))
            and type(value.get("when")) is int and 0 < value["when"] < 2**34
            and _id(value.get("id")) and value.get("source") in protocol.ROLES)


def _valid(action, result):
    """Only typed metadata and known state codes reach UI labels."""
    if type(result) is not dict:
        return False
    if action == "status":
        actions, card = result.get("actions"), result.get("adapter")
        pending, last = result.get("pending"), result.get("last")
        return (type(actions) is dict and all(actions.get(op) in ("available", "unsupported", "denied")
                                              for op in _OPERATIONS)
                and type(card) is dict and type(card.get("network")) is bool
                and card.get("medium") in ("wifi", "ethernet", "network", "")
                and card.get("wake") in (*_FLAGS, "")
                and (pending is None or _job(pending))
                and (last is None or (_job(last) and isinstance(last.get("state"), str))))
    if action in ("schedule", "schedule_wake"):
        return _job(result.get("pending"), action == "schedule_wake")
    if action in ("cancel", "cancel_wake"):
        return result.get("cancelled") is True
    if action == "automatic":
        return type(result.get("automatic")) is bool
    if action == "wake":
        return result.get("state") == "sent"
    if action == "relay" and result == {"state": "wrong_lan"}:
        return True
    if action == "forget" or (action == "relay" and result.get("state") == "missing"):
        return result == {"state": "missing"}
    pending, last = result.get("pending"), result.get("last")
    return (result.get("state") in ("expired", "ready", "wrong_lan", "wake_off")
            and type(result.get("automatic")) is bool
            and (pending is None or _job(pending, True))
            and (last is None or (_job(last, True) and isinstance(last.get("state"), str)))
            and _id(result.get("profile")) and type(result.get("at")) is int
            and 0 < result["at"] < 2**34 and result.get("wake") in tuple(_FLAGS))


def _request(call, pins, role, action, params):
    with protocol.pinned(pins):
        value, block = call(role, "power." + action, params)
    if block or not _valid(action, value):
        raise protocol.ResourceError("protocol" if action in ("status", "relay") else "uncertain")
    if action in ("schedule", "schedule_wake"):
        job = value["pending"]
        if (job["operation"] != params.get("operation", "wake")
                or (params["when"] and job["when"] != params["when"])):
            raise protocol.ResourceError("uncertain")
    if action == "automatic" and value["automatic"] != params["enabled"]:
        raise protocol.ResourceError("uncertain")
    return value


def _button(callback, primary=False):
    button = QPushButton()
    button.setAutoDefault(False)
    button.setProperty("primary", primary)
    button.setCursor(Qt.PointingHandCursor)
    button.setFocusPolicy(Qt.StrongFocus)
    button.clicked.connect(lambda: callback())
    return button


def _name(widget, text):
    widget.setAccessibleName(text)
    widget.setToolTip(text)


class _Choice(QComboBox):
    def wheelEvent(self, event):
        event.ignore()


class _Time(QDateTimeEdit):
    def __init__(self):
        super().__init__(QDateTime.currentDateTime().addSecs(3600))
        self.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.setCalendarPopup(True)
        self.setKeyboardTracking(False)
        self.setFocusPolicy(Qt.StrongFocus)

    def wheelEvent(self, event):
        event.ignore()


class _Relay(QWidget):
    def __init__(self, page, role):
        super().__init__()
        self.role = role
        bar = QHBoxLayout(self)
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(4)
        self.action = _button(lambda: page._via(role))
        self.options = tool("gear", "", None)
        self.options.setCheckable(True)
        self.options.clicked.connect(page._render)
        self.remove = tool("trash", "", lambda: page._via(role, forget=True))
        bar.addWidget(self.action)
        bar.addWidget(self.options)
        bar.addWidget(self.remove)

    def add_options(self, page, body):
        self.automatic = QCheckBox()
        self.automatic.setFocusPolicy(Qt.StrongFocus)
        self.automatic.setCursor(Qt.PointingHandCursor)
        self.automatic.clicked.connect(lambda checked: page._automatic(self.role, checked))
        self.auto_row = body.row("", self.automatic, divider=False)
        self.auto_row.note.show()
        self.when = _Time()
        self.date_row = body.row("", self.when, divider=False)
        self.schedule = _button(lambda: page._wake_time(self.role))
        self.schedule_row = body.row("", self.schedule, divider=False)


class Page(QWidget):
    def __init__(self, hub, parent=None):
        super().__init__(parent)
        self.hub = hub
        self.role = hub.role
        self._closed = self._writing = self._confirming = False
        self._version = 0
        self._source = None
        self._status, self._relays, self._errors = {}, {}, {}
        self._loading = set()
        self._next_check = 0.
        self._timer = QTimer(self, interval=1000)
        self._timer.timeout.connect(self._tick)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 6, 8, 6)
        heading = QHBoxLayout()
        self.title = caption()
        self.title.setProperty("heading", True)
        self.refresh = tool("refresh", "", self._reload)
        heading.addWidget(self.title, 1)
        heading.addWidget(self.refresh)
        layout.addLayout(heading)
        body = SettingsPage()
        layout.addWidget(body)
        body.content.setContentsMargins(1, 2, 10, 16)
        self.notice = caption(secondary=True)
        body.content.addWidget(self.notice)
        self.operation = _Choice()
        self.operation_row = body.row("", self.operation, divider=False)
        self.timing = _Choice()
        self.timing_row = body.row("", self.timing, divider=False)
        self.when = _Time()
        self.date_row = body.row("", self.when, divider=False)
        self.apply = _button(self._schedule, True)
        self.apply_row = body.row("", self.apply, divider=False)
        self.cancel = _button(self._cancel)
        self.pending_row = body.row("", self.cancel, divider=False)
        self.pending_row.note.show()
        line = rule()
        line.setObjectName("chatHeaderRule")
        body.content.addSpacing(10)
        body.content.addWidget(line)
        body.content.addSpacing(17)
        self.wake_title = caption()
        self.wake_title.setProperty("heading", True)
        body.content.addWidget(self.wake_title)
        body.content.addSpacing(8)
        self.adapter = caption(secondary=True)
        body.content.addWidget(self.adapter)
        self.rows = {}
        for role in protocol.ROLES:
            row = body.row("", _Relay(self, role), divider=False)
            row.control.add_options(self, body)
            row.note.show()
            self.rows[role] = row
        self.help = caption(secondary=True)
        body.content.addWidget(self.help)
        self.operation.currentIndexChanged.connect(self._render)
        self.timing.currentIndexChanged.connect(self._render)
        self.refresh_language()
        hub.changed.connect(self._sync)

    def refresh_language(self):
        if self._closed:
            return
        self.setAccessibleName(tr("电源管理"))
        _name(self.refresh, tr("刷新"))
        self.wake_title.setText(tr("局域网唤醒"))
        self.help.setText(tr("唤醒需要网卡持续供电和固件支持。部分设备只能从睡眠中唤醒。"))
        with QSignalBlocker(self.operation), QSignalBlocker(self.timing):
            operation, timing = self.operation.currentData(), self.timing.currentIndex()
            self.operation.clear()
            self.timing.clear()
            for key, name in _OPERATIONS.items():
                self.operation.addItem(icon({"sleep": "moon", "restart": "refresh", "shutdown": "stop"}[key], 16),
                                       tr(name), key)
            self.operation.setCurrentIndex(max(0, self.operation.findData(operation)))
            self.timing.addItems([tr("10 秒后"), tr("指定时间")])
            self.timing.setCurrentIndex(max(0, timing))
        for row, name in ((self.operation_row, "电源操作"), (self.timing_row, "执行时间"), (self.date_row, "本机时间")):
            row.title.setText(tr(name))
            _name(row.control, tr(name))
        self.cancel.setText(tr("取消计划"))
        self._render()

    def select(self, role):
        if self._closed:
            return
        target = role if role in protocol.ROLES else self.hub.role
        if target != self.role:
            self.role = target
            for row in self.rows.values():
                row.control.options.setChecked(False)
            self.operation.setCurrentIndex(0)
            self.timing.setCurrentIndex(0)
        self._sync()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync()

    def hideEvent(self, event):
        self._timer.stop()
        self._source = None
        self._version += 1
        super().hideEvent(event)

    def shutdown(self):
        self._closed = True
        self._timer.stop()
        self._version += 1
        self._status.clear()
        self._relays.clear()

    def _access(self, role):
        route = self.hub.route(role)
        if route in ("denied", "unsupported"):
            return route
        if not self.hub.roles().get(role):
            return "offline"
        return "" if "power" in self.hub.features(role) else "denied"

    def _devices(self):
        roles = self.hub.roles()
        return (self.role, tuple((key, self.hub.binding(key), self._access(key))
                                 for key in protocol.ROLES if key in roles))

    def _sync(self):
        if not self._closed and self.isVisible() and self._source != self._devices():
            self._reload()

    def _reload(self):
        if self._closed or not self.isVisible():
            return
        self._source = self._devices()
        self._version += 1
        version = self._version
        self._timer.stop()
        self._status, self._relays, self._errors = {}, {}, {}
        self._loading = set()
        identity = self.hub.binding(self.role)
        work = []
        for key, binding, error in self._source[1]:
            if error or not protocol.valid_binding(binding):
                self._errors[key] = error or "offline"
            elif not protocol.valid_binding(identity):
                self._errors[key] = "changed"
            else:
                self._loading.add(key)
                work.append((key, binding))
        self._render()
        call = self.hub.call
        for key, binding in work:
            pins = {self.role: identity, key: binding}
            action = "status" if key == self.role else "relay"
            params = {} if action == "status" else dict(target=self.role, identity=identity)
            self.hub.submit(self, lambda p=pins, k=key, a=action, d=params: _request(call, p, k, a, d),
                            lambda value, k=key: self._receive(version, k, value),
                            lambda error, k=key: self._receive(version, k, None, error))

    def _receive(self, version, role, value, error=""):
        if self._closed or version != self._version:
            return
        self._loading.discard(role)
        if error:
            self._errors[role] = error
        elif role == self.role:
            self._status = value
        else:
            self._relays[role] = value
        self._render()

    def _jobs(self):
        return [item["pending"] for item in (self._status, *self._relays.values()) if item.get("pending")]

    def _tick(self):
        jobs = self._jobs()
        submitting = (self._status.get("last") or {}).get("state") == "submitting"
        if self._closed or not (jobs or submitting):
            self._timer.stop()
        elif ((submitting or any(job["when"] < time.time() - 1 for job in jobs))
              and time.monotonic() >= self._next_check and not self._writing and not self._confirming):
            self._next_check = time.monotonic() + 4.
            self._reload()
        elif self._status.get("pending"):
            self._pending(self._status["pending"])

    def _pending(self, job):
        self.pending_row.title.setText(tr("{} · {}", tr(_OPERATIONS[job["operation"]]), _stamp(job["when"])))
        remaining = job["when"] - int(time.time())
        note = tr("由 {} 安排", role_name(job["source"]))
        if remaining <= 60:
            note += " · " + (tr("还剩 {} 秒", remaining) if remaining > 0 else tr("等待系统响应…"))
        self.pending_row.note.setText(note)

    def _render(self):
        if self._closed:
            return
        loading = self.role in self._loading
        role, status = self.role, self._status
        ready = bool(status)
        self.refresh.setEnabled(not self._loading and not self._writing)
        self.title.setText(tr("{} · 电源管理", role_name(role)))
        job, last = status.get("pending"), status.get("last")
        if loading:
            note = tr("正在检查电源权限和网卡设置…")
        elif not ready:
            note = error_text(self._errors.get(role, "offline"))
        elif last:
            note = " · ".join((tr(_OPERATIONS[last["operation"]]), _stamp(last["when"]), _message(last["state"])))
        else:
            note = tr("计划按本机时间显示。目标设备需保持 Jarvis 运行，退出后计划取消。")
        self.notice.setText(note)
        self.pending_row.setVisible(bool(job))
        if job:
            self._pending(job)
            self.cancel.setEnabled(not self._writing)
        submitting = bool(last and last["state"] == "submitting")
        if (self._jobs() or submitting) and self.isVisible():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
        hidden = not ready or bool(job) or submitting
        for row in (self.operation_row, self.timing_row, self.apply_row):
            row.setVisible(not hidden)
        self.date_row.setVisible(not hidden and self.timing.currentIndex() == 1)
        operation = self.operation.currentData()
        state = status.get("actions", {}).get(operation, "")
        available = state == "available"
        self.apply_row.title.setText(tr("请先保存工作。操作可能中断连接。") if available else _message(state))
        self.apply.setText(tr("安排{}…", self.operation.currentText()))
        self.apply.setEnabled(not hidden and available and not self._writing)
        self._render_wake(status.get("adapter"))

    def _render_wake(self, adapter):
        online = bool(self.hub.roles().get(self.role))
        access = self._access(self.role)
        blocked = access in ("denied", "unsupported")
        if blocked:
            hint = error_text(access)
        elif not online:
            hint = tr("目标设备离线。可通过已登记且同网段的在线设备发送唤醒包。")
        elif not adapter:
            hint = tr("目标设备在线时，可登记同一局域网内的唤醒中继。")
        elif not adapter["medium"]:
            hint = tr("没有可用的私有 IPv4 网卡。")
        else:
            name = tr({"wifi": "无线网络", "ethernet": "以太网", "network": "网络"}[adapter["medium"]])
            hint = name + " · " + tr(_FLAGS.get(adapter["wake"], _FLAGS["unknown"]))
            if not adapter["network"]:
                hint += "\n" + tr("无法验证默认网关。请连接带网关的局域网。")
            elif adapter["wake"] != "on":
                hint += "\n" + tr(_CONFIG[self.role])
        self.adapter.setText(hint)
        for role, row in self.rows.items():
            visible = role != self.role and role in self.hub.roles()
            row.setVisible(visible)
            controls = row.control
            relay = self._relays.get(role, {})
            enrolled = bool(relay.get("profile"))
            expanded = visible and enrolled and controls.options.isChecked()
            pending = relay.get("pending")
            controls.auto_row.setVisible(expanded and self.role != "server")
            controls.date_row.setVisible(expanded and not pending)
            controls.schedule_row.setVisible(expanded)
            if not visible:
                continue
            state = relay.get("state", "")
            row.title.setText(tr("通过 {}", role_name(role)))
            if role in self._loading:
                note = tr("正在检查中继…")
            elif not relay:
                note = error_text(self._errors.get(role, "offline"))
            elif state == "ready":
                note = tr("已登记 · {}", _stamp(relay["at"]))
                if relay["wake"] == "unknown":
                    note += "\n" + tr(_FLAGS["unknown"])
            else:
                note = _message(state)
            if pending:
                note += "\n" + tr("定时唤醒 · {}", _stamp(pending["when"]))
            elif relay.get("last"):
                note += "\n" + _message(relay["last"]["state"])
            if relay.get("automatic"):
                note += "\n" + tr("已开启任务自动唤醒")
            row.note.setText(note)
            button = controls.action
            label = tr("更新登记") if enrolled else tr("登记网卡")
            button.setText(label if online else tr("唤醒"))
            possible = (bool(adapter and adapter["network"] and relay and not pending
                             and (state != "wrong_lan" or enrolled))
                        if online else state == "ready")
            button.setEnabled(not self._writing and not blocked and possible)
            _name(button, tr("{} · {}", row.title.text(), button.text()))
            controls.remove.setVisible(enrolled)
            controls.remove.setEnabled(not self._writing)
            _name(controls.remove, tr("移除 {} 上的唤醒登记", role_name(role)))
            controls.options.setVisible(enrolled)
            _name(controls.options, tr("{} 的唤醒设置", role_name(role)))
            if expanded:
                self._options(controls, relay, blocked)

    def _options(self, controls, relay, blocked):
        ready = not blocked and relay["state"] == "ready"
        pending = relay.get("pending")
        automatic = relay["automatic"]
        controls.auto_row.title.setText(tr("任务自动唤醒"))
        controls.auto_row.note.setText(tr("仅当任务明确需要这台离线设备时，才允许服务器请求唤醒。"))
        controls.automatic.setChecked(automatic)
        controls.automatic.setEnabled(not self._writing and (ready or automatic))
        _name(controls.automatic, controls.auto_row.title.text())
        controls.date_row.title.setText(tr("定时唤醒（本机时间）"))
        _name(controls.when, controls.date_row.title.text())
        controls.schedule.setEnabled(not self._writing and (ready or bool(pending)))
        controls.schedule.setText(tr("取消计划") if pending else tr("安排唤醒…"))
        controls.schedule_row.title.setText(tr("由 {} 安排", role_name(pending["source"])) if pending else
                                            tr("中继设备需保持在线并运行 Jarvis。"))

    def _automatic(self, role, enabled):
        relay = self._relays.get(role)
        if not relay or not relay.get("profile") or self.role == "server":
            return
        # Let the receipt, not the click, change the displayed grant.
        self.rows[role].control.automatic.setChecked(relay["automatic"])
        params = dict(target=self.role, identity=self.hub.binding(self.role),
                      profile=relay["profile"], enabled=enabled)
        question = tr("允许服务器在任务需要时通过 {} 自动唤醒 {}？", role_name(role), role_name(self.role))
        label = tr("开启自动唤醒") if enabled else tr("关闭自动唤醒")
        detail = tr("任务开始时不再单独询问。可在此关闭，更新网卡登记也会撤销授权。")
        if not enabled:
            question = tr("关闭通过 {} 对 {} 的自动唤醒？", role_name(role), role_name(self.role))
        self._write(role, "automatic", params, question, label, detail if enabled else "")

    def _wake_time(self, role):
        relay = self._relays.get(role)
        if not relay or not relay.get("profile"):
            return
        params = dict(target=self.role, identity=self.hub.binding(self.role), profile=relay["profile"])
        if relay.get("pending"):
            params["id"] = relay["pending"]["id"]
            text = tr("取消通过 {} 对 {} 的定时唤醒？", role_name(role), role_name(self.role))
            self._write(role, "cancel_wake", params, text, tr("取消计划"))
            return
        when = self.rows[role].control.when.dateTime().toSecsSinceEpoch()
        if not GRACE <= when - math.ceil(time.time()) <= MAX_DELAY:
            self.hub.notify(_message("power_time"))
            return
        params["when"] = when
        text = tr("在 {}（本机时间）通过 {} 唤醒 {}？", _stamp(when), role_name(role), role_name(self.role))
        detail = tr("中继设备需保持在线并运行 Jarvis。") + "\n" + tr("只发送一个唤醒包。设备是否上线取决于电源、网络和固件设置。")
        self._write(role, "schedule_wake", params, text, tr("定时唤醒"), detail)

    def _schedule(self):
        if not self.apply.isEnabled():
            return
        when = self.when.dateTime().toSecsSinceEpoch() if self.timing.currentIndex() else 0
        if self.timing.currentIndex() and not GRACE <= when - math.ceil(time.time()) <= MAX_DELAY:
            self.hub.notify(_message("power_time"))
            return
        action = self.operation.currentData()
        operation = tr(_OPERATIONS[action])
        at = tr("{}（本机时间）", _stamp(when)) if when else tr("10 秒后")
        text = tr("在 {} 对 {} 执行“{}”？", at, role_name(self.role), operation)
        detail = tr("请先保存工作。执行前可以取消计划，目标设备退出 Jarvis 后计划自动取消。")
        if self.role == "server":
            detail += "\n" + tr("服务器断开后，所有设备的服务都会中断。")
        self._write(self.role, "schedule", dict(operation=action, when=when), text, operation, detail)

    def _cancel(self):
        job = self._status.get("pending")
        if job:
            text = tr("取消 {} 上的“{}”计划？", role_name(self.role), tr(_OPERATIONS[job["operation"]]))
            self._write(self.role, "cancel", {"id": job["id"]}, text, tr("取消计划"))

    def _via(self, relay, forget=False):
        state = self._relays.get(relay)
        if not state:
            return
        target = role_name(self.role)
        name = role_name(relay)
        params = dict(target=self.role, identity=self.hub.binding(self.role))
        if forget:
            action, label = "forget", tr("移除登记")
            text = tr("移除 {} 上用于唤醒 {} 的网卡登记？", name, target)
            detail = tr("移除登记也会取消定时唤醒和自动唤醒。")
        elif self.hub.roles().get(self.role):
            action, label = "enroll", tr("登记网卡")
            text = tr("允许 {} 唤醒 {}？", name, target)
            detail = tr("中继将保存网卡地址和网关指纹，登记有效期为 30 天。已配对且有权限的设备可请求唤醒。")
            if state.get("automatic"):
                detail += "\n" + tr("更新网卡登记会关闭自动唤醒。")
        else:
            if state["state"] != "ready":
                return
            action, label = "wake", tr("发送唤醒包")
            text = tr("通过 {} 唤醒 {}？", name, target)
            detail = tr("只发送一个唤醒包。设备是否上线取决于电源、网络和固件设置。")
        if action != "enroll":
            params["profile"] = state["profile"]
        self._write(relay, action, params, text, label, detail)

    def _write(self, role, action, params, text, label, detail=""):
        if self._writing or self._confirming or self._closed:
            return
        version, target = self._version, self.role
        pins = {key: self.hub.binding(key) for key in (target, role)}
        self._confirming = True
        try:
            confirmed = confirm_action(self, tr("电源管理"), text, label,
                                       cancel="保留计划" if action in ("cancel", "cancel_wake") else "取消", detail=detail)
        finally:
            self._confirming = False
        if not confirmed or not isValid(self) or self._closed:
            return
        if version != self._version or self._source != self._devices():
            self.hub.notify(error_text("changed"))
            return
        self._writing = True
        self._render()
        call = self.hub.call

        def done(result, error=""):
            if self._closed:
                return
            self._writing = False
            message = _message(error) if error in ("wrong_lan", "power_time", "wake_expiry", "already_online",
                                                   "rate_limited", "wake_off",
                                                   "expired", "uncertain") else error_text(error)
            self.hub.notify(tr("{} · {}", role_name(target), message if error else tr(_RECEIPTS[action])))
            if version != self._version or error or action in ("cancel", "cancel_wake"):
                self._reload()
                return
            if action == "schedule":
                self._status.update(pending=result["pending"], last=None)
            elif action == "schedule_wake":
                self._relays[role].update(pending=result["pending"], last=None)
            elif action == "automatic":
                self._relays[role].update(automatic=result["automatic"])
            elif action in ("enroll", "forget"):
                self._relays[role] = result
                self.rows[role].control.options.setChecked(action == "enroll")
            self._render()

        self.hub.submit(self, lambda: _request(call, pins, role, action, dict(params, confirmed=True)),
                        done, lambda code: done(None, code))
