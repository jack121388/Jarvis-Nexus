"""Safe native messages from fixed event codes, never from message bodies."""
from __future__ import annotations

import re
import time

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QApplication, QSystemTrayIcon
from shiboken6 import isValid

from ..design import icon
from ..i18n import tr


CHANNELS = {"desktop": "本机系统通知", "weixin": "微信", "dingtalk": "钉钉"}
FREQUENCY = {30: "最多每 30 秒一次", 300: "最多每 5 分钟一次", 1800: "最多每 30 分钟一次"}
EVENTS = {
    "accepted": "接收任务", "completed": "任务完成", "failed": "任务失败", "question": "等待回答",
    "decision": "需要确认", "progress": "长任务进度", "device": "设备上下线、任务等待设备、服务检查异常与恢复",
    "network": "连接中断与恢复", "disk": "磁盘空间不足与恢复", "memory": "内存不足与恢复",
    "workflow": "工作流完成、失败或等待复核",
}
_LABELS = {
    "question": "有问题等你回答", "decision": "有任务等你确认",
    "workflow_timeout": "工作流步骤已超时，请复核结果",
    "workflow_waiting": "工作流正在等待你复核",
    "failed": "任务失败", "workflow_failed": "工作流失败",
    "service_attention": "服务异常或无法核验，请查看“服务维护”",
    "service_clear": "服务检查已恢复正常",
    "disk_low": "磁盘空间不足", "memory_low": "可用内存不足",
    "waiting_device": "任务正在等待设备", "device_down": "设备已离线",
    "network_down": "设备数据连接中断", "completed": "任务已完成",
    "workflow_completed": "工作流已完成", "device_up": "设备已上线",
    "network_up": "设备数据连接已恢复", "disk_up": "磁盘空间已恢复",
    "memory_up": "可用内存已恢复", "stage": "长任务的计划进度已更新",
    "progress": "长任务仍在运行", "accepted": "已接收任务",
}
_ROLES = {"server": "服务器", "mac": "Mac", "windows": "Windows"}
_ID = re.compile(r"[a-f0-9]{32}")


def scope(s):
    if s.authorization_lost:
        return None
    key = (s.api, s.api.base, s.data.get("device"), s.data.get("initialProject"), s.data.get("desktopScope"))
    return key if all(key) and key[2] in ("windows", "mac") else None


def valid(value):
    if not isinstance(value, dict) or not _ID.fullmatch(str(value.get("version"))):
        return False
    for name in ("channels", "bound"):
        source = value.get(name)
        if not isinstance(source, dict) or any(type(source.get(k)) is not bool for k in CHANNELS):
            return False
    pref = value.get("options")
    if not isinstance(pref, dict):
        return False
    selected = pref.get("events")
    return (isinstance(selected, list) and len(selected) <= len(EVENTS)
            and all(isinstance(k, str) and k in EVENTS for k in selected)
            and type(pref.get("quiet")) is bool
            and type(pref.get("interval")) is int and pref["interval"] in FREQUENCY
            and all(type(pref.get(k)) is int and 0 <= pref[k] < 1440 for k in ("start", "end"))
            and type(pref.get("offset")) is int and -720 <= pref["offset"] <= 840 and pref["offset"] % 15 == 0)


def message(item):
    if not isinstance(item, dict):
        return ""
    role, kind, task, count = (item.get("role"), item.get("kind"), item.get("task"), item.get("count", 1))
    if (not isinstance(kind, str) or kind not in _LABELS or not isinstance(role, str)
            or role and role not in _ROLES or not isinstance(task, str) or task and not _ID.fullmatch(task)
            or type(count) is not int or not 1 <= count <= 10**6):
        return ""
    if kind == "decision" and not task and item.get("workflowNotice") in ("workflow_timeout", "workflow_waiting"):
        kind = item["workflowNotice"]
    text = tr(_LABELS[kind])
    if role:
        text = tr(_ROLES[role]) + " · " + text
    minutes = item.get("idleMinutes")
    if kind == "progress" and type(minutes) is int and 30 <= minutes <= 10**6:
        text += " · " + tr("更新于") + " " + tr("{}分钟前", minutes)
    if count > 1:
        text += " · " + tr("共 {} 条提醒", count)
    return text


def supported():
    return QSystemTrayIcon.isSystemTrayAvailable() and QSystemTrayIcon.supportsMessages()


