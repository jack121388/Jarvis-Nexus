"""Only fixed diagnostic codes and bounded pending-workflow captions reach the view."""
from __future__ import annotations

import re

from PySide6.QtCore import QDateTime, QSize, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QPushButton, QSizePolicy, QStyle, QStyleOptionButton

from ..design import color
from ..i18n import tr
from ._editor_fields import label as field_label


WIZARD = "jarvis-server.service"
UNITS = (WIZARD, "jarvis.service", "jarvis-network.service", "jarvis-network-guard.service",
         "jarvis-network-guard.timer", "jarvis-turn.service")
ROLES = ("server", "mac", "windows")
STATES = {
    "connected": "数据连接正常", "offline": "设备离线", "disconnected": "设备在线，数据连接中断",
    "denied": "未授权共享", "unbound": "未登记", "unsupported": "不支持此检查",
    "verified": "运行中，已核验", "unverified": "运行中，未通过安装核验", "active": "已激活",
    "inactive": "未激活", "activating": "正在启动", "deactivating": "正在停止", "reloading": "正在重载",
    "failed": "服务故障", "masked": "已屏蔽", "timeout": "检查超时", "unavailable": "无法读取状态",
    "missing": "未安装", "approved": "已授权重启一次", "revoked": "已撤销重启授权",
    "requested": "已登记重启请求", "restarted": "已核验新服务实例",
}
FAULTS = ("failed", "masked", "timeout", "unavailable", "unverified", "unsupported",
          "disconnected", "offline", "denied")
ERRORS = (
    "设备授权已失效", "请等待设备连接并授权", "维护服务正忙，请稍后重试", "请先启用服务检查",
    "刚刚检查过，请稍后再试", "无法核验安装向导创建的服务", "服务处于冷却期，请稍后再试",
    "已有待用的重启授权", "维护设置或设备授权已变化，请刷新后重试", "维护操作未确认，请刷新后核对",
)
_ID = re.compile(r"[a-f0-9]{32}")
_STEP = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")


def _time(value):
    return type(value) in (int, float) and 0 < value < 2 ** 35


def _code(value):
    return type(value) is str and value in STATES


def valid(data):
    if (type(data) is not dict or not _time(data.get("now"))
            or type(data.get("version")) is not str or not _ID.fullmatch(data["version"])
            or any(type(data.get(key)) is not bool for key in ("enabled", "granted"))
            or type(data.get("failures")) is not int or not 0 <= data["failures"] <= 5
            or any(key not in data or data[key] is not None and not _time(data[key])
                   for key in ("checked", "due", "cooldown"))):
        return False
    if "background" in data:
        watch = data["background"]
        if (type(watch) is not dict or watch.keys() != {"mode", "reports", "challenge"}
                or watch["mode"] not in ("off", "owner", "other", "stopping")
                or watch["mode"] == "owner" and not data["enabled"]
                or type(watch["challenge"]) is not str
                or watch["challenge"] and (watch["mode"] != "off" or not _ID.fullmatch(watch["challenge"]))
                or type(watch["reports"]) is not bool):
            return False
    links, states = data.get("links"), data.get("states")
    if (type(links) is not dict or links.keys() != set(ROLES) or type(states) is not dict
            or states.keys() != (set(UNITS) if data["checked"] else set())
            or not all(_code(v) for v in (*links.values(), *states.values()))):
        return False
    items = data.get("recent")
    if type(items) is not list or len(items) > 32 or any(
            type(entry) is not dict or not _time(entry.get("at")) or not _code(entry.get("code"))
            or entry.get("target") not in ROLES + UNITS for entry in items):
        return False
    pending = data.get("pending")
    if type(pending) is not list or len(pending) > 16:
        return False
    for entry in pending:
        if (type(entry) is not dict or type(entry.get("name")) is not str or not 1 <= len(entry["name"]) <= 80
                or type(entry.get("step")) is not str or not _STEP.fullmatch(entry["step"])
                or any(type(entry.get(key)) is not str or not _ID.fullmatch(entry[key])
                       for key in ("key", "workflow", "run"))
                or "until" not in entry or entry["until"] is not None and not _time(entry["until"])):
            return False
    return True


def when(stamp):
    return QDateTime.fromSecsSinceEpoch(int(stamp)).toString("MM-dd  HH:mm:ss")


def label(heading=False, muted=False):
    return field_label(heading=heading, muted=muted, wrap_long=True)


class _Button(QPushButton):
    def minimumSizeHint(self):
        return QSize(60, super().minimumSizeHint().height())

    def paintEvent(self, event):
        if self.width() >= self.sizeHint().width():
            return super().paintEvent(event)
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        opt.text = self.fontMetrics().elidedText(opt.text, Qt.ElideRight, max(0, self.width() - 26))
        with QPainter(self) as painter:
            self.style().drawControl(QStyle.CE_PushButton, opt, painter, self)


def button(callback):
    value = _Button()
    value.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
    value.setCursor(Qt.PointingHandCursor)
    value.setAutoDefault(False)
    value.clicked.connect(lambda checked=False: callback())
    return value


def status(widget, code):
    if code in FAULTS:
        tone = "error" if code in ("failed", "timeout", "unavailable") else "permission"
    elif code in ("verified", "connected", "restarted", "active"):
        tone = "ok"
    else:
        tone = "muted"
    widget.setStyleSheet("color: " + color(tone) + ";")
    widget.setText(tr(STATES[code]) if code else tr("尚未检查"))
