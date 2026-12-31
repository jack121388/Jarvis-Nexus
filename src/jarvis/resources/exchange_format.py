"""Closed, data-only workflow format shared by desktop and server.

Version 1 carries no free-form strings. A null parameter must be provided
locally, never substituted from a file, expression or environment variable.
"""
from graphlib import CycleError, TopologicalSorter
import json
import re
import unicodedata


_INVALID = "工作流分享文件无效或版本不受支持"
NAME_ERROR = "工作流名称请勿包含账号、凭据、链接或本机路径。"
_ROLES = ("windows", "mac", "server")
_TRIGGERS = {
    "manual": (), "once": ("at",), "interval": ("seconds",),
    "daily": ("time", "offset", "zone"), "weekly": ("time", "offset", "zone", "days"),
    "device": ("role", "state"), "file": ("role", "path", "mode"), "task": ("task",),
    "metric": ("role", "metric", "op", "percent"), "github": ("repo", "branch"),
}
_SECRET = re.compile(
    r"(?i)://|^\s*(?:\\\\|//)|-----BEGIN [A-Z0-9 ]*PRIVATE KEY|"
    r"(?:password|passwd|passcode|passphrase|pwd|token|secret|api[-_ ]?key|access[-_ ]?key|authorization|"
    r"cookie|session[-_ ]?id|private[-_ ]?key|credentials?|otp|\bpin|验证码|密码|密钥|口令|令牌|"
    r"配对码|授权码|私钥|凭证)(?:\s*['\"])?\s*[:=]|"
    r"\b(?:bearer|basic|password|passcode|api[_-]?key|token|secret|otp)\s+[a-z0-9_+./=-]{6,}|"
    r"\b(?:pin|otp|passcode)\s+\d{4,}|"
    r"(?:密码|密钥|口令|令牌|验证码|私钥|配对码|授权码)(?:\s*(?:为|是|[0-9]{4,})|\s+[\w+/=-]{4,})|"
    r"(?<![a-z0-9])(?:gh[pousr]_|github_pat_|glpat-|sk-|sk_(?:live|test)_|xox[baprs]-|AIza)[a-z0-9_-]{8,}|"
    r"(?-i:(?:AKIA|ASIA)[A-Z0-9]{16})|"
    r"eyJ[a-z0-9_-]{6,}\.[a-z0-9_-]{4,}\.[a-z0-9_-]{4,}|"
    r"[^\s/\\:@]{1,64}:[^\s/\\@]{1,128}@"
)
_PRIVATE_NAME = re.compile(
    r"(?i)(?:\b(?:account|username|user|email|login)|账号|帐号|账户|用户名|\b用户|邮箱)(?:\s*['\"])?\s*[:=]|"
    r"[^\s/\\@]+@[^\s/\\@]+|[a-z]:[/\\]|/(?:users|home|root)/|"
    # Recognize delimited paths while preserving titles such as CI/CD and 1/2.
    r"(?:^|[\s:=,;({\[<\"'“‘「『【、])(?:/|\\\\)(?=\S)|"
    r"(?:~|%[a-z_]\w*%|\$(?:\{[a-z_]\w*\}|(?:env:)?[a-z_]\w*))[/\\](?=\S)|"
    r"(?<![a-z0-9])[a-f0-9]{32,}(?![a-z0-9])"
)


def safe_binding(value):
    """Reject common accidental pastes before upload as well as on receipt."""
    return (type(value) is str and len(value) <= 2048 and value.isprintable()
            and not _SECRET.search(unicodedata.normalize("NFKC", value)))


def safe_name(value):
    """Keep account and host details out of titles without rejecting path inputs."""
    return safe_binding(value) and not _PRIVATE_NAME.search(unicodedata.normalize("NFKC", value))


def _check(condition):
    if not condition:
        raise ValueError(_INVALID)


