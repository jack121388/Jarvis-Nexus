"""Fixed, authenticated workflow actions and receipt-based recovery."""
from __future__ import annotations

import hashlib
import re

from ...resources import protocol
from ...resources.protocol import ResourceError
from ..values import require
from ._step_paths import child, native, overlap, parts, path


_CONFIG = "请检查工作流步骤的参数和执行设备"
_ACTIONS = ("health", "backup", "sync", "verify", "build", "test", "service", "notify")
_COPY = ("backup", "sync")


def validate(step):
    """Validate the operation-specific part of an already checked DAG node."""
    require(type(step) is dict and step.get("action") in _ACTIONS
            and type(step.get("params", {})) is dict, _CONFIG)
    action, role = step["action"], step.get("role")
    require(role in protocol.ROLES or (role == "auto" and action == "health"), _CONFIG)
    params = dict(step.get("params", {}))
    if action in _COPY:
        require(params.keys() == {"source", "target", "destination"}
                and params["target"] in protocol.ROLES, _CONFIG)
        target = params["target"]
        source = params["source"] = path(role, params["source"])
        dest = params["destination"] = path(target, params["destination"])
        parent = child(target, dest, "Jarvis-" + "0" * 32) if action == "backup" else dest
        output = child(target, parent, native(role, source).name)
        if target == role:
            require(parts(role, dest)[:len(parts(role, source))] != parts(role, source)
                    and (action == "backup" or not overlap(role, source, output)),
                    "源路径和目标路径不能重叠")
    elif action == "verify":
        require({"path"} <= params.keys() <= {"path", "sha256"}, _CONFIG)
        params["path"] = path(role, params["path"])
        if "sha256" in params:
            expected = params["sha256"]
            require(type(expected) is str and re.fullmatch("[0-9a-fA-F]{64}", expected),
                    "请输入 64 位十六进制的 SHA-256 校验值")
            params["sha256"] = expected.lower()
    elif action in ("build", "test"):
        require(params.keys() == {"recipe", "root"}
                and params["recipe"] in ("python-" + action, "cmake-" + action), _CONFIG)
        params["root"] = path(role, params["root"])
    elif action == "service":
        require(role == "server" and params.keys() == {"service", "operation"}
                and params["service"] == "jarvis-server"
                and params["operation"] in ("health", "restart"), _CONFIG)
    else:
        require(not params and (action == "health" or role == "server"), _CONFIG)
    return dict(step, params=params)


def roles(step):
    return {step["params"]["target"]} if step["action"] in _COPY else set()