class Controller(QObject):
    """A single polling client per Window. An alert never activates a window."""
    def __init__(self, window):
        super().__init__(window)
        self.w, self.s = window, window.s
        self._closed = False
        self._scope = self._pending = self._tray = None
        self._last = None
        self._clear()
        self._timer = QTimer(self)
        self._timer.setInterval(4000)
        self._timer.timeout.connect(self._sync)
        self._timer.start()
        self._connection = self.s.changed.connect(self._sync)
        self._sync()

    def _clear(self):
        self._pending = self._settings = self._disconnected = None
        self._refresh_policy = False
        self._announced = False
        self._target = ""
        self._next = 0
        if self._tray is not None:
            self._tray.hide()

    def shutdown(self):
        if not self._closed:
            self._closed = True
            self._timer.stop()
            QObject.disconnect(self._connection)
            self._clear()

    def saved(self, data):
        if not self._closed and scope(self.s) == self._scope and valid(data):
            # Reject a late fetch issued before this device saved its edit.
            self._pending = None
            self._apply(data)
            self._next = 0

    def _apply(self, data):
        self._refresh_policy = False
        if data["channels"]["desktop"]:
            self._settings = data["options"]
            if "network" not in self._settings["events"]:
                self._disconnected = None
                self._announced = False
        else:
            self._clear()

    def _ready(self):
        if not self._settings or not supported():
            return False
        pref = self._settings
        # Re-evaluate the current interval against the last actual tray message.
        # Muting and re-enabling the same desktop must not reset this clock.
        if self._last is not None and time.monotonic() < self._last + pref["interval"]:
            return False
        minute = (int(time.time() // 60) + pref["offset"]) % 1440
        a, b = pref["start"], pref["end"]
        return not pref["quiet"] or not (a <= minute < b if a < b else minute >= a or minute < b)

    def _sync(self):
        if self._closed:
            return
        s, now = self.s, time.monotonic()
        identity = scope(s)
        if self._scope != identity:
            self._clear()
            self._last = None
            self._scope = identity
        if not identity:
            return
        if not s.online:
            self._pending = None
            self._next = 0
            if not s.transient_disconnect or not s.api.token:
                return self._clear()
            if self._settings and "network" in self._settings["events"]:
                if self._disconnected is None:
                    self._disconnected = now
                elif now - self._disconnected >= 30 and not self._announced and self._ready():
                    self._show(tr("与 Jarvis 服务器的连接已中断"))
                    self._announced = True
            # Another desktop can lengthen the shared interval while we are
            # offline. The server cannot know when our local outage was shown.
            self._refresh_policy = self._last is not None
            return
        self._disconnected = None
        if self._pending or now < self._next or not s.api.token:
            return
        ticket = self._pending = object()
        epoch = s.connection_epoch
        # If the cached policy was cleared after a message, refresh it before
        # claiming another server batch that the local cooldown might suppress.
        refresh = self._refresh_policy or (self._settings is None and self._last is not None)
        native = not refresh and (supported() if self._settings is None else self._ready())

        def received(data):
            if not isValid(self) or self._closed or self._pending is not ticket:
                return
            self._pending = None
            if identity != scope(s) or not s.online or epoch != s.connection_epoch:
                return
            if not valid(data):
                self._next = time.monotonic() + 30
                return
            self._apply(data)
            self._next = time.monotonic() + (6 if self._settings else 60)
            if not self._ready():
                return
            if refresh:
                # Claim immediately once the current policy permits it, so
                # recovery and any pending task can share a single message.
                self._next = 0
                self._sync()
                return
            if not native:
                return
            alert = data.get("alert")
            text = message(alert)
            task = alert["task"] if text and alert.get("count", 1) == 1 else ""
            maintenance = bool(text and alert.get("kind") in ("service_attention", "service_clear")
                               and alert.get("count", 1) == 1 and not task)
            if self._announced:
                self._announced = False
                text = tr("与 Jarvis 服务器的连接已恢复") + (" · " + text if text else "")
            if text:
                self._show(text, "maintenance" if maintenance else task)

        s.api.post("notifications", {"action": "fetch", "native": native}, received, lambda _: received(None))

    def _show(self, text, task=""):
        if self._tray is None:
            glyph = QApplication.windowIcon()
            self._tray = QSystemTrayIcon(icon("mark", 24) if glyph.isNull() else glyph, self)
            self._tray.setToolTip("Jarvis")
            self._tray.messageClicked.connect(self._clicked)
            self._tray.activated.connect(self._activated)
        self._target = task
        self._last = time.monotonic()
        self._tray.show()
        self._tray.showMessage("Jarvis", text, QSystemTrayIcon.MessageIcon.NoIcon, 8000)

    def _activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._open("")

    def _clicked(self):
        self._open(self._target)

    def _open(self, task):
        if not self._closed and self._settings and self._scope == scope(self.s):
            if self.w.isMinimized():
                self.w.showNormal()
            if task == "maintenance":
                self.w.open_workflows(kind="maintenance")
            else:
                self.w.open_tasks(kind="center" if task else "notifications", task=task)
