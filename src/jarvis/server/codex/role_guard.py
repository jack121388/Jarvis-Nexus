"""Filter private role echoes before publishing a Codex event."""

import json
import re


_HIDDEN = "含敏感信息，已隐藏"
_ALIAS = "jarvis_staff_"
_ROUTING = re.compile(_ALIAS + r"(?:[0-9a-f]{24})?")
_ROLE = re.compile(_ALIAS + r"[0-9a-f]{24}", re.ASCII | re.I)
_PARTIAL = re.compile(_ALIAS + r"[0-9a-f]{0,23}\Z", re.ASCII | re.I)
_MARKERS = (
    "【Jarvis 员工岗位指令", "【Jarvis 自定义指令】",
    "仅在本轮处理匹配的工作时采用以下员工偏好",
    "以下 JSON 是仅供本次子任务使用的岗位偏好数据",
    "本轮派工时只让匹配的子 Agent 使用其私有岗位偏好",
)
_KEYS = ('"岗位指令"', '"偏好设备"', '"偏好工具"')
_KEY = r'"(?:岗位指令|偏好设备|偏好工具)"\s*'
_FIELD = re.compile(_KEY + r':\s*["\[]')
_PENDING = re.compile(_KEY + r'(?::\s*)?\Z')
_NAME = re.compile(r'"姓名"\s*:\s*"')
_DETAIL = re.compile(r'"(?:专长|职责)"\s*:\s*"')
_CONTROL = frozenset(("id", "threadId", "turnId", "itemId", "requestId", "parentId", "agent", "peer",
                      "status", "kind", "type", "op", "operation", "device", "delivery", "concealed"))


def _literals(guidance):
    # Read the actual one-line payload, never a JSON-looking line in a reply.
    start = guidance.find("{")
    if start < 0:
        return
    try:
        fields, end = json.JSONDecoder().raw_decode(guidance, start)
    except (ValueError, RecursionError):
        return
    if not isinstance(fields, dict):
        return
    if fields.keys() - {"姓名"}:
        source = guidance[start:end]
        yield source
        yield json.dumps(source, ensure_ascii=False)[1:-1]
        for ascii_only in (False, True):
            yield json.dumps(fields, ensure_ascii=ascii_only)
            yield json.dumps(fields, ensure_ascii=ascii_only, separators=(",", ":"))
    for key in ("岗位指令", "专长"):
        text = fields.get(key)
        if not isinstance(text, str):
            continue
        parts = text.splitlines() if key == "岗位指令" else re.split("[,，、;；|\n]+", text)
        for part in (text, *parts):
            value = part.strip()
            # A shared name, a tool or a short specialty is ordinary public text.
            # Technical names can contain punctuation, e.g. Node.js and REST API.
            short_term = value.isascii() and (key == "专长" or value.isalpha())
            if len(value) < (12 if short_term else 6):
                continue
            if value in (fields.get("姓名"), fields.get("岗位")):
                continue
            yield value
            escaped = json.dumps(value, ensure_ascii=False)[1:-1]
            yield escaped
            yield escaped.replace("【", "\\u3010").replace("】", "\\u3011")
            yield json.dumps(value)[1:-1]


def _boundary(text, literals):
    """Earliest suffix that could become a private literal in the next delta."""
    end = len(text)
    for word in literals:
        start = max(0, len(text) - len(word) + 1)
        while start < end:
            start = text.find(word[0], start, end)
            if start < 0:
                break
            if word.startswith(text[start:]):
                end = start
                break
            start += 1
    return end


class RoleGuard:
    """One turn's literal matches. No process-wide cache of private patterns."""

    def __init__(self, profiles=()):
        self._words = _MARKERS + tuple(dict.fromkeys(
            word for _, guidance in profiles for word in _literals(guidance)
        ))

    def blocked(self, text: str) -> bool:
        if not text or text == _HIDDEN:
            return False
        if "_" in text and _ROLE.search(text):
            return True
        if '"' in text and (_FIELD.search(text) or "{" in text and _NAME.search(text) and _DETAIL.search(text)):
            return True
        return any(word in text for word in self._words)

    def public(self, text: str) -> str:
        return _HIDDEN if self.blocked(text) else text

    def filter(self, text: str, *, final=False) -> str:
        """Return a safe prefix. Retain the omitted suffix for the next call.

        On a hit, replace the whole item and ignore subsequent deltas. A final
        authoritative snapshot must be checked as one complete value.
        """
        if self.blocked(text):
            return _HIDDEN
        if final or not text:
            return text
        end = _boundary(text, self._words + _KEYS)
        tail = text[-len(_ALIAS):].lower()
        end = min(end, len(text) - len(tail) + _boundary(tail, (_ALIAS,)))
        if pending := _PARTIAL.search(text, max(0, len(text) - len(_ALIAS) - 23)):
            end = min(end, pending.start())
        if '"' in text and (pending := _PENDING.search(text)):
            end = min(end, pending.start())
        return text[:end]

    def _value(self, value):
        if isinstance(value, str):
            return self.public(value)
        if isinstance(value, dict):
            return self.clean("", value)
        if isinstance(value, (list, tuple)):
            items = [self._value(item) for item in value]
            if any(a is not b for a, b in zip(items, value)):
                return tuple(items) if isinstance(value, tuple) else items
        return value

    def clean(self, kind: str, data: dict) -> dict:
        """Filter projected event fields without modifying the source snapshot.

        Only exact child routing handles bypass filtering. Their consumer
        resolves and removes them before publishing or persisting the child.
        """
        changes = {}
        for key, value in data.items():
            if key in _CONTROL:
                continue
            if kind == "subagent" and key == "role" and isinstance(value, str) and _ROUTING.fullmatch(value):
                continue
            if kind == "agent_tool" and key == "tool" and isinstance(value, dict):
                clean = self.clean("tool", value)
            elif kind in ("diff", "proposed") and key == "text" and value == _HIDDEN:
                clean = ""
            else:
                clean = self._value(value)
            if clean is not value:
                changes[key] = clean
        if not changes:
            return data
        result = {**data, **changes}
        if kind == "subagent":
            if "role" in changes:
                # Revoked roles stay anonymous. An empty role would let the
                # ordinary name allocator attach an unrelated employee.
                result["role"] = _ALIAS
            for key in ("name", "model"):
                if key in changes:
                    result[key] = ""
            if changes.keys() - {"name", "model", "role"}:
                result.update(redacted=True, task=_HIDDEN, activity=_HIDDEN, result="", events=[])
                for key in ("peer", "peerAt", "report", "completionPreview", "device", "verifiedResult"):
                    result.pop(key, None)
        elif kind == "tool":
            result.update(outputHidden=True, output=_HIDDEN)
            result.pop("outputTruncated", None)
            if changes.keys() - {"output"}:
                result.update(commandHidden=True, command=_HIDDEN, label=_HIDDEN)
                for key in ("action", "actionTarget", "cwd", "commandTruncated"):
                    result.pop(key, None)
                if "paths" in result:
                    result.update(paths=[], pathCount=0)
        elif kind in ("diff", "proposed") and "text" in changes:
            result["text"] = ""
        if "questions" in changes:
            result["questions"] = []
        return result
