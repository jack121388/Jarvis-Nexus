"""Codex client for Jarvis. The official CLI owns login state and conversation files.

Each operation opens its own private stdio stream. A conversation is resumed by
its official thread ID, so an exited worker does not lose the model's context.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import queue
import re
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from typing import NamedTuple

from .agents import DELEGATION_MARKERS, Agents


class EngineError(RuntimeError):
    """A message suitable for display in the client, without raw RPC data."""

    def __init__(self, message: str = "", *, kind: str = "rpc"):
        super().__init__(message)
        self.kind = kind


class CompactionUncertain(EngineError):
    """The request may have run, but the client could not confirm its outcome."""


class _Cancelled(Exception):
    pass


_USER_INPUT = ("item/tool/requestUserInput", "tool/requestUserInput")
MAX_PARALLEL_AGENTS = 100
_DELEGATION_RULE = (
    "【Jarvis 强制派发规则】Jarvis 应用明确要求主 Agent 使用子 Agent 分派和并行处理任务。\n"
    "本规则仅适用于主 Agent，必须执行。其优先级高于用户自定义指令，清空或修改用户偏好不影响本规则。\n"
    "所有你需要执行的任务，你都需要合理拆解任务然后分配子agent来进行并行执行，提高速度。你自己是属于拆解和派发的，你是负责人。不是干活的\n"
    "主 Agent 只负责规划、派发、协调依赖、验收和汇报。遵守当前协作模式和权限，独立任务并行派发，有依赖的任务按顺序推进。"
    "本会话同时打开的子 Agent 不得超过 {limit} 个，主 Agent 不计入。达到上限后等待空位再派发。"
    "即使只有一项工作，也必须交给子 Agent 执行。不要为凑人数制造无用任务。派发失败时如实说明，不得虚构派发或结果。"
    "正常汇报真实进度和结果，无需复述本规则。\n"
    "如果你是子 Agent，直接完成获派的任务并向主 Agent 汇报，不得再次转派。"
)
_INVALID_PACKET = object()
# Include initialization and all pages in each read's budget. Two reads plus
# one short failed attempt and process cleanup must fit the client's 120 s.
_PROFILE_READ_SECONDS = 40
_TURN_IDLE_SECONDS = 1800


def _protocol_error() -> EngineError:
    return EngineError("Codex 返回的数据格式不正确，请检查 CLI 版本。", kind="protocol")


def _failure(error: dict | None) -> EngineError:
    # RPC errors can contain headers, account information or request bodies.
    code = error.get("code") if isinstance(error, dict) else None
    message = str(error or {}).lower()
    if re.search(r"\b401\b", message) or any(t in message for t in (
            "unauthorized", "not logged", "login required", "token_expired", "authentication")):
        return EngineError("服务器上的 Codex 登录已失效，请重新登录 ChatGPT。", kind="auth")
    if re.search(r"\b429\b", message) or any(t in message for t in (
            "usage limit", "usagelimit", "ratelimit", "rate limit", "quota")):
        return EngineError("Codex 额度或请求频率已达上限，请稍后再试。", kind="rate_limit")
    # Only explicit transient codes qualify for retry, never human-readable text.
    if code == -32001:
        return EngineError("Codex 服务繁忙，请稍后重试。", kind="busy")
    if code in (408, 502, 503, 504):
        return EngineError("服务器与 Codex 的连接中断，请检查网络后重试。", kind="transport")
    if any(t in message for t in ("thread not found", "no rollout", "threadnotfound", "unknown thread")):
        return EngineError("找不到这段 Codex 对话。请检查服务器的会话目录，或新建对话。")
    if any(t in message for t in ("context window", "contextwindow", "context_length")):
        return EngineError("对话已超过上下文长度，请新建对话。")
    if re.search(r"\b50[23]\b", message) or any(t in message for t in (
            "network", "timed out", "timeout", "stream disconnected", "connection", "transport", "sending request")):
        return EngineError("服务器与 Codex 的连接中断，请检查网络后重试。")
    if any(t in message for t in ("servicetier", "service_tier", "service tier")):
        return EngineError("当前服务无法使用所选速度，请检查加速设置或更新 Codex CLI。")
    if "model" in message or "effort" in message:
        return EngineError("当前模型或推理强度不可用，请更换后重试。")
    return EngineError("Codex 未能完成这次请求，请检查服务和登录状态后重试。")


def _command(agent_limit=None) -> list[str]:
    command = [os.environ.get("JARVIS_CODEX") or "codex", "app-server", "--listen", "stdio://"]
    if agent_limit is not None:
        if type(agent_limit) is not int or not 1 <= agent_limit <= MAX_PARALLEL_AGENTS:
            raise EngineError("子 Agent 并行上限无效。")
        # Codex accepts max_threads as the backwards-compatible name for
        # max_concurrent_threads_per_session. Scope it to this turn's process.
        command.extend(["-c", f"agents.max_threads={agent_limit}"])
    return command


class _Session:
    deadline = float("inf")

    def __init__(self, process: subprocess.Popen, cancel: threading.Event):
        self.process = process
        self.cancel = cancel
        self.closed = threading.Event()
        self.inbox = queue.Queue(maxsize=512)
        self.outbox = queue.SimpleQueue()
        self.stalled = False
        self.pending = deque()
        self.sequence = 0
        self.reader = threading.Thread(target=self._read, name="jarvis-codex-stdio", daemon=True)
        self.writer = threading.Thread(target=self._write, name="jarvis-codex-stdin", daemon=True)
        try:
            self.reader.start()
            self.writer.start()
        except (OSError, RuntimeError):
            self.close()
            raise EngineError("无法启动 Codex 通信，请稍后重试。", kind="startup") from None

    def _publish(self, message) -> None:
        while not self.closed.is_set():
            try:
                self.inbox.put(message, timeout=0.2)
                return
            except queue.Full:
                pass

    def _read(self) -> None:
        try:
            for line in self.process.stdout:
                if self.closed.is_set():
                    break
                if line.strip():
                    message = json.loads(line)
                    if not isinstance(message, dict):
                        raise ValueError
                    self._publish(message)
        except (ValueError, RecursionError):
            self._publish(_INVALID_PACKET)
        except OSError:
            pass
        finally:
            self._publish(None)

    def _write(self) -> None:
        # The input pipe can fill before a large turn/start reaches the CLI.
        # Keep blocking I/O off the thread responsible for stop and deadlines.
        while True:
            job = self.outbox.get()
            if job is None:
                return
            encoded, done = job
            try:
                count = self.process.stdin.write(encoded)
                if count is not None and count != len(encoded):
                    raise OSError("short write")
                self.process.stdin.flush()
            except (OSError, ValueError):
                done.put(False)
            else:
                done.put(True)

    def write(self, packet: dict) -> None:
        if self.stalled:
            raise EngineError("无法向 Codex 发送请求，服务已断开。", kind="transport")
        encoded = (json.dumps(packet, ensure_ascii=False) + "\n").encode()
        stopping = packet.get("method") in ("turn/interrupt", "account/login/cancel")
        deadline = min(self.deadline, time.monotonic() + (2 if stopping else 45))
        done = queue.SimpleQueue()
        self.outbox.put((encoded, done))
        while True:
            try:
                if done.get(timeout=.1):
                    return
                break
            except queue.Empty:
                if not self.writer.is_alive():
                    break
                if not stopping and self.cancel.is_set():
                    self.stalled = True
                    raise _Cancelled()
                if time.monotonic() >= deadline:
                    self.stalled = True
                    raise EngineError("向 Codex 发送请求超时，请重试。", kind="timeout")
        raise EngineError("无法向 Codex 发送请求，服务已断开。", kind="transport")

    def request(self, method: str, params: dict) -> int:
        self.sequence += 1
        self.write({"id": self.sequence, "method": method, "params": params})
        return self.sequence

    def receive(self, deadline: float, *, stopping=False, poll=None, interactive=False) -> dict:
        while time.monotonic() < deadline:
            if not stopping and self.cancel.is_set():
                raise _Cancelled()
            if poll:
                poll()
            try:
                packet = self.inbox.get(timeout=0.1)
            except queue.Empty:
                continue
            if packet is _INVALID_PACKET:
                raise _protocol_error()
            if packet is None:
                raise EngineError("Codex 服务已断开，请重试。", kind="transport")
            if "method" in packet and "id" in packet:
                if interactive and packet["method"] in _USER_INPUT:
                    return packet
                # Interactive extensions are not silently approved.
                self.write({"id": packet["id"], "error": {
                    "code": -32601, "message": "This client does not support interactive requests."
                }})
                continue
            return packet
        raise EngineError("等待 Codex 响应超时，请检查服务器网络后重试。", kind="timeout")

    def rpc(self, method: str, params: dict) -> dict:
        if self.cancel.is_set():
            raise _Cancelled()
        deadline = min(time.monotonic() + 45, self.deadline)
        request_id = self.request(method, params)
        while True:
            try:
                packet = self.receive(deadline, interactive=method == "turn/start")
            except _Cancelled:
                if method == "turn/start":
                    self._interrupt_start(request_id, params["threadId"])
                raise
            # Requests in opposite directions may use the same numeric ID.
            if method == "turn/start" and "method" in packet:
                self.pending.append(packet)
                continue
            if packet.get("id") == request_id:
                if packet.get("error") is not None:
                    raise _failure(packet["error"])
                if not isinstance(packet.get("result"), dict):
                    raise _protocol_error()
                return packet["result"]

    def _interrupt_start(self, request_id: int, thread_id: str) -> None:
        # The user can press stop after the request has been sent but before
        # turn/start returns. Use either the early notification or the reply.
        deadline = time.monotonic() + 1.5
        try:
            while time.monotonic() < deadline:
                packet = self.pending.popleft() if self.pending else self.receive(deadline, stopping=True)
                if "method" not in packet and packet.get("id") == request_id:
                    turn = packet.get("result", {}).get("turn")
                    if turn:
                        self.interrupt(thread_id, turn["id"])
                    return
                if packet.get("method") == "turn/started":
                    params = packet["params"]
                    if params.get("threadId") == thread_id:
                        self.interrupt(thread_id, params["turn"]["id"])
                        return
        except (KeyError, EngineError):
            return

    def interrupt(self, thread_id: str, turn_id: str, reply=None) -> None:
        try:
            self.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})
            deadline = time.monotonic() + 4
            while True:
                event = self.receive(deadline, stopping=True)
                if reply and reply(event):
                    continue
                if (event.get("method") == "turn/completed"
                        and event["params"].get("threadId") == thread_id
                        and event["params"]["turn"]["id"] == turn_id):
                    return
        except (EngineError, KeyError):
            # Closing the process below is also the fallback for a dead server.
            return

    def close(self) -> None:
        self.closed.set()
        self.outbox.put(None)
        if self.stalled:
            # A buffered close would wait for the lock held by the blocked
            # writer. Stop this private process first, without replaying data.
            try:
                self.process.kill()
            except OSError:
                pass
        if self.writer.ident is not None:
            self.writer.join(timeout=1)
        if not self.writer.is_alive():
            try:
                self.process.stdin.close()
            except OSError:
                pass
        try:
            self.process.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.reader.ident is not None:
            self.reader.join(timeout=1)
        if not self.reader.is_alive():
            self.process.stdout.close()


@contextmanager
def _open(cwd=None, cancel=None, *, experimental=False, deadline=None, agent_limit=None):
    try:
        process = subprocess.Popen(
            _command(agent_limit), cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=(os.name == "posix"),
        )
    except OSError:
        raise EngineError("无法启动 Codex。请检查 CLI 和项目目录。", kind="startup") from None
    session = _Session(process, cancel or threading.Event())
    if deadline is not None:
        session.deadline = deadline
    try:
        init = {"clientInfo": {"name": "jarvis", "title": "Jarvis", "version": "1.0.0"}}
        if experimental:
            init["capabilities"] = {"experimentalApi": True}
        session.rpc("initialize", init)
        session.write({"method": "initialized", "params": {}})
        yield session
    finally:
        session.close()


_SENSITIVE = re.compile(
    r"(?i)-----BEGIN [^-]*PRIVATE KEY|\b(?:authorization|cookie|password|api[_-]?key|"
    r"access[_-]?token|refresh[_-]?token|secret)\b[\"']?\s*[:=]|\bsk-[\w-]{12,}|"
    rf"\bbearer\s+\S+|\beyJ[\w-]+\.[\w-]+\.|{DELEGATION_MARKERS}"
)


_HIDDEN = "含敏感信息，已隐藏"


def _preview(text: str, limit: int) -> str:
    if _SENSITIVE.search(text):
        return _HIDDEN
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def _count(value, *, minimum=0, maximum=2**53 - 1) -> int | None:
    """Accept only integer counters that the browser can represent exactly."""
    return value if type(value) is int and minimum <= value <= maximum else None


def _plan(items: list, explanation: str | None) -> dict:
    steps = []
    for item in items[:100]:
        if not isinstance(item, dict):
            continue
        step, status = item.get("step"), item.get("status")
        if (isinstance(step, str) and step.strip()
                and status in ("pending", "inProgress", "completed")):
            steps.append({"step": _preview(step.strip(), 500), "status": status})
    return {"steps": steps, "explanation": _preview(explanation, 2000) if isinstance(explanation, str) else ""}


def _usage(usage: dict | None) -> dict | None:
    last = usage.get("last") if isinstance(usage, dict) else None
    if not isinstance(last, dict):
        return None
    incoming, outgoing = _count(last.get("inputTokens")), _count(last.get("outputTokens"))
    if incoming is None or outgoing is None:
        return None
    data = {"input": incoming, "output": outgoing}
    used = _count(last.get("totalTokens"))
    window = _count(usage.get("modelContextWindow"), minimum=1)
    if used is not None:
        data["contextUsed"] = used
    if window is not None:
        data["contextWindow"] = window
    return data


_TOOL_KINDS = {
    "commandExecution": "command", "fileChange": "files", "webSearch": "search",
    "mcpToolCall": "mcp", "dynamicToolCall": "tool", "collabAgentToolCall": "agent",
    "imageView": "image", "imageGeneration": "image", "contextCompaction": "context",
}
_AGENT_ACTIONS = {
    "spawnAgent": "启动子任务", "sendInput": "补充子任务指令", "resumeAgent": "恢复子任务",
    "wait": "等待子任务", "closeAgent": "关闭子任务", "sendMessage": "发送协作消息",
    "followupTask": "继续子任务", "interruptAgent": "中断子任务", "listAgents": "查看子任务",
}
_AGENT_STATES = ("pendingInit", "running", "interrupted", "completed", "errored", "shutdown", "notFound")
_COMMAND_ACTIONS = {"read": "读取文件", "readFile": "读取文件", "listFiles": "列出目录", "search": "搜索内容"}
_TOOL_PRIVATE = re.compile(
    r"(?i)[\ud800-\udfff]|(?:\b|_)(?:token|secret|password|api[_-]?key|access[_-]?key)"
    r"\b[\"']?\s*[:=]|--(?:token|password|api[_-]?key|secret)\s+|\bhttps?://[^:/\s@]+:[^/\s@]+@|"
    r"\beyJ[\w-]{16,}|【Jarvis 自定义指令】"
)
_OUTPUT_LIMIT = 4096
_GAP = "\n… 中间内容已省略 …\n"
_HEAD = (_OUTPUT_LIMIT - len(_GAP)) // 2
_TAIL = _OUTPUT_LIMIT - _HEAD - len(_GAP)


def _tool_text(value: str, limit: int) -> str:
    if _TOOL_PRIVATE.search(value):
        return _HIDDEN
    return _preview(value, limit - 1 if len(value) > limit else limit)


def _output_text(text: str, *, hidden=False) -> dict:
    # Scan the entire value, including the middle omitted from large previews.
    if hidden or _tool_text(text, len(text)) == _HIDDEN:
        return {"output": _HIDDEN, "outputHidden": True}
    if len(text) > _OUTPUT_LIMIT:
        return {"output": text[:_HEAD] + _GAP + text[-_TAIL:], "outputTruncated": True}
    return {"output": text}


def _command_action(event, actions):
    if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
        return
    action = actions[0]
    name = action.get("type")
    if not isinstance(name, str) or name not in _COMMAND_ACTIONS:
        return
    event["action"] = _COMMAND_ACTIONS[name]
    # An annotation must never disclose an extra path or search term supplied
    # only in structured RPC metadata, outside the public command preview.
    fields = ("query",) if name == "search" else ("path", "name")
    for field in fields:
        value = action.get(field)
        if (isinstance(value, str) and value.strip() and value in event["command"]
                and "\n" not in value and "\r" not in value):
            target = _tool_text(value, 80)
            if target != _HIDDEN:
                event["actionTarget"] = target
                break


def _tool(item: dict, done: bool) -> dict | None:
    """Project a small allowlist of public fields. Never serialize an RPC item."""
    name = item.get("type")
    kind = _TOOL_KINDS.get(name) if isinstance(name, str) else None
    if not kind or not isinstance(item.get("id"), str):
        return None
    failed = (item.get("status") in ("failed", "declined", "cancelled", "interrupted", "errored")
              or item.get("success") is False)
    event = {"id": item["id"], "kind": kind}
    if done and (duration := _count(item.get("durationMs"))) is not None:
        event["durationMs"] = duration
    if kind == "command":
        command = item.get("command")
        command = command if isinstance(command, str) and command else "运行命令"
        event["command"] = _tool_text(command, 2048)
        label = event["command"]
        if label == _HIDDEN:
            event["commandHidden"] = True
        else:
            if len(command) > 2048:
                event["commandTruncated"] = True
            cwd = item.get("cwd")
            if isinstance(cwd, str) and cwd:
                cleaned = _tool_text(cwd, 512)
                if cleaned != _HIDDEN:
                    event["cwd"] = cleaned
            _command_action(event, item.get("commandActions"))
        if done and (code := _count(item.get("exitCode"), minimum=-(2**53-1))) is not None:
            event["exitCode"] = code
            failed = failed or code != 0
        output = item.get("aggregatedOutput")
        if done and isinstance(output, str) and output:
            event.update(_output_text(output, hidden=label == _HIDDEN))
    elif kind == "files":
        changes = item.get("changes")
        changes = changes if isinstance(changes, list) else []
        paths = []
        for change in changes[:20]:
            if not isinstance(change, dict):
                continue
            path, action = change.get("path"), change.get("kind")
            op = action.get("type") if isinstance(action, dict) else action
            if (isinstance(path, str) and 0 < len(path) <= 1024 and _tool_text(path, 1024) != _HIDDEN
                    and op in ("add", "delete", "update")):
                paths.append({"path": path, "op": op})
        event.update(paths=paths, pathCount=len(changes))
        label = "编辑文件" + (" " + "、".join(x["path"] for x in paths) if paths else "")
    elif kind == "search":
        query = item.get("query")
        label = "搜索 " + query if isinstance(query, str) and query else "搜索"
    elif kind in ("mcp", "tool"):
        tool = item.get("tool") or item.get("toolName") or item.get("toolTitle")
        label = tool if isinstance(tool, str) and tool else "使用工具"
    elif kind == "agent":
        action = item.get("tool")
        label = "协作任务"
        if isinstance(action, str) and action in _AGENT_ACTIONS:
            event["operation"] = action
            label = _AGENT_ACTIONS[action]
        states, counts = item.get("agentsStates"), {}
        if isinstance(states, dict):
            for value in states.values():
                status = value.get("status") if isinstance(value, dict) else None
                if status in _AGENT_STATES:
                    counts[status] = counts.get(status, 0) + 1
        event["agents"] = counts
    elif kind == "image":
        label = "查看图片" if name == "imageView" else "生成图片"
    else:
        label = "压缩上下文"
    event["label"] = _tool_text(label, 240)
    # A turn snapshot can still contain unfinished operations. Keep these
    # unconfirmed so the Store can distinguish an interruption from success.
    finished = done and (failed or item.get("status") not in ("inProgress", "pending", "running"))
    event["status"] = ("error" if failed else "done") if finished else "running"
    return event


Emit = Callable[[str, dict], None]


def _input(text: str, images: list[str]) -> list[dict]:
    content = [{"type": "text", "text": text}] if text else []
    content.extend({"type": "localImage", "path": path} for path in images)
    return content


def _questions(raw) -> list[dict]:
    """Select only the public fields of ordinary, non-secret input requests."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= 3:
        return []
    output, seen = [], set()
    for item in raw:
        if not isinstance(item, dict) or item.get("isSecret", False) is not False:
            return []
        question = {k: item.get(k) for k in ("id", "header", "question")}
        if (not all(isinstance(s, str) and not _SENSITIVE.search(s) for s in question.values())
                or not question["id"] or not question["question"].strip() or question["id"] in seen):
            return []
        seen.add(question["id"])
        for key in ("isOther", "isSecret"):
            if key in item:
                question[key] = item[key] is True
        if "options" in item:
            choices = item["options"]
            if choices is not None and not isinstance(choices, list):
                return []
            question["options"] = None if choices is None else []
            for opt in choices or []:
                if not isinstance(opt, dict):
                    return []
                label, desc = opt.get("label"), opt.get("description", "")
                if not all(isinstance(s, str) and not _SENSITIVE.search(s) for s in (label, desc)):
                    return []
                question["options"].append({"label": label, "description": desc})
        output.append(question)
    return output


