"""Shared plain-text descriptions of the exact workflow being reviewed."""
from __future__ import annotations

from PySide6.QtCore import QDateTime

from ..i18n import tr
from ..resources.browser_data import display


TRIGGERS = {
    "manual": "手动运行", "once": "指定时间", "interval": "固定间隔", "daily": "每天",
    "weekly": "每周", "file": "文件或目录变化", "device": "设备状态变化",
    "task": "任务完成", "metric": "资源阈值", "github": "GitHub 仓库更新",
}
ACTIONS = {
    "health": "设备健康检查", "backup": "备份", "sync": "单向同步", "verify": "校验文件",
    "build": "构建项目", "test": "运行测试", "service": "Jarvis 服务",
    "notify": "工作流通知",
}
DEVICES = {"server": "服务器", "mac": "Mac", "windows": "Windows"}
ROLES = {"auto": "自动选择", **DEVICES}
STATES = {"online": "上线", "offline": "离线"}
METRICS = {
    "cpu": "CPU 使用率", "gpu": "GPU 使用率", "memory": "内存使用率",
    "disk": "磁盘使用率", "battery": "剩余电量",
}
OPS = {"gte": "大于或等于", "lte": "小于或等于", "gt": "大于", "lt": "小于"}
UNITS = {86400: "天", 3600: "小时", 60: "分钟", 1: "秒"}
WEEK = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
SERVICES = {"health": "检查服务", "restart": "重启服务"}
RECIPES = {
    "build": {"python-build": "Python 编译", "cmake-build": "CMake 构建（Release）"},
    "test": {"python-test": "Python 单元测试", "cmake-test": "CMake 构建并运行 CTest"},
}
FETCH_LABEL = "获取并核对触发本次运行的 GitHub 提交"
FETCH_NOTE = "下载该提交的副本，仅在源码与运行设备批准的版本完全一致时执行。不会修改本地项目。"
FETCH_TRIGGER = "仅 GitHub 仓库更新触发时可获取提交源码"
FETCH_UPGRADE = "当前服务器不支持核对 GitHub 提交，请更新服务器。"
FETCH_ONLY = "此工作流需要 GitHub 更新事件，不能手动运行。"
LARGE_LABEL = "允许此工作流下载大型 GitHub ZIP（单次上限从 40 MiB 提高到 256 MiB）"
LARGE_INFO = ("每次下载公开仓库中触发本次运行的提交所对应的完整 ZIP，二进制文件会在内存中跳过。审核源码时会再次下载。"
              "纳入构建或测试的源码仍限 32 MiB，授权要求不变。服务器最多同时下载 2 份大型 ZIP，每小时最多发起 8 次。")
LARGE_NOTE = ("已允许大仓库下载。每次最多下载 256 MiB，包含不会执行的资源文件。审核源码时会再次下载。"
              "纳入构建或测试的源码仍限 32 MiB，授权要求不变。")
LARGE_SETUP = "请先填写公开仓库，并在至少一个构建或测试步骤中勾选获取并核对 GitHub 提交。"
LARGE_HINT = "可在“触发条件”中调整此工作流的 GitHub ZIP 下载上限。"
LARGE_UPGRADE = "当前服务器不支持下载大型 GitHub 压缩包，请更新服务器。"
NOTES = {
    "manual": "保存后可以在工作流列表中手动运行。",
    "file": "首次记录基准。观察单个文件或目录本身的变化，不递归检查目录内容。",
    "device": "首次记录设备状态，后续切换到指定状态才触发。",
    "task": "不指定任务时，任意主任务完成都会触发。",
    "metric": "首次达到阈值时触发。数值恢复后，再次达到阈值可重新触发。",
    "github": "首次检查只记录公开分支的当前提交，后续更新才触发。每个构建或测试步骤可单独选择是否获取并核对源码。",
    "health": "读取设备资源用量。自动选择只会选取一台符合条件的设备。",
    "backup": "每次在目标目录中新建备份文件夹。保留原文件。",
    "sync": "将源文件或目录复制到目标目录。保留目标端独有的文件，不覆盖用户改动。",
    "verify": "计算文件的 SHA-256。填写预期值后，将同时核对结果。",
    "build": "使用临时工作区构建。需在目标设备批准当前项目内容。",
    "test": "使用临时工作区运行测试。需在目标设备批准当前项目内容。",
    "service": "仅支持由安装向导配置的 Jarvis 服务。重启会中断连接，需先在维护页单独授权。",
    "notify": "仅按通知偏好发送简短的工作流状态，不附带路径、文件内容或运行日志。",
}


