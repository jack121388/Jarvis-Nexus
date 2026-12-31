"""Read completed recipe outputs using only a pinned workflow journal entry."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import re
import threading
from types import SimpleNamespace

from ...resources import _recipe_artifacts as wire, protocol
from ...resources.protocol import ResourceError
from ..values import require
from . import _artifacts_manifest as manifest, _github_snapshot as github, steps
from .store import INVALID, MISSING, github_revision, journal_object, matches
from .validation import document, identifier


_SLOTS = threading.BoundedSemaphore(3)
_ERRORS = ("denied", "unsupported", "not_found", "expired", "changed", "offline", "busy", "io", "limit")


def _validate(req):
    fields = {"action", "run", "step"}
    identifier(req.get("run"))
    require(type(req.get("step")) is str and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", req["step"]),
            INVALID)
    if req["action"] == "artifact_read":
        require(req.keys() == fields | {"id", "offset", "confirm"} and req["confirm"] is True
                and protocol.valid_binding(req["id"]) and type(req["offset"]) is int
                and 0 <= req["offset"] < wire.MAX_BYTES and req["offset"] % wire.CHUNK == 0, INVALID)
    else:
        require(req["action"] == "artifacts" and req.keys() == fields, INVALID)


@dataclass(frozen=True)
class _Request:
    role: str
    pins: dict
    generation: str
    checks: int
    params: dict


def _request(run, row, pins):
    """Recover exactly what was submitted. Never fetch a missing GitHub snapshot."""
    definition = json.loads(run["definition"])
    candidates = [s for s in definition["steps"] if s["id"] == row["id"]]
    if (len(candidates) != 1 or row["status"] != "completed" or row["reason"] != "recipe_ok"
            or row["ended"] is None or row["lease"] or row["verify"] != 1
            or row["action"] not in ("build", "test") or row["role"] not in pins):
        raise ResourceError("not_found")
    spec = steps.validate(candidates[0])
    if spec["role"] != row["role"] or spec["action"] != row["action"]:
        raise ResourceError("changed")
    report = journal_object(row["report"])
    if not report or type(report.get("checks")) is not int or not 1 <= report["checks"] <= 1000000:
        raise ResourceError("changed")
    state = journal_object(row["checkpoint"])
    pinned = spec["params"].get("fetch") == "github"
    seq, sent = steps.recipe_checkpoint(state, pinned)
    if not sent:
        raise ResourceError("changed")
    snapshot = None
    expected = {"checks": report["checks"]}
    if pinned:
        # recipe_checkpoint requires a saved dictionary. With it, for_step
        # only validates the event, origin, source digest and inclusion rules.
        ctx = SimpleNamespace(step=spec, trigger=definition["trigger"], github_revision=github_revision(run))
        snapshot = github.for_step(ctx, state["snapshot"], lambda: False)
        expected.update(source_files=snapshot["files"], source_bytes=snapshot["bytes"])
    if report != expected or any(type(n) is not int for n in report.values()):
        raise ResourceError("changed")
    params = steps.recipe_request(spec["params"], identifier(row["key"]), seq, snapshot)
    params["context"] = dict(workflow=run["workflow"], run=run["id"], step=row["id"])
    return _Request(row["role"], pins, run["generation"], report["checks"], params)


def _lookup(service, device, req, authorize):
    # Keep the shared writer free during every host call and any data encoding.
    with service.store.lock:
        current = service._viewer(device, authorize)[1]
        try:
            run = service.repo.run(req["run"])
            flow = service.repo.flow(run["workflow"])
        except ValueError as exc:
            if str(exc) == MISSING:
                raise ResourceError("not_found") from None
            raise
        pins = journal_object(run["pins"])
        if (run["owner"] != device or flow["owner"] != device or flow["reason"] == "changed"
                or run["control"] == "revoked" or run["reason"] == "changed"
                or not pins or not {device, "server"} <= pins.keys() or not matches(pins, current)):
            raise ResourceError("denied")
        if any(flow[k] != run[k] for k in ("pins", "generation", "definition")):
            raise ResourceError("changed")
        row = service.db.execute("SELECT * FROM workflow_steps WHERE run=? AND id=?",
                                 (req["run"], req["step"])).fetchone()
    if row is None:
        raise ResourceError("not_found")
    try:
        return _request(run, row, pins)
    except (KeyError, TypeError, ValueError, RecursionError, github.Failure):
        raise ResourceError("changed") from None
    except ResourceError as exc:
        if exc.code == "uncertain":
            raise ResourceError("changed") from None
        raise


class _Access:
    """A new, revocable read lease for each list or chunk. Never call back into SQLite from a guard."""

    def __init__(self, service, device, request, authorize):
        self.service, self.device, self.request, self.authorize = service, device, request, authorize
        self.host = service.store.resources
        self.stamps = self._grants()
        self.failure = "denied"

    def _grants(self):
        host, pins = self.host, self.request.pins
        if (self.authorize() is False or self.service.scheduler.stopped.is_set()
                or self.service.store.resources is not host or not host.enabled
                or any(host.binding(role) != pin for role, pin in pins.items())):
            raise ResourceError("denied")
        stamps = {"server": host.epoch}
        status = getattr(getattr(host, "transport", None), "task_status", None)
        for role in {self.device, self.request.role, "server"}:
            if role != "server" and callable(status):
                state, stamps[role] = status(role, pins[role])
            else:
                state = host.status(role)
            if state != "server":
                raise ResourceError("offline" if state == "initializing" else state)
            if not host.available(role):
                raise ResourceError("offline")
        return stamps

    def active(self):
        try:
            return self._grants() == self.stamps
        except ResourceError as exc:
            self.failure = exc.code
            return False

    def check(self):
        if not protocol.authorized():
            raise ResourceError(self.failure)

    def call(self, action, **fields):
        self.check()
        params = deepcopy(self.request.params)
        method = "recipes." + action + ("_pinned" if "snapshot" in params else "")
        try:
            reply = self.host.call(self.request.role, method, dict(params, **fields), b"")
        except ResourceError:
            self.check()
            raise
        self.check()
        if (type(reply) is not tuple or len(reply) != 2 or type(reply[0]) is not dict
                or type(reply[1]) is not bytes or action == "artifacts" and reply[1]):
            raise ResourceError("changed")
        return reply

    def index(self, value):
        # Invalidate old selections on any manifest change, grant withdrawal
        # or server restart. A fresh list can still use the durable receipt.
        scope = dict(boot=self.service._artifact_scope, owner=self.request.pins[self.device],
                     grants=self.stamps, manifest=value)
        prefix = hashlib.sha256(document(scope).encode()).digest()
        return {hashlib.sha256(prefix + row["id"].encode()).hexdigest(): row for row in value["items"]}

    def confirm(self, req, proof):
        if _lookup(self.service, self.device, req, self.authorize) != self.request:
            raise ResourceError("changed")
        manifest.check_time(proof)
        self.check()

    def read(self, req):
        value, _ = self.call("artifacts")
        manifest.validate(value, self.request)
        items = self.index(value)
        if req["action"] == "artifacts":
            return dict(value, items=[dict(row, id=key) for key, row in items.items()]), value
        item, offset = items.get(req["id"]), req["offset"]
        if item is None or offset >= item["size"]:
            raise ResourceError("changed")
        self.confirm(req, value)
        header, block = self.call("artifact_read", id=item["id"], offset=offset, limit=wire.CHUNK)
        return manifest.chunk(header, block, item, offset, req["id"]), value


def handle(service, device, req, authorize):
    _validate(req)
    if not _SLOTS.acquire(blocking=False):
        return {"unavailable": "busy"}
    try:
        request = _lookup(service, device, req, authorize)
        access = _Access(service, device, request, authorize)
        with protocol.pinned(request.pins), protocol.guarded(access.active):
            result, proof = access.read(req)
            access.confirm(req, proof)
            return result
    except ResourceError as exc:
        code = "offline" if exc.code in ("timeout", "uncertain", "cancelled") else exc.code
        return {"unavailable": code if code in _ERRORS else "io"}
    except (TimeoutError, ConnectionError, EOFError):
        return {"unavailable": "offline"}
    except PermissionError:
        raise
    except OSError:
        return {"unavailable": "io"}
    finally:
        _SLOTS.release()