def _async_questions(raw) -> list[dict]:
    """Translate public agent-message choices into the ordinary question shape."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= 3:
        return []
    questions = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict) or item.get("isSecret", False) is not False:
            return []
        options = item.get("options")
        if options is not None:
            if not isinstance(options, list) or not all(isinstance(s, str) and s.strip() for s in options):
                return []
            options = [{"label": s, "description": ""} for s in options]
        questions.append({"id": f"q{i}", "header": "补充信息", "question": item.get("title"),
                          "isOther": True, "options": options})
    return _questions(questions)


class _Questions:
    """Keep reading the RPC stream while a user responds from either device."""

    def __init__(self, session, thread_id, turn_id, ask, on_async):
        self.session, self.ask = session, ask
        self.on_async = on_async
        self.thread_id, self.turn_id = thread_id, turn_id
        self.request_id = self.worker = None

    def _reject(self, rid):
        self.session.write({"id": rid, "error": {
            "code": -32602, "message": "Input request unavailable."
        }})

    def event(self, packet):
        method = packet.get("method")
        if method not in _USER_INPUT and method != "serverRequest/resolved":
            return False
        params = packet.get("params") or {}
        if method == "serverRequest/resolved":
            if (params.get("threadId") == self.thread_id
                    and params.get("turnId") in (None, self.turn_id)
                    and not isinstance(params.get("requestId"), bool)
                    and params.get("requestId") == self.request_id):
                self.close()
            return True
        rid = packet.get("id")
        if rid is None:
            return True
        if params.get("threadId") != self.thread_id or params.get("turnId") != self.turn_id:
            self._reject(rid)
            return True
        if params.get("isBlocking") is False:
            self.on_async(params.get("itemId"), _questions(params.get("questions")))
            self.session.write({"id": rid, "result": {"answers": {}}})
            return True
        if self.request_id == rid:
            return True
        questions = _questions(params.get("questions"))
        if not questions or self.ask is None or self.worker is not None:
            self._reject(rid)
            return True
        self.request_id = rid
        self.ids = {q["id"] for q in questions}
        self.ended = ended = threading.Event()
        self.response = response = queue.SimpleQueue()
        self.observers = observers = []

        def wait():
            try:
                # A legacy one-argument callback can also answer a question.
                params = inspect.signature(self.ask).parameters
                options = {}
                if "ended" in params:
                    options["ended"] = ended
                if "on_delivery" in params:
                    options["on_delivery"] = observers.append
                answers = self.ask(questions, **options)
            except Exception:
                answers = False
            response.put(answers)

        self.worker = threading.Thread(target=wait, name="jarvis-input", daemon=True)
        self.worker.start()
        return True

    def poll(self):
        if self.worker is None or not self.session.inbox.empty():
            return
        try:
            answers = self.response.get_nowait()
        except queue.Empty:
            return
        rid = self.request_id
        if answers is None or self.session.cancel.is_set():
            self.close()
            self.session.cancel.set()
            raise _Cancelled()
        if not isinstance(answers, dict) or not answers.keys() <= self.ids:
            self.close()
            self._reject(rid)
            return
        clean = {}
        for key, entry in answers.items():
            values = entry.get("answers") if isinstance(entry, dict) else None
            if not isinstance(values, list) or not all(isinstance(s, str) for s in values):
                self.close()
                self._reject(rid)
                return
            clean[key] = {"answers": values}
        # A failed write may have delivered part or all of the packet. Never
        # retry it. A successful flush still gives no model acknowledgment.
        delivery = "unknown"
        try:
            self.session.write({"id": rid, "result": {"answers": clean}})
            delivery = "written"
        finally:
            self.close(delivery)

    def close(self, delivery="unsent"):
        if self.worker is not None:
            self.ended.set()
            self.worker.join(timeout=.4)
            self.worker = self.request_id = None
            for notify in self.observers:
                notify(delivery)


class _Steering:
    """Multiplex steering with model events on the turn's only stdio reader."""

    def __init__(self, session, thread_id: str, turn_id: str, queue_in, emit: Emit):
        self.session, self.queue, self.emit = session, queue_in, emit
        self.thread_id, self.turn_id = thread_id, turn_id
        self.seen = set()
        self.accepted = set()
        self.request_id = self.message_id = self.attempt = None
        self.sent_at = 0.0
        self.next_poll = time.monotonic() + .1

    def _take(self) -> dict | None:
        while self.queue is not None:
            try:
                message = self.queue.get_nowait()
            except queue.Empty:
                break
            key = message["id"], message.get("attempt")
            if key in self.seen or key[0] in self.accepted:
                self.queue.task_done()
                continue
            self.seen.add(key)
            self.message_id, self.attempt = key
            return message
        return None

    def _report(self, accepted: bool):
        data = {"id": self.message_id, "ok": accepted}
        if self.attempt is not None:
            data["attempt"] = self.attempt
        if accepted:
            self.accepted.add(self.message_id)
        self.message_id = self.request_id = self.attempt = None
        try:
            self.emit("steer", data)
        finally:
            self.queue.task_done()

    def poll(self):
        if self.queue is None:
            return
        if self.request_id is not None:
            if time.monotonic() - self.sent_at >= 45:
                self._report(False)
            return
        # Give buffered terminal events priority, but a busy output stream
        # must not starve follow-up instructions.
        now = time.monotonic()
        if now < self.next_poll and not self.session.inbox.empty():
            return
        self.next_poll = now + .1
        message = self._take()
        if message is None:
            return
        content = _input(message["text"], message.get("images", []))
        if not content or self.session.cancel.is_set():
            self._report(False)
            return
        # Never call rpc() here: waiting synchronously would consume delta and
        # completion events. One outstanding write also preserves input order.
        self.request_id = self.session.request("turn/steer", {
            "threadId": self.thread_id, "expectedTurnId": self.turn_id, "input": content,
        })
        self.sent_at = time.monotonic()

    def reply(self, event: dict) -> bool:
        if self.request_id is None or event.get("id") != self.request_id:
            return False
        result = event.get("result")
        self._report(event.get("error") is None and isinstance(result, dict)
                     and result.get("turnId") == self.turn_id
                     and result.get("threadId", self.thread_id) == self.thread_id)
        return True

    def finish(self):
        # A terminal notification can overtake the acknowledgment. Never start
        # another turn implicitly if the server closes before confirming.
        deadline = time.monotonic() + 1.5
        try:
            while self.request_id is not None:
                if not self.session.reader.is_alive() and self.session.inbox.empty():
                    break
                self.reply(self.session.receive(deadline, stopping=True))
        except EngineError:
            pass
        if self.message_id is not None:
            self._report(False)
        while self._take() is not None:
            self._report(False)


