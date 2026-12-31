"""Closed vocabulary for proactive notifications. Never render provider text."""
from __future__ import annotations

from ..values import require

MOBILE = ("weixin", "dingtalk")
DESKTOP = ("windows", "mac")
ROLES = ("server", *DESKTOP)
EVENTS = ("accepted", "completed", "failed", "question", "decision", "progress",
          "device", "network", "disk", "memory", "workflow")
# In a burst, put the most actionable alert first.
LABELS = {
    "question": "有问题等你回答",
    "decision": "有任务等你确认",
    "workflow_timeout": "工作流步骤已超时，请复核结果",
    "workflow_waiting": "工作流正在等待你复核",
    "failed": "任务失败",
    "workflow_failed": "工作流失败",
    "service_attention": "服务异常或无法核验，请查看“服务维护”",
    "disk_low": "磁盘空间不足",
    "memory_low": "可用内存不足",
    "waiting_device": "任务正在等待设备",
    "device_down": "设备已离线",
    "network_down": "设备数据连接中断",
    "completed": "任务已完成",
    "workflow_completed": "工作流已完成",
    "service_clear": "服务检查已恢复正常",
    "device_up": "设备已上线",
    "network_up": "设备数据连接已恢复",
    "disk_up": "磁盘空间已恢复",
    "memory_up": "可用内存已恢复",
    "stage": "长任务的计划进度已更新",
    "progress": "长任务仍在运行",
    "accepted": "已接收任务",
}
RANK = {name: i for i, name in enumerate(LABELS)}
DEVICE_NAMES = {"server": "服务器", "windows": "Windows", "mac": "Mac"}
LINK_STATES = {"network_down": ("network",), "device_down": ("device",),
               "network_up": ("ok",), "device_up": ("ok", "network")}
SIGNAL_STATES = {**LINK_STATES, "disk_low": ("low",), "memory_low": ("low",),
                 "disk_up": ("ok",), "memory_up": ("ok",)}
PROGRESS_PERIODS = {"stage": 900, "progress": 1800}
DAY = 86400


def defaults():
    return dict(events=list(EVENTS), interval=30, quiet=True, start=1320, end=480, offset=480)


def options(value):
    require(isinstance(value, dict) and value.keys() == defaults().keys())
    kinds = value["events"]
    require(isinstance(kinds, list) and len(kinds) <= len(EVENTS)
            and all(isinstance(k, str) and k in EVENTS for k in kinds)
            and len(set(kinds)) == len(kinds))
    require(type(value["interval"]) is int and value["interval"] in (30, 300, 1800))
    require(type(value["quiet"]) is bool)
    require(all(type(value[k]) is int and 0 <= value[k] < 1440 for k in ("start", "end")))
    require(not value["quiet"] or value["start"] != value["end"], "免打扰的开始和结束时间不能相同")
    require(type(value["offset"]) is int and -720 <= value["offset"] <= 840 and not value["offset"] % 15)
    return dict(value, events=[k for k in EVENTS if k in kinds])


