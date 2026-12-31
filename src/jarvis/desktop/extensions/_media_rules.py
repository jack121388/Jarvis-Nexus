"""Fail closed on unreviewable OmniGen choices and inconsistent billing terms."""
from decimal import Decimal, localcontext
import re

FIELDS = {
    "aspect_ratio": "宽高比", "resolution": "分辨率", "output_format": "输出格式",
    "quality": "画质", "variant": "模型变体", "transparent_background": "透明背景",
    "video_mode": "视频模式", "duration": "时长（秒）", "generate_audio": "生成音频",
}
KINDS = {"image": "文字生成 1 张图片", "video": "文字生成 1 段静音视频"}
MAX_PROMPT = 4000
_ID = re.compile("[0-9a-f]{32}")
_SECRET = re.compile(r"\b(?:Bearer\s+\S+|sk-[a-z0-9_-]{16,}|gh[pousr]_[a-z0-9]{20,}|"
                     r"github_pat_[a-z0-9_]{16,}|eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{4,}\.)", re.I)
_NUMBER = r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?"
_RATE = re.compile(rf"({_NUMBER})(?:–({_NUMBER}))? (CNY|USD|POINTS)( × 1|/s)")
_PRICE = re.compile(rf"({_NUMBER}) (CNY|USD|POINTS)(?: × 1|/s × ([1-9][0-9]*) s) = ({_NUMBER}) \2")
_OPTION = re.compile("[A-Za-z0-9][A-Za-z0-9_.:-]{0,31}")
_LINK = re.compile(r"https://([A-Za-z0-9.-]{3,253})(?::443)?/[A-Za-z0-9._~!$&'()*+,;=:@%/?-]+")
_UNSAFE = re.compile(r"%(?![a-f0-9]{2})|%(?:0.|1.|7f|5c)|[?&](?:authorization|access_token|"
                     r"api[_-]?key|cookie|password|bearer)=", re.I)
_REFERENCE = re.compile(r"@(?:图片|视频|音频|img|vid|aud)\s*(?:\d|:)", re.I)


def identifier(value):
    return isinstance(value, str) and bool(_ID.fullmatch(value))


def valid_prompt(value):
    return bool(0 < len(value) <= MAX_PROMPT and value.strip()
                and all(c.isprintable() or c in "\r\n\t" for c in value)
                and not _SECRET.search(value) and not _REFERENCE.search(value))


def _named(rows, limit, width, keys):
    if not isinstance(rows, list) or not 1 <= len(rows) <= limit:
        return False
    ids, names = set(), set()
    for item in rows:
        if not isinstance(item, dict) or set(item) != keys:
            return False
        name, key = item["label"], item["key"]
        if (not identifier(key) or key in ids or not isinstance(name, str) or not 1 <= len(name) <= width
                or not name.isprintable() or name.strip() != name or key in name
                or "<" in name or ">" in name or _SECRET.search(name)):
            return False
        scope = item.get("kind", "")
        if scope not in ("", *KINDS) or (scope, name) in names:
            return False
        ids.add(key)
        names.add((scope, name))
    return True


def _options(key, values):
    if not isinstance(values, list) or not 1 <= len(values) <= 128:
        return False
    if key in ("transparent_background", "generate_audio"):
        if any(type(v) is not bool for v in values) or key == "generate_audio" and values != [False]:
            return False
    elif key == "duration":
        if any(type(v) is not int or not 0 < v <= 3600 for v in values):
            return False
    elif any(not isinstance(v, str) or not _OPTION.fullmatch(v) or "::" in v
             or _SECRET.search(v) for v in values):
        return False
    elif key == "video_mode" and values != ["frames"]:
        return False
    elif key == "aspect_ratio" and any(not re.fullmatch(r"[1-9]\d{0,3}:[1-9]\d{0,3}", v) for v in values):
        return False
    elif key == "resolution" and any(not re.fullmatch(r"[1-9]\d{0,4}(?:\.\d{1,2})?[KkPp]?", v)
                                     for v in values):
        return False
    return len(set(values)) == len(values)


def _model(item):
    kind, price, fields = item["kind"], item["price"], item["fields"]
    if (kind not in KINDS or " · " not in item["label"] or not isinstance(price, str) or len(price) > 128
            or not isinstance(fields, list) or not 2 <= len(fields) <= len(FIELDS)):
        return False
    rate = _RATE.fullmatch(price)
    if not rate or rate[2] and Decimal(rate[1]) > Decimal(rate[2]):
        return False
    keys = set()
    formats = {"png", "jpg", "jpeg", "webp"} if kind == "image" else {"mp4", "mov"}
    for row in fields:
        if not isinstance(row, dict) or set(row) != {"key", "label", "options"}:
            return False
        key = row["key"]
        if (not isinstance(key, str) or key not in FIELDS or key in keys or row["label"] != FIELDS[key]
                or not _options(key, row["options"])):
            return False
        if key == "output_format" and any(v.lower() not in formats for v in row["options"]):
            return False
        keys.add(key)
    if not {"aspect_ratio", "resolution"} <= keys:
        return False
    video = {"video_mode", "duration", "generate_audio"}
    if kind == "image":
        return not keys & video and rate[4] != "/s"
    return video <= keys and not keys & {"transparent_background", "quality", "variant"} and rate[4] == "/s"


def catalog(reply):
    return (isinstance(reply, dict) and set(reply) == {"version", "workflows", "models"}
            and identifier(reply["version"])
            and _named(reply["workflows"], 3, 160, {"key", "label"})
            and _named(reply["models"], 256, 280, {"key", "label", "kind", "price", "fields"})
            and all(map(_model, reply["models"])))


def expires(reply):
    return type(reply.get("expiresIn")) is int and 0 < reply["expiresIn"] <= 300


def quote(reply, model, workflow, selection):
    """Verify the server's quote without substituting a client-computed price."""
    if (not isinstance(reply, dict)
            or set(reply) != {"requestId", "price", "model_label", "workflow_label", "expiresIn"}
            or not identifier(reply["requestId"]) or not expires(reply)
            or reply["model_label"] != model["label"] or reply["workflow_label"] != workflow
            or not isinstance(reply["price"], str) or len(reply["price"]) > 256):
        return False
    rate, bill = _RATE.fullmatch(model["price"]), _PRICE.fullmatch(reply["price"])
    if not rate or not bill or bill[2] != rate[3]:
        return False
    seconds = rate[4] == "/s"
    if bool(bill[3]) != seconds or seconds and bill[3] != str(selection["params"].get("duration")):
        return False
    with localcontext() as context:
        context.prec = 300
        amount = Decimal(bill[1])
        return (Decimal(rate[1]) <= amount <= Decimal(rate[2] or rate[1])
                and amount * Decimal(bill[3] or "1") == Decimal(bill[4]))


def result_url(value):
    """Keep signed links out of URL parser caches. No navigation, DNS or fetching."""
    if not isinstance(value, str) or len(value) > 8192:
        return False
    match = _LINK.fullmatch(value)
    if not match or _UNSAFE.search(value) or _SECRET.search(value):
        return False
    labels = match[1].lower().split(".")
    return (len(labels) > 1 and labels[-1] not in
            ("local", "localhost", "internal", "home", "arpa", "onion", "lan", "localdomain")
            and bool(re.fullmatch("[a-z]{2,63}", labels[-1]))
            and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in labels))
