"""Bound and check desktop workflow replies before exposing any controls."""
from copy import deepcopy
import math
import re
import unicodedata

from ._editor_rules import complete as definition, requires_fetch, requires_large, supports_fetch, supports_large
from ._editor_summary import FETCH_UPGRADE, LARGE_UPGRADE


ID = re.compile(r"[a-f0-9]{32}")
_STEP = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,31}")
_CODE = re.compile(r"[a-z0-9_]{1,80}")
_REVISION = re.compile(r"[a-f0-9]{40}(?:[a-f0-9]{24})?")
_ROLES = ("server", "windows", "mac", "auto")
_KINDS = ("manual", "once", "interval", "daily", "weekly", "file", "device", "task", "metric", "github")
_OPERATIONS = ("health", "verify", "backup", "sync", "build", "test", "service", "notify")
_STATES = ("queued", "running", "waiting_device", "waiting_user", "paused", "failed", "completed", "cancelled")
FLOW = {
    "run": ("运行一次", "play"), "enable": ("启用", "check"), "disable": ("停用", "pause"),
    "save": ("编辑", "edit"), "delete": ("删除工作流", "trash"),
}
RUN = {
    "pause": ("暂停运行", "pause"), "resume": ("继续运行", "play"), "review": ("复核结果", "shield"),
    "retry": ("重试失败步骤", "retry"), "cancel": ("取消运行", "stop"),
}


def _text(value, size=80):
    return (isinstance(value, str) and 0 < len(value) <= size and value.strip() and all(
        unicodedata.category(c) not in ("Cc", "Cs", "Zl", "Zp")
        and unicodedata.bidirectional(c) not in ("RLO", "LRO", "RLE", "LRE", "PDF", "FSI", "PDI", "RLI", "LRI")
        for c in value))


def _num(value, maximum=2**53):
    return type(value) is int and 0 <= value <= maximum


def _time(value):
    return type(value) in (int, float) and 0 <= value <= 253402300799 and math.isfinite(value)


def _match(pattern, value):
    return isinstance(value, str) and bool(pattern.fullmatch(value))


def github_revision(row):
    value = row.get("github_revision")
    return value if row["trigger"] == "github" and _match(_REVISION, value) else ""


def source_binding(row):
    """Bind a confirmation to the reviewed plan and the exact event, when present."""
    plan = row["definition"]
    if requires_fetch(plan):
        return deepcopy(plan), github_revision(row) if "workflow" in row else ""


def source_upgrade(plan, snapshot):
    """Return the capability warning for the exact definition displayed or retried."""
    if requires_large(plan) and not supports_large(snapshot):
        return LARGE_UPGRADE
    if requires_fetch(plan) and not supports_fetch(snapshot):
        return FETCH_UPGRADE
    return ""


def actions(row, fetch_supported, large_supported=False):
    """Restrict server actions further if this client cannot verify a required event."""
    keys = tuple(row["actions"])
    if not requires_fetch(row["definition"]):
        return keys
    if (not fetch_supported or requires_large(row["definition"]) and not large_supported
            or "workflow" in row and not github_revision(row)):
        return tuple(k for k in keys if k in ("disable", "delete", "pause", "cancel"))
    return tuple(k for k in keys if k != "run")


def _step(row):
    return (isinstance(row, dict) and _match(_STEP, row.get("id")) and _text(row.get("name"))
            and row.get("action") in _OPERATIONS and row.get("role") in _ROLES
            and isinstance(row.get("needs"), list) and len(row["needs"]) < 24
            and all(_match(_STEP, key) for key in row["needs"]))


def _common(row, allowed):
    if not (isinstance(row, dict) and _match(ID, row.get("id")) and _match(ID, row.get("version"))
            and _text(row.get("name")) and row.get("trigger") in _KINDS
            and (row.get("reason") == "" or _match(_CODE, row.get("reason")))
            and all(_time(row.get(key)) for key in ("created", "updated"))):
        return False
    actions = row.get("actions")
    return (isinstance(actions, list) and len(actions) <= len(allowed)
            and all(isinstance(key, str) and key in allowed for key in actions)
            and len(set(actions)) == len(actions))


def _outcome(row):
    return (row.get("status") in _STATES and (row.get("reason") == "" or _match(_CODE, row.get("reason")))
            and all(row.get(key) is None or _time(row[key]) for key in ("started", "ended")))


def _report(report):
    return (isinstance(report, dict) and len(report) <= 32 and all(
        _match(_CODE, key) and _num(v) for key, v in report.items()))


def run(row, wid, *, detail=False):
    if not (_common(row, RUN) and row.get("workflow") == wid and _outcome(row)
            and _num(row.get("total"), 24) and row["total"] and _num(row.get("done"), row["total"])):
        return False
    if not detail:
        return True
    plan, steps, logs = row.get("definition"), row.get("steps"), row.get("logs")
    if not (definition(plan) and isinstance(steps, list) and len(steps) == len(plan["steps"]) == row["total"]
            and all(_step(s) and _outcome(s) and _num(s.get("attempts"))
                    and _report(s.get("report", {})) for s in steps)):
        return False
    by_id = {s["id"]: s for s in steps}
    if plan["name"] != row["name"] or not all(
            s["id"] in by_id and all(s[k] == by_id[s["id"]][k] for k in ("action", "name", "needs"))
            and (s["role"] == "auto" or s["role"] == by_id[s["id"]]["role"]) for s in plan["steps"]):
        return False
    return (isinstance(logs, list) and len(logs) <= 128 and all(
        isinstance(log, dict) and _time(log.get("at")) and _match(_CODE, log.get("code"))
        and (log.get("step") == "" or _match(_STEP, log.get("step"))) for log in logs))


def workflow(row, *, detail=False):
    if not (_common(row, FLOW) and type(row.get("enabled")) is bool and row.get("owner") in ("mac", "windows")
            and _num(row.get("count"), 24) and row["count"]
            and (row.get("next") is None or _time(row["next"]))
            and (row.get("latest") is None or run(row["latest"], row["id"]))):
        return False
    if not detail:
        return True
    plan = row.get("definition")
    return (definition(plan) and row["count"] == len(plan["steps"]) and row["name"] == plan["name"]
            and row["trigger"] == plan["trigger"]["kind"])


def page(reply, limit, wid=""):
    if not isinstance(reply, dict) or not all(_num(reply.get(k)) for k in ("total", "offset")):
        return False
    items = reply.get("items")
    return (isinstance(items, list) and reply["offset"] % limit == 0 and reply["offset"] < max(1, reply["total"])
            and len(items) == min(limit, max(0, reply["total"] - reply["offset"]))
            and all(run(r, wid) if wid else workflow(r) for r in items)
            and len({r["id"] for r in items}) == len(items))
