"""Read-only discovery and exact request preparation for OmniGen."""
from collections import Counter
from copy import deepcopy
from hashlib import sha256
import re

from ..values import require
from ._media_catalog_fields import fields_for
from ._media_catalog_rates import compile_rates, quote, sort_key
from ._media_catalog_schema import validate
from ._media_catalog_task import contains_secret, query, submitted, valid_id


__all__ = ("discover", "public", "prepare", "query", "submitted", "workflows", "validate")
_SELECT = {"kind", "workflow_key", "model_key", "prompt", "params"}
_REFERENCE = re.compile(r"@(?:(?:图片|视频|音频|img|vid|aud)\s*(?:\d|:))", re.I)
_INVALID = "请从当前目录选择可编辑画布、可用模型和所有参数"
_MISSING = "无法读取 OmniGen 目录，请检查连接和权限"


def _key(*parts):
    return sha256("\0".join(parts).encode("utf-8")).hexdigest()[:32]


def _label(value, limit):
    require(isinstance(value, str) and 0 < len(value) <= limit and value.strip()
            and value.isprintable() and "<" not in value and ">" not in value
            and not contains_secret(value))
    return value.strip()


def _items(response, limit):
    require(isinstance(response, dict) and isinstance(response.get("items"), list)
            and len(response["items"]) <= limit and not response.get("error")
            and response.get("isError", False) is False, _MISSING)
    return [row for row in response["items"] if isinstance(row, dict)]


def _number_duplicates(rows):
    totals = Counter(row["label"] for row in rows)
    indexes = Counter()
    for row in rows:
        label = row["label"]
        if totals[label] > 1:
            indexes[label] += 1
            row["label"] = f"{label} ({indexes[label]})"
    require(len({row["label"] for row in rows}) == len(rows), _MISSING)


def _editable(reply, limit, seen):
    for item in _items(reply, limit):
        workflow_id = item.get("workflow_id", item.get("id"))
        if not valid_id(workflow_id):
            continue
        require(workflow_id not in seen, _MISSING)
        seen.add(workflow_id)
        if (item.get("can_edit") is not True or item.get("read_only", False) is not False
                or item.get("id", workflow_id) != workflow_id):
            continue
        try:
            name = _label(item.get("name", item.get("title")), 154)
        except ValueError:
            continue
        yield {"key": _key("workflow", workflow_id), "label": name, "workflow_id": workflow_id}


def workflows(client, match=None):
    """Show the three most recent, or check access for a specific local receipt."""
    tool, seen = "list_canvas_workflows", set()
    if match is not None:
        require(callable(match), _MISSING)
        for page in range(1, 6):
            args = {"can_edit": True, "limit": 100, "page": page}
            validate(client, tool, args)
            reply = client.call(tool, args)
            for row in _editable(reply, 100, seen):
                if match(row["workflow_id"]) is True:
                    return [row]
            if reply.get("has_more") is not True:
                break
        return []
    args = {"can_edit": True, "limit": 3}
    validate(client, tool, args)
    rows = list(_editable(client.call(tool, args), 3, seen))
    require(rows, "未发现可编辑画布，请先在 OmniGen 创建或检查权限")
    rows.sort(key=lambda row: (row["label"], row["key"]))
    _number_duplicates(rows)
    return rows


def _model(item, kind, key):
    require(item.get("modality") == kind and item.get("available") is True
            and item.get("enabled", True) is True and item.get("unavailable_reason") in (None, ""))
    provider = _label(item.get("provider_display_name"), 120)
    name = _label(item.get("display_name"), 145)
    fields = fields_for(item)
    rates = compile_rates(kind, item.get("billing_rules"), fields)
    return {"key": key, "kind": kind, "label": f"{provider} · {name}", "fields": fields,
            "provider": item["provider"], "model": item["id"], **rates}


def discover(client):
    """Keep only stable, non-account inputs needed for the next revalidation."""
    tools = getattr(client, "tools", None)
    required = {"list_canvas_workflows", "list_generation_models", "get_generation_task"}
    require(isinstance(tools, dict) and required <= tools.keys()
            and {"generate_image", "generate_video"}.intersection(tools), _MISSING)
    editable, models, seen = workflows(client), [], set()
    for kind in ("image", "video"):
        if "generate_" + kind not in tools:
            continue
        args = {"modality": kind}
        validate(client, "list_generation_models", args)
        reply = client.call("list_generation_models", args)
        for row in _items(reply, 256):
            if not (valid_id(row.get("id")) and valid_id(row.get("provider"))):
                continue
            if "::" in row["id"] or "::" in row["provider"]:
                continue
            key = _key(kind, row["provider"], row["id"])
            require(key not in seen, _MISSING)
            seen.add(key)
            try:
                models.append(_model(row, kind, key))
            except ValueError:
                # One unsupported tariff or reference-only model must not
                # prevent discovery of the other, independently valid models.
                continue
    require(0 < len(models) <= 256, "未发现可准确估价的纯文字图片或静音视频模型")
    models.sort(key=sort_key)
    _number_duplicates(models)
    return {"workflows": editable, "models": models}


def public(catalog):
    return {"workflows": [{"key": w["key"], "label": w["label"]} for w in catalog["workflows"]],
            "models": [{k: deepcopy(m[k]) for k in ("key", "label", "kind", "price", "fields")}
                       for m in catalog["models"]]}


def _selected(rows, key):
    matches = [item for item in rows if item["key"] == key]
    require(len(matches) == 1, _INVALID)
    return matches[0]


def prepare(catalog, selection):
    """Pure operation. Submission and the one-use key belong to the receipt layer."""
    require(isinstance(selection, dict) and selection.keys() == _SELECT, _INVALID)
    workflow = _selected(catalog["workflows"], selection["workflow_key"])
    item = _selected(catalog["models"], selection["model_key"])
    prompt, params = selection["prompt"], selection["params"]
    require(isinstance(prompt, str) and 1 <= len(prompt) <= 4000 and prompt.strip()
            and all(c.isprintable() or c in "\r\n\t" for c in prompt)
            and not _REFERENCE.search(prompt) and not contains_secret(prompt),
            "请输入不超过 4000 字的纯文字提示词，不得含素材引用、控制字符或密钥")
    require(item["kind"] == selection["kind"] and isinstance(params, dict)
            and params.keys() == {f["key"] for f in item["fields"]}, _INVALID)
    for field in item["fields"]:
        value = params[field["key"]]
        require(any(type(v) is type(value) and v == value for v in field["options"]), _INVALID)
    arguments = {"canvas": {"workflow_id": workflow["workflow_id"]},
                 "provider": item["provider"], "model": item["model"],
                 "prompt": prompt, "params": params.copy()}
    return {"tool": "generate_" + item["kind"], "arguments": arguments, "price": quote(item, params),
            "model_label": item["label"], "workflow_label": workflow["label"]}