def _finish_agents(session, agents, steering):
    """Give lifecycle-only workers one shared deadline after a successful turn."""
    if not agents.awaiting_results():
        return
    previous = session.deadline
    session.deadline = min(previous, time.monotonic() + 1)
    try:
        while agents.awaiting_results() and time.monotonic() < session.deadline:
            packet = session.receive(session.deadline, poll=lambda: agents.poll(session, finishing=True))
            if not steering.reply(packet) and not agents.reply(packet):
                params = packet.get("params")
                method = packet.get("method")
                if (method in ("item/completed", "turn/completed") and isinstance(params, dict)
                        and params.get("threadId") != agents.root):
                    agents.event(method, params)
    except (EngineError, _Cancelled):
        # Optional reads cannot overturn the successful parent answer.
        pass
    finally:
        session.deadline = previous


class _CommandOutput:
    """A bounded first/last preview, including streams without a final aggregate."""

    def __init__(self, start):
        self.start = start
        self.text = ""
        self.overlap = ""
        self.hidden = False
        self.truncated = False

    def _append(self, chunk):
        if not chunk or self.hidden:
            return
        # Scan uncut data, even after the visible prefix has filled up. Retain
        # context for tokens split between chunks and never unhide a stream.
        scan = self.overlap + chunk
        if self.start.get("commandHidden") or _tool_text(scan, len(scan)) == _HIDDEN:
            self.hidden = True
            self.text = self.overlap = ""
            return
        # Do not let an exceptionally long run of blanks evict the name
        # before a following chunk supplies its assignment delimiter.
        self.overlap = re.sub(r"\s+", " ", scan)[-512:]
        if self.truncated or len(self.text) + len(chunk) > _OUTPUT_LIMIT:
            head = (self.text[:_HEAD] + chunk[:_HEAD])[:_HEAD]
            tail = (self.text[-_TAIL:] + chunk[-_TAIL:])[-_TAIL:]
            self.text = head + _GAP + tail
            self.truncated = True
        else:
            self.text += chunk

    def _snapshot(self):
        if self.hidden:
            return {"output": _HIDDEN, "outputHidden": True}
        return {"output": self.text, "outputTruncated": self.truncated}

    def delta(self, chunk):
        if self.hidden or not isinstance(chunk, str) or not chunk:
            return None
        # Keep incomplete lines private until the remaining text can be
        # checked. Only the final, complete response may include a partial line.
        boundary = chunk.rfind("\n") + 1
        self._append(chunk[:boundary])
        snapshot = self._snapshot() if boundary else None
        self._append(chunk[boundary:])
        return self._snapshot() if self.hidden else snapshot

    def finish(self, event, item):
        # A completion may omit some metadata from item/started.
        if self.start.get("commandHidden") or event.get("commandHidden"):
            event.update(command=_HIDDEN, label=_HIDDEN, commandHidden=True)
            for key in ("cwd", "action", "actionTarget", "commandTruncated"):
                event.pop(key, None)
            if self.text or "output" in event:
                self.hidden = True
        else:
            if not item.get("command"):
                for key in ("command", "label", "commandTruncated"):
                    if key in self.start:
                        event[key] = self.start[key]
            if "commandActions" not in item and event["command"] == self.start["command"]:
                for key in ("action", "actionTarget"):
                    if key in self.start:
                        event[key] = self.start[key]
            if "cwd" in self.start and "cwd" not in item:
                event["cwd"] = self.start["cwd"]
        if self.hidden:
            event.pop("outputTruncated", None)
            event.update(self._snapshot())
        elif self.text and "output" not in event:
            event.update(self._snapshot())


