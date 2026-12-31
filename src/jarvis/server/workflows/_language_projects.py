"""Closed, clause-scoped project requests. Never search for paths on a host."""

from __future__ import annotations

from dataclasses import dataclass
import re

from ..values import require
from ._language_phrases import UNSUPPORTED, canonical
from ._language_time import calendar_token
from ._step_paths import child, native, path


_SINGLE = "每个工作流只能有一个触发条件，请拆开描述"
_TRIGGER = "请说明一个触发条件，例如每天早上九点，或选择手动触发"
_ROLE = "请为每个步骤明确选择一台设备"
_SCOPE = "请为每个项目写明执行设备、用双引号标出的绝对路径，以及 Python 或 CMake 方案"
_ORDER = "请用“然后”说明同步后的步骤，或用“同时”分开两台设备上的独立操作"
_OUTPUT = "请在接收设备上构建或测试同步的项目。项目路径应为目标目录加上源目录名。"
_DEVICES = ("windows", "mac")
_ACTIONS = ("build", "test")
_PIPELINES = (("build",), ("test",), _ACTIONS)
_RECIPES = ("python", "cmake")
# A control character is impossible in a caller's input. Positions remain
# attached to the corresponding clauses through tokenization and splitting.
SLOT = "\0"
_PROJECT = re.compile(r"构建|编译|测试|(?<![a-z])(?:compile|build|ctest|tests?|testing)(?![a-z])", re.I)
_SYNC = re.compile(r"同步|(?<![a-z])sync(?:hroni[sz]e)?(?![a-z])", re.I)
_WINDOWS = re.compile(r"微软电脑|(?<![a-z])win(?:dows)?(?![a-z])", re.I)
_MAC = re.compile(r"苹果电脑|(?<![a-z])mac(?:os|book)?(?![a-z])", re.I)
_MANUAL = re.compile(r"手(?:动|工)(?:触发|运行|执行)?|manual(?:ly)?(?: trigger)?(?![a-z])", re.I)
_SKIP = re.compile(r"[\s,、]+|请帮我|请|帮我|麻烦|please(?![a-z])", re.I)
_TIME_LINK = re.compile(r"(?:at|on|every|and)\s+", re.I)
_WEEK_DAY = re.compile(r"(?:mon|tues|wednes|thurs|fri|satur|sun)days?", re.I)


@dataclass(frozen=True)
class Project:
    role: str
    root: str
    recipe: str
    actions: tuple[str, ...]


@dataclass(frozen=True)
class Plan:
    trigger: str
    projects: tuple[Project, ...]
    notify: bool
    transfer: tuple[str, dict] | None = None


def _start(text):
    """Consume a single leading manual/calendar clause, never any action words."""
    pos = 0
    words = []
    while pos < len(text):
        skip = _SKIP.match(text, pos)
        if skip:
            pos = skip.end()
            continue
        manual = _MANUAL.match(text, pos)
        if manual:
            require(not words, _SINGLE)
            return "手动", text[manual.end():].lstrip(" ,:、")
        term = calendar_token(text, pos)
        if not term:
            link = _TIME_LINK.match(text, pos)
            if not link:
                break
            name = link[0].strip().lower()
            term = calendar_token(text, link.end())
            if not term and name == "on":
                break  # "every morning at nine on Windows ..."
            require(term, _SINGLE)
            if name == "and":
                require(words and _WEEK_DAY.fullmatch(words[-1]) and _WEEK_DAY.fullmatch(term[1]), _SINGLE)
            if name == "every":
                require(term[1] in ("工作日", "周末") or _WEEK_DAY.fullmatch(term[1]), _SINGLE)
        pos, word, _ = term
        if word in ("to", "through"):
            require(words and _WEEK_DAY.fullmatch(words[-1]) and _WEEK_DAY.match(text[pos:].lstrip()), _SINGLE)
        words.append(word)
    require(words, _TRIGGER)
    require(all(sum(word.startswith(term) for word in words) <= 1 for term in ("每天", "工作日", "周末")), _SINGLE)
    return " ".join(words), text[pos:].lstrip(" :")


