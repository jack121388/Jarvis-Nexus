"""Trust boundaries for the native workflow exchange."""
from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path
import stat

from PySide6.QtCore import QIODevice, QSaveFile

from ...resources.exchange_format import check_package, loads_package, safe_binding, safe_name
from ..i18n import tr
from ..workflows import _flow_model as model
from ..workflows._editor_rules import allowed_roles, complete, matches, requires_fetch
from ..workflows._editor_summary import DEVICES, NOTES, TRIGGERS, role_name, step_summary, trigger_summary
from ..workflows._flow_view import _block, join
from ..workspace.transfer import _destination, _safe, _stamp


def _file(filename):
    path = Path(filename)
    reserved = getattr(os.path, "isreserved", None)
    if (not path.is_absolute() or path.suffix.casefold() != ".json"
            or os.name == "nt" and (path.drive.startswith("\\") or ":" in str(path)[2:]
                                    or (reserved(path) if reserved else path.is_reserved()))):
        raise ValueError
    return path


def read_package(filename):
    path = _file(filename)
    stamp = _destination(path)
    if stamp is None or stamp[2] > 262144:
        raise ValueError
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or not _safe(info) or _stamp(info) != stamp:
            raise ValueError
        raw = file.read(262145)
        if len(raw) != info.st_size or _destination(path) != stamp:
            raise ValueError
    return loads_package(raw)


