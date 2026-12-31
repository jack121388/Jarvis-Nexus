"""Canonical workflow definitions and bounded, exact request types."""

from graphlib import CycleError, TopologicalSorter
import json
import re
import unicodedata

from ...resources import protocol
from ..values import require


_STEP_ID = re.compile("[a-zA-Z][a-zA-Z0-9_]{0,31}")
_INVALID = "工作流请求无效"
_STEP = "请检查步骤名称、操作和执行设备"
_DEPENDENCY = "步骤依赖必须指向其他已有步骤，且不能重复"
_LIMIT = "工作流内容过长或包含不支持的字符"
_ROLES = (*protocol.ROLES, "auto")


def document(value, maximum=65536):
    """Use a stable encoding for persisted records and request receipts."""
    require(type(value) is dict, _INVALID)
    try:
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
                         allow_nan=False)
        require(len(raw.encode()) <= maximum, _LIMIT)
        return raw
    except (TypeError, OverflowError, RecursionError, ValueError):
        raise ValueError(_LIMIT) from None


def identifier(value):
    require(type(value) is str and re.fullmatch("[0-9a-f]{32}", value), _INVALID)
    return value


def text(value, limit, *, multiline=False):
    require(type(value) is str and 1 <= len(value.strip()) <= limit and len(value) <= limit
            and all((multiline and c in "\r\n\t") or
                    unicodedata.category(c) not in ("Cc", "Cs", "Zl", "Zp")
                    and unicodedata.bidirectional(c) not in (
                        "RLO", "LRO", "RLE", "LRE", "PDF", "FSI", "PDI", "RLI", "LRI")
                    for c in value), _LIMIT)
    return value.strip()


def _step(value):
    from . import steps

    require(type(value) is dict and {"id", "name", "action", "role"} <= value.keys()
            <= {"id", "name", "action", "role", "params", "needs"}, _STEP)
    step = dict(params={}, needs=[])
    step.update(value)
    require(type(step["id"]) is str and _STEP_ID.fullmatch(step["id"]),
            "步骤编号须以字母开头，最多 32 位，仅支持字母、数字和下划线")
    step["name"] = text(step["name"], 80)
    require(type(step["action"]) is str and step["role"] in _ROLES
            and type(step["params"]) is dict, _STEP)
    needs = step["needs"]
    require(type(needs) is list and len(needs) < 24 and all(
        type(item) is str and item != step["id"] and _STEP_ID.fullmatch(item) for item in needs)
            and len(set(needs)) == len(needs), _DEPENDENCY)
    return steps.validate(step)


def validate(definition):
    from . import triggers

    document(definition)
    require(definition.keys() == {"name", "trigger", "steps"}, _INVALID)
    name = text(definition["name"], 80)
    source = definition["steps"]
    require(type(source) is list and 1 <= len(source) <= 24,
            "每个工作流需要 1 到 24 个步骤")
    steps = [_step(item) for item in source]
    graph = {step["id"]: step["needs"] for step in steps}
    require(len(graph) == len(steps), "步骤编号不能重复")
    require(sum(map(len, graph.values())) <= 96, "步骤之间最多可以设置 96 条依赖")
    require(all(set(needs) <= graph.keys() for needs in graph.values()), _DEPENDENCY)
    try:
        TopologicalSorter(graph).prepare()
    except CycleError:
        raise ValueError("步骤之间不能循环依赖") from None
    result = dict(name=name, trigger=triggers.validate(definition["trigger"]), steps=steps)
    if any(step["action"] in ("build", "test") and step["params"].get("fetch") == "github"
           for step in steps):
        require(result["trigger"]["kind"] == "github", "仅 GitHub 仓库更新触发时可获取提交源码")
    else:
        require("large_archive" not in result["trigger"], "允许下载大压缩包需要至少一个构建或测试步骤获取 GitHub 提交源码")
    document(result)
    return result


def roles(value):
    from . import steps, triggers

    result = {"server", *triggers.roles(value["trigger"])}
    for step in value["steps"]:
        if step["role"] != "auto":
            result.add(step["role"])
        result.update(steps.roles(step))
    require(result <= set(protocol.ROLES), _STEP)
    return result


def draft(req):
    from . import language

    require(req.keys() <= {"action", "text", "offset", "zone"}, _INVALID)
    description = text(req.get("text"), 512, multiline=True)
    offset, zone = req.get("offset", 0), req.get("zone", "")
    require(type(offset) is int and -720 <= offset <= 840 and type(zone) is str and
            (not zone or re.fullmatch(r"[a-zA-Z0-9_+/-]{1,128}", zone)
             and not zone.startswith("/") and "//" not in zone), _INVALID)
    value = language.draft(description, offset, zone)
    document(value, 81920)
    return value