# Keep conjunctions and path slots that the general one-action vocabulary
# deliberately drops. No free-form strings, commands or conditions are ignored.
_WORDS = (
    ("slot", SLOT),
    ("comma", r"[,、。]|[.](?=\s)"),
    ("windows", r"微软电脑|windows|win"),
    ("mac", r"苹果电脑|mac(?:os|book)?"),
    ("target", r"目标设备|接收设备|目标端|there|the target device"),
    ("copy", r"同步的项目|synced project|synchronized project"),
    ("synced", r"同步(?:成功|完成)?后|after (?:the )?sync (?:completes|succeeds|finishes)"),
    ("then", r"然后|接着|随后|再|之后|后|接下来|(?:and )?then|next|after that|afterwards|followed by"),
    ("sync", r"(?:单向)?同步|sync(?:hroni[sz]e)?"),
    ("to", r"到|至|->|to|into|onto"),
    ("from", r"从|from"),
    ("python", r"python"),
    ("cmake", r"cmake"),
    ("ctest", r"ctest"),
    ("build", r"构建|编译|build|compile"),
    ("test", r"(?:单元)?测试|(?:unit )?tests?|testing"),
    ("parallel", r"并行(?:执行|运行)?|同时|分别|与此同时|in parallel|simultaneously|concurrently|meanwhile|while"),
    ("also", r"并且?|以及"),
    ("and", r"和|与|及|and"),
    ("both", r"(?:等|待)?(?:二者|两者|两个(?:步骤|项目|任务)|两台设备|双方|全部|都|均)(?:都|均|全部)?"
             r"(?:成功完成|完成|成功|结束|通过)(?:之?后|时|(?=再|通知|汇报|报告|提醒))|"
             r"(?:after|once|when|if) (?:both|all)(?: (?:steps|projects|tasks|devices))? "
             r"(?:have |are )?(?:succeed(?:ed)?|finish(?:ed)?|completed?|done|pass(?:ed)?)(?: successfully)?"),
    ("done", r"(?:成功完成|完成|成功|结束|通过)(?:之?后|时|(?=再|通知|汇报|报告|提醒))|"
             r"on success|if successful|after success|"
             r"(?:after|once|when|if) (?:it |they |the workflow )?(?:succeeds?|finishes?|completes?|done|successful)"),
    ("notify", r"(?:向我|给我)?(?:发送通知|通知|提醒|告知|汇报|报告|发消息)(?:我)?(?:工作流)?(?:结果|状态)?|告诉我|"
               r"notify(?: me)?|report(?: the)?(?: results?| status| success)?(?: to me)?|"
               r"send (?:me )?a notification|let me know"),
    ("source", r"源目录|source (?:folder|directory|path)"),
    ("dest", r"(?:目标|父)目录|(?:destination|parent|target) (?:folder|directory|path)"),
    ("noun", r"(?:本地)?项目(?:目录|路径|下)?|目录|文件夹|路径|"
             r"(?:local )?project(?: folder| directory)?|directory|folder|path|it"),
    ("first", r"先|first"),
    ("filler", r"请帮我|请|帮我|将|把|让|由|负责|在|的|上|用|使用|通过|执行|运行|进行|做|自动|"
               r"please|on|the|my|a|using|with|in|at|run(?:ning)?|do|automatically"),
)
_TOKENS = tuple((name, re.compile(r"(?:" + pattern + r")(?!(?<=[a-z])[a-z])", re.I))
                for name, pattern in _WORDS)


def _tokens(text):
    result = []
    pos = 0
    text = text.rstrip(" 。.！!")
    while pos < len(text):
        if text[pos].isspace():
            pos += 1
            continue
        for word, pattern in _TOKENS:
            match = pattern.match(text, pos)
            if match:
                pos = match.end()
                if word != "filler":
                    result.extend(("cmake", "test") if word == "ctest" else (word,))
                break
        else:
            raise ValueError(UNSUPPORTED)
    return result


def _notice(tokens):
    """A result notification is a terminal join, never an interposed action."""
    if "notify" not in tokens:
        return False, False
    require(tokens.count("notify") == 1, UNSUPPORTED)
    gate = ""
    if tokens[-1] in ("both", "done"):
        gate = tokens.pop()
    require(tokens and tokens.pop() == "notify", UNSUPPORTED)
    require(tokens and tokens[-1] != "parallel", _ORDER)
    connector = False
    while tokens and tokens[-1] in ("comma", "both", "done", "also", "and", "then"):
        word = tokens.pop()
        if word in ("both", "done"):
            require(not gate, UNSUPPORTED)
            gate = word
        elif word != "comma":
            require(not connector, UNSUPPORTED)
            connector = True
    return True, gate == "both"


def _one(words, choices):
    found = [item for item in words if item in choices]
    require(len(found) <= 1, _SCOPE)
    return found[0] if found else ""


def _actions(words):
    return tuple(item for item in words if item in _ACTIONS)