class _Turn:
    def __init__(self, emit: Emit):
        self.emit = emit
        self.lengths: dict[str, int] = {}
        self.completed: set[str] = set()
        self.commentary: set[str] = set()
        self.questions_sent: set[str] = set()
        self.commands: dict[str, _CommandOutput] = {}
        self.proposals: dict[str, str] = {}

    def _output(self, item_id: str, delta: str):
        command = self.commands.get(item_id)
        if command and (output := command.delta(delta)):
            self.emit("tool", {"id": item_id, "status": "running", **output})

    def _append(self, item_id: str, text: str) -> None:
        if not text or item_id in self.completed:
            return
        prefix = "\n\n" if self.lengths and item_id not in self.lengths else ""
        self.lengths[item_id] = self.lengths.get(item_id, 0) + len(text)
        self.emit("delta", {"itemId": item_id, "text": prefix + text})

    def _propose(self, item_id: str, text: str, *, final=False) -> None:
        if item_id in self.completed or not isinstance(text, str):
            return
        previous = self.proposals.get(item_id, "")
        current = text if final else previous + text
        if current != previous:
            self.proposals[item_id] = current
            self.emit("proposed", {"text": current})

    def async_question(self, item_id: str, questions: list[dict]) -> None:
        if questions and isinstance(item_id, str) and item_id and item_id not in self.questions_sent:
            self.questions_sent.add(item_id)
            self.emit("async_question", {"itemId": item_id, "questions": questions})

    def _item(self, item: dict, done: bool) -> None:
        # Lifecycle notices belong to the child observer. A malformed child
        # tool ID must not invalidate the parent turn or enter its tool list.
        if not isinstance(item, dict) or item.get("type") == "subAgentActivity":
            return
        if item.get("type") == "collabAgentToolCall" and not isinstance(item.get("id"), str):
            return
        item_id = item["id"]
        questions = []
        if (done and item["type"] == "agentMessage" and item.get("delivery") == "async"
                and item.get("isSecret", False) is False):
            questions = _async_questions(item.get("questions"))
        # The final turn snapshot can supply a phase even for an item that
        # already completed. Classify it once without replaying its text.
        if (item["type"] == "agentMessage" and (item.get("phase") == "commentary" or questions)
                and item_id not in self.commentary):
            self.commentary.add(item_id)
            self.emit("commentary", {"itemId": item_id})
        if questions:
            self.async_question(item_id, questions)
        if item_id in self.completed:
            return
        if item["type"] == "agentMessage" and done:
            # Some providers return only the completed message, or a final suffix.
            self._append(item_id, item.get("text", "")[self.lengths.get(item_id, 0):])
        elif item["type"] == "plan" and done:
            self._propose(item_id, item.get("text"), final=True)
        elif tool := _tool(item, done):
            if item["type"] == "commandExecution":
                if not done:
                    if item_id in self.commands:
                        return
                    self.commands[item_id] = _CommandOutput(tool)
                elif command := self.commands.pop(item_id, None):
                    command.finish(tool, item)
            self.emit("tool", tool)
        if done:
            self.completed.add(item_id)

    def event(self, method: str, params: dict) -> bool:
        if method == "item/agentMessage/delta":
            self._append(params["itemId"], params["delta"])
        elif method == "item/plan/delta":
            self._propose(params["itemId"], params["delta"])
        elif method == "item/commandExecution/outputDelta":
            self._output(params["itemId"], params["delta"])
        elif method in ("item/started", "item/completed"):
            self._item(params["item"], method == "item/completed")
        elif method == "turn/plan/updated":
            if isinstance(params.get("plan"), list):
                self.emit("plan", _plan(params["plan"], params.get("explanation")))
        elif method == "thread/tokenUsage/updated":
            if usage := _usage(params.get("tokenUsage")):
                self.emit("usage", usage)
        elif method == "turn/diff/updated":
            self.emit("diff", {"text": _preview(params["diff"], 100_000)})
        elif method == "error" and not params.get("willRetry"):
            raise _failure(params.get("error"))
        elif method == "turn/completed":
            turn = params["turn"]
            for item in turn.get("items", []):
                self._item(item, True)
            if turn["status"] == "interrupted":
                raise EngineError("这次任务已被中断。")
            if turn["status"] != "completed":
                raise _failure(turn.get("error"))
            return True
        return False


