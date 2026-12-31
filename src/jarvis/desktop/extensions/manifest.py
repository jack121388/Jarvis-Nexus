"""Data-only manifests. A local definition has exactly one built-in text operation."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata

SAMPLE_MANIFEST = """{
  "schema": 1,
  "id": "local.report",
  "name": "Report",
  "version": "1.0.0",
  "template": "{title}\\n\\n{body}"
}"""
MAX_MANIFEST = 16 * 1024
MAX_RESULT = 64 * 1024
MAX_WIRE = 160 * 1024
MAX_WORKBOOK = 4 << 20
INVALID = "插件清单无效，请检查格式、版本和模板变量。"
INPUT = "请检查插件参数，勿输入密码、密钥或验证码。"
DENIED = "插件未启用或未获所需权限。"
FAILED = "插件运行失败，请检查参数后重试。"
TOO_LONG = "插件结果过长，请缩短输入。"
CHANGED = "插件或版本已变化，请重新核对。"

_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}")
_LOCAL = re.compile(r"local\.[a-z][a-z0-9_-]{0,39}")
_SLOT = re.compile(r"\{\{|\}\}|\{([A-Za-z][A-Za-z0-9_]{0,31})\}|[{}]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")
# Do not create credential prompts or save obvious secrets in imported text.
_SECRET = re.compile(
    r"(?:jarvis|otpauth)://|-----BEGIN [A-Z ]*PRIVATE KEY|密码|口令|密钥|验证码|配对码|"
    r"(?:passw(?:or)?d|passphrase|passcode|private[_ -]?key|api[_ -]?key|access[_ -]?token|"
    r"refresh[_ -]?token|client[_ -]?secret)|"
    r"(?:authorization|cookie|token|secret|pin|otp|pwd)['\" ]{0,4}[:=]|"
    r"\bbearer\s+\S+|[a-z][a-z0-9+.-]{0,15}://[^/\s:@]+:[^/\s@]+@|"
    r"eyJ[a-z0-9_=-]{5,}\.[a-z0-9_=-]{5,}\.[a-z0-9_=-]{5,}|"
    r"(?:sk-(?:proj-)?|gh[pousr]_|github_pat_|glpat-|xox[baprs]-|AKIA|ASIA)[a-z0-9_-]{12,}", re.I)


class PluginError(Exception):
    """A fixed application message suitable for translation. Never include input."""


def require(test, error=INVALID):
    if not test:
        raise PluginError(error)


def _unique(items):
    result = dict(items)
    require(len(result) == len(items))
    return result


def encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"),
                      sort_keys=True, allow_nan=False).encode("utf-8")


def decode(raw, limit):
    try:
        if isinstance(raw, str) and len(raw) <= limit:
            raw = raw.encode("utf-8")
        require(isinstance(raw, bytes) and len(raw) <= limit)
        return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    except (ValueError, RecursionError, OverflowError):
        raise PluginError(INVALID) from None


def version(value):
    require(isinstance(value, str) and _VERSION.fullmatch(value))
    return tuple(map(int, value.split(".")))


def reject_secrets(value):
    require(not _SECRET.search(unicodedata.normalize("NFKC", value)), INPUT)


def _text(value, limit, *, multiline=False, error=INVALID):
    require(isinstance(value, str) and len(value) <= limit and value.strip()
            and not _CONTROL.search(value) and (multiline or value.isprintable()), error)
    reject_secrets(value)


def _fields(template):
    names = {}
    count = 0
    for token in _SLOT.finditer(template):
        name = token[1]
        if name is None:
            require(len(token[0]) == 2)
            continue
        count += 1
        require(count <= 64)
        require(not re.search(r"token|secret|credential|authorization|cookie|pin_?code|one_?time_?code|"
                              r"^(?:otp|pin|pwd|auth|mfa|totp|cvv)$", name, re.I), INPUT)
        names[name] = dict(id=name, name=name, kind="text", placeholder="", filter="")
    require(1 <= len(names) <= 12)
    return list(names.values())


def parse(raw):
    data = decode(raw, MAX_MANIFEST)
    required = {"id", "schema", "version", "name", "template"}
    require(isinstance(data, dict) and required <= data.keys() <= required | {"description"})
    require(type(data["schema"]) is int and data["schema"] == 1)
    require(isinstance(data["id"], str) and _LOCAL.fullmatch(data["id"]))
    _text(data["id"], 46)
    version(data["version"])
    _text(data["name"], 64)
    if "description" in data and data["description"] != "":
        _text(data["description"], 256)
    _text(data["template"], 8192, multiline=True)
    _fields(data["template"])
    require(len(encode(data)) <= MAX_MANIFEST)
    return data


def describe(data):
    scopes = ["template.render"]
    action = dict(id="render", name="生成文本", scopes=list(scopes), fields=_fields(data["template"]))
    return dict(data, description=data.get("description", ""), scopes=scopes, actions=[action])


def fingerprint(item):
    # A grant is tied to the exact definition, including its capability set.
    if item["id"].startswith("local."):
        # UI copy may evolve independently of a saved template.
        item = {key: item[key] for key in ("schema", "id", "name", "version", "template", "description", "scopes")}
    return hashlib.sha256(encode(item)).hexdigest()


def validate(item, action_id, values, grants):
    action = next((a for a in item["actions"] if a["id"] == action_id), None)
    require(action and action["scopes"] and isinstance(grants, list) and all(isinstance(s, str) for s in grants)
            and set(action["scopes"]) <= set(grants) <= set(item["scopes"]), DENIED)
    require(isinstance(values, dict) and values.keys() == {f["id"] for f in action["fields"]}, INPUT)
    for value in values.values():
        _text(value, 4096, multiline=item["id"].startswith("local."), error=INPUT)
    require(len(encode(values)) <= MAX_RESULT, INPUT)
    return action


def destination(action, value):
    # This separate, host-only argument never crosses the plugin pipe.
    if action.get("save") == ".xlsx":
        _text(value, 4096, error=INPUT)
    else:
        require(value is None, INPUT)


def render(template, values):
    # Replace literal tokens once. No format specifications, lookups or recursion.
    text = _SLOT.sub(lambda token: values[token[1]] if token[1] else token[0][0], template)
    require(len(text.encode("utf-8")) <= MAX_RESULT, TOO_LONG)
    return text