def _branch(words, paths, *, target="", output="", recipe=""):
    """Scope every verb to a local project, also checking repeated references."""
    actions = _actions(words)
    require(actions in _PIPELINES and words.count("slot") == len(paths), _ORDER)
    role = ""
    group = []
    for word in [*words, "end"]:
        if word == "comma" and not set(group).intersection(_ACTIONS):
            continue
        if word not in ("then", "and", "also", "comma", "end"):
            group.append(word)
            continue
        action = _one(group, _ACTIONS)
        require(action and all(item in (*_DEVICES, *_ACTIONS, *_RECIPES, "target", "slot", "noun", "copy")
                               for item in group), _SCOPE)
        require("copy" not in group or target, _SCOPE)
        device = _one(group, (*_DEVICES, "target"))
        if device == "target":
            require(target, _ROLE)
            device = target
        require(not role or not device or device == role, _ROLE)
        role = role or device
        schemes = set(group).intersection(_RECIPES)
        require(len(schemes) <= 1 and (not recipe or not schemes or recipe in schemes), _SCOPE)
        recipe = recipe or next(iter(schemes), "")
        require(group.count("slot") <= 1, _SCOPE)
        group = []
    require(role and recipe and (paths or output), _SCOPE)
    roots = {path(role, value) for value in paths}
    require(len(roots) <= 1, _SCOPE)
    root = next(iter(roots), output)
    require(not target or (role == target and root == output), _OUTPUT)
    return Project(role, root, recipe, actions)


def _chain(words, paths, start, notify):
    require(words.count("sync") == words.count("to") == 1 and "then" in words, _ORDER)
    split = words.index("then")
    transfer = words[:split]
    require("to" in transfer and "sync" in transfer and len(paths) >= 2, _SCOPE)
    i = transfer.index("to")
    left, right = transfer[:i], transfer[i + 1:]
    require("sync" in left and left.count("slot") == right.count("slot") == 1
            and left.count("from") <= 1 and left.count("first") <= 1
            and all(item in (*_DEVICES, *_RECIPES, "sync", "from", "slot", "noun", "source", "first")
                    for item in left)
            and all(item in (*_DEVICES, "slot", "noun", "dest") for item in right), _SCOPE)
    role, target = _one(left, _DEVICES), _one(right, _DEVICES)
    require(role and target and role != target, _ROLE)
    source, dest = path(role, paths[0]), path(target, paths[1])
    output = child(target, dest, native(role, source).name)
    project = _branch(words[split + 1:], paths[2:], target=target, output=output, recipe=_one(left, _RECIPES))
    return Plan(start, (project,), notify, (role, dict(source=source, target=target, destination=dest)))


def _branches(words, paths, start, notify, both):
    require(len(paths) == 2 and words.count("parallel") <= 1, _SCOPE)
    explicit = "parallel" in words
    require(explicit or both, _ORDER)
    if words and words[0] == "parallel":
        words.pop(0)
    if words and words[-1] == "parallel":
        words.pop()
    separators = ("parallel",) if "parallel" in words else ("and", "comma")
    # A separator must split the two device/path clauses. Never reinterpret
    # a bare 并/then between devices as permission to run them independently.
    require(2 <= len(_actions(words)) <= 4, _ORDER)
    splits = [i for i, item in enumerate(words) if item in separators and words[:i].count("slot") == 1
              and _actions(words[:i]) in _PIPELINES and _actions(words[i + 1:]) in _PIPELINES]
    require(len(splits) == 1, _ORDER)
    i = splits[0]
    first = _branch(words[:i], paths[:1])
    second = _branch(words[i + 1:], paths[1:])
    require(first.role != second.role, _ROLE)
    return Plan(start, (first, second), notify)


def parse(text, paths):
    """Return None only for requests outside the multi-device project grammar."""
    if "github" in text.lower():
        return None
    text = canonical(text)
    if not _PROJECT.search(text) or not (_SYNC.search(text) or _WINDOWS.search(text) and _MAC.search(text)):
        return None
    require(len(paths) <= 4 and not any(re.search(r'[;"“”「」『』«»„$|\x60<>]|&&', p) for p in paths), _SCOPE)
    start, body = _start(text)
    words = _tokens(body)
    notify, both = _notice(words)
    # Merge punctuation around explicit boundaries and “完成后，再…”.
    boundaries = ("then", "done", "synced", "parallel", "and", "also")
    trimmed = []
    for i, word in enumerate(words):
        if word == "comma" and (i and words[i - 1] in boundaries
                               or i + 1 < len(words) and words[i + 1] in boundaries):
            continue
        if word == "synced":
            # It must refer to the actual transfer, never an unstated event.
            require("sync" in trimmed and "then" not in trimmed, _ORDER)
            word = "then"
        if word == "then" and trimmed and trimmed[-1] == "then":
            continue
        trimmed.append("then" if word == "done" else word)
    if "sync" in words:
        return _chain(trimmed, paths, start, notify)
    return _branches(trimmed, paths, start, notify, both)
