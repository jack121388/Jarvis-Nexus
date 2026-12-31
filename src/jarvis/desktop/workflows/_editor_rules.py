"""Bound incoming drafts and give users field-specific feedback before validation."""
from __future__ import annotations

from copy import deepcopy
from pathlib import PurePosixPath, PureWindowsPath
import re
import unicodedata

from ..resources.browser_data import absolute
from ._editor_summary import ACTIONS, DEVICES, METRICS, OPS, RECIPES, ROLES, SERVICES, STATES


_TRIGGERS = {
    "manual": (), "once": ("at",), "interval": ("seconds",), "daily": ("time", "offset", "zone"),
    "weekly": ("time", "offset", "zone", "days"), "file": ("role", "path", "mode"),
    "device": ("role", "state"), "task": ("task",), "metric": ("role", "metric", "op", "percent"),
    "github": ("repo", "branch", "large_archive"),
}
_PARAMS = {
    "health": (), "backup": ("source", "destination", "target"), "sync": ("source", "destination", "target"),
    "build": ("root", "recipe", "fetch"), "test": ("root", "recipe", "fetch"), "verify": ("path", "sha256"),
    "service": ("service", "operation"), "notify": (),
}
_CHOICES = {
    "state": STATES, "role": DEVICES, "target": DEVICES, "metric": METRICS, "op": OPS,
    "mode": ("change", "settled"), "operation": SERVICES, "service": ("jarvis-server",),
}
_NUMBERS = {"at": (1, 253402300799), "seconds": (1, 31536000), "offset": (-720, 840), "percent": (1, 100)}


def supports_fetch(snapshot):
    version = snapshot.get("workflowGithubFetch")
    return type(version) is int and version == 1


def supports_large(snapshot):
    version = snapshot.get("workflowGithubLarge")
    return type(version) is int and version == 1 and supports_fetch(snapshot)


def requires_fetch(plan):
    return any(step["action"] in ("build", "test") and step["params"].get("fetch") == "github"
               for step in plan["steps"])


def requires_large(plan):
    return plan["trigger"].get("large_archive") is True


def _text(s, limit=80):
    return (isinstance(s, str) and len(s) <= limit
            and all(unicodedata.category(c) not in ("Cc", "Cs", "Zl", "Zp")
                    and unicodedata.bidirectional(c) not in (
                        "RLO", "LRO", "RLE", "LRE", "PDF", "FSI", "PDI", "RLI", "LRI") for c in s))


def _fields(params, keys):
    if not isinstance(params, dict) or not params.keys() <= set(keys):
        return False
    for key, value in params.items():
        if key == "large_archive":
            if value is not True:
                return False
        elif key == "days":
            if (not isinstance(value, list) or len(value) > 7
                    or not all(type(day) is int and 0 <= day <= 6 for day in value)
                    or len(set(value)) != len(value)):
                return False
        elif key in _NUMBERS:
            low, high = _NUMBERS[key]
            if type(value) is not int or not low <= value <= high:
                return False
        elif not _text(value, 2048) or (value and key in _CHOICES and value not in _CHOICES[key]):
            return False
    return True


def layers(rows):
    """Group steps by longest prerequisite chain for review, retaining display order."""
    seen = set()
    while len(seen) < len(rows):
        group = [r for r in rows if r["id"] not in seen and seen.issuperset(r["needs"])]
        if not group:
            raise ValueError("工作流步骤存在循环或缺少依赖")
        yield group
        seen.update(r["id"] for r in group)


def descendants(rows, key):
    blocked = {key}
    while True:
        new = {row["id"] for row in rows if blocked.intersection(row["needs"])}
        if new <= blocked:
            return blocked
        blocked.update(new)


def editable(plan):
    """Incomplete language drafts may carry explicit blanks but never unknown actions."""
    if (not isinstance(plan, dict) or set(plan) != {"name", "trigger", "steps"}
            or not _text(plan["name"])):
        return False
    t, rows = plan["trigger"], plan["steps"]
    if not isinstance(t, dict) or not isinstance(t.get("kind"), str) or t["kind"] not in _TRIGGERS:
        return False
    keys = _TRIGGERS[t["kind"]]
    if (not _fields(t, ("kind", *keys)) or set(keys) - {"zone", "op", "mode", "branch", "large_archive"} - t.keys()
            or not isinstance(rows, list) or not 1 <= len(rows) <= 24):
        return False
    for s in rows:
        if not isinstance(s, dict) or set(s) != {"id", "name", "role", "action", "params", "needs"}:
            return False
        action, p, role = s["action"], s["params"], s["role"]
        if (not _text(s["name"]) or not _text(s["id"], 32)
                or not re.fullmatch("[a-zA-Z][a-zA-Z0-9_]*", s["id"])
                or not _text(action) or action not in ACTIONS or not _fields(p, _PARAMS[action])
                or set(_PARAMS[action]) - {"sha256", "fetch"} - p.keys()
                or ("fetch" in p and (p["fetch"] != "github" or t["kind"] != "github"))
                or not _text(role) or (role and role not in allowed_roles(action))
                or (action in RECIPES and p.get("recipe") and p["recipe"] not in RECIPES[action])):
            return False
        needs = s["needs"]
        if (not isinstance(needs, list) or len(needs) >= len(rows)
                or not all(_text(i, 32) for i in needs) or len(set(needs)) != len(needs)):
            return False
    if requires_large(plan) and not requires_fetch(plan):
        return False
    if len({r["id"] for r in rows}) != len(rows) or sum(len(r["needs"]) for r in rows) > 96:
        return False
    try:
        list(layers(rows))
    except ValueError:
        return False
    return True


