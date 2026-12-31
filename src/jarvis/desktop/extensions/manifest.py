"""Data-only manifests. Local actions can only substitute text into fixed templates."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata

from .. import VERSION

SAMPLE_MANIFEST = """{
  "schema": 1,
  "id": "local.report",
  "name": "Report",
  "version": "1.0.0",
  "template": "{title}\\n\\n{body}"
}"""
SAMPLE_MANIFEST_V2 = """{
  "schema": 2,
  "id": "local.handoff",
  "name": "工作交接",
  "version": "1.0.0",
  "min_jarvis": "2.15.0",
  "description": "选择一种格式，整理交接内容或待办事项。",
  "actions": [
    {
      "id": "brief",
      "name": "交接摘要",
      "template": "【{project}】\\n{summary}\\n{note}",
      "fields": [
        {"id": "project", "name": "项目", "required": true},
        {"id": "summary", "name": "进展", "required": true},
        {"id": "note", "name": "备注", "required": false}
      ]
    },
    {
      "id": "todo",
      "name": "待办事项",
      "template": "□ {task}（{owner}）",
      "fields": [
        {"id": "task", "name": "事项", "required": true},
        {"id": "owner", "name": "负责人", "required": true}
      ]
    }
  ]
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
INCOMPATIBLE = "此插件与当前 Jarvis 版本不兼容，请检查版本要求。"

_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}")
_LOCAL = re.compile(r"local\.[a-z][a-z0-9_-]{0,39}")
_ACTION = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_PROMPT = re.compile(r"token|secret|credential|authorization|cookie|pin_?code|one_?time_?code|"
                     r"^(?:otp|pin|pwd|auth|mfa|totp|cvv)$", re.I)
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


def _text(value, limit, *, multiline=False, blank=False, error=INVALID):
    require(isinstance(value, str) and len(value) <= limit and (blank or value.strip())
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
        require(not _PROMPT.search(name), INPUT)
        names[name] = dict(id=name, name=name, kind="text", placeholder="", filter="")
    require(1 <= len(names) <= 12)
    return list(names.values())


def _label(value, seen):
    _text(value, 64)
    key = unicodedata.normalize("NFKC", value).strip().casefold()
    require(key not in seen)
    require(not _PROMPT.search(key), INPUT)
    seen.add(key)


def _actions(items):
    require(isinstance(items, list) and 1 <= len(items) <= 8)
    ids, labels = set(), set()
    for action in items:
        require(isinstance(action, dict) and action.keys() == {"id", "name", "template", "fields"})
        key = action["id"]
        require(isinstance(key, str) and _ACTION.fullmatch(key) and key not in ids)
        reject_secrets(key)
        ids.add(key)
        _label(action["name"], labels)
        _text(action["template"], 8192, multiline=True)
        remaining = {field["id"] for field in _fields(action["template"])}
        fields = action["fields"]
        require(isinstance(fields, list) and len(fields) == len(remaining))
        names = set()
        for field in fields:
            require(isinstance(field, dict) and field.keys() == {"id", "name", "required"})
            require(isinstance(field["id"], str) and field["id"] in remaining
                    and type(field["required"]) is bool)
            remaining.remove(field["id"])
            _label(field["name"], names)


def parse(raw):
    data = decode(raw, MAX_MANIFEST)
    require(isinstance(data, dict) and type(data.get("schema")) is int and data["schema"] in (1, 2))
    required = {"id", "schema", "version", "name"}
    optional = {"description"}
    if data["schema"] == 1:
        required.add("template")
    else:
        required.update(("min_jarvis", "actions"))
        optional.add("max_jarvis")
    require(required <= data.keys() <= required | optional)
    require(isinstance(data["id"], str) and _LOCAL.fullmatch(data["id"]))
    _text(data["id"], 46)
    version(data["version"])
    _text(data["name"], 64)
    if "description" in data and data["description"] != "":
        _text(data["description"], 256)
    if data["schema"] == 1:
        _text(data["template"], 8192, multiline=True)
        _fields(data["template"])
    else:
        minimum = version(data["min_jarvis"])
        maximum = version(data["max_jarvis"]) if "max_jarvis" in data else None
        require(maximum is None or minimum <= maximum)
        _actions(data["actions"])
        current = version(VERSION)
        require(minimum <= current and (maximum is None or current <= maximum), INCOMPATIBLE)
    require(len(encode(data)) <= MAX_MANIFEST)
    return data


def describe(data):
    scopes = ["template.render"]
    if data["schema"] == 1:
        actions = [dict(id="render", name="生成文本", scopes=list(scopes), fields=_fields(data["template"]))]
    else:
        actions = [dict(action, scopes=list(scopes), fields=[
            dict(field, kind="text", placeholder="", filter="") for field in action["fields"]
        ]) for action in data["actions"]]
    return dict(data, description=data.get("description", ""), scopes=scopes, actions=actions)


def template_for(item, action):
    return item["template"] if item["schema"] == 1 else action["template"]


def fingerprint(item):
    # A grant is tied to the exact definition, including its capability set.
    if item["id"].startswith("local."):
        # Preserve existing grants. Schema 1's generated action label is UI copy.
        keys = ("schema", "id", "name", "version", "description", "scopes")
        if item["schema"] == 1:
            keys += ("template",)
        else:
            keys += ("min_jarvis", "actions")
            if "max_jarvis" in item:
                keys += ("max_jarvis",)
        item = {key: item[key] for key in keys}
    return hashlib.sha256(encode(item)).hexdigest()


def validate(item, action_id, values, grants):
    action = next((a for a in item["actions"] if a["id"] == action_id), None)
    require(action and action["scopes"] and isinstance(grants, list) and all(isinstance(s, str) for s in grants)
            and len(grants) == len(set(grants))
            and set(action["scopes"]) <= set(grants) <= set(item["scopes"]), DENIED)
    fields = {f["id"] for f in action["fields"]}
    required = {f["id"] for f in action["fields"] if f.get("required", True)}
    require(isinstance(values, dict) and required <= values.keys() <= fields, INPUT)
    for key, value in values.items():
        _text(value, 4096, multiline=item["id"].startswith("local."), blank=key not in required, error=INPUT)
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
