"""Explicit, device-bound, single-use OmniGen requests. No automatic discovery."""
from dataclasses import dataclass
import hashlib
import json
import math
import re
import secrets
import threading
import time

from ...resources.protocol import valid_binding
from ..conversations.store import ChangeConflict
from ..values import require, uid, validate_request_id
from . import _media_api_receipts as receipts, _media_catalog as catalog, _media_wire as wire


_UNAVAILABLE = "无法连接已注册的 OmniGen，请检查服务器配置和登录状态"
_EMPTY = "OmniGen 未返回可写工作流或支持明确计价的模型，请检查画布权限与模型定价"
_CHANGED = "OmniGen 工作流、模型或费用已变化，请重新发现并核对"
_INVALID = "请核对工作流、模型、提示词、参数及本次费用"
_UNVERIFIED = "无法核验原 OmniGen 连接或工作流，请到 OmniGen 核实任务"
_BUSY = "媒体请求正在处理，请稍后再试"
_PUBLIC = (_UNAVAILABLE, _EMPTY, _CHANGED, _INVALID, _UNVERIFIED, _BUSY, receipts.MISSING,
           receipts.USED, "请求内容有误", "无效的请求编号", "无法访问模型私有配置，请检查服务器存储权限")
_BASE = {"action", "version", "selection"}
_FIELDS = {
    "media.discover": {"action"},
    "media.preview": _BASE,
    "media.confirm": _BASE | {"requestId", "accepted", "price"},
    "media.submit": _BASE | {"requestId", "confirmation", "confirmed", "price"},
    "media.discard": {"action", "version", "requestId"},
    "media.status": {"action", "requestId"},
}
_TIMEOUT = 45
_PRICE = re.compile(r"[0-9]+(?:\.[0-9]+)? (CNY|USD|POINTS)(?: × 1|/s × [1-9][0-9]* s)"
                    r" = [0-9]+(?:\.[0-9]+)? \1")


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise ValueError(_INVALID) from None


@dataclass
class _Review:
    request_id: str
    expires: float
    choice: bytes
    plan: bytes
    confirmation: str = ""

    def remaining(self):
        seconds = self.expires - time.monotonic()
        if seconds <= 0:
            raise ChangeConflict(receipts.USED)
        return math.ceil(seconds)


class _Session:
    """One current catalog and review per enrolled desktop. Keep only keyed digests."""
    def __init__(self, owner):
        self.owner = owner
        self.lock = threading.Lock()
        self._key = secrets.token_bytes(32)
        self.reset()

    def reset(self):
        self.version = self.review = self.snapshot = None
        self.expires = 0

    def digest(self, *values):
        # Canonical JSON keeps true, 1, "1" and 1.0 distinct, including in params.
        return hashlib.blake2b(_json(values), key=self._key, digest_size=32).digest()

    def verify(self, version):
        if self.version != version or time.monotonic() >= self.expires:
            raise ChangeConflict(_CHANGED)

    def refresh(self, client, version):
        data = _discover(client)
        self.verify(version)
        if self.snapshot != self.digest(client.binding, data):
            self.reset()
            raise ChangeConflict(_CHANGED)
        return data


def _discover(client):
    try:
        require(valid_binding(client.binding))
        data = catalog.discover(client)
        require(data["workflows"] and data["models"])
        return data
    except (KeyError, TypeError, ValueError):
        raise ValueError(_EMPTY) from None


def _selection(value):
    require(isinstance(value, dict)
            and set(value) == {"kind", "workflow_key", "model_key", "prompt", "params"}
            and value["kind"] in ("image", "video")
            and isinstance(value["prompt"], str) and 0 < len(value["prompt"]) <= 4000
            and value["prompt"].strip()
            and isinstance(value["params"], dict)
            and all(type(v) in (str, int, bool) for v in value["params"].values())
            and len(_json(value)) <= 128 << 10, _INVALID)
    validate_request_id(value["model_key"])
    validate_request_id(value["workflow_key"])
    return value


def _prepare(client, data, selection, request_id):
    try:
        plan = catalog.prepare(data, selection)
        args, price = plan["arguments"], plan["price"]
        workflow, = (w for w in data["workflows"] if w["key"] == selection["workflow_key"])
        model, = (m for m in data["models"] if m["key"] == selection["model_key"])
        require(plan["tool"] == "generate_" + selection["kind"]
                and model["kind"] == selection["kind"]
                and plan["model_label"] == model["label"]
                and plan["workflow_label"] == workflow["label"]
                and args["model"] == model["model"] and args["provider"] == model["provider"]
                and set(args) == {"provider", "model", "prompt", "canvas", "params"}
                and args["canvas"] == {"workflow_id": workflow["workflow_id"]}
                and args["prompt"] == selection["prompt"]
                and _json(args["params"]) == _json(selection["params"])
                and (selection["kind"] == "image" or args["params"].get("generate_audio") is False)
                and isinstance(price, str) and len(price) <= 256 and _PRICE.fullmatch(price))
        args["idempotency_key"] = request_id
        catalog.validate(client, plan["tool"], args)
        return plan
    except (KeyError, TypeError, ValueError):
        raise ValueError(_INVALID) from None