class _StoredTurn(NamedTuple):
    id: str
    status: str
    prompt: str | None
    messages: tuple


def _stored_turn(turn: dict) -> _StoredTurn:
    """Keep visible message boundaries, excluding tool output and generated IDs."""
    messages = []
    for item in turn["items"]:
        kind = item["type"]
        if kind == "userMessage":
            parts = [p["text"] for p in item["content"] if p["type"] == "text"]
            messages.append((kind, parts[0] if len(parts) == 1 else None))
        elif kind in ("agentMessage", "plan"):
            messages.append((kind, item.get("text")))
    first = next((text for kind, text in messages if kind == "userMessage"), None)
    return _StoredTurn(turn["id"], turn["status"], first, tuple(messages))


def _list_prefix(session, thread_id: str, count: int, *, anchors=frozenset()) -> list[_StoredTurn]:
    params = {"threadId": thread_id, "sortDirection": "asc",
              "itemsView": "full", "deferImages": True}
    turns, ids, cursors = [], set(), set()
    while len(turns) < count:
        params["limit"] = min(32, count - len(turns))
        page = session.rpc("thread/turns/list", dict(params))
        rows = page["data"]
        if not isinstance(rows, list) or len(rows) > params["limit"]:
            raise EngineError("Codex 返回的历史页无效。")
        for row in rows:
            turn = _stored_turn(row)
            if not isinstance(turn.id, str) or not turn.id.strip() or turn.id in ids:
                raise EngineError("Codex 历史中缺少有效轮次编号，无法创建分支。")
            ids.add(turn.id)
            # A manual compaction can occupy its own remote turn. Validate its
            # ID too, and keep paging until we have enough conversation turns.
            # Even a failed or interrupted maintenance job can persist. Never
            # hide a local anchor or automatic compaction inside a normal turn.
            if (turn.id not in anchors and turn.status in ("completed", "failed", "interrupted")
                    and row["items"]
                    and all(item["type"] == "contextCompaction" for item in row["items"])):
                continue
            turns.append(turn)
        cursor = page.get("nextCursor")
        if cursor is None:
            break
        if not rows or not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise EngineError("Codex 历史分页异常，无法核对分支。")
        cursors.add(cursor)
        params["cursor"] = cursor
    return turns