def allowed_roles(action):
    if action in ("notify", "service"):
        return {"server": DEVICES["server"]}
    return ROLES if action == "health" else DEVICES


def _path(path, role):
    return (absolute(path) and len(path) <= 2048 and path.isprintable()
            and ((role == "windows") == (path[0] != "/")))


def setup_error(name, t):
    if not name.strip() or not _text(name.strip()):
        return "name", "请填写 1 至 80 个字符的工作流名称。"
    kind = t["kind"]
    if kind in ("file", "device", "metric") and not t.get("role"):
        return "role", "请选择触发条件对应的设备。"
    if kind == "once" and not t.get("at"):
        return "at", "请设置运行时间。"
    if kind == "interval" and not 60 <= t.get("seconds", 0) <= 31536000:
        return "seconds", "运行间隔应为 60 秒至 365 天。"
    if kind in ("daily", "weekly"):
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t.get("time", ""), re.ASCII):
            return "time", "请按 24 小时制填写时间，例如 09:00。"
        if kind == "weekly" and not t.get("days"):
            return "days", "请选择每周执行的星期几"
    if kind == "file" and not _path(t.get("path", ""), t["role"]):
        return "path", "请填写所选设备上的绝对路径，最长 2048 个字符。"
    if kind == "task" and t.get("task") and not re.fullmatch("[0-9a-f]{32}", t["task"]):
        return "task", "请选择任务或填写 32 位任务编号。"
    if kind == "github" and not re.fullmatch(r"[a-zA-Z0-9-]{1,39}/[a-zA-Z0-9._-]{1,100}", t.get("repo", "")):
        return "repo", "请填写公开仓库的所有者和名称，例如 owner/repo。"
    if kind == "github" and len(t.get("branch", "")) > 128:
        return "branch", "分支名称不能超过 128 个字符。"


def step_error(s):
    p, a, role = s["params"], s["action"], s["role"]
    if not s["name"].strip() or not _text(s["name"].strip()):
        return "name", "请填写 1 至 80 个字符的步骤名称。"
    if role not in allowed_roles(a):
        return "role", "请选择运行设备。"
    for key in _PARAMS[a]:
        if key == "target" and p.get(key) not in DEVICES:
            return key, "请选择目标设备。"
        if key in ("source", "destination", "root", "path"):
            on = p.get("target") if key == "destination" else role
            if not _path(p.get(key, ""), on):
                return key, "请填写所选设备上的绝对路径，最长 2048 个字符。"
    if a == "verify" and p.get("sha256") and not re.fullmatch("[0-9a-fA-F]{64}", p["sha256"]):
        return "sha256", "SHA-256 应为 64 位十六进制字符。"
    if a in RECIPES and p.get("recipe") not in RECIPES[a]:
        return "recipe", "请选择与项目匹配的执行方案。"
    if a == "service" and p.get("operation") not in SERVICES:
        return "operation", "请选择服务操作。"


def complete(plan):
    """A saved or validated definition has all mandatory actions and choices."""
    if not editable(plan) or setup_error(plan["name"], plan["trigger"]):
        return False
    t = plan["trigger"]
    if t["kind"] == "device" and t.get("role") == "server":
        return False
    if len(t.get("zone", "")) > 80 or any(key in t and not t[key] for key in _CHOICES):
        return False
    for row in plan["steps"]:
        p = row["params"]
        if step_error(row) or ("sha256" in p and not p["sha256"]) or ("service" in p and not p["service"]):
            return False
    return True


def matches(requested, checked):
    """Only allow canonicalization. A different reviewed plan must never replace the user's choices."""
    def canonical(plan):
        data = deepcopy(plan)
        trigger = data["trigger"]
        if trigger["kind"] in ("daily", "weekly"):
            trigger.setdefault("zone", "")
        if "days" in trigger:
            trigger["days"].sort()
        if trigger["kind"] == "github":
            trigger.setdefault("branch", "")
        if trigger["kind"] == "metric":
            trigger.setdefault("op", "gte")
        if trigger["kind"] == "file":
            trigger.setdefault("mode", "change")
        params = [(s["params"], s["role"]) for s in data["steps"]]
        for p, role in [(trigger, trigger.get("role")), *params]:
            if "sha256" in p:
                p["sha256"] = p["sha256"].lower()
            for field in ("source", "destination", "root", "path"):
                if field in p:
                    device = p["target"] if field == "destination" else role
                    native = PureWindowsPath if device == "windows" else PurePosixPath
                    p[field] = str(native(p[field]))
        return data

    return complete(requested) and complete(checked) and canonical(requested) == canonical(checked)
