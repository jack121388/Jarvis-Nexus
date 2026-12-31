"""Private stdio bridge to the existing OmniGen registration in Codex."""
from contextlib import ExitStack, contextmanager
import hashlib
import json
import math
import re
import tempfile
import threading
import time

from ..codex import engine


_SERVER = "omnigen"
_SUBMIT = {"generate_image", "generate_video"}
_TOOLS = _SUBMIT | {"list_generation_models", "list_canvas_workflows", "get_generation_task"}
_ID = re.compile("[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


class Unavailable(RuntimeError):
    """Discovery, validation or an unconfirmed read failed."""


class UnknownResult(RuntimeError):
    """A generation request may have reached the service. Never replay it."""


@contextmanager
def _guard(failure=Unavailable):
    # RPC errors, parsing failures and local paths must stay inside this module.
    # Caller authorization checks and business logic run outside this guard.
    try:
        yield
        return
    except Exception:
        pass
    raise failure() from None


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _result(response):
    error = response.get("isError")
    if error is not None and error is not False:
        raise ValueError
    result = response.get("structuredContent")
    if result is None:
        blocks = response["content"]
        if not isinstance(blocks, list) or len(blocks) != 1 or blocks[0]["type"] != "text":
            raise ValueError
        text = blocks[0]["text"]
        if not isinstance(text, str) or len(text) > 4 << 20:
            raise ValueError
        result = json.loads(text, object_pairs_hook=_unique)
    # Reject arrays, NaN/Infinity (including exponent overflow), unpaired
    # surrogates and oversized replies on both MCP representation paths.
    if not isinstance(result, dict) or len(_encode(result)) > 4 << 20:
        raise ValueError
    return result


def _arguments(name, args):
    # The catalog constructs a confirmed selection. Keep the wire narrow even
    # if a future caller accidentally passes through a complete API request.
    encoded = _encode(args)
    if type(args) is not dict or len(encoded) > 128 << 10:
        raise ValueError
    # Freeze a private copy before the final authorization check.
    args = json.loads(encoded)
    if name == "list_generation_models":
        if set(args) != {"modality"} or args["modality"] not in ("image", "video"):
            raise ValueError
    elif name == "list_canvas_workflows":
        # Preview lists three choices. Status may look for an existing
        # authorized workflow further down the editable list.
        if args["can_edit"] is not True or type(args["limit"]) is not int:
            raise ValueError
        if "page" in args:
            if (set(args) != {"can_edit", "limit", "page"} or args["limit"] != 100
                    or type(args["page"]) is not int or not 1 <= args["page"] <= 5):
                raise ValueError
        elif set(args) != {"can_edit", "limit"} or args["limit"] != 3:
            raise ValueError
    elif name == "get_generation_task":
        if set(args) != {"task_id"} or not _ID.fullmatch(args["task_id"]):
            raise ValueError
    elif name in _SUBMIT:
        if (set(args) != {"model", "provider", "prompt", "params", "canvas", "idempotency_key"}
                or not all(_ID.fullmatch(args[k]) for k in ("model", "provider"))
                or not isinstance(args["prompt"], str) or not args["prompt"].strip()
                or len(args["prompt"]) > 4000 or "\0" in args["prompt"]
                or not re.fullmatch("[a-f0-9]{32}", args["idempotency_key"])
                or type(args["canvas"]) is not dict or set(args["canvas"]) != {"workflow_id"}
                or not _ID.fullmatch(args["canvas"]["workflow_id"])):
            raise ValueError
        _parameters(name, args["params"])
    else:
        raise ValueError
    return args


def _parameters(name, params):
    if type(params) is not dict or not {"aspect_ratio", "resolution"} <= params.keys():
        raise ValueError
    strings = {"aspect_ratio", "resolution", "output_format"}
    if name == "generate_image":
        strings.update(("quality", "variant"))
        if (params.keys() - strings - {"transparent_background"}
                or type(params.get("transparent_background", False)) is not bool):
            raise ValueError
    elif (params.keys() - strings - {"duration", "generate_audio", "video_mode"}
          or type(params["duration"]) is not int or params["duration"] <= 0
          or params["generate_audio"] is not False or params["video_mode"] != "frames"):
        raise ValueError
    for key in strings & params.keys():
        if not _ID.fullmatch(params[key]) or len(params[key]) > 32 or "::" in params[key]:
            raise ValueError


def _registration(row):
    if row.get("runtimeStatus") not in (None, "connected") or row.get("toolsError") is not None:
        raise ValueError
    tools = {}
    for key, tool in row["tools"].items():
        name = tool["name"]
        if key in _TOOLS and key != name:
            raise ValueError
        if name in _TOOLS:
            if name in tools or not isinstance(tool["inputSchema"], dict):
                raise ValueError
            tools[name] = tool["inputSchema"]
    if not tools:
        raise ValueError
    # This detects registration and schema drift, not an account change at
    # the same origin. Never retain or expose the raw URL or server metadata.
    source = {k: row.get(k) for k in ("name", "environmentId", "pluginId", "httpOrigin", "httpUrl")}
    return tools, hashlib.sha256(_encode([source, tools])).hexdigest()


class _Client:
    def __init__(self, session, deadline, check, closed):
        self._session, self._deadline = session, deadline
        self._check, self._closed = check, closed
        self._lock = threading.Lock()
        self._submitted = False

    def _rpc(self, method, params, *, submit=False):
        _authorize(self._check)
        if self._closed.is_set() or time.monotonic() >= self._deadline:
            raise Unavailable
        if submit:
            self._submitted = True
        failure = UnknownResult if submit else Unavailable
        try:
            with _guard(failure):
                reply = self._session.rpc(method, params)
                if time.monotonic() >= self._deadline or not isinstance(reply, dict):
                    raise ValueError
                return reply
        finally:
            _authorize(self._check, failure)

    def _discover(self, cwd):
        reply = self._rpc("thread/start", {
            "cwd": cwd, "ephemeral": True, "sandbox": "read-only", "approvalPolicy": "never",
        })
        with _guard():
            thread = reply["thread"]
            self._thread = thread["id"]
            if not _ID.fullmatch(self._thread) or thread["ephemeral"] is not True or thread["turns"] != []:
                raise ValueError
        delay = .1
        while True:
            row = self._status()
            if row.get("runtimeStatus") not in ("starting", "notStarted"):
                break
            # Starting an ephemeral thread can return before MCP initialization.
            time.sleep(min(delay, max(0, self._deadline - time.monotonic())))
            delay = min(delay * 2, 1)
        with _guard():
            self.tools, self.binding = _registration(row)
            self._allowed = frozenset(self.tools)

    def _status(self):
        params = {"threadId": self._thread, "serverName": _SERVER, "limit": 100}
        cursors, matches = set(), []
        while True:
            page = self._rpc("mcpServerStatus/list", params)
            with _guard():
                if not isinstance(page["data"], list):
                    raise ValueError
                matches.extend(row for row in page["data"] if row["name"] == _SERVER)
                cursor = page.get("nextCursor")
                if cursor is None:
                    if len(matches) != 1:
                        raise ValueError
                    return matches[0]
                if not isinstance(cursor, str) or not cursor.strip() or cursor in cursors or len(cursors) >= 16:
                    raise ValueError
                cursors.add(cursor)
                params = dict(params, cursor=cursor)

    def call(self, name, arguments):
        with self._lock:
            with _guard():
                if (type(name) is not str or name not in self._allowed
                        or self._submitted and name in _SUBMIT):
                    raise ValueError
                params = {"threadId": self._thread, "server": _SERVER, "tool": name,
                          "arguments": _arguments(name, arguments)}
            submit = name in _SUBMIT
            reply = self._rpc("mcpServer/tool/call", params, submit=submit)
            with _guard(UnknownResult if submit else Unavailable):
                return _result(reply)


def _authorize(check, failure=Unavailable):
    try:
        result = check()
    except (PermissionError, ValueError):
        # The API owns revocation and cancellation messages.
        raise
    except Exception:
        raise failure() from None
    if result is not None and result is not True:
        raise PermissionError


@contextmanager
def connected(timeout, check):
    """Use one private CLI, empty ephemeral thread and deadline. No model turn."""
    with _guard():
        if type(timeout) not in (int, float) or not 0 < timeout < math.inf or not callable(check):
            raise ValueError
        deadline = time.monotonic() + timeout
    _authorize(check)
    resources, closed = ExitStack(), threading.Event()
    client = None
    try:
        with _guard():
            cwd = resources.enter_context(tempfile.TemporaryDirectory(prefix="jarvis-omnigen-"))
            session = resources.enter_context(engine._open(
                cwd, closed, experimental=True, deadline=deadline))
        client = _Client(session, deadline, check, closed)
        client._discover(cwd)
        yield client
    finally:
        # Even on success no child of this private CLI should outlive the call.
        closed.set()
        with _guard(UnknownResult if client and client._submitted else Unavailable):
            resources.close()
