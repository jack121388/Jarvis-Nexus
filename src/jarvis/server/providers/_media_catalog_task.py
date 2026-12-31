"""Strict, non-fetching projections of OmniGen task responses."""
import re
from urllib.parse import unquote

from ..values import require
from ._media_catalog_schema import validate


_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SECRET = re.compile(r"\b(?:Bearer\s+\S+|sk-[a-z0-9_-]{16,}|gh[pousr]_[a-z0-9]{20,}|"
                     r"github_pat_[a-z0-9_]{16,}|eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{4,}\.)", re.I)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_LINK = re.compile(r"https://([A-Za-z0-9.-]{3,253})(?::443)?/([A-Za-z0-9._~!$&'()*+,;=:@%/?-]+)")
_UNSAFE = re.compile(r"%(?![a-f0-9]{2})|%(?:0.|1.|7f|5c)", re.I)
_AUTH = re.compile(r"[?&;](?:authorization|access[_-]?token|refresh[_-]?token|token|"
                   r"api[_-]?key|cookie|password|bearer)=", re.I)
_PRIVATE = ("local", "localhost", "internal", "home", "arpa", "onion", "lan", "localdomain")
_ERROR = "无法核对 OmniGen 任务，请在原画布查看，请勿重复提交"


def contains_secret(value):
    return _SECRET.search(value) is not None


def valid_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None and not contains_secret(value)


def _link(value):
    # Validate syntax only. Do not fetch, resolve DNS, or place signed URLs
    # in urllib's process-wide URL parsing cache.
    if not isinstance(value, str) or len(value) > 8192:
        return ""
    match = _LINK.fullmatch(value)
    if not match or _UNSAFE.search(value):
        return ""
    decoded = unquote(value)
    if _AUTH.search(decoded) or contains_secret(decoded):
        return ""
    labels = match[1].lower().split(".")
    if (len(labels) < 2 or labels[-1] in _PRIVATE or not re.fullmatch("[a-z]{2,63}", labels[-1])
            or not all(_LABEL.fullmatch(label) for label in labels)):
        return ""
    return value


def submitted(raw):
    require(isinstance(raw, dict) and valid_id(raw.get("task_id")), _ERROR)
    require(not raw.get("error") and raw.get("isError", False) is False, _ERROR)
    return raw["task_id"]


def query(client, remote_id, workflow_id=None):
    require(valid_id(remote_id) and (workflow_id is None or valid_id(workflow_id)), _ERROR)
    arguments = {"task_id": remote_id}
    validate(client, "get_generation_task", arguments)
    raw = client.call("get_generation_task", arguments)
    require(isinstance(raw, dict) and raw.get("task_id") == remote_id
            and raw.get("isError", False) is False, _ERROR)
    if workflow_id is not None:
        canvas = raw.get("canvas", {})
        require(isinstance(canvas, dict) and all(
            obj.get("workflow_id", workflow_id) == workflow_id for obj in (raw, canvas)), _ERROR)
    status = raw.get("status")
    require(status in ("queued", "running", "succeeded", "failed", "canceled"), _ERROR)
    answer = {"status": status, "url": "", "asset_id": ""}
    if status == "succeeded":
        require(not raw.get("error"), _ERROR)
        answer["url"] = _link(raw.get("result_url"))
        if valid_id(raw.get("result_asset_id")):
            answer["asset_id"] = raw["result_asset_id"]
        require(answer["url"] or answer["asset_id"], _ERROR)
    return answer