def _label(options, key):
    return tr(options.get(key, "待设置") if isinstance(key, str) else "待设置")


def action_name(action):
    return _label(ACTIONS, action)


def trigger_name(kind):
    return _label(TRIGGERS, kind)


def role_name(role):
    return _label(ROLES, role)


def clean(value):
    if not isinstance(value, str) or not value:
        return tr("待设置")
    return display(value[:2048]).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def zone(offset):
    if type(offset) is not int or not -720 <= offset <= 840:
        return tr("待设置")
    h, m = divmod(abs(offset), 60)
    return f"UTC{'+' if offset >= 0 else '-'}{h:02d}:{m:02d}"


def interval(seconds):
    if type(seconds) is int and seconds > 0:
        for size in UNITS:
            if seconds % size == 0:
                return seconds // size, size
    return 0, 1


def trigger_summary(trigger):
    t = trigger if isinstance(trigger, dict) else {}
    kind = t.get("kind")
    title = trigger_name(kind)
    detail = []
    if kind == "once":
        at = t.get("at")
        if type(at) is int and 1 <= at <= 253402300799:
            when = QDateTime.fromSecsSinceEpoch(at)
            detail.append(when.toString("yyyy-MM-dd HH:mm:ss") + " " + zone(when.offsetFromUtc() // 60))
        else:
            detail.append(tr("待设置"))
    elif kind == "interval":
        number, unit = interval(t.get("seconds"))
        detail.append(f"{number} " + tr(UNITS[unit]))
    elif kind in ("daily", "weekly"):
        if kind == "weekly":
            days = t.get("days")
            detail.append(" · ".join(tr(day) for i, day in enumerate(WEEK)
                                     if isinstance(days, list) and i in days) or tr("待设置"))
        tz = clean(t["zone"]) if t.get("zone") else zone(t.get("offset"))
        detail.append(clean(t.get("time")) + " " + tz)
    elif kind == "device":
        detail.extend((role_name(t.get("role")), _label(STATES, t.get("state"))))
    elif kind == "metric":
        value = t.get("percent")
        number = f"{value}%" if type(value) is int else tr("待设置")
        detail.extend((role_name(t.get("role")), _label(METRICS, t.get("metric")),
                       _label(OPS, t.get("op", "gte")) + " " + number))
    elif kind == "file":
        detail.extend((role_name(t.get("role")), clean(t.get("path"))))
        if t.get("mode") == "settled":
            detail.append(tr("等待文件稳定"))
    elif kind == "task":
        detail.append(clean(t["task"]) if t.get("task") else tr("任意主任务"))
    elif kind == "github":
        detail.extend((clean(t.get("repo")), clean(t["branch"]) if t.get("branch") else tr("默认分支")))
        if t.get("large_archive") is True:
            detail.append(tr("GitHub ZIP 每次最多 256 MiB"))
    return " · ".join([title, *detail])


def step_summary(step, *, github=False):
    s = step if isinstance(step, dict) else {}
    action = s.get("action")
    p = s["params"] if isinstance(s.get("params"), dict) else {}
    lines = [action_name(action) + " · " + role_name(s.get("role"))]
    if action in ("backup", "sync"):
        lines.extend((tr("来源") + " · " + clean(p.get("source")),
                      tr("目标目录") + " · " + role_name(p.get("target")) + " · " + clean(p.get("destination"))))
    elif action == "verify":
        lines.append(clean(p.get("path")))
        lines.append("SHA-256 · " + clean(p["sha256"]) if p.get("sha256") else tr("仅计算校验值"))
    elif action in ("build", "test"):
        lines.append(_label(RECIPES[action], p.get("recipe")) + " · " + clean(p.get("root")))
        if p.get("fetch") == "github":
            lines.append(tr(FETCH_LABEL))
        elif github:
            lines.append(tr("仅使用运行设备上已批准的本地源码，不核对触发提交。"))
    elif action == "service":
        lines.append(clean(p.get("service")) + " · " + _label(SERVICES, p.get("operation")))
    return "\n".join(lines)
