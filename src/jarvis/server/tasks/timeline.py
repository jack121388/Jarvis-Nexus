"""Read-only, bounded activity history from the existing operation journals."""

import json
import re

from ..codex.agents import restricted
from ..values import require


_ID = re.compile("[0-9a-f]{32}")
_PREFIX = re.compile("[0-9a-f]{4,32}")
_ROLES = ("server", "mac", "windows", "")
_STATES = ("queued", "running", "waiting_device", "waiting_user", "paused",
           "failed", "completed", "cancelled", "unknown")
_CODES = {
    "status": ("accepted", "started", "offline", "online", "question", "answered",
               "paused", "resumed", "failed", "completed", "cancelled", "interrupted",
               "uncertain", "review", "unbound", "steered", "recovered"),
    "tool": ("command", "read", "list", "search", "files", "mcp", "tool", "agent", "image",
             "imageView", "imageGeneration", "context", "spawnAgent", "sendInput", "resumeAgent",
             "wait", "closeAgent", "sendMessage", "followupTask", "interruptAgent", "listAgents"),
    "agent": ("agent",),
    "checkpoint": ("submitted", "confirmed", "pausing", "cancelling", "checking", "continued", "restarted"),
    "plan": ("plan",),
}
_BAD_FILTER = "时间线筛选条件无效"
_BAD_EVENT = "无法读取操作记录"
# Paths are the only variable text in this feed. Accept ordinary relative
# names only. An absolute path contributes at most its final component.
_PART = re.compile(r"[\w.+-]{1,128}")
_SENSITIVE = re.compile(
    r"(?i)password|passwd|secret|credential|token|auth(?:orization)?|cookie|bearer|"
    r"(?:api|private|access|signing)[_-]?key|session[_-]?id|(?:^|/)\.(?:env|netrc|npmrc|"
    r"pypirc|ssh|aws|gnupg)|id_(?:rsa|dsa|ecdsa|ed25519)|\.(?:pem|p12|pfx|key|kdbx|jks)(?:$|\.)|"
    r"(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|eyJ|AKIA)[\w-]{6,}|[a-z0-9_-]{36,}|"
    r"(?:^|[./_-])(?:otp|pwd|passcode|totp|mfa|2fa|pin)(?:$|[./_-]|\d)|"
    r"密码|密碼|密钥|密鑰|私钥|私鑰|口令|令牌|验证码|驗證碼|授权码|授權碼"
)


def _path(change):
    if (not isinstance(change, dict) or restricted(change)
            or change.get("op") not in ("add", "update", "delete")):
        return None
    path = change.get("path")
    if not isinstance(path, str) or not 0 < len(path) <= 1024 or not path.isprintable():
        return None
    path = path.replace("\\", "/")
    if path.startswith("//") or "://" in path or _SENSITIVE.search(path):
        return None
    absolute = path.startswith("/") or re.match("[A-Za-z]:/", path)
    if absolute:
        path = path.rsplit("/", 1)[-1]
    elif path.startswith("./"):
        path = path[2:]
    if (len(path) > 200 or any(part in (".", "..") or not _PART.fullmatch(part)
                               for part in path.split("/"))):
        return None
    return dict(op=change["op"], path=path, shortened=bool(absolute) or change.get("shortened") is True)


def _files(item):
    changes = item.get("paths")
    if not isinstance(changes, list):
        return [], 0
    count = item.get("pathCount")
    if type(count) is not int or not len(changes) <= count < 2**31:
        count = len(changes)
    return [entry for change in changes[:20] if (entry := _path(change))], count


def _hidden(tool):
    return (restricted(tool) or tool.get("commandHidden") or tool.get("outputHidden")
            or tool.get("label") == "含敏感信息，已隐藏")


def _encode(paths, count):
    if not count:
        return ""
    return json.dumps(dict(paths=paths, pathCount=count), ensure_ascii=False, separators=(",", ":"))


