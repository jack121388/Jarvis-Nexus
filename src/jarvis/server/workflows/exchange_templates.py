"""Project saved definitions onto the portable grammar and bind local values."""
from copy import deepcopy
import re

from ...resources.exchange_format import NAME_ERROR, check_package, safe_binding, safe_name
from ...resources.protocol import ROLES
from ..values import require
from .store import INVALID
from .validation import validate


_TRIGGER_INPUTS = ("at", "time", "offset", "zone", "path", "task", "repo", "branch")
_STEP_INPUTS = ("source", "destination", "path", "sha256", "root")
_REQUIRED = "请填写必填参数"
_TIME = "请使用有效的时间和日期"


def _package(trigger, steps):
    return check_package(dict(format="jarvis.workflow", version=1, trigger=trigger, steps=steps))


def portable(definition):
    """Discard all free text, including custom step labels and graph IDs.

    The closed grammar also checks the retained fields. Unexpected future
    options can never silently pass through into an older export.
    """
    trigger = definition["trigger"].copy()
    if "large_archive" in trigger:
        # Exports and archived versions share this projection. Only discard
        # valid local consent, never accept malformed or unknown options.
        trigger = validate(definition)["trigger"]
        del trigger["large_archive"]
    for field in _TRIGGER_INPUTS:
        if field in trigger and not (field == "task" and trigger[field] == ""):
            trigger[field] = None
    nodes = definition["steps"]
    keys = {s["id"]: f"s{i}" for i, s in enumerate(nodes, 1)}
    steps = []
    for node in nodes:
        params = {k: None if k in _STEP_INPUTS else v for k, v in node["params"].items()}
        steps.append(dict(id=keys[node["id"]], action=node["action"], role=node["role"],
                          params=params, needs=[keys[k] for k in node["needs"]]))
    return _package(trigger, steps)


def _chain(trigger, *operations):
    result = []
    for i, (action, role, params) in enumerate(operations, 1):
        result.append(dict(id=f"s{i}", action=action, role=role, params=params,
                           needs=[f"s{i - 1}"] if i > 1 else []))
    return _package(trigger, result)


_MANUAL = dict(kind="manual")
_NOTICE = ("notify", "server", {})
_TEMPLATES = {
    "health": ("设备健康检查", _chain(_MANUAL, ("health", "auto", {}), _NOTICE)),
    "backup": ("备份", _chain(_MANUAL, ("backup", "server",
                                     dict(source=None, target="server", destination=None)))),
    "verify": ("校验文件", _chain(_MANUAL, ("verify", "server", dict(path=None, sha256=None)))),
    "github": ("GitHub 仓库更新", _chain(dict(kind="github", repo=None, branch=None), _NOTICE)),
    "metric": ("磁盘使用率", _chain(dict(kind="metric", role="server", metric="disk",
                                   op="gte", percent=90), ("health", "server", {}), _NOTICE)),
    "pipeline": ("Python 编译与测试", _chain(
        _MANUAL, ("build", "server", dict(recipe="python-build", root=None)),
        ("test", "server", dict(recipe="python-test", root=None)), _NOTICE)),
    "sync": ("单向同步", _chain(_MANUAL, ("sync", "server",
                                      dict(source=None, target="server", destination=None)))),
    "interval": ("固定间隔", _chain(dict(kind="interval", seconds=3600), ("health", "auto", {}), _NOTICE)),
    "file": ("文件或目录变化", _chain(dict(kind="file", role="server", mode="change", path=None), _NOTICE)),
}


def templates():
    return [dict(id=key, name=name, trigger=package["trigger"]["kind"], count=len(package["steps"]))
            for key, (name, package) in _TEMPLATES.items()]


def template(key):
    require(type(key) is str and key in _TEMPLATES, INVALID)
    return deepcopy(_TEMPLATES[key][1])


def bind(package, values):
    """Construct a new ordinary workflow. Inputs never become keys or expressions."""
    check_package(package)
    # Name, up to three trigger inputs and four fields for each copy step.
    require(type(values) is dict and len(values) <= 4 + 4 * len(package["steps"]), INVALID)
    require(safe_name(values.get("name", "")), NAME_ERROR)
    require(all(safe_binding(v) for v in values.values()), "请勿输入凭据或链接")
    variables, issues = [], []

    def read(field, step=0, role="", choices=()):
        scope = f"s{step}" if step else "trigger"
        key = "name" if field == "name" else f"{scope}.{field}"
        item = dict(key=key, field=field, step=step, role=role, default=role if choices else "",
                    required=not choices and field not in ("zone", "branch"))
        variables.append(item)
        raw = values.get(key, "")
        if choices:
            item["options"] = list(choices)
            require(not raw or raw in choices, INVALID)
            return raw or role
        if not raw.strip():
            if item["required"]:
                issues.append(_REQUIRED)
                return None
            return ""
        if field in ("offset", "at"):
            if not re.fullmatch(r"-?[0-9]{1,12}", raw):
                issues.append(_TIME)
                return None
            return int(raw)
        return raw

    name = read("name")
    plan = deepcopy(package)
    trigger, steps = plan["trigger"], plan["steps"]
    if "role" in trigger:
        choices = ("windows", "mac") if trigger["kind"] == "device" else ROLES
        trigger["role"] = read("role", role=trigger["role"], choices=choices)
    for field in _TRIGGER_INPUTS:
        if field in trigger and trigger[field] is None:
            trigger[field] = read(field, role=trigger.get("role", ""))
    for i, step in enumerate(steps, 1):
        step["name"] = f"#{i}"
        if step["action"] not in ("service", "notify"):
            choices = ("auto", *ROLES) if step["action"] == "health" else ROLES
            step["role"] = read("role", i, step["role"], choices)
        params = step["params"]
        if "target" in params:
            params["target"] = read("target", i, params["target"], ROLES)
        for field in _STEP_INPUTS:
            if field in params:
                role = params["target"] if field == "destination" else step["role"]
                params[field] = read(field, i, role)
    require(values.keys() <= {v["key"] for v in variables}, INVALID)
    definition = dict(name=name, trigger=trigger, steps=steps)
    if not issues:
        try:
            definition = validate(definition)
        except ValueError as exc:
            issues.append(str(exc))
    return definition, variables, list(dict.fromkeys(issues))