def encoded(package):
    # Only the portable object is shareable. Never serialize a preview or bindings.
    return json.dumps(check_package(package), ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def write_package(filename, package):
    path = _file(filename)
    data = encoded(package).encode("utf-8")
    stamp = _destination(path)
    output = QSaveFile(str(path))
    output.setDirectWriteFallback(False)
    if not output.open(QIODevice.WriteOnly):
        raise OSError
    if output.write(data) != len(data) or _destination(path) != stamp:
        output.cancelWriting()
        raise OSError
    if not output.commit():
        raise OSError


def identifier(value):
    return isinstance(value, str) and bool(model.ID.fullmatch(value))


def _summary(row):
    return (isinstance(row, dict) and isinstance(row.get("trigger"), str) and row["trigger"] in TRIGGERS
            and type(row.get("count")) is int and 1 <= row["count"] <= 24)


def _version(row):
    return identifier(row.get("version")) and model._time(row.get("updated"))


def catalog(reply):
    if not isinstance(reply, dict):
        return False
    for key in ("workflows", "templates"):
        items = reply.get(key)
        if not isinstance(items, list) or len(items) > 256:
            return False
        seen = set()
        for item in items:
            if not _summary(item) or not model._text(item.get("name")) or not safe_binding(item["name"]):
                return False
            if key == "workflows":
                if not identifier(item.get("id")) or not _version(item):
                    return False
            elif not model._text(item.get("id"), 64) or not safe_name(item["name"]):
                return False
            if item["id"] in seen:
                return False
            seen.add(item["id"])
    return True


def private_catalog(reply):
    """Older servers may return a path or account in a workflow title."""
    items = reply.get("workflows") if isinstance(reply, dict) else None
    if not isinstance(items, list) or len(items) > 256:
        return None
    rows = []
    for row in items:
        if not isinstance(row, dict) or not model._text(row.get("name")):
            return None
        rows.append(row if safe_name(row["name"]) else dict(row, name="•••"))
    return dict(reply, workflows=rows)


def history(reply):
    rows = reply.get("versions") if isinstance(reply, dict) else None
    return (isinstance(rows, list) and 1 <= len(rows) <= 32
            and all(_summary(r) and _version(r) and type(r.get("current")) is bool for r in rows)
            and len({r["version"] for r in rows}) == len(rows)
            and sum(r["current"] for r in rows) == 1)


def variables(package):
    """Derive the only acceptable field targets from a locally validated file."""
    fields = {"name": (0, "name", "")}
    trigger = package["trigger"]
    for i, step in enumerate([None, *package["steps"]]):
        prefix = step["id"] if i else "trigger"
        params = step["params"] if i else trigger
        if i and step["action"] not in ("notify", "service"):
            fields[prefix + ".role"] = (i, "role", step["role"])
        for field, value in params.items():
            if value is None or field in ("role", "target"):
                fields[prefix + "." + field] = (i, field, value)
    return fields


def _devices(package, bindings, device):
    required = {"server", device}
    if "role" in package["trigger"]:
        required.add(bindings.get("trigger.role") or package["trigger"]["role"])
    for step in package["steps"]:
        key = step["id"]
        required.add(bindings.get(key + ".role") or step["role"])
        if "target" in step["params"]:
            required.add(bindings.get(key + ".target") or step["params"]["target"])
    return required


def preview(reply, package, bindings, device):
    if not isinstance(reply, dict) or type(reply.get("ready")) is not bool:
        return False
    rows, deps, issues = (reply.get(k) for k in ("variables", "dependencies", "issues"))
    if not (isinstance(rows, list) and 1 <= len(rows) <= 128
            and isinstance(deps, list) and 1 <= len(deps) <= len(DEVICES)
            and isinstance(issues, list) and len(issues) <= 128
            and all(model._text(issue, 320) and safe_binding(issue) for issue in issues)
            and reply["ready"] == (not issues)):
        return False
    fields = variables(package)
    for variable in rows:
        if not (isinstance(variable, dict) and isinstance(variable.get("key"), str)
                and type(variable.get("required")) is bool and type(variable.get("step")) is int
                and variable.get("role") in ("", "server", "windows", "mac", "auto")):
            return False
        spec = fields.pop(variable["key"], None)
        if not spec or spec[:2] != (variable["step"], variable.get("field")):
            return False
        if variable["required"] != (spec[1] not in ("role", "target", "branch", "zone")):
            return False
        if spec[1] in ("role", "target"):
            options = variable.get("options")
            allowed = set(DEVICES)
            if spec[0] and spec[1] == "role":
                allowed = set(allowed_roles(package["steps"][spec[0] - 1]["action"]))
            elif not spec[0] and package["trigger"]["kind"] == "device":
                allowed.discard("server")
            if (variable.get("default") != spec[2] or not isinstance(options, list)
                    or not all(isinstance(k, str) for k in options)
                    or len(options) != len(allowed) or set(options) != allowed):
                return False
        elif variable.get("default") != "":
            return False
    if fields:
        return False
    if not all(isinstance(d, dict) and d.get("role") in ("server", "windows", "mac")
               and type(d.get("registered")) is bool and type(d.get("available")) is bool
               and (not d["available"] or d["registered"]) for d in deps):
        return False
    hosts = {d["role"]: d for d in deps}
    required = _devices(package, bindings, device)
    if (len(hosts) != len(deps) or not required - {"auto"} <= hosts.keys()
            or any("auto" not in required or not hosts[key]["registered"] for key in hosts.keys() - required)):
        return False
    if not reply["ready"]:
        return reply.get("token") == ""
    if not identifier(reply.get("token")) or not all(d["registered"] for d in deps) or not hosts[device]["available"]:
        return False
    checked = dict(name=bindings.get("name"), trigger=reply.get("trigger"), steps=reply.get("steps"))
    if not complete(checked) or len(checked["steps"]) != len(package["steps"]):
        return False
    # The confirmation must describe exactly the submitted bindings, including
    # targets, not simply another valid plan with the same number of steps.
    expected = dict(name=bindings["name"].strip(), trigger=deepcopy(package["trigger"]),
                    steps=deepcopy(package["steps"]))
    checked["name"] = expected["name"]
    for index, step in enumerate(expected["steps"], 1):
        step["name"] = f"#{index}"
    for variable in rows:
        key, index, field = variable["key"], variable["step"], variable["field"]
        if field == "name":
            continue
        obj = expected["trigger"]
        if index:
            step = expected["steps"][index - 1]
            obj = step if field == "role" else step["params"]
        value = bindings.get(key, variable.get("default", ""))
        if field in ("at", "offset"):
            value = int(value)
        obj[field] = value
    return complete(expected) and matches(expected, checked)


def overview(package, review, name, devices=None):
    """Only show bound details after checking the complete plan."""
    ready = bool(review and review["ready"])
    plan = review if ready else package
    if devices and not ready:
        plan = deepcopy(package)
        if "trigger.role" in devices:
            plan["trigger"]["role"] = devices["trigger.role"]
        for step in plan["steps"]:
            step["role"] = devices.get(step["id"] + ".role", step["role"])
            if "target" in step["params"]:
                step["params"]["target"] = devices[step["id"] + ".target"]
    trigger = plan["trigger"]
    blocks = []
    if ready:
        blocks.append(_block(name, heading=True))
    if requires_fetch(plan):
        blocks.append(_block(tr("分享文件和历史版本不保留大压缩包授权。导入后 GitHub ZIP 下载上限为 40 MiB，可在工作流编辑器中重新授权。"),
                             "permission"))
    if review:
        for problem in review["issues"]:
            if problem != "请填写必填参数":
                blocks.append(_block(tr(problem), "permission"))
        blocks.append(_block(tr("设备依赖"), heading=True))
        for entry in review["dependencies"]:
            state = "已连接" if entry["available"] else "暂时无法执行"
            if not entry["registered"]:
                state = "未登记此设备"
            tone = "ok" if entry["available"] and entry["registered"] else "permission"
            blocks.append(_block(join(role_name(entry["role"]), tr(state)), tone))
        if trigger["kind"] in ("file", "github") or any(
                step["action"] not in ("health", "notify") for step in plan["steps"]):
            blocks.append(_block(tr("检查依赖不会访问文件或外部服务。运行前请确认路径和权限。"), "muted"))
    else:
        blocks.append(_block(tr("参数已更改，请重新检查。"), "permission"))
    blocks.append(_block(join(tr("触发条件"), tr("{} 个步骤", len(plan["steps"]))), heading=True))
    if trigger["kind"] == "task" and trigger["task"] is None:
        trigger = dict(trigger, task=tr("待设置"))
    blocks.append(_block(trigger_summary(trigger)))
    if trigger["kind"] in NOTES:
        blocks.append(_block(tr(NOTES[trigger["kind"]]), "muted"))
    for step in plan["steps"]:
        if step["action"] == "verify" and step["params"].get("sha256", "") is None:
            step = dict(step, params=dict(step["params"], sha256=tr("待设置")))
        detail, *params = step_summary(step, github=trigger["kind"] == "github").split("\n")
        blocks.append(_block(join(step["id"], detail), heading=True))
        if params:
            blocks.append(_block("\n".join(params), "sideText"))
        if step["needs"]:
            blocks.append(_block(join(tr("前置步骤"), *step["needs"]), "muted"))
        risky = step["action"] in ("service", "backup", "sync", "build", "test")
        blocks.append(_block(tr(NOTES[step["action"]]), "permission" if risky else "muted"))
    return "".join(blocks)
