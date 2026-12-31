"""Project the current conversation and the shared agent feed into one office."""

import re
from dataclasses import dataclass, field

from ...agent_names import MAX_AVATAR
from ..i18n import labels, tr
from ..services._task_state import run_activity, turn_badge
from .load import overloaded


@dataclass(frozen=True)
class Device:
    key: str
    name: str
    theme: int
    online: bool
    load: tuple = ()

    @property
    def overloaded(self):
        return self.online and overloaded(self.load)


@dataclass(frozen=True)
class Worker:
    key: str
    name: str
    device: str
    status: str
    text: str
    updated: float
    peer: str = ""
    peer_at: float = 0.0
    turn: str = ""
    started: float = 0.
    assigned_name: bool = False
    avatar: int = 0
    employee_id: str = ""
    observed_device: bool = False


@dataclass(frozen=True)
class Snapshot:
    chat: str
    devices: tuple[Device, ...]
    workers: tuple[Worker, ...]
    boss: str
    reports: tuple[Worker, ...] = ()
    busy: bool = False
    turn: str = ""
    receiving: bool = False
    thinking: bool = False
    endings: tuple[Worker, ...] = ()
    origin: tuple = ()
    withheld: frozenset = frozenset()
    _checked: frozenset = field(default_factory=frozenset, compare=False, repr=False)
    withdrawals: frozenset = field(default_factory=frozenset, repr=False)
    _tracked_turns: frozenset = field(default_factory=frozenset, compare=False, repr=False)
    _forms: frozenset = field(default_factory=frozenset, repr=False)


_SLOTS = labels({"windows": "Windows", "server": "服务器 · 公共区", "mac": "Mac"})
_ACTIVE = ("pending", "running", "waiting")
_STATES = {
    "pending": "正在启动", "running": "正在执行", "waiting": "等待输入或批准",
    "done": "已完成", "error": "执行失败", "stopped": "已停止", "unknown": "状态未知",
}
_ACTIONS = {
    "command": "运行命令", "files": "编辑文件", "search": "搜索网页",
    "agent": "协作任务", "context": "压缩上下文", "image": "处理图片",
    "mcp": "调用工具", "tool": "调用工具",
}
_OPERATIONS = {
    "spawnAgent": "启动子任务", "sendInput": "补充子任务指令", "resumeAgent": "恢复子任务",
    "wait": "等待子任务", "closeAgent": "关闭子任务", "sendMessage": "发送协作消息",
    "followupTask": "继续子任务", "interruptAgent": "中断子任务", "listAgents": "查看子任务",
}
_READS = ("读取文件", "搜索内容", "列出目录")
_IMAGES = ("查看图片", "生成图片")
_ACTIVITIES = {*_STATES.values(), *_ACTIONS.values(), *_READS, *_IMAGES}

# Overhead text is visible without opening a chat. Decline unsafe excerpts
# as a whole, including their Markdown destinations and hidden prefixes.
_PRIVATE = re.compile(
    r"(?i)[\x00\ud800-\udfff]|含敏感信息，已隐藏|-----BEGIN |"
    r"<(?:system|developer|instructions|environment_context|jarvis_delegation)\b|"
    r"【(?:工作环境|我保存的记忆|Jarvis 自定义指令|本次请求|Jarvis 强制派发规则)】|"
    r"(?:^|\n)\s*(?:system|developer|prompt|instructions|系统提示词|提示词)\s*[:：]|"
    r"(?:password|passwd|api[_. -]?key|secret|token|authorization|cookie|bearer|private[_. -]?key|"
    r"密码|密钥|令牌|口令|验证码)[\"' ]{0,4}[:=：]|\bbearer\s+\S+|"
    r"\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|eyJ|AKIA)[\w-]{8,}|"
    r"""[a-z]:[/\\]|\\\\|(?:^|[\s(\[<:=：'"‘“（])(?:~|\.\.?)?/[\w.-]|"""
    r"(?:file|jarvis|otpauth)://|https?://\S*[?@]|(?<![\w.-])[\w.-]+[/\\][\w.-]+(?:[/\\]|\.\w)|"
    r"[/\\](?:home|root|users|etc|private|tmp|var|mnt|opt|usr|srv|volumes|appdata)[/\\]|"
    r"(?<!\w)(?:\.env|\.ssh|id_rsa|id_ed25519)\b|--(?:token|password|secret|api-key)\s+"
)


def _public(item):
    return (isinstance(item, dict) and item.get("isSecret", False) is False
            and item.get("visibility") not in ("private", "hidden", "secret", "internal")
            and not any(item.get(flag) for flag in ("moderation", "hidden", "isHidden", "private", "isPrivate")))