def _trigger(t):
    _check(type(t) is dict and type(t.get("kind")) is str)
    kind = t["kind"]
    _check(kind in _TRIGGERS and t.keys() == {"kind", *_TRIGGERS[kind]})
    if "role" in t:
        _check(t["role"] in _ROLES)
    if kind == "device":
        _check(t["role"] != "server" and t["state"] in ("online", "offline"))
    elif kind == "metric":
        _check(t["metric"] in ("cpu", "gpu", "memory", "disk", "battery")
               and t["op"] in ("gt", "lt", "gte", "lte")
               and type(t["percent"]) is int and 1 <= t["percent"] <= 100)
    elif kind == "file":
        _check(t["mode"] in ("change", "settled") and t["path"] is None)
    elif kind == "github":
        _check(t["repo"] is None and t["branch"] is None)
    elif kind == "task":
        _check(t["task"] in (None, ""))
    elif kind == "once":
        _check(t["at"] is None)
    elif kind == "interval":
        _check(type(t["seconds"]) is int and 60 <= t["seconds"] <= 31536000)
    elif kind in ("daily", "weekly"):
        _check(all(t[k] is None for k in ("time", "offset", "zone")))
        if kind == "weekly":
            days = t["days"]
            _check(type(days) is list and 1 <= len(days) <= 7
                   and all(type(d) is int and 0 <= d <= 6 for d in days)
                   and days == sorted(set(days)))


def _step(step):
    _check(type(step) is dict and step.keys() == {"id", "role", "action", "params", "needs"})
    action, role, p = step["action"], step["role"], step["params"]
    _check(type(p) is dict and (role in _ROLES or role == "auto" and action == "health"))
    if action in ("backup", "sync"):
        _check(p.keys() == {"source", "target", "destination"} and p["target"] in _ROLES
               and p["source"] is None and p["destination"] is None)
    elif action == "verify":
        _check(p in ({"path": None}, {"path": None, "sha256": None}))
    elif action in ("build", "test"):
        _check((p.keys() == {"recipe", "root"} or
                p.keys() == {"recipe", "root", "fetch"} and p["fetch"] == "github")
               and p["root"] is None
               and p["recipe"] in ("python-" + action, "cmake-" + action))
    elif action == "service":
        _check(role == "server" and p.keys() == {"service", "operation"}
               and p["service"] == "jarvis-server" and p["operation"] in ("health", "restart"))
    else:
        _check(not p and (action == "health" or action == "notify" and role == "server"))


def check_package(package):
    """Validate the exact envelope, bounded graph, and every leaf before use."""
    _check(type(package) is dict and package.keys() == {"format", "version", "trigger", "steps"})
    _check(package["format"] == "jarvis.workflow" and type(package["version"]) is int
           and package["version"] == 1)
    _trigger(package["trigger"])
    steps = package["steps"]
    _check(type(steps) is list and 1 <= len(steps) <= 24)
    graph = {}
    for index, step in enumerate(steps, 1):
        _step(step)
        if "fetch" in step["params"]:
            _check(package["trigger"]["kind"] == "github")
        key, needs = step["id"], step["needs"]
        _check(key == f"s{index}" and type(needs) is list and len(needs) < len(steps)
               and all(type(item) is str for item in needs) and len(set(needs)) == len(needs))
        graph[key] = needs
    _check(sum(map(len, graph.values())) <= 96
           and all(set(needs) <= graph.keys() for needs in graph.values()))
    try:
        TopologicalSorter(graph).prepare()
    except CycleError:
        raise ValueError(_INVALID) from None
    return package


def _unique(pairs):
    result = dict(pairs)
    _check(len(result) == len(pairs))
    return result


def loads_package(raw):
    """Parse bounded UTF-8 bytes from a file or plain text from the clipboard."""
    try:
        _check(type(raw) in (bytes, str) and len(raw) <= 262144)
        data = raw.encode("utf-8") if type(raw) is str else raw
        _check(len(data) <= 262144)
        return check_package(json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique))
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise ValueError(_INVALID) from None
