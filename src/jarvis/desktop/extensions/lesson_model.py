"""Named, declarative lessons. Invocation chooses a saved lesson and never executes text."""
from __future__ import annotations

import re
import unicodedata

from ..i18n import tr
from .teaching_common import PARAMETER, TeachingError


MAX_ROWS = 20
MAX_HISTORY = 20
BAD_NAME = "名称请用 1 到 48 个字母、汉字、数字、空格、短横线或下划线。"
BAD_BATCH = "请按参数顺序填写，每行一组，用逗号分隔，最多 20 组。"
NO_MATCH = "请指明一个已保存的示范名称，或输入“上次教你的方法”。"
BAD_ARGUMENTS = "请用 参数名=值 指定每个参数，或在下方逐行填写。"
_INVALID = "操作参数无效"
SENSITIVE = "示范名称和参数不能包含密码、密钥或验证码。"
_SECRET = re.compile(
    r"密码|密钥|口令|验证码|配对码|私钥|安全码|passw(?:or)?d|passphrase|passcode|"
    r"(?:private|api)[ _-]?key|(?:access|refresh)[ _-]?token|one[ _-]?time[ _-]?code|"
    r"(?:^|[ _-])(?:otp|totp|mfa|2fa|pin|pwd|secret|token|cvv|credential)(?=$|[ _-]|\d)", re.I,
)
_ASSIGN = re.compile(r"([a-zA-Z_][a-zA-Z_0-9]{0,31})\s*=\s*([0-9]{1,8}|on|off)\b")


class RowError(TeachingError):
    def __init__(self, key, row):
        super().__init__(key)
        self.row = row


def _key(value):
    return unicodedata.normalize("NFKC", value).casefold()


def name_of(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 48
            or value.strip() != value or not any(c.isalpha() for c in value)
            or any(c not in " _-" and unicodedata.category(c)[0] not in "LMN" for c in value)
            or re.search(r"(?:^| )(?:sk-|gh[pousr]_|xox[baprs]-|github_pat_)|[a-z0-9_-]{36}", _key(value))
            or _key(value) in ("上次教你的方法", "上次", "last", "last lesson")):
        raise TeachingError(BAD_NAME)
    return _key(value)


def parameters(steps):
    result = []
    for step in steps:
        match = PARAMETER.fullmatch(step["value"])
        if match and match[1] not in result:
            result.append(match[1])
    return result


def safe_labels(name, steps=()):
    # Check deliberately entered labels, never inspect an external text field.
    if any(_SECRET.search(_key(label)) for label in (name, *parameters(steps))):
        raise TeachingError(SENSITIVE)


def checked(item):
    from . import teaching

    if (set(item) != {"name", "app", "steps", "history"} or type(item["history"]) is not list
            or len(item["history"]) > MAX_HISTORY or not isinstance(item["app"], str)):
        raise TeachingError(_INVALID)
    name_of(item["name"])
    steps = teaching.validate(item["app"], item["steps"])
    if steps != item["steps"]:
        raise TeachingError(_INVALID)
    for record in item["history"]:
        if (type(record) is not list or len(record) != 4 or not all(type(n) is int for n in record[:3])
                or not 0 <= record[0] < 2**32 or not 0 <= record[1] <= record[2] <= MAX_ROWS
                or not record[2] or record[3] not in ("done", "failed", "cancelled")
                or record[3] == "done" and record[1] != record[2]):
            raise TeachingError(_INVALID)
    return item


def _bindings(line, names):
    values = {}
    for pair in re.split(r"\s*,\s*|\s+(?=[a-zA-Z_]\w*\s*=)", line.strip()):
        match = _ASSIGN.fullmatch(pair)
        if not match or match[1] in values or match[1] not in names:
            raise TeachingError(BAD_ARGUMENTS)
        values[match[1]] = match[2]
    if set(values) != set(names):
        raise TeachingError(BAD_ARGUMENTS)
    return [values[name] for name in names]


