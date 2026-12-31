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
_READS = frozenset(("recipes.status", "recipes.status_pinned", "stats.snapshot",
                    "files.stat", "files.digest", "files.read", "files.list"))


class _ReadInterrupted(Exception):
    """A read lost its reply. The device has supplied no operation outcome."""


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
        require((params.keys() == {"recipe", "root"} or
                 params.keys() == {"recipe", "root", "fetch"} and params["fetch"] == "github")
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
        if getattr(self.ctx, "draining", False):
            raise ResourceError("uncertain")
        self.ctx.save(dict(state))
        self.state = dict(state)
        self.check()

    def call(self, role, action, params, data=b""):
        self.check()
        if getattr(self.ctx, "draining", False) and (
                action not in ("recipes.status", "recipes.status_pinned",
                               "recipes.retire", "recipes.retire_pinned") or data):
            raise ResourceError("uncertain")
        if role not in self.pins:
            raise ResourceError("denied")
        try:
            result = self.hub.call(role, action, params, data)
        except (ResourceError, ConnectionError, TimeoutError) as exc:
            # Never turn an ambiguous mutation into an automatic retry. A
            # file checkpoint may still have an outstanding publish intent.
            if (action not in _READS or data or self.state.get("pending")
                    or isinstance(exc, ResourceError) and exc.code not in ("uncertain", "timeout", "io")):
                raise
            self.check()
            raise _ReadInterrupted from None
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
    if status == "uncertain" and code in ("timeout", "interrupted", "verification", "revoked"):
        # This is a terminal receipt from the enrolled host, not a network
        # timeout. It proves the worker stopped, never that replay is safe.
        return dict(status="waiting_user",
                    code="recipe_timeout" if code == "timeout" else "recipe_unverified")
    if status != "missing" or code:
        raise ResourceError("uncertain")
    return None


def recipe_checkpoint(state, pinned):
    """The delivery reader and the executor must select the same attempt."""
    if type(state) is not dict:
        raise ResourceError("uncertain")
    seq, sent = state.get("sequence", 0), state.get("sent", False)
    fields = {"sequence", "sent", "snapshot"} if pinned else {"sequence", "sent"}
    if (type(seq) is not int or not 0 <= seq <= 2**31 - 1 or type(sent) is not bool
            or (state and (state.keys() != fields or pinned and type(state["snapshot"]) is not dict))):
        raise ResourceError("uncertain")
    return seq, sent


def _recipe(scope, verifying):
    ctx, state = scope.ctx, scope.state
    pinned = scope.params.get("fetch") == "github"
    seq, sent = recipe_checkpoint(state, pinned)
    if getattr(ctx, "draining", False) and (not verifying or not sent):
        raise ResourceError("uncertain")
    if not pinned:
        return _submit_recipe(scope, verifying, seq, sent)
    from . import _github_snapshot as github

    if not state and verifying:
        # A fresh fetch is a read, but leave it to the next execution lease.
        return dict(status="ready")
    try:
        snapshot = github.for_step(ctx, state.get("snapshot"), protocol.authorized)
    except github.Failure as exc:
        return dict(status="failed", code=exc.code)
    if not state:
        scope.save(dict(sequence=seq, sent=False, snapshot=snapshot))
    try:
        result = _submit_recipe(scope, verifying, seq, sent, snapshot)
    except ResourceError as exc:
        if exc.code != "unsupported":
            raise
        # A downgraded host cannot reconcile an earlier submission.
        result = (dict(status="waiting_user", code="uncertain") if sent else
                  dict(status="failed", code="github_recipe_unsupported"))
    if result["status"] != "ready":
        result.setdefault("report", {}).update(source_files=snapshot["files"], source_bytes=snapshot["bytes"])
    return result


def recipe_request(params, key, seq, snapshot):
    options = dict(params)
    if snapshot:
        options.pop("fetch")
        options["snapshot"] = {field: snapshot[field] for field in ("origin", "commit", "digest")}
    attempt = hashlib.sha256(f"{key}:{seq}".encode()).hexdigest()[:32] if seq else key
    return dict(options, key=attempt)


def _launch(scope, suffix, params):
    ctx = scope.ctx
    context = dict(workflow=ctx.workflow, run=ctx.run, step=scope.step["id"])
    try:
        return scope.call(scope.role, "recipes.run_v1" + suffix, dict(params, context=context))
    except ResourceError as exc:
        if exc.code != "unsupported":
            raise
    # Only an explicit method rejection permits the legacy call. It uses the
    # same receipt key and snapshot, and cannot request retention.
    return scope.call(scope.role, "recipes.run" + suffix, params)


def _submit_recipe(scope, verifying, seq, sent, snapshot=None):
    ctx = scope.ctx
    suffix = "_pinned" if snapshot else ""

    def save(sequence, submitted):
        value = dict(sequence=sequence, sent=submitted)
        if snapshot:
            value["snapshot"] = snapshot
        scope.save(value)

    def approval(code="recipe_approval"):
        return dict(status="waiting_user" if snapshot else "failed", code=code)

    params = recipe_request(scope.params, ctx.key, seq, snapshot)
    draining = getattr(ctx, "draining", False)
    try:
        status, _ = scope.call(scope.role, "recipes.status" + suffix, params)
        result = _recipe_receipt(status)
        if result is None and draining and verifying and sent:
            # A crash can leave a persisted dispatch intent before the call
            # reaches the host. Absence alone never releases the workspace.
            retired, _ = scope.call(scope.role, "recipes.retire" + suffix, params)
            result = _recipe_receipt(retired)
    except ResourceError as exc:
        if draining and exc.code == "unsupported":
            return dict(status="waiting_device", code="recipe_cancel_upgrade", delay=60)
        raise
    if result is not None:
        # Only a definite failure plus a fresh, explicit retry grants a new key.
        if verifying and ctx.retry and not draining and result["status"] == "failed":
            save(seq + 1, False)
            return dict(status="ready")
        return result
    if sent:
        # Lost host storage can erase a receipt even after a successful run.
        return dict(status="waiting_user", code="recipe_absent")
    if verifying:
        return dict(status="ready")
    options = {field: value for field, value in params.items() if field != "key"}
    approved, _ = scope.call(scope.role, "recipes.check" + suffix, options)
    if approved.get("approved") is not True or approved.keys() != {"approved"}:
        if snapshot and approved.get("reason") == "github_source_mismatch":
            return approval("github_source_mismatch")
        if snapshot and approved.get("reason") == "unsupported":
            return dict(status="failed", code="unsupported")
        return approval()
    save(seq, True)
    try:
        value, _ = _launch(scope, suffix, params)
    except ResourceError as exc:
        if snapshot and exc.code == "github_source_mismatch":
            save(seq, False)
            return approval("github_source_mismatch")
        if exc.code in ("offline", "busy", "denied", "unsupported", "changed", "limit"):
            # These are definite admission failures. A lost transport reply
            # instead reports uncertain and must be reconciled by status.
            save(seq, False)
            if exc.code in ("denied", "changed"):
                return approval()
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
    except _ReadInterrupted:
        return dict(status="waiting_device", code="unavailable", delay=15)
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