class _Scope:
    """A live step lease. All resource calls use the original enrolled devices."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.hub = ctx.store.resources
        self.step = validate(ctx.step)
        self.role, self.params = self.step["role"], self.step["params"]
        self.state = dict(ctx.checkpoint)
        expected = {self.role, ctx.device, "server"} | roles(self.step)
        if not expected <= ctx.pins.keys() or not re.fullmatch("[0-9a-f]{32}", ctx.key):
            raise ResourceError("denied")
        self.pins = {role: ctx.pins[role] for role in expected}

    def active(self):
        return (all(self.hub.binding(role) == owner and self.hub.status(role) != "denied"
                    for role, owner in self.pins.items())
                and self.ctx.active() is True)

    def check(self):
        # protocol.guarded calls self.active and latches any revocation.
        if not protocol.authorized():
            raise ResourceError("denied")

    def save(self, state):
        self.check()
        self.ctx.save(dict(state))
        self.state = dict(state)
        self.check()

    def call(self, role, action, params, data=b""):
        self.check()
        if role not in self.pins:
            raise ResourceError("denied")
        result = self.hub.call(role, action, params, data)
        self.check()
        if (type(result) is not tuple or len(result) != 2 or type(result[0]) is not dict
                or type(result[1]) is not bytes or (action != "files.read" and result[1])):
            raise ResourceError("uncertain")
        return result


def _health(scope):
    value, _ = scope.call(scope.role, "stats.snapshot", {"processes": False, "history": 0})
    report = {}
    cpu = value.get("cpu_pct")
    if type(cpu) in (float, int) and 0 <= cpu <= 100:
        report["cpu"] = round(cpu)
    for key, prefix in (("memory", "mem"), ("disk", "disk")):
        total, used = value.get(prefix + "_total"), value.get(prefix + "_used")
        if type(total) is int and type(used) is int and 0 <= used <= total < 2**64 and total:
            report[key] = round(used * 100 / total)
    if not report:
        return dict(status="failed", code="health_unavailable")
    return dict(status="completed", code="health_ok", report=report)


def _recipe_receipt(value):
    if (value.keys() != {"status", "code", "count"} or type(value["code"]) is not str
            or type(value["count"]) is not int or not 0 <= value["count"] <= 1000000):
        raise ResourceError("uncertain")
    status, code = value["status"], value["code"]
    if status == "completed" and code == "verified" and value["count"]:
        return dict(status="completed", code="recipe_ok", report={"checks": value["count"]})
    if value["count"]:
        raise ResourceError("uncertain")
    if status == "running" and code == "":
        return dict(status="running", code="recipe_running", delay=3)
    if status == "failed" and code == "recipe_failed":
        return dict(status="failed", code="recipe_failed")
    if status != "missing" or code:
        raise ResourceError("uncertain")
    return None


def _recipe(scope, verifying):
    ctx, state = scope.ctx, scope.state
    seq, sent = state.get("sequence", 0), state.get("sent", False)
    if (type(seq) is not int or not 0 <= seq <= 2**31 - 1 or type(sent) is not bool
            or (state and state.keys() != {"sequence", "sent"})):
        raise ResourceError("uncertain")
    key = hashlib.sha256(f"{ctx.key}:{seq}".encode()).hexdigest()[:32] if seq else ctx.key
    params = dict(scope.params, key=key)
    status, _ = scope.call(scope.role, "recipes.status", params)
    result = _recipe_receipt(status)
    if result is not None:
        # Only a definite failure plus a fresh, explicit retry grants a new key.
        if verifying and ctx.retry and result["status"] == "failed":
            scope.save(dict(sequence=seq + 1, sent=False))
            return dict(status="ready")
        return result
    if sent:
        # Lost host storage can erase a receipt even after a successful run.
        raise ResourceError("uncertain")
    if verifying:
        return dict(status="ready")
    approved, _ = scope.call(scope.role, "recipes.check", scope.params)
    if approved.get("approved") is not True:
        return dict(status="failed", code="recipe_approval")
    scope.save(dict(sequence=seq, sent=True))
    try:
        value, _ = scope.call(scope.role, "recipes.run", params)
    except ResourceError as exc:
        if exc.code in ("offline", "busy", "denied", "unsupported", "changed", "limit"):
            # These are definite admission failures. A lost transport reply
            # instead reports uncertain and must be reconciled by status.
            scope.save(dict(sequence=seq, sent=False))
            if exc.code in ("denied", "changed"):
                return dict(status="failed", code="recipe_approval")
        if exc.code in ("uncertain", "timeout", "io"):
            return dict(status="running", code="recipe_running", delay=3)
        raise
    result = _recipe_receipt(value)
    if result is None:
        raise ResourceError("uncertain")
    return result


def _notification(scope, verifying):
    # A DAG node cannot assert that its sibling branches completed. The engine
    # emits the single sanitized, consent-filtered event at the terminal commit.
    service = getattr(scope.ctx.store, "notifications", None)
    if not callable(getattr(service, "workflow", None)):
        return dict(status="failed", code="notice_unavailable")
    if scope.state.get("terminal") is not True:
        if verifying:
            return dict(status="ready")
        scope.save({"terminal": True})
    return dict(status="completed", code="notice_pending")


def _run(scope, verifying):
    action, ctx = scope.step["action"], scope.ctx
    if action == "service":
        service = ctx.store.workflows.maintenance
        return service.verify(ctx) if verifying else service.execute(ctx)
    if action == "notify":
        return _notification(scope, verifying)
    if action in ("build", "test"):
        return _recipe(scope, verifying)
    if action in _COPY:
        from ._step_files import transfer
        return transfer(scope, verifying)
    if verifying:
        return dict(status="ready")
    if action == "health":
        return _health(scope)
    from ._step_files import verify_file
    return verify_file(scope)


def _outcome(ctx, verifying):
    try:
        scope = _Scope(ctx)
        with protocol.pinned(scope.pins), protocol.guarded(scope.active):
            scope.check()
            result = _run(scope, verifying)
            scope.check()
            return result
    except ResourceError as exc:
        if exc.code in ("offline", "busy"):
            code = "offline" if exc.code == "offline" else "waiting"
            return dict(status="waiting_device", code=code, delay=10)
        if exc.code == "limit":
            return dict(status="failed", code="limits")
        if exc.code in ("uncertain", "timeout", "cancelled"):
            return dict(status="waiting_user", code="uncertain")
        if ctx.step["action"] not in (*_COPY, "verify") and exc.code in ("changed", "io", "not_found"):
            return dict(status="failed", code="unavailable")
        code = {"not_found": "file_unavailable", "exists": "file_conflict",
                "changed": "file_changed", "io": "file_io"}.get(exc.code, exc.code)
        if code not in ("file_unavailable", "file_conflict", "file_changed", "file_io",
                        "file_limit", "file_unsupported", "checksum", "denied",
                        "unsupported", "invalid"):
            return dict(status="waiting_user", code="uncertain")
        return dict(status="failed", code=code)


def execute(ctx):
    return _outcome(ctx, False)


def verify(ctx):
    """Read prior receipts before the engine starts or repeats a mutation."""
    return _outcome(ctx, True)