def file_summary(tool):
    """Called by Tasks before writing an event. Never parse commands or diffs."""
    if (not isinstance(tool, dict) or _hidden(tool) or tool.get("kind") != "files"
            or tool.get("status") not in ("done", "completed")):
        return ""
    return _encode(*_files(tool))


def _saved(files):
    if isinstance(files, str) and 0 < len(files) <= 6144:
        try:
            saved = json.loads(files)
        except (ValueError, RecursionError):
            return [], 0
        if isinstance(saved, dict) and not _hidden(saved):
            return _files(saved)
    return [], 0


def clean_summary(files):
    """Re-validate public path metadata without returning arbitrary stored JSON."""
    return _encode(*_saved(files))


def _event(row):
    seq, at, task, chat, turn, kind, status, role, agent, code, files = row
    require(type(seq) is int and 0 < seq < 2**53 and type(at) in (int, float)
            and 0 <= at <= 253402300799 and all(isinstance(x, str) for x in (task, chat, turn, agent))
            and _ID.fullmatch(task) and _ID.fullmatch(chat)
            and (not turn or _ID.fullmatch(turn)) and (not agent or _ID.fullmatch(agent))
            and kind in _CODES and status in _STATES and role in _ROLES, _BAD_EVENT)
    if code not in _CODES[kind]:
        code = "unknown"
    paths, count = [], 0
    if code == "files" and status == "completed":
        paths, count = _saved(files)
    return dict(seq=seq, at=at, task=task, chat=chat, turn=turn, kind=kind, status=status,
                role=role, agent=agent, code=code, files=paths, fileCount=count)


class Timeline:
    """Each journal keeps ownership of its retention and deletion rules."""

    def __init__(self, store):
        self.store = store

    def handle(self, device, req, *, authorize=None):
        require(device in ("mac", "windows", "dev") and isinstance(req, dict)
                and req.get("action") == "list", _BAD_FILTER)
        mixed = "includeRuns" in req
        extra = {"includeRuns", "kind", "cursor", "eventRoles"} if mixed else {"before"}
        require(req.keys() <= {"action", "start", "end", "device", "chat", "task", "limit"} | extra,
                _BAD_FILTER)
        limit, before = req.get("limit", 60), req.get("before", 0)
        start, end = req.get("start", 0), req.get("end", 253402300800)
        role, chat, task = (req.get(k, "") for k in ("device", "chat", "task"))
        require(type(limit) is int and 1 <= limit <= 100 and type(before) is int and 0 <= before < 2**53
                and type(start) in (int, float) and type(end) in (int, float) and 0 <= start < end <= 253402300800
                and role in (*_ROLES, "unknown") and isinstance(chat, str) and (not chat or _ID.fullmatch(chat))
                and isinstance(task, str) and (not task or _PREFIX.fullmatch(task)), _BAD_FILTER)

        # Legacy readers seek by sequence even across clock changes.
        # Include children of a selected turn as well as an exact agent task.
        supported = ",".join("?" for _ in _CODES)
        clauses, params = [f"kind IN ({supported})", "at>=?", "at<?"], [*_CODES, start, end]
        if before:
            clauses.append("seq<?")
            params.append(before)
        if role:
            clauses.append("role=?")
            params.append("" if role == "unknown" else role)
        if chat:
            clauses.append("chat=?")
            params.append(chat)
        if task:
            clauses.append("(task GLOB ? OR turn GLOB ?)")
            params.extend((task + "*", task + "*"))

        if mixed:
            from ._timeline_query import page

            require(req["includeRuns"] is True and device in ("mac", "windows") and callable(authorize)
                    and ("eventRoles" not in req or req["eventRoles"] is True), _BAD_FILTER)
            return page(self.store, device, authorize, req, clauses, params, limit)

        sql = ("SELECT seq,at,task,chat,turn,kind,status,role,agent,code,files FROM task_events WHERE "
               + " AND ".join(clauses) + " ORDER BY seq DESC LIMIT ?")
        with self.store.lock:
            rows = self.store.db.execute(sql, (*params, limit + 1)).fetchall()
        return dict(items=[_event(row) for row in rows[:limit]], more=len(rows) > limit)