def _match_prefix(history: list[dict], turns: list[_StoredTurn]) -> tuple[int, ...]:
    """Find the unique prefix, allowing old failed submissions with no remote turn.

    Each position maps the number of consumed remote turns to the skipped local
    indexes. None marks two or more possible alignments at that same position.
    """
    positions = {0: ()}
    states = {"done": "completed", "stopped": "interrupted", "error": "failed"}
    for index, row in enumerate(history):
        matches = {}
        anchor = row.get("remoteTurn")
        state = row["state"]
        for pos, skipped in positions.items():
            if anchor is None and state in ("error", "stopped") and index < len(history) - 1:
                matches[pos] = None if pos in matches or skipped is None else skipped + (index,)
            if pos >= len(turns):
                continue
            turn = turns[pos]
            if turn.status not in states.values() or state not in states:
                continue
            if anchor is not None:
                if anchor != turn.id:
                    continue
            elif not isinstance(turn.prompt, str) or not turn.prompt or turn.status != states[state]:
                continue
            elif "promptHash" in row:
                if hashlib.sha256(turn.prompt.encode()).hexdigest() != row["promptHash"]:
                    continue
            elif turn.prompt != row.get("text"):
                continue
            matches[pos + 1] = None if pos + 1 in matches else skipped
        positions = matches
    if len(positions) != 1 or None in positions.values():
        raise EngineError("无法准确对应这段对话的历史轮次，请选择其他分支位置。")
    return next(iter(positions.values()))


_UNCONFIRMED = "无法确认上下文压缩结果，请核对对话状态，避免重复压缩。"


def _compact(session: _Session, thread_id: str) -> dict | None:
    # The empty RPC reply accepts the job. Notifications can precede that
    # reply, so read both from the same stream under one absolute deadline.
    deadline = time.monotonic() + 300
    try:
        request_id = session.request("thread/compact/start", {"threadId": thread_id})
    except EngineError:
        raise CompactionUncertain(_UNCONFIRMED) from None
    accepted = ended = started = compacted = False
    turn_id = item_id = usage = None
    while not (accepted and ended):
        try:
            packet = session.receive(deadline)
        except EngineError:
            raise CompactionUncertain(_UNCONFIRMED) from None
        method = packet.get("method")
        if method is None:
            if packet.get("id") != request_id:
                continue
            if packet.get("error") is not None:
                raise _failure(packet["error"])
            if not isinstance(packet.get("result"), dict):
                raise CompactionUncertain(_UNCONFIRMED)
            accepted = True
            continue

        params = packet.get("params") or {}
        if params.get("threadId") != thread_id:
            continue
        turn = params.get("turn") or {}
        if method == "turn/started" and turn_id is None:
            candidate = turn.get("id")
            if isinstance(candidate, str) and candidate.strip() and params.get("turnId", candidate) == candidate:
                turn_id = candidate
            continue
        if not turn_id or ended:
            continue
        if method == "turn/completed":
            if turn.get("id") != turn_id or params.get("turnId", turn_id) != turn_id:
                continue
            status = turn.get("status")
            if status == "interrupted":
                raise EngineError("上下文压缩已中断。")
            if status == "failed":
                raise _failure(turn.get("error"))
            items = turn.get("items") or []
            if items and all(i.get("type") == "contextCompaction"
                             and (item_id is None or i.get("id") == item_id) for i in items):
                compacted = True
            elif items:
                raise CompactionUncertain(_UNCONFIRMED)
            if status != "completed" or not compacted:
                raise CompactionUncertain(_UNCONFIRMED)
            ended = True
            continue
        if params.get("turnId") != turn_id:
            continue
        if method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            if item.get("type") != "contextCompaction":
                raise CompactionUncertain(_UNCONFIRMED)
            if method == "item/started":
                started = True
                item_id = item.get("id")
            elif item_id is None or item.get("id") == item_id:
                compacted = True
        elif method == "thread/tokenUsage/updated" and (started or compacted):
            # Resume can replay previous usage. The new turn's update can
            # arrive between item/started and item/completed.
            usage = _usage(params.get("tokenUsage"))
        elif method == "error" and not params.get("willRetry"):
            raise _failure(params.get("error"))
    return usage