def _caption(text):
    if isinstance(text, str) and text.strip() and not _PRIVATE.search(text):
        return text
    return ""


def _activity(row, caption=_caption):
    # Only translate protocol labels. Preserve the worker's actual public
    # commentary verbatim. Never consult task, command, output or prompt.
    text = "" if row["status"] == "waiting" else caption(row.get("activity"))
    if not text:
        return tr(_STATES[row["status"]])
    if text in _ACTIVITIES:
        return tr(text)
    if match := re.fullmatch(r"编辑 ([0-9]+) 个文件", text):
        return tr("编辑 {} 个文件", match[1])
    return text


def _working(turn):
    tools = turn.get("tools")
    for tool in reversed(tools) if isinstance(tools, list) else ():
        if (not _public(tool) or tool.get("status") != "running"
                or tool.get("commandHidden") or tool.get("outputHidden")):
            continue
        kind = tool.get("kind")
        if kind == "command" and tool.get("action") in _READS:
            return tr(tool["action"])
        if kind == "image" and tool.get("label") in _IMAGES:
            return tr(tool["label"])
        if kind == "agent" and isinstance(tool.get("operation"), str):
            return tr(_OPERATIONS.get(tool["operation"], _ACTIONS["agent"]))
        return tr(_ACTIONS.get(kind, "调用工具")) if isinstance(kind, str) else tr("调用工具")
    return ""


def _devices(online, connected, order=(), loads=None):
    # Only workspace roles get employee seats. A heartbeat key is not a
    # registration. View-only screens have a separate authenticated shelf.
    peers = online if isinstance(online, dict) else {}
    devices = []
    for theme, (key, name) in enumerate(_SLOTS.items()):
        present = connected and (key == "server" or peers.get(key) is True)
        devices.append(Device(key, name, theme, present, loads.get(key, ()) if present and loads else ()))
    # The room order is cosmetic. Keep each original theme, key and route.
    if order:
        ranks = {key: i for i, key in enumerate(order) if key in _SLOTS}
        devices.sort(key=lambda d: ranks.get(d.key, len(order)))
    return tuple(devices)


_LIST_ITEM = re.compile(r"^(?:[-*+•]|\d{1,9}[.)])\s+")


def _rows(items):
    return (item for item in items if _public(item)) if isinstance(items, list) else ()


def _form_line(line):
    return _LIST_ITEM.sub("", line.strip()).strip("*`")


def _fingerprint(text):
    lines = tuple(_form_line(line) for line in text.splitlines() if line.strip())
    return hash(lines[0]), hash(lines)


def _forms(request):
    # An RPC can expire without a receipt. Remember only process-local
    # fingerprints of the public form, never the options or a user's input.
    titles, blocks = [], []
    for question in _rows(request.get("questions")):
        title = _caption(question.get("question"))
        if title:
            choices = tuple(label for opt in _rows(question.get("options"))
                            if (label := _caption(opt.get("label"))))
            titles.append(title)
            blocks.append("\n".join((title, *choices)))
    if len(titles) > 1:
        blocks.extend(("\n".join(titles), "\n".join(blocks)))
    return frozenset(map(_fingerprint, (*titles, *blocks)))


def _submitted(title, turn, answered, queue):
    for receipt in _rows(turn.get("replies")):
        for item in _rows(receipt.get("items")):
            question = item.get("question")
            if isinstance(question, str) and title == question.strip():
                return True
    # Standalone async forms are submitted as "title\nanswer" steering
    # messages. Compare only the prefix, gated by this turn's task journal.
    if answered:
        prefix = title + "\n"
        for group in (turn.get("steers"), queue):
            for item in _rows(group):
                if group is queue and item.get("status") != "steering":
                    continue
                message = item.get("text")
                if (not item.get("files") and isinstance(message, str)
                        and len(message) > len(prefix) and message.startswith(prefix)):
                    return True
    return False


def _closed_question(text, turn, forms, answered, queue):
    if not isinstance(text, str) or not text or not (forms or turn.get("replies") or answered):
        return False
    # Check only the heading on a long streaming reply. A matching form
    # requires the original choices too, so a new report can quote the title.
    start = text.lstrip()
    end = start.find("\n")
    title = _form_line(start if end < 0 else start[:end])
    if not title:
        return False
    key = hash(title)
    if any(first == key for first, _ in forms):
        return _fingerprint(text) in forms
    # A fresh view has only the submitted titles. Require a full heading
    # and an optional list, never a substring in a later update.
    if not _submitted(title, turn, answered, queue):
        return False
    tail = start.rstrip().splitlines()[1:]
    return (all(_LIST_ITEM.match(line.strip()) for line in tail if line.strip())
            or len(tail) >= 2 and all(line.strip() for line in tail))


