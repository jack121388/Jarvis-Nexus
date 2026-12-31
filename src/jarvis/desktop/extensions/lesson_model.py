"""Named, declarative lessons. Invocation chooses a saved lesson and never executes text."""
from __future__ import annotations

import re
import unicodedata

from ..i18n import tr
from .teaching_common import MAX_ROWS, SENSITIVE, TeachingError, parameters, safe_labels


MAX_HISTORY = 20
BAD_NAME = "名称请用 1 到 48 个字母、汉字、数字、空格、短横线或下划线。"
BAD_BATCH = "请按参数顺序填写，每行一组，用逗号分隔，最多 20 组。"
NO_MATCH = "请指明一个已保存的示范名称，或输入“上次教你的方法”。"
BAD_ARGUMENTS = "请用 参数名=值 指定每个参数，或在下方逐行填写。"
_INVALID = "操作参数无效"
_ASSIGN = re.compile(r"([a-zA-Z_][a-zA-Z_0-9]{0,31})\s*=\s*([0-9]{1,8}|on|off|@prev)\b")
_PREVIOUS = "@prev 仅可用于计算器，从第二组开始引用上一组的结果。该结果须为不超过八位的非负整数。"
_HEADER = "表头请填写全部参数名，每个参数只列一次。表头下方每行填写一组值。"
_COLUMNS = re.compile("[,，\t]")
REPEAT = re.compile(r"上次(?:教给?你)?的(?:方法|方式|做法|操作|步骤|流程)|"
                    r"(?a:\blast\s+(?:lesson|method|recipe|demonstration)\b)")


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


def new_parameter(steps, index):
    """A suggested name must not silently bind a number to another input."""
    used = {name.casefold() for name in parameters(steps)}
    while f"p{index}" in used:
        index += 1
    return "${p" + str(index) + "}"


def parameterized_steps(app, steps):
    """Replace literals in a validated copy. Preserve existing names and shared inputs."""
    from . import teaching

    template = teaching.validate(app, steps)
    safe_labels("", template)
    for index, step in enumerate(template, 1):
        if not step["value"] or step["value"].startswith("${"):
            continue
        # Equal literals need not have the same meaning. Sharing is explicit via the editor.
        step["value"] = new_parameter(template, index)
    return teaching.validate(app, template)


def parameterize(app, steps):
    """Turn a fully fixed demonstration into a template and a transient example."""
    template = parameterized_steps(app, steps)
    if parameters(steps):
        raise TeachingError(_INVALID)
    return template, ", ".join(step["value"] for step in steps if step["value"])


def checked(item):
    """Keep older records addressable for local deletion without displaying their labels."""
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


def approved(item):
    checked(item)
    safe_labels(item["name"], item["steps"])
    return item


def restricted(item):
    try:
        safe_labels(item["name"], item["steps"])
    except TeachingError:
        return True
    return False


def _bindings(line, names, switches=None):
    values = {}
    for pair in re.split(r"\s*,\s*|\s+(?=[a-zA-Z_]\w*\s*=)", line.strip()):
        if switches:
            key, separator, value = pair.partition("=")
            if separator and value.strip() in switches:
                pair = key + "=" + switches[value.strip()]
        match = _ASSIGN.fullmatch(pair)
        if not match or match[1] in values or match[1] not in names:
            raise TeachingError(BAD_ARGUMENTS)
        values[match[1]] = match[2]
    if set(values) != set(names):
        raise TeachingError(BAD_ARGUMENTS)
    return [values[name] for name in names]


def _columns(line):
    return [v.strip() for v in _COLUMNS.split(line)]


def prepare(app, steps, text):
    return prepare_with_references(app, steps, text)[0]


def prepare_with_references(app, steps, text):
    """Resolve every row before proposing any interaction with another application."""
    from . import teaching

    valid = teaching.validate(app, steps)
    safe_labels("", valid)
    names = parameters(valid)
    if len(text) > 8192 or not names and text.strip():
        raise TeachingError(BAD_BATCH)
    lines = text.strip(" \r\n").splitlines() if names else [""]
    switches = {} if app == "calculator" else {tr("开启"): "on", tr("关闭"): "off", "on": "on", "off": "off"}
    columns = None
    if names and lines and "=" not in lines[0] and "＝" not in lines[0]:
        first = _columns(lines[0])
        # A row of literal switches is data even for parameters called 'on' and 'off'.
        if any(key in names and key not in switches for key in first):
            if len(first) != len(names) or set(first) != set(names) or len(lines) < 2:
                raise TeachingError(_HEADER)
            columns = [first.index(name) for name in names]
            lines = lines[1:]
    if not 1 <= len(lines) <= MAX_ROWS:
        raise TeachingError(BAD_BATCH)
    rows, references = [], []
    for number, line in enumerate(lines, start=1):
        if "=" in line or "＝" in line:
            if columns is not None:
                raise RowError(_HEADER, number)
            try:
                values = _bindings(unicodedata.normalize("NFKC", line), names, switches)
            except TeachingError as exc:
                raise RowError(exc.key, number) from None
        else:
            values = _columns(line) if names else []
        if len(values) != len(names) or not all(values):
            raise RowError(BAD_BATCH, number)
        if columns is not None:
            values = [values[index] for index in columns]
        sources = tuple(key for key, value in zip(names, values) if value == "@prev")
        if sources:
            if app != "calculator" or not rows or not re.fullmatch(r"[0-9]{1,8}", rows[-1][1]):
                raise RowError(_PREVIOUS, number)
            values = [rows[-1][1] if value == "@prev" else value for value in values]
        if switches:
            values = [switches.get(value, value) for value in values]
        params = dict(zip(names, values))
        try:
            expected = teaching.evaluate(app, valid, params)
        except TeachingError as exc:
            raise RowError(exc.key, number) from None
        rows.append((params, expected))
        references.append(sources)
    return rows, references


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
    # A saved title can itself contain a last-taught phrase. Treat a quoted
    # title literally, but reject a conflicting alias outside the quotation.
    named = [i for i, item in enumerate(items) if _key(item["name"]) in quoted]
    context = quotes.sub(" ", folded) if named else folded
    if exact:
        candidates = exact
    elif (localized and localized in context or REPEAT.search(context)
          or "上次示范" in context or folded in ("上次", "last")):
        # A last-taught alias cannot silently win over a different named lesson.
        if named and named != [0]:
            raise TeachingError(NO_MATCH)
        if (quoted and not REPEAT.fullmatch(quoted[0])
                and quoted[0] not in (localized, "上次示范", _key(items[0]["name"]))):
            raise TeachingError(NO_MATCH)
        remaining = REPEAT.sub(" ", folded).replace("上次示范", " ")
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
    if "app" in items[index]:
        safe_labels(command)
    safe_labels(items[index]["name"], items[index]["steps"])
    names = parameters(items[index]["steps"])
    values = "\n".join(", ".join(_bindings(line, names)) for line in groups)
    if groups and "app" in items[index]:
        # Reject invalid invocations before offering to discard the user's current draft.
        prepare(items[index]["app"], items[index]["steps"], values)
    return index, values