def prepare(app, steps, text):
    """Resolve every row before proposing any interaction with another application."""
    from . import teaching

    valid = teaching.validate(app, steps)
    safe_labels("", valid)
    names = parameters(valid)
    if len(text) > 8192 or not names and text.strip():
        raise TeachingError(BAD_BATCH)
    lines = text.strip().splitlines() if names else [""]
    if not 1 <= len(lines) <= MAX_ROWS:
        raise TeachingError(BAD_BATCH)
    switches = {tr("开启"): "on", tr("关闭"): "off", "on": "on", "off": "off"}
    rows = []
    for number, line in enumerate(lines, start=1):
        if "=" in line or "＝" in line:
            try:
                values = _bindings(unicodedata.normalize("NFKC", line), names)
            except TeachingError as exc:
                raise RowError(exc.key, number) from None
        else:
            values = [v.strip() for v in re.split("[,，\t]", line)] if names else []
        if len(values) != len(names) or not all(values):
            raise RowError(BAD_BATCH, number)
        if app != "calculator":
            values = [switches.get(value, value) for value in values]
        params = dict(zip(names, values))
        try:
            expected = teaching.evaluate(app, valid, params)
        except TeachingError as exc:
            raise RowError(exc.key, number) from None
        rows.append((params, expected))
    return rows


def resolve(items, text):
    """Recognize an unambiguous lesson name or last-taught reference, plus named values."""
    phrase = unicodedata.normalize("NFKC", text.strip()).rstrip(".。!！")
    if not items or not phrase or len(phrase) > 512 or not phrase.isprintable():
        raise TeachingError(NO_MATCH)
    command = phrase
    groups = []
    if "=" in phrase:
        first = _ASSIGN.search(phrase)
        if not first:
            raise TeachingError(BAD_ARGUMENTS)
        command = phrase[:first.start()].rstrip(" ,")
        groups = phrase[first.start():].split(";")
        if len(groups) > MAX_ROWS:
            raise TeachingError(BAD_BATCH)
    if any(c in command for c in "/\\;|$\x60<>") or "&&" in command:
        raise TeachingError(BAD_ARGUMENTS)
    folded = command.casefold()
    localized = _key(tr("上次教你的方法")).strip()
    if "=" in command:
        raise TeachingError(BAD_ARGUMENTS)
    quotes = re.compile(r'[“「《"]([^”」》"]+)[”」》"]')
    quoted = quotes.findall(folded)
    if len(quoted) > 1 or any(c in quotes.sub("", folded) for c in '“「《"”」》'):
        raise TeachingError(NO_MATCH)
    exact = [i for i, item in enumerate(items) if folded == _key(item["name"])]
    if exact:
        candidates = exact
    elif (localized and localized in folded or "上次教你的方法" in folded
          or "上次示范" in folded or folded in ("上次", "last")
          or re.search(r"\blast lesson\b", folded)):
        # A last-taught alias cannot silently win over a different named lesson.
        if quoted and quoted[0] not in (localized, "上次教你的方法", "上次示范", "last lesson", _key(items[0]["name"])):
            raise TeachingError(NO_MATCH)
        remaining = folded.replace("上次教你的方法", " ").replace("上次示范", " ").replace("last lesson", " ")
        if localized:
            remaining = remaining.replace(localized, " ")
        if any(re.search(r"(?<![a-z0-9_])" + re.escape(_key(row["name"])) + r"(?![a-z0-9_])", remaining)
               for row in items[1:]):
            raise TeachingError(NO_MATCH)
        candidates = [0]
    else:
        candidates = []
        for i, item in enumerate(items):
            key = _key(item["name"])
            pattern = r"(?<![a-z0-9_])" + re.escape(key) + r"(?![a-z0-9_])"
            if (key in quoted if quoted else re.search(pattern, folded)):
                candidates.append(i)
    if len(candidates) != 1:
        raise TeachingError(NO_MATCH)
    index = candidates[0]
    safe_labels(items[index]["name"], items[index]["steps"])
    names = parameters(items[index]["steps"])
    return index, "\n".join(", ".join(_bindings(line, names)) for line in groups)
