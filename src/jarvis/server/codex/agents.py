"""Project public subagent activity from one Codex turn and its descendants."""

import hashlib
import re
import shlex
import time
from collections import OrderedDict


_STATES = {
    "pendingInit": "pending", "running": "running", "completed": "done",
    "interrupted": "stopped", "errored": "error", "shutdown": "stopped", "notFound": "unknown",
}
_LABELS = {
    "pending": "正在启动", "running": "正在执行", "waiting": "等待输入或批准",
    "done": "已完成", "error": "执行失败", "stopped": "已停止", "unknown": "状态未知",
}
_FINAL = {"done", "error", "stopped"}
_LIFECYCLE = {"started": "running", "completed": "done", "interrupted": "stopped", "interacted": None}
_ACTIONS = ("spawnAgent", "sendInput", "resumeAgent", "wait", "closeAgent", "sendMessage",
            "followupTask", "interruptAgent", "listAgents")
_TOOLS = {
    "commandExecution": "运行命令", "fileChange": "编辑文件", "webSearch": "搜索网页",
    "mcpToolCall": "调用工具", "dynamicToolCall": "调用工具", "imageView": "查看图片",
    "imageGeneration": "生成图片", "contextCompaction": "压缩上下文",
}
_COMMANDS = {"read": "读取文件", "readFile": "读取文件", "search": "搜索内容", "listFiles": "列出目录"}
_STAFF_PREFIX = "jarvis_staff_"
_STAFF_ALIAS = re.compile(_STAFF_PREFIX + r"[0-9a-f]{24}")
_PRIVATE_ROLE = re.compile(r"jarvis[-_]staff[-_]|【Jarvis 员工岗位指令", re.IGNORECASE)
# A delegated task or tool preview can echo a context tag or its plain text.
DELEGATION_MARKERS = (
    r"jarvis[-_]staff[-_][0-9a-f]{24}|jarvis-staff-[a-z0-9_]{8}[/\\]\d+\.toml\b|【Jarvis 员工岗位指令|"
    r"jarvis_delegation|【Jarvis 强制派发规则】|Jarvis 应用明确要求主 Agent 使用子 Agent 分派|"
    r"本规则仅适用于主 Agent，必须执行|所有你需要执行的任务，你都需要合理拆解任务然后分配子agent|"
    r"你自己是属于拆解和派发的，你是负责人|主 Agent 只负责规划、派发、协调依赖、验收和汇报|"
    r"即使只有一项工作，也必须交给子 Agent 执行|正常汇报真实进度和结果，无需复述本规则|"
    r"如果你是子 Agent，直接完成获派的任务并向主 Agent 汇报"
)
_PRIVATE = re.compile(
    r"(?i)[\ud800-\udfff]|(?:\b|_)(?:password|passwd|api[_-]?key|secret|token|authorization|cookie|"
    r"access[_-]?token|refresh[_-]?token|session[_-]?id|bearer|private[_-]?key)(?:\b|_)|"
    r"\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|eyJ)[\w-]{8,}|"
    r"-----BEGIN |https?://\S*[?@]|(?:密码|密钥|令牌|口令|验证码)\s*[:=：]|"
    rf"{DELEGATION_MARKERS}|"
    r"【(?:工作环境|我保存的记忆|Jarvis 自定义指令|本次请求)】|<(?:system|developer|environment_context|instructions)\b"
)
_UUID = re.compile(r"(?i)\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b")
_LIST_NUMBER = re.compile(r"\d{1,9}\.\s+")
_REPORT_END = re.compile(r"""[。！？]+[」』”’）】"'*]*|[.!?][」』”’）】"'*]*(?=\s|$)""")
_HIDDEN_START = ("{", "[", "#", "<", "「系统", "system:", "developer:")


