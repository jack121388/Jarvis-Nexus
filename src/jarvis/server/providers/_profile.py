"""The only accepted model request shapes. No conversations or tools enter this API."""
import base64
import binascii
import re
from typing import NamedTuple

from ..values import require, uid, validate_request_id


CAPABILITIES = ("text", "code", "vision")
_FIELDS = {"id", "name", "endpoint", "model", "capabilities", "enabled", "automatic"}
_ASK = {"action", "revision", "id", "requestId", "automatic", "capability", "prompt", "confirmed"}
_INVALID = "请核对模型名称、编号和用途"
_ENDPOINT = "请填写公共 HTTPS 模型接口，或指定端口的服务器本机 HTTP 接口"
_IMAGE = "请提供一张不超过 3 MiB 的 PNG 或 JPEG 图片"
_KEY = "请核对 API 密钥，并确保其他字段不含密钥"
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+/-]{0,127}")
_SECRET = re.compile(r"(?:\bBearer\s+\S+|\bsk-[A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{20,})", re.I)
_CLOUD = re.compile(r"https://([a-zA-Z0-9.-]{3,253})(?::443)?"
                    r"((?:/[a-zA-Z0-9_-]{1,64}){0,8}/v[0-9]{1,2}(?:(?:alpha|beta)[0-9]?)?)/?")
_LOCAL = re.compile(r"http://(127\.0\.0\.1|localhost|\[::1\]):(11434|1234|8080|8000)/v1/?")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


class Endpoint(NamedTuple):
    host: str
    port: int
    path: str
    tls: bool


def endpoint(value):
    # Don't put a user-supplied URL (possibly with embedded credentials) into
    # urllib's URL cache. Allow a base URL, never arbitrary methods or targets.
    require(isinstance(value, str) and len(value) <= 512, _ENDPOINT)
    local = _LOCAL.fullmatch(value)
    if local:
        return Endpoint(local[1].strip("[]"), int(local[2]), "/v1", False)
    cloud = _CLOUD.fullmatch(value)
    require(cloud, _ENDPOINT)
    host, path = cloud[1].lower(), cloud[2]
    labels = host.split(".")
    require(len(labels) > 1 and all(_LABEL.fullmatch(label) for label in labels)
            and re.fullmatch("[a-z][a-z0-9-]+", labels[-1])
            and labels[-1] not in ("local", "localhost", "internal", "home", "arpa", "onion", "lan"),
            _ENDPOINT)
    return Endpoint(host, 443, path, True)


def _profile(raw):
    require(isinstance(raw, dict) and set(raw) == _FIELDS, _INVALID)
    if raw["id"] != "":
        validate_request_id(raw["id"])
    name, model, caps = raw["name"], raw["model"], raw["capabilities"]
    require(isinstance(name, str) and 0 < len(name.strip()) <= 64 and name.strip().isprintable()
            and "<" not in name and ">" not in name
            and isinstance(model, str) and _MODEL.fullmatch(model)
            and ".." not in model and "//" not in model
            and type(raw["enabled"]) is bool and type(raw["automatic"]) is bool
            and isinstance(caps, list) and 0 < len(caps) <= len(CAPABILITIES)
            and all(c in CAPABILITIES for c in caps) and len(set(caps)) == len(caps), _INVALID)
    endpoint(raw["endpoint"])
    require(not any(_SECRET.search(raw[k]) for k in ("name", "model", "endpoint")), _KEY)
    return dict(raw, name=name.strip(), id=raw["id"] or uid())


def _with_key(item, secret, old_secret=None):
    require(isinstance(secret, str) and re.fullmatch(r"[!-~]{0,1024}", secret), _KEY)
    _protect((secret, old_secret), (item[k] for k in ("name", "endpoint", "model")))
    return dict(item, apiKey=secret)