def _reply(turn, forms=(), answered=False, queue=()):
    # Only the public reply, plan and commentary shown by the conversation
    # reader. Never fall back to an assignment, a user prompt or tool output.
    if not _public(turn):
        return ""
    for key in ("answer", "proposed"):
        text = turn.get(key)
        if isinstance(text, str) and text.strip():
            return _caption(text)
    if turn.get("state") == "running" and (operation := _working(turn)):
        return operation
    progress = turn.get("progress")
    for step in reversed(progress) if isinstance(progress, list) else ():
        if (_public(step) and step.get("kind") in (None, "message", "commentary", "progress")
                and step.get("phase") in (None, "commentary", "partial_answer")
                and step.get("role") in (None, "assistant")):
            if text := _caption(step.get("text")):
                # Never rewind past an expired question to an older report.
                return "" if _closed_question(text, turn, forms, answered, queue) else text
    return ""


def snapshot(session, feed, receiving=False, *, order=(), loads=None, previous=None) -> Snapshot:
    """Read only the selected chat. The feed itself spans all projects."""
    data = session.data
    binding = getattr(session, "_binding", None)
    api = getattr(session, "api", None)
    locked = (getattr(session, "authorization_lost", False) or getattr(session, "_closed", False)
              or getattr(api, "_closed", False) or getattr(session, "missing_project", False)
              or not getattr(api, "token", True)
              or hasattr(session, "_identity") and (not binding or binding != session._identity(data)))
    connected = session.online and not locked
    devices = _devices({} if locked else data.get("online"), connected, order, loads)
    chat = session.cid
    if not connected or not chat or getattr(session, "switching_editor", False) or getattr(session, "loading", False):
        return Snapshot("", devices, (), "", receiving=bool(connected and receiving))
    selected = session.chat()
    if (not selected or not _public(selected) or selected.get("id", chat) != chat
            or selected.get("project", getattr(session, "pid", None)) != getattr(session, "pid", None)):
        return Snapshot("", devices, (), "")

    turns = data["turns"]
    latest = turns[-1] if turns else {}
    if selected.get("latestTurn") and selected["latestTurn"] != latest.get("id"):
        latest = {"id": selected["latestTurn"]}
        receiving = True
    if not _public(latest) or latest.get("chat", chat) != chat:
        return Snapshot("", devices, (), "")
    turn = latest.get("id", "")
    running = latest.get("state") == "running"
    phase = turn_badge(session, selected, latest, chat) if latest.get("state") else None
    busy = running and not phase
    thinking = False
    connection = id(api), getattr(session, "connection_epoch", 0)
    forms = frozenset()
    if (turn and previous and previous.chat == chat and previous.turn == turn
            and previous.origin[:2] == connection):
        forms = previous._forms
    request = data.get("question")
    if (phase and phase.key == "waiting" and _public(request) and request.get("id")
            and request["id"] == selected.get("waitingId")):
        forms |= _forms(request)
    task = selected.get("taskState")
    answered = (busy and turn and selected.get("latestTurn") == turn and selected.get("status") == "running"
                and _public(task) and task.get("turn") == turn and task.get("status") == "running"
                and task.get("code") == "answered" and task.get("submitted") is True)
    queue = data.get("queue")
    # A provider can stream the form before it declares the commentary
    # phase. Exclude that placeholder from the streaming indicator too.
    if (not phase and latest.get("state") != "done"
            and _closed_question(latest.get("answer"), latest, forms, answered, queue)
            and _caption(latest["answer"])):
        latest = dict(latest, answer="")
    boss = "" if phase else _reply(latest, forms, answered, queue)
    if phase:
        boss = tr("等待输入或批准") if phase.key == "waiting" else phase.detail
    elif running and not boss:
        activity = run_activity(latest)
        boss, thinking = activity.label, activity.thinking and not receiving
    elif not boss and latest.get("state") in ("done", "stopped", "error"):
        # A protected response can still have a public terminal state.
        boss = tr(_STATES[latest["state"]])
    connected_feed = feed.available and not feed.error and feed.s is session
    if connected_feed and hasattr(feed, "current"):
        connected_feed = feed.current(session)
    origin = (*connection, getattr(feed, "generation", 0), connected_feed)
    # The main reply can stream much faster than the roster. Reuse only
    # exact strings that passed the excerpt filter in this office. Never
    # cache a rejected string, visibility decision or entire feed record.
    same_office = previous and previous.chat == chat and previous.origin == origin
    known_text = previous._checked if same_office else ()
    checked = set()

    def caption(text):
        if isinstance(text, str) and (text in known_text or text in checked or _caption(text)):
            checked.add(text)
            return text
        return ""

    known = set(data.get("turnIds") or ()) | {turn}
    hidden = {item["id"] for item in turns if not _public(item) or item.get("chat", chat) != chat}
    # The agent list is bounded, so an absent worker may still have a
    # pending visit. An explicit removal from the chat's full history,
    # however, must also withdraw that turn's queued words and portraits.
    tracked = set(previous._tracked_turns) if same_office else set()
    if "turnIds" in data:
        hidden.update(tracked - known)
        if same_office and previous.turn and previous.turn not in known:
            hidden.add(previous.turn)
    tracked.difference_update(hidden)
    withheld = {(key, "") for key in hidden}
    withdrawals = frozenset()
    rows = []
    if connected_feed:
        # A turn can be withdrawn and followed up between two polls. Keep
        # its opaque marker separate from the *current* row's visibility.
        withdrawals = frozenset(getattr(feed, "withdrawals", ()))
        for row in feed.agents:
            if row["chat"] != chat or row["turn"] in hidden:
                continue
            if "turnIds" in data and row["turn"] not in known:
                withheld.add((row["turn"], ""))
                continue
            if row.get("redacted", False) is not False or not _public(row):
                withheld.add((row["turn"], row["id"]))
                continue
            rows.append(row)
        if withheld:
            rows = [row for row in rows if (row["turn"], row["id"]) not in withheld]
        tracked.update(row["turn"] for row in rows)
    active = {(row["turn"], row["id"]) for row in rows if row["status"] in _ACTIVE}
    completed = {(row["turn"], row["id"]) for row in rows if row["status"] == "done"}
    keys = {device.key for device in devices}
    targets = {turn["id"]: turn.get("target") for turn in turns}
    workers, reports, endings = [], [], []
    for row in rows:
        key, status = row["id"], row["status"]
        peer = row.get("peer", "")
        # A nested result can arrive in the same poll as its recipient's
        # completion. Keep that address only for a confirmed same-turn report.
        delivered = row.get("peerAt") and (row["turn"], peer) in completed
        if peer != "boss" and (peer == key or ((row["turn"], peer) not in active and not delivered)):
            peer = ""
        if status in _ACTIVE:
            text = _activity(row, caption)
            destination = workers
        elif status == "done":
            # Keep the public result even after the server's brief signal
            # expires. The stage decides which completions are new.
            # One speech bubble shows one excerpt. Keep numbering in the
            # agent's full result, where the rest of the list is visible.
            # A top-level preview supplies the words only. Leave the contact
            # and delivery time to the verified report above.
            result = caption(row.get("report") or row.get("completionPreview"))
            # List markers may run straight into an opening CJK quote.
            # Preserve decimal numbers and version strings in actual text.
            text = re.sub(r"^\d{1,9}[.)](?:\s+(?=\S)|(?=[「『“]))", "", result, count=1)
            destination = reports
        elif status in ("error", "stopped", "unknown"):
            text, destination, peer = tr(_STATES[status]), endings, ""
        else:
            continue
        # The sending desktop (turn.device) can differ from both the default
        # target and the actual tool's device. Never infer one from free text.
        device = row.get("device")
        observed = isinstance(device, str) and device in keys
        if not observed:
            device = targets.get(row["turn"])
        if not isinstance(device, str) or device not in keys:
            device = "server"
        name = caption(row["name"]) or caption(row["role"]) or tr("子 Agent")
        assigned_name = bool(row.get("alias") and name == row["alias"])
        if not assigned_name and name == "子 Agent " + key[:6]:
            name = tr("子 Agent") + " " + key[:6]
        employee = row.get("employeeId")
        if not assigned_name or not isinstance(employee, str) or not re.fullmatch("[0-9a-f]{32}", employee):
            employee = ""
        avatar = row.get("avatar")
        if not employee or type(avatar) is not int or not 1 <= avatar <= MAX_AVATAR:
            avatar = 0
        destination.append(Worker(key, name, device, status, text, row["updated"],
                                  peer, row.get("peerAt", 0.0) if peer else 0.0, row["turn"],
                                  row.get("started") or 0., assigned_name, avatar, employee, observed))
    return Snapshot(chat, devices, tuple(workers), boss, tuple(reports), busy, turn,
                    receiving, thinking, tuple(endings), origin, frozenset(withheld),
                    _checked=frozenset(checked), withdrawals=withdrawals, _tracked_turns=frozenset(tracked),
                    _forms=forms)