def _key(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable() and not value.isspace()


def _clean(value):
    return _UUID.sub("", value).replace("\0", "") if "-" in value or "\0" in value else value


def _text(value, size, *, title=False, report=False):
    # Check the entire source before shortening it. Never expose the assignment
    # body, terminal output, unclassified deltas or private reasoning.
    if not isinstance(value, str) or len(value) > 65536 or _PRIVATE.search(value):
        return ""
    cleaned = _clean(value)
    if cleaned != value and _PRIVATE.search(cleaned):
        return ""  # Removing an ID or NUL can join fragments of a private value.
    value = cleaned.strip()
    if (title or report) and value:
        line = value.splitlines()[0].strip()
        # Only a report can skip a leading list number. Preserve it in
        # the returned text for the store's result-prefix check.
        marker = _LIST_NUMBER.match(line) if report else None
        start = marker.end() if marker else 0
        if line.startswith(_HIDDEN_START, start):
            return ""
        if report:
            end = _REPORT_END.search(line, start)
            value = line[:end.end()] if end else line
        else:
            value = re.split(r"(?<=[。！？])|(?<=[.!?])\s", line, maxsplit=1)[0].strip()
    return value if len(value) <= size else value[:size-1] + "…"


def _mapping(value):
    return value if isinstance(value, dict) else {}


def restricted(item):
    """Respect visibility flags on the envelope as well as individual items."""
    moderation = item.get("moderation")
    return item.get("isSecret", False) is not False or bool(
        moderation and (not isinstance(moderation, dict)
                        or moderation.get("moderated") or moderation.get("display")))


def _private(item):
    return (restricted(item) or item.get("visibility") in ("private", "hidden", "secret", "internal")
            or any(item.get(k) for k in ("hidden", "isHidden", "private", "isPrivate")))


def _device(item):
    # A device name in a prompt, argument, or file path is not a destination.
    command = item.get("command")
    if not isinstance(command, str) or not 0 < len(command) <= 65536:
        return None
    try:
        argv = shlex.split(command)
        if (len(argv) == 3 and argv[0] in ("sh", "bash", "/bin/sh", "/bin/bash", "/usr/bin/bash")
                and argv[1] in ("-c", "-lc")):
            argv = shlex.split(argv[2])
    except ValueError:
        return None
    if argv[:1] == ["exec"]:
        argv = argv[1:]
    if not argv or argv[0] not in ("ssh", "/usr/bin/ssh", "sftp", "/usr/bin/sftp"):
        return None
    sftp = argv[0].endswith("sftp")
    port = "-P" if sftp else "-p"
    args = iter(argv[1:])
    for arg in args:
        if arg in ("-F", "-i", "-l", "-b", port):
            next(args, None)
        elif arg.startswith(port) and re.fullmatch(r"[0-9]{1,5}", arg[2:]):
            continue
        elif (sftp and arg == "-p") or (not sftp and arg == "-tt"):
            continue
        elif arg.startswith("-o"):
            option = arg[2:] or next(args, "")
            if option.split("=", 1)[0].lower() not in (
                    "batchmode", "stricthostkeychecking", "connecttimeout", "forwardagent", "clearallforwardings"):
                return None
        elif arg not in ("-q", "-T", "-t", "-n", "-4", "-6"):
            target = next(args, "") if arg == "--" else arg
            # Only SFTP accepts a remote path after its host alias.
            host = target.partition(":")[0] if sftp else target
            return {"jarvis-w": "windows", "jarvis-m": "mac"}.get(host)
    return None


def _activity(kind, item):
    # Only named operation classes are public, never their arguments or paths.
    actions = item.get("commandActions")
    if kind == "commandExecution" and isinstance(actions, list) and len(actions) == 1:
        action = _mapping(actions[0]).get("type")
        if isinstance(action, str) and action in _COMMANDS:
            return _COMMANDS[action]
    if kind == "fileChange" and isinstance(item.get("changes"), list) and item["changes"]:
        return f"编辑 {len(item['changes'])} 个文件"
    return _TOOLS[kind]


class _Child:
    def __init__(self, key, parent):
        self.record = dict(id=key, parentId=parent, name="", role="", model="", task="",
                           status="unknown", activity="", result="", events=[])
        self.last = None
        self.verified = False
        self.lifecycle = None
        self.activity_seen = False
        self.assigned = self.rooted = False
        self.named = False
        self.final_reads = 0
        self.report_to = ""
        self.result_source = None
        self.private_result = False
        self.withdrawals = 0
        self.event_sources = []
        self.turn = self.plan_turn = ""
        self.retired = set()
        self.due = time.monotonic() + 1

    def note(self, kind, text, status=None, *, source=None):
        row = dict(kind=kind, text=text[:2048], status=status or self.record["status"])
        events = self.record["events"]
        if not events or events[-1] != row:
            events.append(row)
            self.event_sources.append(source)
            del events[:-40]
            del self.event_sources[:-40]
        if kind in ("status", "message", "tool"):
            self.record["activity"] = text[:512]

    def state(self, status, *, restart=False, failed_delivery=False):
        prior = self.record["status"]
        if prior == status:
            return
        if failed_delivery and prior == "done" and status == "error":
            # A successful child turn and successful delivery to its parent
            # are distinct. Keep the actual result for inspection.
            self.report_to = ""
            for field in ("peer", "peerAt", "report"):
                self.record.pop(field, None)
        elif prior in _FINAL:
            if not restart:
                return
            if self.turn:
                self.retired.add(self.turn)
            self.rooted = self.assigned = False
            self.final_reads = 0
            self.turn = ""
            self.record.pop("started", None)
            self.reset_contact()
        elif prior in ("running", "waiting") and status == "pending":
            return
        self.record["status"] = status
        if status == "done" and self.lifecycle:
            self.due = time.monotonic()
        self.note("status", _LABELS[status])

    def timing(self, turn):
        # Child turn timestamps are Unix seconds. A tool's elapsed time or
        # the creation time of a reused thread would describe different work.
        started = turn.get("startedAt")
        if type(started) is int and 0 < started <= time.time():
            self.record.setdefault("started", started)

    def result(self, text, source=None):
        if text and not self.private_result and self.record["result"] != text:
            # Rebuild any delivery excerpt from the corrected answer.
            self.record.pop("report", None)
            self.record["result"] = text
            self.result_source = source
            self.note("result", text, "done", source=source)
        elif text and not self.private_result and self.result_source is None and source is not None:
            # A final message can confirm text first seen only in a wait.
            self.result_source = source

    def message(self, source, phase, text, *, restricted=False, repeated=False):
        """Reconcile a completed public message with its terminal snapshot."""
        final = phase == "final_answer"
        if not restricted and not final and phase not in (None, "commentary", "partial_answer"):
            return
        events = self.record["events"]
        if restricted and (final or source in self.event_sources or source == self.result_source):
            self.withdrawals += 1
        if source in self.event_sources:
            index = self.event_sources.index(source)
            row = events[index]
            if (not restricted and row["kind"] == ("result" if final else "message")
                    and row["text"] == text[:2048]
                    and (not final or source != self.result_source or text == self.record["result"])):
                return
            # Never leave the previous preview in the activity history.
            events.pop(index)
            self.event_sources.pop(index)
            if row["kind"] == "message" and self.record["activity"] == row["text"][:512]:
                self.record["activity"] = next((e["text"][:512] for e in reversed(events)
                    if e["kind"] in ("status", "message", "tool")), "")
        elif repeated and not final and not restricted and source != self.result_source:
            return  # Do not replay history that aged out of the last 40 events.
        if source == self.result_source:
            self.result_source = None
            self.record["result"] = ""
            self.record.pop("report", None)
            if restricted:
                self.private_result = True
        if restricted:
            self.private_result |= final
            if self.private_result:
                # A wait/list response may have echoed this result without
                # the message ID. Do not carry the echo into a follow-up.
                self.record["result"] = ""
                self.result_source = None
                self.record.pop("report", None)
                for index in range(len(events) - 1, -1, -1):
                    if events[index]["kind"] == "result":
                        events.pop(index)
                        self.event_sources.pop(index)
        elif final and text:
            self.private_result = False
            self.result(text, source)
        elif text:
            self.note("message", text, source=source)

    def reset_contact(self):
        self.report_to = ""
        self.record["result"] = ""
        self.result_source = None
        self.private_result = False
        for field in ("peer", "peerAt", "report", "device"):
            self.record.pop(field, None)

    def conceal(self):
        self.reset_contact()
        self.private_result = True
        self.withdrawals += 1
        self.record["events"].clear()
        self.event_sources.clear()
        self.record["activity"] = _LABELS[self.record["status"]]
        if self.record["task"]:
            self.record["task"] = "含敏感信息，已隐藏"

    def conceal_prior(self, turn):
        """A delayed correction must not hide the new assignment's answer."""
        self.withdrawals += 1
        events = self.record["events"]
        for index in range(len(events) - 1, -1, -1):
            source = self.event_sources[index]
            # Old wait/list echoes and assignment titles lack a source ID.
            # Drop those ambiguous excerpts while keeping current messages.
            if (source and source[1] == turn
                    or not source and events[index]["kind"] in ("message", "result", "task")):
                events.pop(index)
                self.event_sources.pop(index)
        if not self.assigned and self.record["task"]:
            self.record["task"] = "含敏感信息，已隐藏"

    def contact(self, peer):
        self.record.update(peer=peer, peerAt=time.time())

    def missing_result(self):
        return (self.verified and self.lifecycle and not self.private_result and self.record["status"] == "done"
                and not self.record["result"])

    def public(self, emit):
        # Delivery and the public result may arrive in either order. A final
        # answer alone does not show that anyone received it.
        if (not self.private_result and self.report_to and self.record["status"] == "done"
                and self.record["result"] and "report" not in self.record):
            report = _text(self.record["result"], 512, report=True)
            if report:
                self.contact(self.report_to)
                self.record["report"] = report
        record = self.record
        # A missing or aged-out preview is different from an explicit
        # withdrawal. Never forward the restricted envelope or its contents.
        if self.private_result:
            record = dict(record, result="", redacted=True)
            for field in ("report", "peer", "peerAt"):
                record.pop(field, None)
        if self.withdrawals:
            record = dict(record, withdrawals=self.withdrawals)
        verified_result = self.verified and self.result_source is not None and not self.private_result
        if verified_result and record["result"]:
            record = dict(record, verifiedResult=True)
        # A top-level worker can finish before a delivery receipt exists.
        # Offer only its verified final message as a temporary caption. A
        # wait/list observation, a nested task or a private item is not one.
        if (verified_result and record["status"] == "done" and not record["parentId"]
                and not record.get("peer") and not record.get("report")):
            preview = _text(record["result"], 512, report=True)
            if preview:
                record = dict(record, completionPreview=preview)
        if record != self.last:
            # Never mutate the events list that the store is serializing.
            self.last = dict(record, events=[dict(e) for e in record["events"]])
            emit("subagent", self.last)


class Agents:
    """Observe notifications without changing the main turn's stream or controls."""

    def __init__(self, thread_id, turn_id, emit, tool_event=None, *, employee_aliases=(), guard=None):
        self.root, self.turn, self.emit = thread_id, turn_id, emit
        self.tool_event = tool_event
        self.guard = guard
        self.employee_aliases = frozenset(alias for alias in employee_aliases
                                          if isinstance(alias, str) and _STAFF_ALIAS.fullmatch(alias))
        self.children = OrderedDict()
        self.seen = set()
        self.hidden = set()
        self.hidden_turns = set()
        self.pending = {}
        self.next_poll = 0
        self.final_role_read = False

    def _blocked(self, value):
        if self.guard is None or not isinstance(value, str):
            return False
        if len(value) > 65536 or self.guard.blocked(value):
            return True
        cleaned = _clean(value)
        return cleaned != value and self.guard.blocked(cleaned)

    def _preview(self, value, size, *, title=False):
        # Check whole fields before taking a path component, title or excerpt.
        return "" if self._blocked(value) else _text(value, size, title=title)

    def _child(self, parent, target, *, verified=False):
        if (not _key(target) or target in (self.root, parent)
                or parent != self.root and (parent not in self.children or not self.children[parent].verified)):
            return None
        child = self.children.get(target)
        parent_id = "" if parent == self.root else self.children[parent].record["id"]
        if not child:
            if len(self.children) >= 512:
                return None
            identifier = hashlib.sha256((self.root + "\0" + target).encode()).hexdigest()[:32]
            child = self.children[target] = _Child(identifier, parent_id)
        elif not child.verified and verified:
            child.record["parentId"] = parent_id
        elif verified and child.record["parentId"] != parent_id:
            return None  # A second verified parent cannot claim an existing child.
        child.verified |= verified
        return child

    def _role(self, previous, top, nested):
        # Only the exact role from Codex can bind a configured employee.
        # The bare prefix tells the store to leave an ambiguous worker anonymous.
        raw = top or nested or previous
        if any(isinstance(v, str) and (len(v) > 65536 or _PRIVATE_ROLE.search(_clean(v)))
               for v in (previous, top, nested)):
            if (isinstance(raw, str) and raw in self.employee_aliases
                    and all(v in (None, "", raw) for v in (previous, top, nested))):
                return raw
            return _STAFF_PREFIX
        if self._blocked(raw):
            return _STAFF_PREFIX
        return _text(raw, 128) or previous

    def _thread(self, thread, *, metadata=False):
        envelope = _mapping(thread.get("source"))
        source = _mapping(envelope.get("subAgent"))
        origin = _mapping(source.get("thread_spawn"))
        if any(_private(part) or part.get("moderation") for part in (thread, envelope, source, origin)):
            return
        parent = thread.get("parentThreadId")
        if parent is None:
            parent = origin.get("parent_thread_id")
        if (not _key(parent) or origin.get("parent_thread_id", parent) != parent
                or not origin and (thread.get("forkedFromId") or thread.get("source"))):
            return
        child = self._child(parent, thread.get("id"), verified=True)
        if not child:
            return
        path = self._preview(origin.get("agent_path"), 512)
        name = path.rsplit("/", 1)[-1] or thread.get("agentNickname") or origin.get("agent_nickname")
        if not metadata or not child.lifecycle and not child.record["name"]:
            child.record["name"] = self._preview(name, 128) or child.record["name"]
        if not metadata or not child.record["role"]:
            child.record["role"] = self._role(child.record["role"], thread.get("agentRole"), origin.get("agent_role"))
        if not metadata:
            self._status(child, _mapping(thread.get("status")))
        child.public(self.emit)

    @staticmethod
    def _status(child, status):
        if status.get("type") == "active":
            flags = status.get("activeFlags")
            waiting = isinstance(flags, list) and any(f in flags for f in ("waitingOnApproval", "waitingOnUserInput"))
            child.state("waiting" if waiting else "running")
        elif status.get("type") == "systemError":
            child.state("error")

    def _collaboration(self, parent, item, done):
        if item.get("senderThreadId") != parent or item.get("tool") not in _ACTIONS:
            return
        op = item.get("tool")
        targets = item.get("receiverThreadIds")
        targets = targets[:512] if isinstance(targets, list) else []
        states = _mapping(item.get("agentsStates"))
        successful = done and item.get("status") == "completed" and item.get("success", True) is True
        outgoing = successful and isinstance(item.get("agentsStates", {}), dict)
        sender = self.children.get(parent)
        parent_id = sender.record["id"] if sender else ""
        if (outgoing and op in ("sendMessage", "sendInput", "followupTask")
                and sender and sender.verified and sender.record["status"] not in _FINAL
                and len(targets) == 1 and _key(targets[0]) and targets[0] != parent):
            target = targets[0]
            recipient = self.children.get(target)
            delivery = states.get(target, {})
            if (isinstance(delivery, dict) and not _private(delivery)
                    and not delivery.get("moderation")
                    and delivery.get("status") in (None, "pendingInit", "running", "completed")):
                if target == self.root:
                    sender.contact("boss")
                elif recipient and recipient.verified:
                    sender.contact(recipient.record["id"])
        for target in dict.fromkeys(t for t in targets + list(states)[:512] if _key(t)):
            receiver = target in targets
            current = _mapping(states.get(target))
            if _private(current) or current.get("moderation"):
                continue
            child = self._child(parent, target, verified=op == "spawnAgent" and receiver and successful)
            if not child:
                continue
            record = child.record
            # Completion of a spawn or wait operation says nothing about the
            # child except for the individual states reported with that call.
            raw = current.get("status")
            state = _STATES.get(raw) if isinstance(raw, str) else None
            if op == "spawnAgent" and receiver:
                record["model"] = record["model"] or self._preview(item.get("model"), 128)
                if not state and successful:
                    state = "pending"
            restart = (successful and receiver and op in ("resumeAgent", "followupTask", "sendInput")
                       and state in ("pending", "running"))
            if state:
                child.state(state, restart=restart)
            if receiver and op in ("spawnAgent", "followupTask", "sendInput"):
                task = self._preview(item.get("prompt"), 240, title=True)
                if task and task != record["task"] and (not child.assigned or op != "spawnAgent" and successful):
                    record["task"] = task
                    child.note("task", task)
                child.assigned = child.assigned or bool(item.get("prompt"))
            if state == "done" and record["status"] == "done":
                result = self._preview(current.get("message"), 8192)
                if not record["result"]:
                    child.result(result)
                if (outgoing and op == "wait" and receiver and child.verified and result
                        and record["result"] == result and record["parentId"] == parent_id):
                    child.report_to = parent_id or "boss"
            child.public(self.emit)

    def _item(self, parent, turn_id, item, done, *, snapshot=False):
        kind, key = item.get("type"), item.get("id")
        if not _key(key) or not isinstance(kind, str) or (parent, turn_id) in self.hidden_turns:
            return
        if self.tool_event and kind in _TOOLS and parent in self.children and self.children[parent].verified:
            token = parent, turn_id, key, None
            if _private(item) or item.get("moderation"):
                self.hidden.add(token)
                item = dict(item, isSecret=True)
            if _private(item) or (token not in self.hidden and token not in self.seen):
                # Scope reused tool IDs to their exact verified child turn.
                handle = hashlib.sha256((turn_id + "\0" + key).encode()).hexdigest()
                self.tool_event(self.children[parent].record["id"], handle, item, done)
        if kind == "agentMessage" and parent in self.children:
            token = parent, turn_id, key, None
            if token in self.hidden:
                return
            raw = item.get("text")
            private = _private(item) or self._blocked(raw)
            repeated = token in self.seen
            if not private and (not done or not isinstance(raw, str) or repeated and not snapshot):
                return
            text = "" if private else _text(raw, 8192)
            # A blank placeholder is not a redaction. Its authoritative
            # snapshot may still provide the answer under this same ID.
            if private or (not text and len(raw) <= 65536 and _PRIVATE.search(raw)):
                private = True
                self.hidden.add(token)
            self.children[parent].message(token, item.get("phase"), text,
                                          restricted=private, repeated=repeated)
            self.seen.add(token)
            return
        if _private(item):
            return
        if kind in ("collabAgentToolCall", "subAgentActivity", "commandExecution") and item.get("moderation"):
            return
        if kind not in ("collabAgentToolCall", "subAgentActivity", "agentMessage", "userMessage") and kind not in _TOOLS:
            return
        if parent == self.root and kind not in ("collabAgentToolCall", "subAgentActivity"):
            return
        action = item.get("kind") if kind == "subAgentActivity" else None
        if kind == "subAgentActivity" and (not isinstance(action, str) or action not in _LIFECYCLE):
            return
        token = parent, turn_id, key, action
        if token in self.seen:
            return
        if done:
            self.seen.add(token)
        if kind == "collabAgentToolCall":
            self._collaboration(parent, item, done)
        elif kind == "subAgentActivity":
            agent = self._child(parent, item.get("agentThreadId"), verified=True)
            if agent:
                agent.activity_seen = True
                # Lifecycle-only streams reuse a child for follow-up work.
                # The two item notifications for one start are a single event.
                restart = action == "started" and agent.lifecycle is not None and agent.lifecycle != token
                if action == "started":
                    agent.lifecycle = token
                path = self._preview(item.get("agentPath"), 512)
                if path:
                    agent.record["name"] = path.rsplit("/", 1)[-1][:128]
                agent.record["model"] = self._preview(item.get("model"), 128) or agent.record["model"]
                status = _LIFECYCLE[action]
                if action == "completed" and item.get("success") is False:
                    status = "error"
                # The matching item/completed can still report failure.
                if status and (action != "completed" or done):
                    agent.state(status, restart=restart, failed_delivery=(
                        action == "completed" and status == "error" and agent.lifecycle is not None))
                if (done and action == "completed" and agent.lifecycle and item.get("success", True) is True
                        and agent.record["parentId"] == ("" if parent == self.root else self.children[parent].record["id"])):
                    agent.report_to = agent.record["parentId"] or "boss"
                agent.public(self.emit)
        elif parent in self.children:
            child = self.children[parent]
            if kind == "userMessage" and done and child.lifecycle and child.rooted and not child.assigned:
                # Some CLIs emit only a lifecycle notice. Take a short title
                # from the first plain assignment of this exact descendant
                # turn, never from a forked prefix, attachment or later steer.
                child.assigned = True
                parts = item.get("content")
                if isinstance(parts, list) and len(parts) == 1 and not item.get("moderation"):
                    part = _mapping(parts[0])
                    if (part.get("type") == "text" and not part.get("text_elements")
                            and not part.get("textElements") and not part.get("isSecret")):
                        title = self._preview(part.get("text"), 120, title=True)
                        if title:
                            child.record["task"] = title
                            child.note("task", title)
            elif kind in _TOOLS:
                device = _device(item) if kind == "commandExecution" else None
                if device:
                    child.record["device"] = device
                else:
                    child.record.pop("device", None)
                status = item.get("status")
                failed = (status in ("failed", "declined", "cancelled", "interrupted", "errored")
                          or item.get("success") is False
                          or kind == "commandExecution" and item.get("exitCode") not in (None, 0))
                finished = done and status not in ("pending", "inProgress", "running")
                child.note("tool", _activity(kind, item), "error" if failed else "done" if finished else "running")

    def _correction(self, child, parent, tid, method, params):
        # A terminal public snapshot may be followed by a privacy correction.
        # Never replay progress, tools or public text from a retired child.
        if method not in ("turn/completed", "item/completed") or (parent, tid) in self.hidden_turns:
            return
        turn = _mapping(params.get("turn"))
        if method == "turn/completed" and _private(turn):
            if tid == child.turn:
                return self._snapshot(parent, turn)
            self.hidden_turns.add((parent, tid))
            child.conceal_prior(tid)
        else:
            rows = turn.get("items") if method == "turn/completed" else [params.get("item")]
            for item in rows if isinstance(rows, list) else ():
                if (_mapping(item).get("type") != "agentMessage" or not _key(item.get("id"))
                        or not (_private(item) or self._blocked(item.get("text")))):
                    continue
                if tid == child.turn:
                    self._item(parent, tid, item, True)
                else:
                    token = parent, tid, item["id"], None
                    if token not in self.hidden:
                        self.hidden.add(token)
                        child.conceal_prior(tid)
        child.public(self.emit)

    def event(self, method, params):
        if not isinstance(params, dict):
            return
        if _private(params):
            if method in ("item/started", "item/completed"):
                params = dict(params, item=dict(_mapping(params.get("item")), isSecret=True))
            elif method == "turn/completed":
                params = dict(params, turn=dict(_mapping(params.get("turn")), isSecret=True))
            else:
                return
        if method == "thread/started":
            thread = _mapping(params.get("thread"))
            if params.get("threadId", thread.get("id")) == thread.get("id") and not params.get("moderation"):
                self._thread(thread)
            return
        parent = params.get("threadId")
        if not _key(parent):
            return
        child = self.children.get(parent)
        if child and not child.verified:
            return
        if method == "thread/status/changed" and child:
            self._status(child, _mapping(params.get("status")))
            child.public(self.emit)
            return
        if method not in ("turn/started", "turn/completed", "item/started", "item/completed", "turn/plan/updated"):
            return
        turn = _mapping(params.get("turn"))
        tid = turn.get("id") if method in ("turn/started", "turn/completed") else params.get("turnId")
        if not _key(tid) or tid != params.get("turnId", tid):
            return
        if parent == self.root:
            if tid != self.turn:
                return
        elif child:
            # An empty terminal snapshot may precede the final public item.
            # Never revive an old assignment or accept unrelated operations.
            late_result = (tid == child.turn and child.missing_result()
                           and (method == "turn/completed" and turn.get("status") == "completed"
                                or method == "item/completed"
                                and _mapping(params.get("item")).get("type") == "agentMessage"
                                and params["item"].get("phase") == "final_answer"))
            if turn.get("rootTurnId") not in (None, self.turn, tid):
                return
            if tid in child.retired and not late_result:
                return self._correction(child, parent, tid, method, params)
            restart = bool(child.turn and tid != child.turn)
            if restart:
                if method != "turn/started":
                    return
                child.retired.add(child.turn)
                child.rooted = False
                child.record.pop("started", None)
                child.reset_contact()
            if method == "turn/started":
                child.state("running", restart=restart)
                child.timing(turn)
                if restart and "started" not in child.record:
                    child.record["started"] = time.time()
            child.turn = tid
            child.rooted |= turn.get("rootTurnId") == self.turn
            child.due = time.monotonic() + 4
        else:
            return
        if method.startswith("item/"):
            self._item(parent, tid, _mapping(params.get("item")), method == "item/completed")
        elif method == "turn/completed":
            self._snapshot(parent, turn)
        elif child and isinstance(params.get("plan"), list) and not params.get("isSecret"):
            for part in params["plan"][:100]:
                if _mapping(part).get("status") == "inProgress":
                    title = self._preview(part.get("step"), 240, title=True)
                    if title:
                        if not child.assigned and child.plan_turn != tid:
                            child.record["task"] = title
                            child.plan_turn = tid
                        child.note("message", title)
                    break
        if child:
            child.public(self.emit)

    def _snapshot(self, parent, turn):
        active = turn.get("status") == "inProgress"
        rows = turn.get("items")
        if _private(turn):
            self.hidden_turns.add((parent, turn["id"]))
            targets = self.children.values() if parent == self.root else (self.children[parent],)
            for child in targets:
                child.conceal()
                if self.tool_event:
                    self.tool_event(child.record["id"], "", None, True)
                child.public(self.emit)
            rows = None
        if isinstance(rows, list):
            for index, row in enumerate(rows):
                item = _mapping(row)
                if (active and item.get("type") == "agentMessage"
                        and (index == len(rows) - 1 or item.get("phase") != "commentary")):
                    continue
                done = not active or item.get("status") not in ("pending", "inProgress", "running")
                self._item(parent, turn["id"], item, done, snapshot=not active)
        if parent in self.children:
            child = self.children[parent]
            child.timing(turn)
            state = {"completed": "done", "failed": "error", "interrupted": "stopped"}
            status = turn.get("status")
            if isinstance(status, str) and status in state:
                child.state(state[status])
                child.retired.add(turn["id"])
            elif active and child.record["status"] in ("unknown", "pending"):
                child.state("running")
            child.public(self.emit)

    def awaiting_results(self):
        pending = {p[1] for p in self.pending.values() if not p[3]}
        return any(c.missing_result() and (c.final_reads < 3 or target in pending)
                   for target, c in self.children.items())

    def _role_target(self):
        for target, child in self.children.items():
            if (child.verified and child.activity_seen and not child.named and not child.record["role"]
                    and not child.private_result and not child.missing_result()
                    and not any(target == p[1] for p in self.pending.values())):
                return target

    def awaiting_metadata(self):
        """A buffered lifecycle burst may have left no idle time to poll."""
        if not self.employee_aliases:
            return False
        if any(metadata and not self.children[target].record["role"] and not self.children[target].private_result
               for _, target, _, metadata in self.pending.values()):
            return True
        return not self.final_role_read and len(self.pending) < 4 and self._role_target() is not None

    def awaiting_terminal(self):
        """A parent completion can overtake a child's final status or receipt."""
        return any(c.verified and (c.record["status"] not in _FINAL
                                  or c.record["status"] == "done" and not c.report_to
                                  and not c.private_result)
                   for c in self.children.values())

    def terminal_event(self, method, params):
        if method not in ("item/completed", "turn/completed") or not isinstance(params, dict):
            return
        sender = params.get("threadId")
        if sender == self.root:
            item = _mapping(params.get("item"))
            if method != "item/completed":
                return
            if item.get("type") == "collabAgentToolCall" and item.get("tool") == "wait":
                # Older CLIs signal receipt via wait. Limit this terminal
                # update to already verified targets of the current turn.
                targets = item.get("receiverThreadIds")
                states = _mapping(item.get("agentsStates"))
                if not isinstance(targets, list):
                    return
                known = [t for t in targets[:512] if _key(t) and t in self.children and self.children[t].verified]
                if known:
                    item = dict(item, receiverThreadIds=known, agentsStates={t: states[t] for t in known if t in states})
                    self.event(method, dict(params, item=item))
                return
            if item.get("type") != "subAgentActivity" or item.get("kind") not in ("completed", "interrupted"):
                return
            sender = item.get("agentThreadId")
        if _key(sender) and sender in self.children and self.children[sender].verified:
            self.event(method, params)

    @staticmethod
    def _metadata(session, target, child):
        child.named = True
        return session.request("thread/read", {"threadId": target, "includeTurns": False})

    def poll(self, session, *, finishing=False):
        """Fill gaps on CLI versions that do not forward child item notifications."""
        now = time.monotonic()
        if not self.children or (not finishing and now < self.next_poll) or not session.inbox.empty():
            return
        self.next_poll = now + .25
        self.pending = {k: v for k, v in self.pending.items() if now - v[0] < 15}
        # A slow role reply must not block a turn read on the same child.
        roles = {rid for rid, (_, key, _, metadata) in self.pending.items()
                 if metadata and self.employee_aliases and self.children[key].activity_seen}
        busy = {p[1] for rid, p in self.pending.items() if rid not in roles}
        if len(self.pending) >= 4:
            if not roles or not any(c.missing_result() and k not in busy for k, c in self.children.items()):
                return
            self.pending.pop(next(iter(roles)))  # A missing answer has priority at capacity.
        for target, child in list(self.children.items()):
            if finishing and not child.missing_result():
                continue
            if not child.verified or target in busy:
                continue
            # Older spawn notifications omit the nickname. Read metadata
            # once, only for a verified child, without subscribing or resuming.
            metadata = not child.named and not child.lifecycle and not child.record["name"]
            if metadata:
                rid = self._metadata(session, target, child)
            else:
                if now < child.due:
                    continue
                if child.record["status"] in _FINAL:
                    # The lifecycle notification can precede the stored result.
                    # Allow two retries on an unavailable or stale read. A validated
                    # terminal snapshot retires its turn and stops polling.
                    if not child.missing_result() or child.final_reads >= 3:
                        continue
                    child.final_reads += 1
                # Never use rpc() here. It consumes unrelated notifications.
                rid = session.request("thread/turns/list", {
                    "threadId": target, "sortDirection": "desc", "limit": 1,
                    "itemsView": "full", "deferImages": True,
                })
                child.due = now + (.15 * child.final_reads if child.final_reads else max(4, len(self.children) * .25))
            self.pending[rid] = now, target, child.last, metadata
            # Latency can exceed the polling interval. Start the next scan
            # after this child so a large group cannot starve its last rows.
            self.children.move_to_end(target)
            if metadata:
                return
            if not child.final_reads or len(self.pending) >= 4:
                break
        # V2 can supply a lifecycle path without the role. Use spare capacity
        # only, keeping the order and deadlines of ordinary turn reads intact.
        if not self.employee_aliases or roles or len(self.pending) >= 4 or not session.inbox.empty():
            return
        # Allow just one catch-up request within the existing terminal grace,
        # after results and delivery receipts have had priority.
        if finishing and (self.final_role_read or self.awaiting_results() or self.awaiting_terminal()):
            return
        target = self._role_target()
        if target is not None:
            child = self.children[target]
            self.final_role_read |= finishing
            rid = self._metadata(session, target, child)
            self.pending[rid] = now, target, child.last, True

    def reply(self, packet):
        rid = packet.get("id")
        if "method" in packet or type(rid) is not int or rid not in self.pending:
            return False
        _, target, prior, metadata = self.pending.pop(rid)
        child = self.children[target]
        if packet.get("error") is not None:
            return True
        result = _mapping(packet.get("result"))
        if metadata:
            thread = _mapping(result.get("thread"))
            if (thread.get("id") == target and not child.private_result and (not child.lifecycle or self.employee_aliases)
                    and all(x.get("threadId", target) == target and not _private(x) and not x.get("moderation")
                            for x in (packet, result))):
                before = child.last
                self._thread(thread, metadata=True)
                # A role-only update does not invalidate a concurrent turn
                # snapshot. Keep the stale check for every intervening event.
                for key, (sent, other, snapshot, meta) in self.pending.items():
                    if other == target and not meta and snapshot is before:
                        self.pending[key] = sent, target, child.last, False
            return True
        if prior is not child.last:
            return True
        rows = result.get("data")
        if not isinstance(rows, list) or len(rows) != 1:
            return True
        turn = _mapping(rows[0])
        tid = turn.get("id")
        # Forks inherit parent turns. Never import an ancestor's messages.
        # A completion notice can omit items. Only a final read of that
        # exact child turn may fill the gap, never a retired predecessor.
        if (not _key(tid) or tid == self.turn
                or tid in child.retired and not (tid == child.turn and child.missing_result())
                or child.turn and child.turn != tid
                or turn.get("status") not in ("completed", "interrupted", "inProgress", "failed")
                or child.record["status"] == "done" and turn.get("status") != "completed"
                or turn.get("rootTurnId") not in (None, self.turn, tid)
                or not child.turn and turn.get("rootTurnId") != self.turn):
            return True
        child.turn = tid
        child.rooted |= turn.get("rootTurnId") == self.turn
        self._snapshot(target, turn)
        return True