def contains_key(token, text):
    """Short loopback placeholders can occur inside ordinary words. Match
    them at token boundaries without caching any secrets in a regex."""
    if not token:
        return False
    if len(token) >= 8:
        return token in text
    position = text.find(token)
    while position >= 0:
        end = position + len(token)
        before = text[position - 1] if position else ""
        after = text[end:end + 1]
        if not (before.isascii() and before.isalnum() or after.isascii() and after.isalnum()):
            return True
        position = text.find(token, position + 1)
    return False


def _protect(tokens, values):
    fields = tuple(values)
    for token in tokens:
        require(not any(contains_key(token, value) for value in fields), _KEY)


def restore(values):
    """Validate the private record before projecting any fields or building a header."""
    require(isinstance(values, list) and len(values) <= 32)
    rows = {}
    for value in values:
        require(isinstance(value, dict) and set(value) == _FIELDS | {"apiKey"} and value["id"])
        item = _profile({k: value[k] for k in _FIELDS})
        require(item["id"] not in rows)
        rows[item["id"]] = _with_key(item, value["apiKey"])
    return rows


def update(req, rows):
    """Only preserve an existing token for the exact endpoint it was granted to."""
    if req["action"] == "remove":
        require(set(req) == {"action", "revision", "id"})
        validate_request_id(req["id"])
        require(req["id"] in rows, _INVALID)
        del rows[req["id"]]
        return req["id"]
    require(set(req) - {"apiKey"} == {"action", "revision", "profile"})
    item = _profile(req["profile"])
    key = item["id"]
    if req["profile"]["id"]:
        require(key in rows, _INVALID)
    else:
        require(len(rows) < 32, "最多可配置 32 个模型")
    old = rows.get(key, {})
    if old.get("apiKey") and old["endpoint"] != item["endpoint"]:
        require("apiKey" in req, "接口地址已变化，请重新输入或清除密钥")
    secret = req.get("apiKey", old.get("apiKey", ""))
    rows[key] = _with_key(item, secret, old.get("apiKey"))
    return key


def catalog(rows):
    _protect((row["apiKey"] for row in rows.values()),
             (item[k] for item in rows.values() for k in ("name", "model", "endpoint")))
    return [dict({k: item[k] for k in _FIELDS}, hasKey=bool(item["apiKey"]))
            for item in rows.values()]


def _image(value):
    require(isinstance(value, dict) and set(value) == {"mime", "data"}
            and value["mime"] in ("image/png", "image/jpeg")
            and isinstance(value["data"], str) and 0 < len(value["data"]) <= 4 << 20, _IMAGE)
    try:
        data = base64.b64decode(value["data"], validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(_IMAGE) from None
    if value["mime"] == "image/png":
        require(data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
                and data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"), _IMAGE)
    else:
        require(data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"), _IMAGE)
    return {"type": "image_url", "image_url": {"url": "data:" + value["mime"] + ";base64," + value["data"]}}


def content(req):
    require(req.get("confirmed") is True, "请先确认本次问题要使用的模型")
    vision = req.get("capability") == "vision"
    require(set(req) == (_ASK | {"image"} if vision else _ASK)
            and req["capability"] in CAPABILITIES and type(req["automatic"]) is bool)
    validate_request_id(req["id"])
    validate_request_id(req["requestId"])
    text = req["prompt"]
    require(isinstance(text, str) and len(text) <= 16000 and text.strip()
            and "\0" not in text, "请输入不超过 16000 个字符的问题")
    text.encode("utf-8")
    return [{"type": "text", "text": text}, _image(req["image"])] if vision else text


def select(req, rows):
    """Server repeats the exact first-match decision shown in the approval dialog."""
    _protect((row["apiKey"] for row in rows.values()), (req["prompt"],))
    for profile in rows.values():
        if profile["enabled"] and req["capability"] in profile["capabilities"]:
            if req["automatic"] and profile["automatic"]:
                if profile["id"] != req["id"]:
                    break
                return profile
            if not req["automatic"] and profile["id"] == req["id"]:
                return profile
    raise ValueError("模型未启用或用途不符，请重新选择")
