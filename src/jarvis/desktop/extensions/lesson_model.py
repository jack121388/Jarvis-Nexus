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


def prepare(app, steps, text):
    """Resolve every row before proposing any interaction with another application."""
    from . import teaching

    valid = teaching.validate(app, steps)
    names = parameters(valid)
    if len(text) > 8192:
        raise TeachingError(BAD_BATCH)
    lines = text.strip().splitlines() if names else [""]
    if not 1 <= len(lines) <= MAX_ROWS:
        raise TeachingError(BAD_BATCH)
    switches = {tr("开启"): "on", tr("关闭"): "off", "on": "on", "off": "off"}
    rows = []
    for number, line in enumerate(lines, start=1):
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
    values = {}
    if "=" in phrase:
        first = _ASSIGN.search(phrase)
        if not first:
            raise TeachingError(BAD_ARGUMENTS)
        command = phrase[:first.start()].rstrip(" ,")
        tail = phrase[first.start():]
        for pair in re.split(r"\s*,\s*|\s+(?=[a-zA-Z_]\w*\s*=)", tail):
            match = _ASSIGN.fullmatch(pair)
            if not match or match[1] in values:
                raise TeachingError(BAD_ARGUMENTS)
            values[match[1]] = match[2]
    folded = command.casefold()
    localized = _key(tr("上次教你的方法")).strip()
    if "=" in command:
        raise TeachingError(BAD_ARGUMENTS)
    exact = [i for i, item in enumerate(items) if folded == _key(item["name"])]
    if exact:
        candidates = exact
    elif (localized and localized in folded or "上次教你的方法" in folded
          or "上次示范" in folded or folded in ("上次", "last")
          or re.search(r"\blast lesson\b", folded)):
        candidates = [0]
    else:
        quoted = re.findall(r'[“「《"]([^”」》"]+)[”」》"]', folded)
        candidates = []
        for i, item in enumerate(items):
            key = _key(item["name"])
            pattern = r"(?<![a-z0-9_])" + re.escape(key) + r"(?![a-z0-9_])"
            if (key in quoted if quoted else re.search(pattern, folded)):
                candidates.append(i)
    if len(candidates) != 1:
        raise TeachingError(NO_MATCH)
    index = candidates[0]
    names = parameters(items[index]["steps"])
    if values and set(names) != set(values):
        raise TeachingError(BAD_ARGUMENTS)
    return index, ", ".join(values[name] for name in names) if values else ""