def quiet(settings, now):
    minute = (int(now // 60) + settings["offset"]) % 1440
    start, end = settings["start"], settings["end"]
    return settings["quiet"] and (start <= minute < end if start < end else minute >= start or minute < end)


def category(kind):
    return {"waiting_device": "device", "stage": "progress",
            "service_attention": "device", "service_clear": "device"}.get(kind, kind.split("_", 1)[0])


def task_alert(row):
    kind, status, code = row["kind"], row["status"], row["code"]
    if kind == "workflow" and status in ("completed", "failed"):
        return "workflow_" + status
    if (kind == "plan" and status == "running" and row["started"]
            and row["at"] - row["started"] >= PROGRESS_PERIODS["stage"]):
        return "stage"
    if kind != "status" or code == "steered":
        # A steer only confirms that input reached an existing turn.
        return ""
    if status == "waiting_user":
        return "question" if code == "question" else "decision"
    if status in ("completed", "failed", "waiting_device"):
        return status
    return "accepted" if code in ("accepted", "started") else ""


def relevant(row, route, direct=(), events=()):
    kind = row["kind"]
    if kind not in LABELS:
        return False
    if kind in LINK_STATES and row["role"] == route:
        # The disconnected computer observes its own server link locally.
        return False
    if not row["task"]:
        return True
    status = row["status"]
    # A cancellation can be durable while the worker is still shutting down.
    if not status or row["control"] or row["code"] == "steered":
        return False
    if route in MOBILE and kind in ("accepted", "completed", "failed", "question", "decision"):
        # The issuing phone gets a processing receipt. Later replies can also
        # belong to a taken-over desktop turn, or lose their original hook.
        if kind == "accepted" and row["device"] == route:
            return False
        claim = row["question"] if kind == "question" else ""
        if (row["task"], None) in direct or (row["task"], claim) in direct:
            return False
    if kind in ("question", "decision"):
        return status == "waiting_user" and (kind == "question") == (row["code"] == "question")
    if kind in PROGRESS_PERIODS:
        return status == "running"
    if kind in ("waiting_device", "completed", "failed"):
        return status == kind
    if kind == "accepted" and status not in ("queued", "running"):
        # A later subscribed outcome wins even before the worker consumes its
        # event. Keep acceptance-only subscriptions useful for fast tasks.
        if status == "waiting_user":
            return ("question" if row["code"] == "question" else "decision") not in events
        return status in ("waiting_device", "completed", "failed") and category(status) not in events
    return True


def _idle_minutes(row, now):
    """Time since an observed task update. Silence alone does not prove failure."""
    if row["kind"] == "progress" and now is not None:
        started, updated = row["started"], row["updated"]
        if (type(started) in (int, float) and type(updated) in (int, float)
                and 0 < started <= updated <= now - PROGRESS_PERIODS["progress"]):
            return int((now - updated) // 60)
    return 0


def report(row, now, **fields):
    item = dict(kind=row["kind"], role=row["role"], task=row["task"], **fields)
    minutes = _idle_minutes(row, now)
    if minutes:
        item["idleMinutes"] = minutes
    return item


def summary(rows, route, direct=(), events=(), *, now=None):
    """Collapse superseded states and repeated progress within one bounded batch."""
    current = {}
    for row in rows:
        if not relevant(row, route, direct, events):
            continue
        kind, task = row["kind"], row["task"]
        if task:
            key = ("task", task)
            # A fast acceptance must not obscure its outcome or a question.
            if kind == "accepted" and key in current:
                continue
        elif kind in LINK_STATES:
            # Both describe the same desktop link. Only the last qualified
            # transition can still be current after a quiet period.
            key = ("link", row["role"])
        elif category(kind) in ("device", "disk", "memory"):
            key = (category(kind), row["role"])
        elif (kind.startswith("workflow_") and "key" in row.keys()
              and isinstance(row["key"], str) and row["key"].startswith("workflow/")):
            key = ("workflow", row["key"].split("/", 2)[1])
        else:
            key = ("event", row["seq"])
        current[key] = row
    if not current:
        return None
    # Within routine running updates, show the longest silence first.
    first = min(current.values(), key=lambda r: (RANK[r["kind"]], -_idle_minutes(r, now), -r["seq"]))
    return report(first, now, count=len(current))


def mobile_text(batch):
    label = LABELS[batch["kind"]]
    if batch["role"] in DEVICE_NAMES:
        label = DEVICE_NAMES[batch["role"]] + " · " + label
    minutes = batch.get("idleMinutes")
    if batch["kind"] == "progress" and type(minutes) is int and 30 <= minutes <= 10**6:
        label += " · 已有 {} 分钟没有任务更新".format(minutes)
    if batch["count"] > 1:
        label += " · 共 {} 条提醒".format(batch["count"])
    return "Jarvis · " + label


def metric_state(snapshot, metric):
    prefix = "mem" if metric == "memory" else "disk"
    used, total = snapshot.get(prefix + "_used"), snapshot.get(prefix + "_total")
    if not (type(used) is int and type(total) is int and 0 < total < 2**64 and 0 <= used <= total):
        return None
    free = (total - used) / total
    low = 0.1 if metric == "memory" else 0.05
    if free < low:
        return "low"
    if free >= round(low + 0.05, 2):
        return "ok"
    return None  # Hysteresis band: no evidence of either transition.