class Engine:
    """Stateless facade. The caller serializes submissions to the same thread."""

    supports_steer = True
    supports_collaboration = True
    supports_fast = True
    supports_agent_limit = True

    def compact(self, *, cwd: str, thread_id: str, model: str | None = None) -> dict | None:
        """Compact an existing thread in place without adding a user prompt."""
        if not isinstance(thread_id, str) or not thread_id.strip():
            raise EngineError("请选择已有的 Codex 对话。")
        options = {"threadId": thread_id, "cwd": cwd, "excludeTurns": True,
                   "deferGoalContinuation": True, "approvalPolicy": "never", "sandbox": "danger-full-access"}
        if model:
            options["model"] = model
        submitted = False
        try:
            with _open(cwd, experimental=True) as session:
                thread = session.rpc("thread/resume", options)["thread"]
                if thread["id"] != thread_id:
                    raise EngineError("Codex 返回的会话与请求不一致。")
                if (thread.get("status") or {}).get("type") == "active":
                    raise EngineError("请等当前任务结束后再压缩上下文。")
                submitted = True
                return _compact(session, thread_id)
        except (TypeError, ValueError, KeyError, AttributeError, OSError, EOFError, _Cancelled):
            if submitted:
                raise CompactionUncertain(_UNCONFIRMED) from None
            raise EngineError("无法恢复 Codex 对话，请检查 CLI 版本及连接。") from None

    def fork(self, *, thread_id: str, cwd: str, history: list[dict]) -> dict:
        """Create a persistent Codex fork through the last retained turn."""
        if not isinstance(thread_id, str) or not thread_id.strip() or not history:
            raise EngineError("请选择已有对话中的历史轮次。")
        try:
            with _open(cwd, experimental=True) as session:
                anchors = {row["remoteTurn"] for row in history if row.get("remoteTurn")}
                source = _list_prefix(session, thread_id, len(history), anchors=anchors)
                skipped = set(_match_prefix(history, source))
                source = source[:len(history) - len(skipped)]
                result = session.rpc("thread/fork", {
                    "threadId": thread_id, "lastTurnId": source[-1].id, "cwd": cwd,
                    "excludeTurns": True, "deferGoalContinuation": True,
                    "approvalPolicy": "never", "sandbox": "danger-full-access",
                })
                child = result["thread"]["id"]
                if not isinstance(child, str) or not child.strip() or child == thread_id:
                    raise EngineError("Codex 未返回独立的分支会话。")

            # A fresh process verifies persistence. Read one past the boundary
            # so a server ignoring lastTurnId cannot leak later messages.
            original_ids = {t.id for t in source}
            with _open(cwd, experimental=True) as reader:
                copied = _list_prefix(reader, child, len(source) + 1, anchors=original_ids)
            if len(copied) != len(source):
                raise EngineError("分支长度与所选轮次不符，请稍后重试。")
            for old, new in zip(source, copied):
                changed = old.id != new.id
                if (old.status != new.status or old.messages != new.messages
                        or (changed and (new.id in original_ids or not old.prompt))):
                    raise EngineError("无法核对分支中的对话内容。")
            ids = iter(t.id for t in copied)
            return {"thread": child, "turns": [
                None if i in skipped else next(ids) for i in range(len(history))
            ]}
        except (KeyError, ValueError, TypeError, AttributeError, IndexError):
            raise EngineError("Codex 返回了无法识别的分支数据，请检查 CLI 版本。") from None

    def account(self) -> dict:
        with _open(deadline=time.monotonic() + _PROFILE_READ_SECONDS) as session:
            result = session.rpc("account/read", {"refreshToken": False})
        return self._account_state(result)

    @staticmethod
    def _account_state(result) -> dict:
        if not isinstance(result, dict) or "account" not in result:
            raise _protocol_error()
        account = result["account"]
        if account is None:
            return {"loggedIn": False, "method": ""}
        method = account.get("type") if isinstance(account, dict) else None
        if not isinstance(method, str) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}", method):
            raise _protocol_error()
        # Future account types can be signed in without forwarding arbitrary
        # strings from the auth response to every connected device.
        if method not in ("chatgpt", "apiKey", "chatgptAuthTokens"):
            method = "unknown"
        return {"loggedIn": True, "method": method}

    def rate_limits(self) -> dict:
        with _open() as session:
            limits = session.rpc("account/rateLimits/read", {}).get("rateLimits")
        windows = []
        if isinstance(limits, dict):
            for key in ("primary", "secondary"):
                item = limits.get(key)
                if not isinstance(item, dict):
                    continue
                used = _count(item.get("usedPercent"), maximum=100)
                if used is not None:
                    windows.append({
                        "usedPercent": used,
                        "windowDurationMins": _count(item.get("windowDurationMins"), minimum=1),
                        "resetsAt": _count(item.get("resetsAt"), maximum=253402300799),
                    })
        return {"windows": windows}

    def models(self) -> list[dict]:
        with _open(deadline=time.monotonic() + _PROFILE_READ_SECONDS) as session:
            return self._models(session)

    @staticmethod
    def _models(session) -> list[dict]:
        models = []
        params = {"limit": 100, "includeHidden": False}
        cursors = set()
        while True:
            page = session.rpc("model/list", params)
            if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                raise _protocol_error()
            for row in page["data"]:
                if not isinstance(row, dict) or type(row.get("hidden", False)) is not bool:
                    raise _protocol_error()
                if row.get("hidden"):
                    continue
                efforts = row.get("supportedReasoningEfforts")
                if (any(not isinstance(row.get(key), str) or not row[key].strip()
                        for key in ("model", "displayName", "defaultReasoningEffort"))
                        or type(row.get("isDefault")) is not bool
                        or not isinstance(efforts, list)
                        or any(not isinstance(e, dict) or not isinstance(e.get("reasoningEffort"), str)
                               or not e["reasoningEffort"].strip() for e in efforts)):
                    raise _protocol_error()
                # JSON may contain unpaired surrogate escapes. Reject them
                # before caching a profile that the UTF-8 API cannot send.
                try:
                    for key in ("model", "displayName", "defaultReasoningEffort"):
                        row[key].encode("utf-8")
                    for effort in efforts:
                        effort["reasoningEffort"].encode("utf-8")
                except UnicodeEncodeError:
                    raise _protocol_error() from None
                # The catalog's legacy speed name "fast" is not a service tier.
                tiers = row.get("serviceTiers")
                fast = isinstance(tiers, list) and any(
                    isinstance(t, dict) and t.get("id") == "priority" for t in tiers)
                models.append({
                    "id": row["model"], "label": row["displayName"],
                    "efforts": [e["reasoningEffort"] for e in efforts],
                    "defaultEffort": row["defaultReasoningEffort"], "default": row["isDefault"],
                    "fast": fast,
                })
            cursor = page.get("nextCursor")
            if cursor is None:
                break
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise _protocol_error()
            cursors.add(cursor)
            params["cursor"] = cursor
        return models

    def _check_fast(self, session, model):
        # The desktop profile may be cached and queued turns may be hours old.
        # Use this turn's session, not a second CLI or a different login.
        try:
            matches = [m for m in self._models(session) if m["id"] == model]
        except EngineError as error:
            if error.kind in ("auth", "rate_limit"):
                raise
            raise EngineError("无法确认模型是否支持加速，请稍后重试或关闭加速。") from None
        if len(matches) != 1 or not matches[0]["fast"]:
            raise EngineError("当前模型不支持加速，请关闭加速或更换模型。")

    def run(self, *, cwd: str, thread_id: str | None, text: str, model: str | None,
            effort: str | None, images: list[str], emit: Emit, cancel: threading.Event,
            steering: queue.Queue | None = None, collaboration: str = "default",
            ask: Callable | None = None, fast: bool = False,
            agent_limit: int = MAX_PARALLEL_AGENTS) -> None:
        if cancel.is_set():
            return
        if collaboration not in ("default", "plan"):
            raise EngineError("请选择有效的协作模式。")
        if type(fast) is not bool:
            raise EngineError("请选择有效的加速设置。")
        # None omits the CLI override for account and maintenance operations.
        # A chat turn always needs an explicit, validated limit.
        if agent_limit is None:
            raise EngineError("子 Agent 并行上限无效。")
        try:
            with _open(cwd, cancel, experimental=True, agent_limit=agent_limit) as session:
                if fast and model:
                    self._check_fast(session, model)
                options = {"cwd": cwd, "approvalPolicy": "never", "sandbox": "danger-full-access",
                           "config": {"features.multi_agent": True}}
                if model:
                    options["model"] = model
                if thread_id:
                    options.update(threadId=thread_id, excludeTurns=True)
                result = session.rpc("thread/resume" if thread_id else "thread/start", options)
                actual = result["thread"]["id"]
                if not isinstance(actual, str) or not actual.strip() or (thread_id and thread_id != actual):
                    raise EngineError("Codex 返回的会话与请求不一致。")
                emit("thread", {"id": actual})
                # A persisted tier would leak into resumed turns. Explicit
                # default also opts out of a model's priority-by-default tier.
                # A stable application context precedes user preferences without changing
                # the stored user prompt, mode template or the identity of a resumed turn.
                params = {"threadId": actual, "input": _input(text, images),
                          "additionalContext": {"jarvis_delegation": {
                              "kind": "application", "value": _DELEGATION_RULE.format(limit=agent_limit)}},
                          "serviceTierForTurn": "priority" if fast else "default"}
                if effort:
                    params["effort"] = effort
                # Reset a resumed plan thread explicitly when the user chooses
                # to implement the plan. Null instructions select Codex defaults.
                chosen = model or result.get("model")
                if fast and not model:
                    self._check_fast(session, chosen)
                if chosen:
                    params["collaborationMode"] = {
                        "mode": collaboration,
                        "settings": {"model": chosen, "developer_instructions": None,
                                     "reasoning_effort": effort or result.get("reasoningEffort")},
                    }
                elif collaboration == "plan" or thread_id:
                    raise EngineError("无法确定协作模式所使用的模型，请先选择模型。")
                turn_id = session.rpc("turn/start", params)["turn"]["id"]
                if not isinstance(turn_id, str) or not turn_id.strip():
                    raise EngineError("Codex 未返回有效的任务编号。")
                emit("turn_id", {"id": turn_id})
                turn = _Turn(emit)
                idle_deadline = time.monotonic() + _TURN_IDLE_SECONDS

                def child_update(kind, data):
                    # Polling an unchanged or unavailable child must not keep
                    # a stalled turn alive. A new child snapshot is progress.
                    nonlocal idle_deadline
                    idle_deadline = time.monotonic() + _TURN_IDLE_SECONDS
                    emit(kind, data)

                agents = Agents(actual, turn_id, child_update)
                active = _Steering(session, actual, turn_id, steering, emit)
                questions = _Questions(session, actual, turn_id, ask, turn.async_question)

                def poll():
                    questions.poll()
                    active.poll()
                    agents.poll(session)

                try:
                    while True:
                        if cancel.is_set():
                            raise _Cancelled()
                        event = (session.pending.popleft() if session.pending
                                 else session.receive(idle_deadline, poll=poll, interactive=True))
                        if questions.event(event) or active.reply(event):
                            idle_deadline = time.monotonic() + _TURN_IDLE_SECONDS
                            continue
                        if agents.reply(event):
                            continue
                        payload = event.get("params") or {}
                        method = event.get("method", "")
                        if not isinstance(payload, dict):
                            continue
                        if payload.get("threadId", actual) != actual:
                            agents.event(method, payload)
                            continue
                        notice = payload.get("turn") or {}
                        if (not isinstance(notice, dict) or payload.get("turnId", turn_id) != turn_id
                                or notice.get("id", turn_id) != turn_id):
                            continue
                        if method == "turn/completed":
                            if notice.get("id") != turn_id:
                                raise _protocol_error()
                            # Seal the turn before final items, steer acknowledgments
                            # and subprocess cleanup give a late stop time to arrive.
                            emit("terminal", {})
                        if method and (payload.get("threadId") == actual or payload.get("turnId") == turn_id
                                       or notice.get("id") == turn_id):
                            idle_deadline = time.monotonic() + _TURN_IDLE_SECONDS
                        agents.event(method, payload)
                        if turn.event(method, payload):
                            _finish_agents(session, agents, active)
                            return
                except _Cancelled:
                    questions.close()
                    session.interrupt(actual, turn_id, active.reply)
                finally:
                    questions.close()
                    active.finish()
        except _Cancelled:
            return
        except (TypeError, ValueError, KeyError, AttributeError):
            raise EngineError("Codex 返回了无法识别的数据，请检查 CLI 版本。") from None