def _submit(session, req, review, ledger, check):
    request_id = review.request_id
    sent = False
    try:
        with wire.connected(_TIMEOUT, check) as client:
            data = session.refresh(client, req["version"])
            plan = _prepare(client, data, req["selection"], request_id)
            if review.plan != session.digest(plan):
                raise ChangeConflict(_CHANGED)
            args = plan["arguments"]
            review.remaining()
            ledger.reserve(request_id, client.binding, args["canvas"]["workflow_id"], args["prompt"])
            # Never hold a database transaction or the provider lock across this call.
            check()
            review.remaining()
            sent = True
            result = client.call(plan["tool"], args)
            check()
            task_id = catalog.submitted(result)
            require(task_id != args["prompt"])
            ledger.attach(request_id, task_id)
        return dict(requestId=request_id, status="submitted")
    except PermissionError:
        raise
    except Exception:
        if not sent:
            raise
        # An error, malformed RPC result or interrupted DB write cannot prove
        # that no charge occurred. The durable reservation remains consumed.
        return dict(requestId=request_id, status="unknown")


def _status(request_id, ledger, check):
    binding, workflow, task_id = ledger.find(request_id)
    if task_id is None:
        return dict(requestId=request_id, status="unknown")
    try:
        with wire.connected(_TIMEOUT, check) as client:
            require(client.binding == binding)
            rows = catalog.workflows(
                client, match=lambda value: receipts.workflow_key(value) == workflow)
            original, = (row["workflow_id"] for row in rows
                         if receipts.workflow_key(row["workflow_id"]) == workflow)
            check()
            result = catalog.query(client, task_id, original)
            status = result["status"]
            require(status in ("queued", "running", "succeeded", "failed", "canceled"))
            reply = dict(requestId=request_id, status="submitted" if status == "queued" else status)
            if status == "succeeded":
                for field in ("url", "asset_id"):
                    if result.get(field):
                        reply[field] = result[field]
            return reply
    except PermissionError:
        raise
    except Exception:
        raise ValueError(_UNVERIFIED) from None


def _dispatch(session, req, ledger, check):
    action = req["action"]
    review = session.review
    # Taking the ticket precedes checking the echoed fields. Editing and then
    # restoring a value cannot revive a rejected approval or a failed submission.
    if action == "media.discover":
        session.reset()
    elif action == "media.preview" or (action in ("media.confirm", "media.submit")
                                       and review and req.get("requestId") == review.request_id):
        session.review = None
    require(set(req) == _FIELDS[action])
    if "requestId" in req:
        validate_request_id(req["requestId"])
    if action == "media.status":
        return _status(req["requestId"], ledger, check)
    if action == "media.discover":
        with wire.connected(_TIMEOUT, check) as client:
            data = _discover(client)
            public = catalog.public(data)
            require(public["workflows"] and public["models"], _EMPTY)
            session.snapshot = session.digest(client.binding, data)
        session.version = uid()
        session.expires = time.monotonic() + 1800
        return dict(version=session.version, workflows=public["workflows"], models=public["models"])

    version = req["version"]
    validate_request_id(version)
    if action == "media.discard":
        if review and version == session.version and req["requestId"] == review.request_id:
            session.review = None
            return dict(discarded=True)
        return dict(discarded=False)

    session.verify(version)
    selection = _selection(req["selection"])
    if action == "media.preview":
        request_id = uid()
        with wire.connected(_TIMEOUT, check) as client:
            plan = _prepare(client, session.refresh(client, version), selection, request_id)
        review = _Review(request_id, min(time.monotonic() + 300, session.expires),
                         session.digest(selection, plan["price"]), session.digest(plan))
        session.review = review
        return dict(requestId=review.request_id, expiresIn=review.remaining(), price=plan["price"],
                    model_label=plan["model_label"], workflow_label=plan["workflow_label"])

    if not review or req["requestId"] != review.request_id:
        raise ChangeConflict(receipts.USED)
    remaining = review.remaining()
    if (not isinstance(req["price"], str) or len(req["price"]) > 256
            or review.choice != session.digest(selection, req["price"])):
        raise ChangeConflict(receipts.USED)
    if action == "media.confirm":
        if review.confirmation or req["accepted"] is not True:
            raise ChangeConflict(receipts.USED)
        review.confirmation = uid()
        session.review = review
        return dict(confirmation=review.confirmation, expiresIn=remaining)

    if (action != "media.submit" or not review.confirmation
            or req["confirmed"] is not True or req["confirmation"] != review.confirmation):
        raise ChangeConflict(receipts.USED)
    return _submit(session, req, review, ledger, check)


def handle(state, root, device, owner, req, authorize):
    """Serialize only this desktop's media work, leaving text and other peers free."""
    require(req["action"] in _FIELDS)

    def check():
        authorize()
        if state.closed:
            raise PermissionError

    with state.lock:
        check()
        session = state.media.get(device)
        if not session or session.owner != owner:
            state.media[device] = session = _Session(owner)
    require(session.lock.acquire(blocking=False), _BUSY)
    try:
        ledger = receipts.Receipts(state, root, device, owner, check)
        check()
        result = _dispatch(session, req, ledger, check)
        check()
        return result
    except PermissionError:
        raise PermissionError from None
    except Exception as error:
        # HTTP exposes ValueError text directly. Never forward an RPC diagnostic.
        if isinstance(error, ValueError) and str(error) in _PUBLIC:
            raise
        raise ValueError(_UNAVAILABLE) from None
    finally:
        session.lock.release()
