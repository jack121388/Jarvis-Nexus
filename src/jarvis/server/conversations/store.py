"""Persistent projects, Codex thread mapping and a small cross-device event feed."""
import base64
import binascii
from collections import OrderedDict
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
import hashlib
import json
import os
import queue
import secrets
import sqlite3
import stat
import threading
import time
from pathlib import Path

from ..channels.session import chat_origins, current_chats
from ..projects import editing
from ..codex import engine as codex
from ..codex.role_guard import RoleGuard
from . import agents, employees, personalization
from ._task_state import project_tasks, revised_turn
from ..tasks import deliveries
from ..projects import workspace
from ..values import clean, filename, require, uid, validate_request_id


ATTACHMENT_LIMIT = 16 * 1024 * 1024
_SCENE_COUNT = 10
_SCAN_LIMIT = 768
_SCAN_BYTES = 1024 * 1024
_PROMPT_BYTES = 512 * 1024
_TURN_RANGE = """
    FROM turns WHERE chat=? AND (created,rowid) >= (?,?) AND (created,rowid) <= (?,?)
    ORDER BY created,rowid LIMIT ?
"""

# SQLite matches a partial index by its exact predicate. Guard the JSON read
# so one damaged legacy record cannot prevent building the index at startup.
_DONE = "CASE WHEN json_valid(content) THEN json_extract(content,'$.state') END='done'"
_LATEST_DONE = f"SELECT id FROM turns WHERE chat=? AND {_DONE} ORDER BY created DESC,rowid DESC LIMIT 1"


class CompactConflict(ValueError):
    """A compression request no longer applies to this conversation."""


class ChangeConflict(ValueError):
    """The metadata or context this action was based on has changed."""


def _check_message_source(req):
    # A previous client may still refer to an unsent message by ID.
    if "draftId" in req or "draftVersion" in req:
        raise ChangeConflict("共享草稿功能已移除。请更新 Jarvis，核对内容后重新发送。")


def _validate_scene(value):
    require(type(value) is int and 0 <= value < _SCENE_COUNT, "请选择有效的办公室场景")


def _prompt_text(value):
    # Indentation and trailing line breaks can be part of the instruction.
    if value is None:
        return ""
    require(isinstance(value, str))
    require(len(value) <= 150000 and "\x00" not in value, "内容过长或包含无效字符")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("消息包含无效字符") from None
    return "" if value.isspace() else value


_COMPACT_MESSAGES = {
    "running": "正在压缩上下文…",
    "done": "上下文已压缩，原消息已保留。",
    "failed": "上下文压缩失败，请稍后重试。",
    "unknown": "无法确认压缩结果，已保留原消息，不会重复压缩。",
}


def _public_compaction(row):
    status = {k: row[k] for k in ("state", "turn", "device", "started", "finished")}
    return dict(status, message=_COMPACT_MESSAGES[row["state"]],
                usage=json.loads(row["usage"]) if row["usage"] else None)


def _compact_usage(data):
    # Do not persist raw engine fields or expose counters the UI cannot represent.
    if not isinstance(data, dict):
        return None
    result = {k: data[k] for k in ("input", "output", "contextUsed", "contextWindow")
              if type(data.get(k)) is int and 0 <= data[k] < 2**53 and (k != "contextWindow" or data[k] > 0)}
    return json.dumps(result) if "input" in result and "output" in result else None


def _write_blocked(error, *, locks_only=False):
    # Keep reads available if storage temporarily stops accepting writes.
    # Extended SQLite codes have the primary code in their low byte.
    code = getattr(error, "sqlite_errorcode", None)
    if code is None:
        if str(error) in ("database is locked", "database table is locked"):
            return True
        return not locks_only and str(error) in (
            "database or disk is full", "attempt to write a readonly database", "disk I/O error")
    primary = code & 255
    return primary in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or (
        not locks_only and primary in (sqlite3.SQLITE_FULL, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_IOERR))


class ActiveTurn(threading.Event):
    """Cancellation handle bound to one local turn, never to the whole chat."""
    def __init__(self, tid, *, origin=""):
        super().__init__()
        self.id = tid
        self.origin = origin
        self.steering = queue.Queue()
        self.attempts = {}
        self.question = None
        self.had_question = False
        # An input RPC takes precedence. Retain earlier optional questions
        # and their stable IDs while the model continues to work.
        self.rpc_pending = False
        self.async_questions = OrderedDict()
        self.asked = set()
        self.response = None
        self.record_answer = None
        self.question_ended = None
        # Keep uncommitted engine events until their transaction succeeds.
        self.remote = self.remote_turn = None
        self.acks = {}
        self.subagents = {}
        self.terminal = False
        self.final = None
        self.ended = None
        self.submitted = False
        self.before_submit = None
        self.confirmed = ""
        self.task_tools, self.task_seen, self.hidden_workers = [], {}, set()
        self.checked_next = None

    def on_submitting(self):
        # This is a one-way boundary. Even an RPC failure after this point
        # cannot prove that the instruction never reached the model.
        if self.before_submit is not None:
            self.before_submit()
        self.submitted = True

    def pending_question(self):
        if (self.terminal or self.final is not None or self.is_set() or self.response
                or (self.question_ended and self.question_ended.is_set())):
            return None
        if self.question or self.rpc_pending:
            return self.question
        return next(iter(self.async_questions.values()), None)

    def steer(self, packet):
        packet["attempt"] = self.attempts[packet["id"]] = uid()
        self.steering.put_nowait(packet)


def _attachment_name(value):
    name = filename(value)
    if os.name == "nt":
        reserved = os.path.isreserved(name) if hasattr(os.path, "isreserved") else Path(name).is_reserved()
        require(not reserved and not name.endswith("."), "请更换附件名称")
    return name


def _message_options(req):
    model, effort = clean(req.get("model"), 100), clean(req.get("effort"), 24)
    model.encode("utf-8")
    target = clean(req.get("target"), 20) or "auto"
    collaboration = clean(req.get("collaboration"), 10, "default")
    require(collaboration in {"default", "plan"})
    require(target in {"auto", "server", "windows", "mac"})
    require(effort in {"", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"})
    options = dict(model=model, effort=effort, target=target, collaboration=collaboration)
    require(type(req.get("fast", False)) is bool, "请选择有效的加速设置")
    if req.get("fast"):
        options["fast"] = True
    return options


def _strip_legacy_fields(body):
    """Never expose or copy retired preferences to new messages."""
    for field in ("_memoryPrefix", "_memoryVersion", "memoryCount", "memoryStale"):
        body.pop(field, None)


def _message_body(row, *, history=False):
    try:
        body = json.loads(row["content"])
    except (ValueError, RecursionError):
        if not history:
            raise
        body = None
    # Preserve cursors and surrounding history. Never write a placeholder
    # back to the database or substitute one into an outgoing message.
    if history and not isinstance(body, dict):
        return dict(text="", answer="", files=[], tools=[], steers=[], state="error",
                    error="读取失败", model="", effort="", target="auto")
    if history and "state" not in body:
        body.update(state="error", error="读取失败")
    _strip_legacy_fields(body)
    body.pop("_promptHash", None)
    body.pop("_employeeMatch", None)
    return body


_PENDING_UNREADABLE = "这条待发消息无法读取，已保留原记录。请核对后再移除。"


def _pending_body(row, *, display=False):
    """A damaged queue item must not block saving the preceding answer."""
    try:
        body = _message_body(row)
        _check_event_text(body)
        options = _message_options(body)
        require(all(body[k] == options[k] for k in ("model", "effort", "target")))
        require(isinstance(body.get("_queueContext", {}), dict))
        require(isinstance(body.get("_originPrefix", ""), str))
        if "_queueVersion" in body:
            validate_request_id(body["_queueVersion"])
        require(not {"id", "created", "device", "status", "paused", "unavailable", "_sourceFiles"} & body.keys())
        files = body["files"]
        require(isinstance(files, list) and len(files) <= 8)
        require(isinstance(body["text"], str) and (_prompt_text(body["text"]) or files))
        for item in files:
            require(isinstance(item, dict) and _attachment_name(item["name"]) == item["name"]
                    and type(item["size"]) is int and 0 <= item["size"] <= ATTACHMENT_LIMIT
                    and type(item["image"]) is bool)
        return body
    except (AttributeError, KeyError, RecursionError, TypeError, ValueError):
        if not display:
            raise ChangeConflict(_PENDING_UNREADABLE) from None
        # Use a content-derived version, never the unreadable record's stamp.
        # This placeholder is for display and explicit removal only.
        return dict(text="读取失败", files=[], model="", effort="", target="auto",
                    collaboration="default", unavailable=True)


def _queue_version(row, message):
    if "_queueVersion" in message:
        return message["_queueVersion"]
    # A pending message from an older release has no stored revision. Both
    # devices must agree on one across reads and restarts, without a migration.
    source = "\0".join((row["id"], row["device"], row["content"]))
    return hashlib.sha256(source.encode()).hexdigest()[:32]


def _local_path(p):
    """Refuse redirected application directories, including loops and broken links."""
    try:
        return p.resolve() == p
    except (OSError, RuntimeError):
        return False


def _tool_rows(turn):
    # A partial legacy entry must not prevent interruption recovery. Only
    # filter it for display and status updates, preserving the original data.
    items = turn.get("tools")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _finish_tools(turn):
    # A completed conversation does not imply successful subprocesses. Missing
    # completion notices are distinct from a known non-zero exit status.
    for item in _tool_rows(turn):
        if item.get("status") == "running":
            item["status"] = "stopped" if turn["state"] == "stopped" else "unknown"


def _check_event_text(value):
    # Validate before mutating an in-memory snapshot. A lone surrogate in a
    # provider ID or nested field would make every later SQLite flush fail.
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_event_text(key)
            _check_event_text(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            _check_event_text(item)


def _record_tool(turn, patch, starts):
    tools = turn["tools"]
    item = next((t for t in tools if t["id"] == patch["id"]), None)
    if item is None:
        item = {}
        tools.append(item)
    elif item.get("status") in {"done", "error", "stopped", "unknown"} and patch.get("status") == "running":
        return item
    command_hidden, output_hidden = item.get("commandHidden"), item.get("outputHidden")
    if patch.get("kind") and patch.get("label") and patch.get("status") in ("done", "error", "stopped"):
        # The final event is authoritative, e.g. a now-redacted command
        # must not leave a previously visible action or working directory.
        item.clear()
    item.update(patch)
    if command_hidden or item.get("commandHidden"):
        item["commandHidden"] = True
        for key in ("action", "actionTarget", "cwd", "commandTruncated"):
            item.pop(key, None)
        item["command"] = item["label"] = "含敏感信息，已隐藏"
        item["outputHidden"] = True
    if output_hidden or item.get("outputHidden"):
        item["outputHidden"] = True
        item.pop("outputTruncated", None)
        item["output"] = "含敏感信息，已隐藏"
    if not item.get("kind"):
        return item
    key = item["id"]
    if item.get("status") == "running":
        if key not in starts:
            starts[key] = (time.monotonic(), round(time.time() * 1000))
        item["startedAt"] = starts[key][1]
    elif key in starts:
        began, item["startedAt"] = starts.pop(key)
        if item.get("durationMs") is None:
            item["durationMs"] = max(0, round((time.monotonic() - began) * 1000))
            item["estimated"] = True
    return item


class Store:
    def __init__(self, root, engine):
        self.root, self.engine = Path(root).resolve(), engine
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self._upload_slots = threading.BoundedSemaphore(2)
        self.revision = secrets.randbits(42)
        self.initial_file_rev = self.revision
        self.file_versions = {}
        # Field generations are scoped to this writer's lifetime. On restart
        # fresh reads are required, but accepted requests keep their receipts.
        self._change_epoch = uid()
        self._agent_rev = uid()
        self._agent_signals = OrderedDict()
        self._generations = {}
        self.running = {}
        self.tasks = self.snapshots = None
        self.writing = {}  # Project ID -> active file saves and Git writes.
        self._compaction_writes = {}
        self.forking = {}  # (device, request ID) -> source conversation until CLI fork completes
        self.db = sqlite3.connect(self.root / "jarvis.db", check_same_thread=False,
                                  isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(f"""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS projects(
              id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
              path TEXT NOT NULL UNIQUE, created REAL);
            CREATE TABLE IF NOT EXISTS project_pins(
              project TEXT PRIMARY KEY REFERENCES projects(id), pinned_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS chats(
              id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects,
              title TEXT NOT NULL, model TEXT, effort TEXT, target TEXT,
              updated REAL, status TEXT, archived INTEGER DEFAULT 0,
              remote TEXT, pinned INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS turns(
              id TEXT PRIMARY KEY, chat TEXT NOT NULL REFERENCES chats,
              created REAL, device TEXT, content TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS by_chat ON turns(chat, created);
            CREATE INDEX IF NOT EXISTS by_done ON turns(chat, created) WHERE {_DONE};
            CREATE TABLE IF NOT EXISTS outbox(
              id TEXT PRIMARY KEY, chat TEXT NOT NULL REFERENCES chats,
              created REAL NOT NULL, device TEXT NOT NULL, content TEXT NOT NULL,
              position INTEGER NOT NULL, status TEXT NOT NULL, paused INTEGER DEFAULT 0);
            CREATE INDEX IF NOT EXISTS by_position ON outbox(chat, position);
            CREATE TABLE IF NOT EXISTS send_receipts(
              device TEXT NOT NULL, request_id TEXT NOT NULL, digest BLOB NOT NULL,
              chat TEXT NOT NULL REFERENCES chats, PRIMARY KEY(device, request_id));
            CREATE TABLE IF NOT EXISTS change_receipts(
              device TEXT NOT NULL, request_id TEXT NOT NULL, digest BLOB NOT NULL,
              version TEXT NOT NULL, resource_kind TEXT NOT NULL, resource_id TEXT NOT NULL,
              PRIMARY KEY(device, request_id));
            CREATE INDEX IF NOT EXISTS changed_resources ON change_receipts(resource_kind,resource_id);
            CREATE TABLE IF NOT EXISTS chat_compactions(
              device TEXT NOT NULL, request_id TEXT NOT NULL, chat TEXT NOT NULL REFERENCES chats,
              turn TEXT NOT NULL REFERENCES turns, started REAL NOT NULL, finished REAL, usage TEXT,
              state TEXT NOT NULL CHECK(state IN ('running','done','failed','unknown')),
              PRIMARY KEY(device, request_id));
            CREATE INDEX IF NOT EXISTS compact_by_chat ON chat_compactions(chat);
            CREATE UNIQUE INDEX IF NOT EXISTS compact_active ON chat_compactions(chat) WHERE state='running';
            CREATE UNIQUE INDEX IF NOT EXISTS compact_once ON chat_compactions(chat,turn) WHERE state!='failed';
            CREATE TABLE IF NOT EXISTS branches(
              chat TEXT PRIMARY KEY REFERENCES chats(id), parent TEXT NOT NULL REFERENCES chats(id),
              fork_turn TEXT NOT NULL REFERENCES turns(id), action TEXT NOT NULL, prefix_count INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS child_branches ON branches(parent, fork_turn);
            CREATE TABLE IF NOT EXISTS remote_turns(
              turn TEXT PRIMARY KEY REFERENCES turns(id), remote TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chat_activity(
              chat TEXT PRIMARY KEY REFERENCES chats(id), turn TEXT NOT NULL REFERENCES turns(id),
              state TEXT NOT NULL CHECK(state IN ('done','error','stopped')), ended REAL NOT NULL,
              unread INTEGER NOT NULL, stamp TEXT NOT NULL, manual INTEGER NOT NULL);
        """)
        # Only interrupted work creates a new activity on startup. Old history
        # and copied branch prefixes must not produce a flood of unread items.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            # Keep existing offices and allow older writers to omit the column.
            if not any(c["name"] == "scene" for c in self.db.execute("PRAGMA table_info(chats)")):
                self.db.execute("ALTER TABLE chats ADD COLUMN scene INTEGER NOT NULL DEFAULT 0 "
                                f"CHECK(typeof(scene)='integer' AND scene >= 0 AND scene < {_SCENE_COUNT})")
            agents.recover(self.db)
            deliveries.install(self.db)
            personalization.recover(self.db)
            # A remote operation may already have completed before a crash. Keep
            # its receipt and never start a second compaction of the same head.
            self.db.execute("UPDATE chat_compactions SET state='unknown',finished=? WHERE state='running'",
                            (time.time(),))
            self.db.execute("UPDATE outbox SET paused=1,status='queued'")
            interrupted = self.db.execute("""
                SELECT t.id,t.chat,t.content FROM chats c JOIN turns t ON t.id=(
                  SELECT id FROM turns WHERE chat=c.id ORDER BY created DESC,rowid DESC LIMIT 1
                ) WHERE c.status='running' AND json_valid(t.content)
            """).fetchall()
            checkpoints = interrupted and self._has_table("task_center")
            for row in interrupted:
                task = json.loads(row["content"])
                if isinstance(task, dict) and task.get("state") == "running":
                    # Older stores did not distinguish crash recovery from user
                    # cancellation. Persist the difference across startup failures
                    # until Task Center imports this non-replayable turn.
                    if not checkpoints or not self.db.execute(
                            "SELECT 1 FROM task_center WHERE id=?", (row["id"],)).fetchone():
                        task["_legacyInterrupted"] = True
                    task["state"] = "stopped"
                    deliveries.recover(self.db, row["chat"], row["id"], task)
                    _finish_tools(task)
                    self.db.execute("UPDATE turns SET content=? WHERE id=?", (json.dumps(task), row["id"]))
                    self._finish(row["chat"], row["id"], "stopped")
            self.db.execute("UPDATE chats SET status='stopped' WHERE status='running'")
        if not self.db.execute("SELECT 1 FROM projects").fetchone():
            self._create_project(uid(), "工作区")
        # Every conversation needs a durable FK and a working directory.
        # Project creation reserves names starting with a dot for internal use.
        row = self.db.execute("SELECT id FROM projects WHERE name='.unscoped-' || id").fetchone()
        if row:
            self.unscoped = row["id"]
            validate_request_id(self.unscoped)
        else:
            self.unscoped = uid()
            self._create_project(self.unscoped, ".unscoped-" + self.unscoped)
        self.channel_peers = {}
        self.channel_origins = chat_origins(self)
        # Clients bind credentials and local drafts to the original workspace ID.
        # After that project is removed it must no longer be a navigation target.
        if self._has_table("workspace_anchor"):
            self.initial_project = self.db.execute("SELECT project FROM workspace_anchor WHERE id=1").fetchone()[0]
            validate_request_id(self.initial_project)
        else:
            self.initial_project = self._default_project()

    def _has_table(self, name):
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()

    def _default_project(self):
        row = self.db.execute("SELECT id FROM projects WHERE id!=? ORDER BY created,rowid LIMIT 1",
                              (self.unscoped,)).fetchone()
        return row[0] if row else self.unscoped

    def tick(self):
        self.revision += 1
        self.changed.notify_all()

    @contextmanager
    def _interactive_write(self, *, reject=True):
        # Under self.lock. Don't stall stop, callbacks and other chats behind
        # an external writer. Preserve storage errors for channel retries.
        timeout = self.db.execute("PRAGMA busy_timeout").fetchone()[0]
        self.db.execute("PRAGMA busy_timeout=0")
        try:
            yield
        except sqlite3.OperationalError as error:
            if not reject or not _write_blocked(error, locks_only=True):
                raise
            raise ChangeConflict("服务暂不可用，请稍后重试") from None
        finally:
            self.db.execute(f"PRAGMA busy_timeout={timeout}")

    def personalization(self):
        with self.lock:
            return personalization.read(self.db)

    def save_personalization(self, req):
        with self.changed, self._interactive_write():
            result = personalization.save(self.db, req)
            if result is None:
                raise ChangeConflict("自定义指令已在其他设备上更新，请重新读取后再保存")
            if result["revision"] != req["revision"]:
                self.tick()
            return result

    def save_agent_limit(self, req):
        with self.changed, self._interactive_write(reject=False):
            result = agents.save_limit(self.db, req)
            if result is None:
                raise ChangeConflict("其他设备已更新并行上限，请核对后再保存")
            if result["revision"] != req["revision"]:
                self.tick()
            return result

    def save_agent_names(self, req):
        with self.changed, self._interactive_write(reject=False):
            result = agents.save_names(self.db, req)
            if result is None:
                raise ChangeConflict("其他设备已更新员工名单，请核对后再保存")
            if result["revision"] != req["revision"]:
                self.tick()
            return result

    def files_changed(self, pid):
        with self.changed:
            self.file_versions[pid] = self.revision + 1
            self.tick()

    def wait(self, previous, seconds=12):
        with self.changed:
            self._flush_finished()
            self.changed.wait_for(lambda: self.revision != previous, timeout=seconds)
            self._flush_finished()
            self._flush_compactions()
            return self.revision

    def project(self, title):
        name = filename(title)
        require(len(name) <= 52 and not name.startswith("."), "项目名须为 1 到 52 个字符，不能以点开头")
        with self.lock, self._interactive_write():
            return self._create_project(uid(), name)

    def _create_project(self, pid, name):
        with self.lock:
            base = self.root / "projects"
            base.mkdir(mode=0o700, exist_ok=True)
            require(_local_path(base), "项目目录不能重定向")
            path = base / name
            require(not self.db.execute("SELECT 1 FROM projects WHERE name=?", (name,)).fetchone(), "此项目名已存在")
            # Removing a project leaves its files alone. Reusing its display
            # name must create a fresh directory, never adopt the old tree.
            if not name.startswith(".") and path.is_dir() and _local_path(path):
                path = base / f"{name}-{pid[:8]}"
            require(not path.exists() and not path.is_symlink(), "此项目名已存在")
            # Reserve the name first so an INSERT failure leaves no directory.
            with editing._directory(base) as fd:
                entry = path.name if fd is not None else path
                created = None
                try:
                    with self.db:
                        self.db.execute("BEGIN IMMEDIATE")
                        self.db.execute("INSERT INTO projects VALUES(?,?,?,?)",
                                        (pid, name, str(path), time.time()))
                        os.mkdir(entry, mode=0o700, dir_fd=fd)
                        created = os.stat(entry, dir_fd=fd, follow_symlinks=False)
                        require(stat.S_ISDIR(created.st_mode) and not workspace._linked(created)
                                and _local_path(path) and os.path.samestat(created, path.lstat()),
                                "项目目录已变化，请重新检查")
                except sqlite3.Error:
                    # A failed COMMIT can leave an empty directory. Never remove
                    # a replacement, a registered project or any contents.
                    if created and created.st_ino and not self.db.in_transaction:
                        with suppress(OSError, sqlite3.Error):
                            registered = self.db.execute("SELECT 1 FROM projects WHERE name=? OR path=?",
                                                         (name, str(path))).fetchone()
                            current = os.stat(entry, dir_fd=fd, follow_symlinks=False)
                            if (not registered and os.path.samestat(created, current)
                                    and created.st_ctime_ns == current.st_ctime_ns
                                    and created.st_mtime_ns == current.st_mtime_ns
                                    and _local_path(path) and os.path.samestat(current, path.lstat())
                                    and not any(path.iterdir())):
                                os.rmdir(entry, dir_fd=fd)
                    raise
            self.tick()
            return pid

    def pin_project(self, req):
        require(isinstance(req, dict) and set(req) == {"project", "pinned"})
        pid, pinned = req["project"], req["pinned"]
        self._validate_request_id(pid)
        require(type(pinned) is bool)
        with self.lock:
            with self._interactive_write(), self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self._project_pin(pid) == pinned:
                    return True
                self._check_legacy("project", pid)
                self._set_project_pin(pid, pinned)
            self._changed(pid, {"project"}, uid())
            return True

    def _project_pin(self, pid):
        require(pid != self.unscoped, "无项目的工作区不能置顶")
        row = self.db.execute("SELECT s.project IS NOT NULL FROM projects p "
                              "LEFT JOIN project_pins s ON s.project=p.id WHERE p.id=?", (pid,)).fetchone()
        require(row is not None, "找不到这个项目")
        return bool(row[0])

    def _set_project_pin(self, pid, pinned):
        if pinned:
            self.db.execute("INSERT INTO project_pins(project,pinned_at) VALUES(?,?)", (pid, time.time()))
        else:
            self.db.execute("DELETE FROM project_pins WHERE project=?", (pid,))

    def _delete_version(self, project, chats):
        # Cover changes in this project only. A reply on another device or a
        # paused message edited during confirmation must invalidate the dialog.
        members = sorted((c["id"], c["title"], c["status"], c["updated"], c["latestTurn"],
                          c["archived"], c["pinned"], self._generations.get(("archived", c["id"])))
                         for c in chats)
        pending = []
        for c in chats:
            if c["pausedQueued"]:
                for item in self.db.execute(
                        "SELECT id,device,position,content FROM outbox WHERE chat=? AND paused=1 AND status='queued'",
                        (c["id"],)):
                    pending.append((c["id"], item["id"], item["device"], item["position"],
                                    hashlib.sha256(item["content"].encode()).hexdigest()))
        return self._version("delete", project["id"],
                             (project["name"], project["path"], bool(project["pinned"]), members, sorted(pending)),
                             self._generations.get(("project", project["id"])))

    def _check_deletion(self, pid, expected):
        project = self.db.execute("""
            SELECT p.id,p.name,p.path,s.project IS NOT NULL AS pinned
            FROM projects p LEFT JOIN project_pins s ON s.project=p.id WHERE p.id=?
        """, (pid,)).fetchone()
        if project is None:
            raise ChangeConflict("项目已删除，请刷新项目列表")
        if pid in self.writing:
            raise ChangeConflict("请等待项目文件或 Git 操作完成后再删除")
        chats = self.db.execute("""
            SELECT c.id,c.title,c.status,c.updated,c.archived,c.pinned,
                   (SELECT id FROM turns WHERE chat=c.id ORDER BY created DESC,rowid DESC LIMIT 1) AS latestTurn,
                   EXISTS(SELECT 1 FROM outbox WHERE chat=c.id AND paused=1 AND status='queued') AS pausedQueued
            FROM chats c WHERE project=?
        """, (pid,)).fetchall()
        ids = {c["id"] for c in chats}
        if (not ids.isdisjoint(self.running) or not ids.isdisjoint(self.forking.values())
                or any(c["status"] == "running" for c in chats)
                or self.db.execute("""
                    SELECT 1 FROM chat_compactions a JOIN chats c ON a.chat=c.id
                    WHERE c.project=? AND a.state='running' LIMIT 1
                """, (pid,)).fetchone()):
            raise ChangeConflict("请先停止项目内的任务，等待分支创建和上下文压缩完成后再删除")
        if self.db.execute("""
                SELECT 1 FROM outbox q JOIN chats c ON q.chat=c.id
                WHERE c.project=? AND (q.paused IS NOT 1 OR q.status!='queued') LIMIT 1
        """, (pid,)).fetchone():
            raise ChangeConflict("请先处理项目中正在发送或等待执行的消息")
        if self._delete_version(project, chats) != expected:
            raise ChangeConflict("项目或对话已变化，请重新确认删除")
        return ids

    def _remove_project(self, pid):
        db = self.db
        if pid == self.initial_project:
            db.execute("CREATE TABLE workspace_anchor(id INTEGER PRIMARY KEY CHECK(id=1),project TEXT NOT NULL)")
            db.execute("INSERT INTO workspace_anchor VALUES(1,?)", (pid,))
        # Older databases predate project deletion and have restrictive foreign
        # keys. Remove children first, including the former shared draft table.
        if self._has_table("drafts"):
            db.execute("DELETE FROM drafts WHERE project=?", (pid,))
        members = "(SELECT id FROM chats WHERE project=?)"
        for table in ("subagents", "chat_activity", "chat_compactions", "branches", "outbox", "send_receipts"):
            db.execute(f"DELETE FROM {table} WHERE chat IN {members}", (pid,))
        db.execute(f"DELETE FROM remote_turns WHERE turn IN (SELECT id FROM turns WHERE chat IN {members})", (pid,))
        db.execute(f"DELETE FROM turns WHERE chat IN {members}", (pid,))
        db.execute(f"DELETE FROM change_receipts WHERE resource_kind IN ('chat','scene') AND resource_id IN {members}",
                   (pid,))
        db.execute("DELETE FROM change_receipts WHERE resource_kind='project' AND resource_id=?", (pid,))
        db.execute("DELETE FROM chats WHERE project=?", (pid,))
        db.execute("DELETE FROM project_pins WHERE project=?", (pid,))
        db.execute("DELETE FROM projects WHERE id=?", (pid,))

    def delete_project(self, req, device):
        require(isinstance(req, dict) and set(req) == {"project", "requestId", "expectedVersion"})
        pid, rid, expected = req["project"], req["requestId"], req["expectedVersion"]
        for value in (pid, rid, expected):
            self._validate_request_id(value)
        require(pid != self.unscoped, "不能删除无项目的工作区")
        digest = hashlib.sha256(json.dumps(req, sort_keys=True, separators=(",", ":")).encode()).digest()
        with self.lock:
            if self.db.in_transaction:
                raise ChangeConflict("项目正在更新，请稍后再试")
            timeout = self.db.execute("PRAGMA busy_timeout").fetchone()[0]
            self.db.execute("PRAGMA busy_timeout=0")
            try:
                with self.db:
                    self.db.execute("BEGIN")  # A receipt replay is read-only.
                    previous = self.db.execute("SELECT digest,version FROM change_receipts "
                                               "WHERE device=? AND request_id=?", (device, rid)).fetchone()
                    if previous:
                        if previous["digest"] != digest:
                            raise ChangeConflict("该请求编号已用于不同操作，请核对最新状态")
                        return {"ok": True, "version": previous["version"]}
                    ids = self._check_deletion(pid, expected)
                    self._remove_project(pid)
                    version = uid()
                    self.db.execute("INSERT INTO change_receipts VALUES(?,?,?,?,?,?)",
                                    (device, rid, digest, version, "delete", pid))
            except sqlite3.OperationalError as error:
                if not _write_blocked(error):
                    raise
                raise ChangeConflict("暂时无法更新项目，请稍后再试") from None
            finally:
                self.db.execute(f"PRAGMA busy_timeout={timeout}")
            self.file_versions.pop(pid, None)
            self._generations = {k: v for k, v in self._generations.items() if k[1] != pid and k[1] not in ids}
            for key in list(self._agent_signals):
                if key[0] in ids:
                    del self._agent_signals[key]
            self._agent_rev = uid()
            self.tick()
        if self.snapshots:
            self.snapshots.forget(pid)
        return {"ok": True, "version": version}

    def project_path(self, pid):
        with self.lock:
            pid = clean(pid, 32)
            row = self.db.execute("SELECT path FROM projects WHERE id=?", (pid,)).fetchone()
            require(row is not None, "找不到这个项目")
            p = Path(row["path"])
            if pid == self.unscoped:
                require(p.name == ".unscoped-" + pid, "工作目录已变化，请重新检查")
            require(p.parent == self.root / "projects" and _local_path(p) and p.is_dir(),
                    "项目目录不存在或已重定向")
            return str(p)

    def _chat(self, cid):
        row = self.db.execute("SELECT * FROM chats WHERE id=?", (cid,)).fetchone()
        require(row is not None, "找不到这个对话")
        return dict(row)

    def read_agents(self, chat=None, agent_id=None, *, office=None):
        if chat is not None or agent_id is not None:
            self._validate_request_id(chat)
            self._validate_request_id(agent_id)
        if office is not None:
            cid, turn, previous = office
            self._validate_request_id(cid)
            self._validate_request_id(turn)
            if previous is not None:
                self._validate_request_id(previous)
                require(previous != turn)
        with self.lock:
            self._flush_finished()
            return agents.read(self.db, self._agent_rev, chat, agent_id, self._agent_signals, office=office)

    @classmethod
    def _public_turn(cls, row):
        body = _message_body(row, history=True)
        deliveries.publish(body)
        body["tools"] = _tool_rows(body)
        origin, replay = cls._origin_devices(body, row["device"])
        body["originDevice"] = origin
        body.pop("retryOriginDevice", None)
        if replay != origin:
            body["retryOriginDevice"] = replay
        for field in ("_sourceFiles", "_originPrefix", "_queueVersion", "_localOnly",
                      "_legacyInterrupted", "_dispatchRole", "_revised"):
            body.pop(field, None)
        return dict(id=row["id"], created=row["created"], device=row["device"], **body)

    @staticmethod
    def _turn_bounds(db, cid, first, last):
        # Both endpoints are local turn IDs. Branch copies can share their
        # timestamps with one another but never their IDs with the parent.
        bounds = {r["id"]: (r["created"], r["rowid"]) for r in db.execute(
            "SELECT id,created,rowid FROM turns WHERE chat=? AND id IN (?,?)", (cid, first, last))}
        require(first in bounds and last in bounds and bounds[first] <= bounds[last], "消息范围无效")
        return (cid, *bounds[first], *bounds[last])

    def _turn_rows(self, cid, first, last, *, outline=False):
        bounds = self._turn_bounds(self.db, cid, first, last)
        # The outline never brings a full message into Python. Allow some
        # extra whitespace in the projected prompt before collapsing lines.
        fields = """
            id,created,device,
            CASE WHEN json_valid(content) AND json_type(content,'$.text')='text'
                 THEN substr(json_extract(content,'$.text'),1,512) END AS prompt,
            CASE WHEN json_valid(content) AND json_type(content,'$.files[0].name')='text'
                 THEN substr(json_extract(content,'$.files[0].name'),1,121) END AS attachment
        """ if outline else "*"
        limit = 200 if outline else 96
        rows = self.db.execute(f"SELECT {fields} " + _TURN_RANGE, (*bounds, limit + 1)).fetchall()
        require(len(rows) <= limit, f"一次最多读取 {limit} 轮对话")
        return rows

    def _scan_turns(self, cid, first, last):
        # Use one read-only WAL snapshot for both bounds and page. Close it
        # before JSON decoding, compression or any potentially slow writes.
        uri = (self.root / "jarvis.db").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            bounds = self._turn_bounds(db, cid, first, last)
            # Count on the covering by_chat index before touching large bodies.
            amount = db.execute("SELECT count(*) FROM (SELECT 1 " + _TURN_RANGE + ")",
                                (*bounds, _SCAN_LIMIT + 1)).fetchone()[0]
            require(0 < amount <= _SCAN_LIMIT, f"一次最多查找 {_SCAN_LIMIT} 轮对话")
            # Measure UTF-8 bytes before materializing the prefix in Python.
            # A large next turn stays out of the result buffer. Always allow
            # an oversized first turn so the client can make progress.
            count, remaining = 0, _SCAN_BYTES
            sizes = "SELECT length(CAST(content AS BLOB)) " + _TURN_RANGE
            for size, in db.execute(sizes, (*bounds, amount)):
                if count and size > remaining:
                    break
                count += 1
                remaining -= size
                if remaining <= 0:
                    break
            rows = db.execute("SELECT * " + _TURN_RANGE, (*bounds, count)).fetchall()
        turns = [self._public_turn(r) for r in rows]
        require(all(t.get("state") in ("done", "stopped", "error") for t in turns), "只能查找已结束的消息")
        return dict(chat=cid, turns=turns, more=len(turns) < amount)

    @staticmethod
    def _outline_item(row):
        text = " ".join((row["prompt"] or "").split()) or " ".join((row["attachment"] or "").split())
        if len(text) > 120:
            text = text[:119].rstrip() + "…"
        return dict(id=row["id"], created=row["created"], device=row["device"], text=text)

    def read_turns(self, cid, first, last, *, outline=False, scan=False):
        for value in (cid, first, last):
            self._validate_request_id(value)
        if scan:
            require(scan is True and not outline)
            return self._scan_turns(cid, first, last)
        with self.lock:
            rows = self._turn_rows(cid, first, last, outline=outline)
        if outline:
            return dict(chat=cid, items=[self._outline_item(r) for r in rows])
        return dict(chat=cid, turns=[self._public_turn(r) for r in rows])

    def read_prompts(self, cid, last):
        """Recall authored text in reverse turn order, including the cursor."""
        self._validate_request_id(cid)
        self._validate_request_id(last)
        # A single read-only WAL statement resolves the cursor in this chat
        # and uses by_chat in reverse. Project only authored text, including
        # empty slots, so answer bodies and private prefixes stay in SQLite.
        uri = (self.root / "jarvis.db").as_uri() + "?mode=ro"
        items, remaining = [], _PROMPT_BYTES
        with closing(sqlite3.connect(uri, uri=True)) as db:
            rows = db.execute("""
                SELECT t.id,
                    CASE WHEN json_valid(t.content) AND json_type(t.content,'$.text')='text'
                         THEN json_extract(t.content,'$.text') ELSE '' END,
                    CASE WHEN json_valid(t.content) AND json_type(t.content,'$.steers')='array' THEN (
                        SELECT json_group_array(
                            CASE WHEN s.type='object' AND json_type(s.value,'$.text')='text'
                                 THEN json_extract(s.value,'$.text') ELSE '' END)
                        FROM json_each(t.content,'$.steers') AS s
                    ) ELSE '[]' END
                FROM turns AS t WHERE t.chat=? AND (t.created,t.rowid) <= (
                    SELECT created,rowid FROM turns WHERE chat=? AND id=?
                ) ORDER BY t.created DESC,t.rowid DESC LIMIT 40
            """, (cid, cid, last))
            for tid, text, raw in rows:
                steers = json.loads(raw)
                remaining -= len(text.encode()) + sum(len(s.encode()) for s in steers)
                # Even a single very long prompt must be possible to recall.
                if items and remaining < 0:
                    break
                items.append(dict(id=tid, text=text, steers=steers))
        require(items and items[0]["id"] == last, "消息范围无效")
        return dict(chat=cid, items=items)

    def _window(self, cid, recent, focus, *, replace=None):
        # Keep the original ordinals for task navigation and branch markers.
        # Only the visible windows need the much larger serialized bodies.
        ids = [r["id"] for r in self.db.execute(
            "SELECT id FROM turns WHERE chat=? ORDER BY created,rowid", (cid,))]
        # Replace only a revised body and its tail when the client may
        # still have the stopped or failed checkpoint under the same ID.
        if replace and replace in ids:
            recent = min(recent, len(ids) - ids.index(replace))
        earlier = ids[:-recent]
        tail = self._turn_rows(cid, ids[len(earlier)], ids[-1]) if ids else []
        nearby = []
        if replace and replace in earlier:
            # More than a page of new turns has arrived since the check.
            nearby = self._turn_rows(cid, replace, replace)
        elif focus and focus in earlier:
            start = max(0, min(earlier.index(focus) - recent // 2, len(earlier) - recent))
            section = earlier[start:start + recent]
            nearby = self._turn_rows(cid, section[0], section[-1])
        # by_done is also a bounded seek if a long run of failures or stops
        # puts the last forkable reply far outside both windows.
        done = self.db.execute(_LATEST_DONE, (cid,)).fetchone()
        return tail, earlier, nearby, done["id"] if done else ""

    def _can_compact(self, chat, last, has_remote, pending, status):
        return bool(last and has_remote and not chat["archived"] and
                    chat["status"] in ("done", "error", "stopped") and not pending and
                    chat["id"] not in self.running and chat["id"] not in self.forking.values() and
                    (not status or status["state"] == "failed") and
                    callable(getattr(self.engine, "compact", None)))

    def _check_compacting(self, cid):
        self._flush_compactions()
        if cid and self.db.execute("SELECT 1 FROM chat_compactions WHERE chat=? AND state='running'",
                                   (cid,)).fetchone():
            raise CompactConflict("正在压缩上下文，请等压缩结束后再操作")

    def _compact_receipt(self, device, request_id):
        return self.db.execute("SELECT * FROM chat_compactions WHERE device=? AND request_id=?",
                               (device, request_id)).fetchone()

    def compact(self, req, device):
        """Reserve this exact chat head before starting any remote work."""
        require(isinstance(req, dict) and set(req) == {"chat", "expectedTurn", "requestId"})
        cid, tid, rid = req["chat"], req["expectedTurn"], req["requestId"]
        for value in (cid, tid, rid):
            self._validate_request_id(value)
        with self.lock:
            self._flush_compactions()
            if cid in self.running and not self._compact_receipt(device, rid):
                self._check_turn(cid, None)
            with self._interactive_write(), self.db:
                self.db.execute("BEGIN")  # A receipt replay is read-only.
                previous = self._compact_receipt(device, rid)
                if previous:
                    if previous["chat"] != cid or previous["turn"] != tid:
                        raise CompactConflict("该请求编号已用于另一项压缩操作")
                    return dict(ok=True, compact=_public_compaction(previous))
                chat = self._chat(cid)
                head = self.db.execute("""
                    SELECT id, CASE WHEN json_valid(content) THEN json_extract(content,'$.state') END AS state
                    FROM turns WHERE chat=? ORDER BY created DESC,rowid DESC LIMIT 1
                """, (cid,)).fetchone()
                if not head or head["id"] != tid or head["state"] not in ("done", "error", "stopped"):
                    raise CompactConflict("对话已更新，请核对最新消息后再压缩")
                prior = self.db.execute("SELECT state FROM chat_compactions WHERE chat=? AND turn=? "
                                        "ORDER BY rowid DESC LIMIT 1", (cid, tid)).fetchone()
                pending = self.db.execute("SELECT 1 FROM outbox WHERE chat=? LIMIT 1", (cid,)).fetchone()
                remote = chat["remote"]
                if not self._can_compact(chat, tid, remote and remote.strip(), pending, prior):
                    raise CompactConflict("当前对话暂时无法压缩，请刷新后检查对话状态")
                cwd = self.project_path(chat["project"])
                self.db.execute("INSERT INTO chat_compactions(device,request_id,chat,turn,state,started) "
                                "VALUES(?,?,?,?,'running',?)", (device, rid, cid, tid, time.time()))
            self.tick()
            try:
                threading.Thread(target=self._run_compaction, name="compact-"+cid[:8], daemon=True,
                                 args=(device, rid, cwd, remote, chat["model"] or None)).start()
            except (OSError, RuntimeError):
                self._end_compaction(device, rid, "failed")
            return dict(ok=True, compact=_public_compaction(self._compact_receipt(device, rid)))

    def _run_compaction(self, device, rid, cwd, remote, model):
        usage = None
        try:
            usage = _compact_usage(self.engine.compact(cwd=cwd, thread_id=remote, model=model))
            state = "done"
        except codex.CompactionUncertain:
            state = "unknown"
        except codex.EngineError:
            state = "failed"
        except Exception:
            state = "unknown"
        with self.lock:
            self._end_compaction(device, rid, state, usage)
        # Only retry the terminal UPDATE. No remote operation is repeated and
        # the store stays available to readers throughout the backoff.
        for delay in (.05, .2, .75):
            with self.lock:
                if (device, rid) not in self._compaction_writes:
                    return
            time.sleep(delay)
            with self.lock:
                self._flush_compactions()

    def _end_compaction(self, device, rid, state, usage=None):
        self._compaction_writes[device, rid] = (state, time.time(), usage)
        self._flush_compactions()

    def _flush_compactions(self):
        # Called under self.lock. Never join or commit someone else's transaction.
        # On a prolonged write lock the next snapshot, watch or conflict check
        # retries the pending result, with its original completion timestamp.
        if not self._compaction_writes or self.db.in_transaction:
            return
        timeout = self.db.execute("PRAGMA busy_timeout").fetchone()[0]
        self.db.execute("PRAGMA busy_timeout=0")
        try:
            for key, result in list(self._compaction_writes.items()):
                updated = self.db.execute("UPDATE chat_compactions SET state=?,finished=?,usage=? "
                                          "WHERE device=? AND request_id=? AND state='running'",
                                          (*result, *key))
                del self._compaction_writes[key]
                if updated.rowcount:
                    self.tick()
        except sqlite3.OperationalError:
            return
        finally:
            self.db.execute(f"PRAGMA busy_timeout={timeout}")

    def snapshot(self, cid=None, after=None, *, recent=None, focus=None, changes=False, task_state=False):
        if recent is not None:
            require(type(recent) is int and 1 <= recent <= 80, "最近消息数量应在 1 到 80 之间")
            self._validate_request_id(cid)
        if focus is not None:
            require(recent is not None)
            self._validate_request_id(focus)
        window = None
        with self.lock:
            self._flush_finished()
            self._flush_compactions()
            # Pinning changes sidebar order, not the fallback for a new client.
            default_project = self._default_project()
            projects = [dict(r) for r in self.db.execute("""
                SELECT p.id,p.name,p.path,s.project IS NOT NULL AS pinned
                FROM projects p LEFT JOIN project_pins s ON s.project=p.id
                ORDER BY p.id=?,s.pinned_at DESC,s.rowid DESC,p.created,p.rowid
            """, (self.unscoped,))]
            for project in projects:
                project["pinned"] = bool(project["pinned"])
                project["fileRevision"] = self.file_versions.get(project["id"], self.initial_file_rev)
                # Older clients index this field when composing an ordinary message.
                project["memoryVersion"] = {"global": "0", "local": "0"}
                if project["id"] == self.unscoped:
                    project.update(unscoped=True, name="不在项目中工作", pinned=False)
            # by_chat provides an indexed seek for the last turn. No message
            # bodies for other conversations are needed to update the sidebar.
            chats = [dict(r) for r in self.db.execute("""
                SELECT c.id,project,title,model,effort,target,updated,status,archived,pinned,c.scene,
                       length(trim(c.remote))>0 AS hasRemote,q.chat IS NOT NULL AS hasPending,
                       b.parent,b.fork_turn AS forkTurn,b.action AS forkAction,b.prefix_count AS prefixCount,
                       (SELECT id FROM turns WHERE chat=c.id ORDER BY created DESC,rowid DESC LIMIT 1) AS latestTurn,
                       coalesce(q.queued,0) AS queued,coalesce(q.paused,0) AS paused,
                       coalesce(q.steering,0) AS steering,coalesce(q.pausedQueued,0) AS pausedQueued
                FROM chats c LEFT JOIN branches b ON b.chat=c.id
                LEFT JOIN (SELECT chat,sum(status='queued') AS queued,sum(paused) AS paused,
                                  sum(status='steering') AS steering,
                                  sum(status='queued' AND paused=1) AS pausedQueued
                           FROM outbox GROUP BY chat) q ON q.chat=c.id
                ORDER BY pinned DESC,updated DESC
            """)]
            has_tasks = task_state and self._has_table("task_center")
            if has_tasks:
                project_tasks(self.db, chats)
            channel_targets = current_chats(self)
            compactions = {r["chat"]: r for r in self.db.execute("""
                SELECT a.* FROM chats c JOIN chat_compactions a ON a.rowid=(
                    SELECT rowid FROM chat_compactions WHERE chat=c.id ORDER BY rowid DESC LIMIT 1)
            """)}
            activities = {r["chat"]: dict(turn=r["turn"], state=r["state"], ended=r["ended"],
                                          unread=bool(r["unread"]), stamp=r["stamp"], manual=bool(r["manual"]))
                          for r in self.db.execute("SELECT * FROM chat_activity")}
            turns, pending = [], []
            question = None
            for c in chats:
                if task_state:
                    # A desktop can have a delivery open outside its current
                    # conversation. Send only a revocation stamp, never receipts.
                    c["deliveryRevision"] = self._version("delivery", c["id"], None)
                channel = self.channel_origins.get(c["id"])
                if channel:
                    c.update(channel=channel, channelCurrent=c["id"] in channel_targets)
                status = compactions.get(c["id"])
                if status and status["turn"] != c["latestTurn"]:
                    status = None
                c["compact"] = _public_compaction(status) if status else None
                c["canCompact"] = self._can_compact(c, c["latestTurn"], c.pop("hasRemote"),
                                                     c.pop("hasPending"), status)
                c["activity"] = activities.get(c["id"])
                active = self.running.get(c["id"])
                if active and (active.terminal or active.final is not None):
                    c["saving"] = True
                c["stopping"] = bool(active and active.is_set())
                waiting = active.pending_question() if active else None
                if waiting:
                    c["waiting"] = True
                    c["waitingId"] = waiting["id"]
                    if cid == c["id"]:
                        question = dict(waiting, isBlocking=waiting is active.question)
            anchor = replace = None
            if cid:
                if after:
                    anchor = self.db.execute("SELECT rowid,created,content FROM turns "
                                             "WHERE id=? AND chat=?", (after, cid)).fetchone()
                    if anchor:
                        body = _message_body(anchor, history=True)
                        if body["state"] == "running":
                            anchor = None
                        elif recent is not None and has_tasks and revised_turn(
                                self.db, cid, after, anchor["created"], body):
                            # A 2.2 desktop sends this as an exclusive cursor.
                            replace, anchor = after, None
                if recent is not None and not anchor:
                    activity = activities.get(cid)
                    if not focus and not replace and activity and activity["unread"]:
                        focus = activity["turn"]
                    window = self._window(cid, recent, focus, replace=replace)
                else:
                    query = "SELECT * FROM turns WHERE chat=?"
                    values = (cid,)
                    if anchor:
                        query += " AND (created,rowid) > (?,?)"
                        values += (anchor["created"], anchor["rowid"])
                    turns = [self._public_turn(r) for r in self.db.execute(query + " ORDER BY created,rowid", values)]
                pending = self.db.execute("SELECT * FROM outbox WHERE chat=? ORDER BY position", (cid,)).fetchall()
            # Older clients index this list when validating an unsent message.
            state = dict(rev=self.revision, promptTextVersion=1, sceneVersion=1,
                         personalizationRevision=personalization.revision(self.db),
                         agentLimit=agents.limit(self.db),
                         agentNames=agents.names(self.db),
                         employeeRevision=employees.revision(self.db),
                         employeeIds=employees.identities(self.db),
                         subagents=dict(active=agents.active_count(self.db), rev=self._agent_rev, office=True),
                         projects=projects, initialProject=self.initial_project, defaultProject=default_project,
                         chats=chats, turns=turns, queue=[],
                         drafts=[], question=question, after=after if anchor else "")
            state["delivery"] = deliveries.summary(self, cid) if cid else {}
            if changes:
                state["changes"] = 1
                members = {}
                for chat in chats:
                    members.setdefault(chat["project"], []).append(chat)
                for project in projects:
                    project["pinVersion"] = self._version("project", project["id"], project["pinned"])
                    if project["id"] != self.unscoped:
                        group = members.get(project["id"], ())
                        project.update(chatCount=len(group), deleteVersion=self._delete_version(project, group))
                for chat in chats:
                    activity = chat["activity"] or {}
                    stamp = activity["stamp"] if activity.get("manual") else ""
                    chat["versions"] = self._chat_versions(chat, chat["latestTurn"], stamp)
        # Queue rows belong to the same revision. Decode large prompts after
        # releasing the lock so another client can stop an unrelated task.
        for row in pending:
            body = _pending_body(row, display=True)
            body["version"] = _queue_version(row, body)
            for field in ("_queueVersion", "_queueContext", "_originPrefix"):
                body.pop(field, None)
            state["queue"].append(dict(id=row["id"], created=row["created"], device=row["device"],
                                       status=row["status"], paused=bool(row["paused"]), **body))
        if recent is not None:
            state["scanLimit"] = _SCAN_LIMIT
        if window:
            # Rows are a single snapshot of the state revision. Decode outside
            # the lock so a large reply does not block the streaming writer.
            tail, earlier, nearby, latest = window
            state.update(turns=[self._public_turn(r) for r in tail], earlier=earlier,
                         nearby=[self._public_turn(r) for r in nearby], latestDone=latest)
        return state

    def _finish(self, cid, tid, state, ended=None):
        # Called inside the same transaction as the terminal turn write. A
        # queued successor may set chats.status back to running before commit.
        now = time.time() if ended is None else ended
        # Keep sidebar order and read markers consistent after a clock reset.
        started = self.db.execute("SELECT updated FROM chats WHERE id=?", (cid,)).fetchone()
        now = max(now, started["updated"] or now)
        self.db.execute("UPDATE chats SET status=?,updated=? WHERE id=?", (state, now, cid))
        self.db.execute("INSERT OR REPLACE INTO chat_activity(chat,turn,state,ended,unread,stamp,manual) "
                        "VALUES(?,?,?,?,1,?,0)", (cid, tid, state, now, uid()))

    def mark_activity(self, req):
        """A delayed acknowledgment cannot clear a newer result or manual unread mark."""
        require(isinstance(req, dict) and set(req) == {"chat", "turn", "stamp", "unread"})
        cid, tid, stamp, unread = (req[k] for k in ("chat", "turn", "stamp", "unread"))
        require(type(unread) is bool)
        self._validate_request_id(cid)
        self._validate_request_id(tid)
        if stamp != "":
            self._validate_request_id(stamp)
        with self.lock, self._interactive_write():
            chat = self._chat(cid)
            activity = self.db.execute("SELECT * FROM chat_activity WHERE chat=?", (cid,)).fetchone()
            if chat["archived"] or (activity["stamp"] if activity else "") != stamp:
                return False
            if unread:
                latest = self.db.execute("SELECT id FROM turns WHERE chat=? ORDER BY created DESC,rowid DESC LIMIT 1",
                                         (cid,)).fetchone()
                if chat["status"] == "running" or not latest or latest["id"] != tid:
                    return False
            if activity:
                if activity["turn"] != tid:
                    return False
                if bool(activity["unread"]) == unread and (not unread or activity["manual"]):
                    return True
                self.db.execute("UPDATE chat_activity SET unread=?,manual=?,stamp=? WHERE chat=?",
                                (unread, unread, uid(), cid))
            elif unread:
                # A manually flagged old chat or plain fork has no completion
                # record yet. Retain its original time and sidebar ordering.
                self.db.execute("INSERT INTO chat_activity(chat,turn,state,ended,unread,stamp,manual) "
                                "VALUES(?,?,?,?,1,?,1)", (cid, tid, chat["status"], chat["updated"], uid()))
            else:
                return False
            self.tick()
            return True

    def _version(self, field, key, value, generation=None):
        generation = generation or self._generations.get((field, key), self._change_epoch)
        data = json.dumps((field, key, generation, value), separators=(",", ":"))
        return hashlib.sha256(data.encode()).hexdigest()[:32]

    def _chat_versions(self, chat, head, manual, generation=None):
        cid = chat["id"]
        # Archiving hides the title, pin and manual unread mark together.
        context = (chat["title"], bool(chat["pinned"]), bool(chat["archived"]),
                   head or "", chat["status"], manual)
        return dict(title=self._version("title", cid, chat["title"], generation),
                    pinned=self._version("pinned", cid, bool(chat["pinned"]), generation),
                    scene=self._version("scene", cid, chat["scene"], generation),
                    archived=self._version("archived", cid, context, generation))

    def _changed(self, key, fields, generation):
        # Publish only after the database commit. A change followed by its
        # inverse still invalidates a menu opened before either operation.
        if "archived" in fields:
            fields = {"archived", "pinned", "title"}
        elif fields != {"project"} and fields != {"scene"}:
            fields = fields | {"archived"}
        for field in fields:
            self._generations[field, key] = generation
        self.tick()

    def _check_legacy(self, kind, key):
        # Unversioned clients cannot safely overwrite a newer client's work.
        if self.db.execute("SELECT 1 FROM change_receipts WHERE resource_kind=? "
                           "AND resource_id=? LIMIT 1", (kind, key)).fetchone():
            raise ChangeConflict("此项已由新版客户端管理，请升级 Jarvis 后再修改")

    def _save_chat(self, current, values):
        self.db.execute("UPDATE chats SET title=?,archived=?,pinned=? WHERE id=?",
                        (values["title"], values["archived"], values["pinned"], current["id"]))
        if values["archived"] and not current["archived"]:
            self.db.execute("UPDATE chat_activity SET unread=0,manual=0,stamp=? WHERE chat=?",
                            (uid(), current["id"]))

    def update(self, req):
        """Legacy clients can update several fields together."""
        fields = {"title", "pinned", "archived"}
        require(isinstance(req, dict) and "id" in req and set(req) - {"id"} <= fields)
        cid = req["id"]
        self._validate_request_id(cid)
        with self.lock:
            if req.get("archived"):
                self._check_compacting(cid)
                require(cid not in self.running, "请先停止进行中的任务")
                require(cid not in self.forking.values(), "正在创建对话分支，请完成后再归档")
            with self._interactive_write(), self.db:
                self.db.execute("BEGIN IMMEDIATE")
                current = self._chat(cid)
                values = dict(current, title=clean(req.get("title"), 96, current["title"]),
                              pinned=bool(req.get("pinned", current["pinned"])),
                              archived=bool(req.get("archived", current["archived"])))
                require(values["title"], "对话名称不能为空")
                changed = {k for k in fields if values[k] != current[k]}
                if not changed:
                    return
                self._check_legacy("chat", cid)
                if values["archived"]:
                    require(cid not in self.running, "请先停止进行中的任务")
                    require(not self.db.execute("SELECT 1 FROM outbox WHERE chat=?", (cid,)).fetchone(),
                            "请先处理待发消息，再归档对话")
                self._save_chat(current, values)
            self._changed(cid, changed, uid())

    def _change_chat(self, req, field, value, generation):
        cid = req["id"]
        current = self._chat(cid)
        head, manual = "", ""
        if field == "archived":
            head = self._head_id(cid)
            if req["expectedTurn"] != head:
                raise ChangeConflict("对话已有新消息，请查看后再更改归档状态")
            mark = self.db.execute("SELECT stamp FROM chat_activity WHERE chat=? AND manual=1",
                                   (cid,)).fetchone()
            manual = mark[0] if mark else ""
        elif current["archived"]:
            raise ChangeConflict("对话已归档，请先恢复再修改")
        version = self._chat_versions(current, head, manual)[field]
        if req["expectedVersion"] != version:
            raise ChangeConflict({"title": "对话名称已变化，请查看最新名称后再修改",
                                  "pinned": "对话置顶状态已变化，请重新核对",
                                  "scene": "办公室场景已变化，请重新选择",
                                  "archived": "对话状态已变化，请核对后再更改归档状态"}[field])
        if current[field] == value:
            return version
        if field == "scene":
            self.db.execute("UPDATE chats SET scene=? WHERE id=?", (value, cid))
            return self._version(field, cid, value, generation)
        if field == "archived" and value:
            if cid in self.running or current["status"] == "running":
                raise ChangeConflict("请等待当前任务结束后再归档")
            if cid in self.forking.values():
                raise ChangeConflict("正在创建对话分支，请完成后再归档")
            if self.db.execute("SELECT 1 FROM outbox WHERE chat=? LIMIT 1", (cid,)).fetchone():
                raise ChangeConflict("请先处理待发消息，再归档对话")
            if self.db.execute("SELECT 1 FROM chat_compactions WHERE chat=? AND state='running'",
                               (cid,)).fetchone():
                raise ChangeConflict("请等待上下文压缩完成后再归档")
            manual = ""
        updated = {**current, field: value}
        self._save_chat(current, updated)
        return self._chat_versions(updated, head, manual, generation)[field]

    def change_receipt(self, device, rid):
        self._validate_request_id(rid)
        with self.lock:
            row = self.db.execute("SELECT version FROM change_receipts WHERE device=? AND request_id=?",
                                  (device, rid)).fetchone()
            return {"ok": True, "version": row[0]} if row else {"ok": False}

    def change(self, req, device):
        """Apply one conditional edit and record its acknowledgement atomically."""
        require(isinstance(req, dict))
        project = "project" in req
        target = "project" if project else "id"
        fields = set(req) & ({"pinned"} if project else {"title", "archived", "pinned", "scene"})
        require(len(fields) == 1)
        field = fields.pop()
        required = {target, field, "requestId", "expectedVersion"}
        if field == "archived":
            required.add("expectedTurn")
        require(set(req) == required)
        key, rid, expected = req[target], req["requestId"], req["expectedVersion"]
        for item in (key, rid, expected):
            self._validate_request_id(item)
        if field == "archived" and req["expectedTurn"] != "":
            self._validate_request_id(req["expectedTurn"])
        value = req[field]
        if field == "title":
            value = clean(value, 96)
            require(value, "对话名称不能为空")
            value.encode("utf-8")
        elif field == "scene":
            _validate_scene(value)
        else:
            require(type(value) is bool)
        digest = hashlib.sha256(json.dumps(req, sort_keys=True, separators=(",", ":")).encode()).digest()
        # A scene edit cannot overwrite fields managed by unversioned clients.
        kind = "project" if project else "scene" if field == "scene" else "chat"
        generation = uid()
        with self.lock:
            with self._interactive_write(), self.db:
                self.db.execute("BEGIN")  # A receipt replay is read-only.
                previous = self.db.execute("SELECT digest,version FROM change_receipts "
                                           "WHERE device=? AND request_id=?", (device, rid)).fetchone()
                if previous:
                    if previous["digest"] != digest:
                        raise ChangeConflict("该请求编号已用于不同操作，请核对最新状态")
                    return {"ok": True, "version": previous["version"]}
                if project:
                    current = self._project_pin(key)
                    version = self._version("project", key, current)
                    if version != expected:
                        raise ChangeConflict("项目置顶状态已变化，请重新核对")
                    if current != value:
                        self._set_project_pin(key, value)
                        version = self._version("project", key, value, generation)
                else:
                    version = self._change_chat(req, field, value, generation)
                self.db.execute("INSERT INTO change_receipts VALUES(?,?,?,?,?,?)",
                                (device, rid, digest, version, kind, key))
            if version != expected:
                self._changed(key, {"project" if project else field}, generation)
            return {"ok": True, "version": version}

    @staticmethod
    def _parse_uploads(files):
        require(isinstance(files, list) and len(files) <= 8, "最多同时上传 8 个文件")
        parsed, total = [], 0
        for file in files:
            require(isinstance(file, dict))
            name = _attachment_name(file.get("name"))
            try:
                data = base64.b64decode(file["data"], validate=True)
            except (KeyError, ValueError, TypeError, binascii.Error):
                raise ValueError("无法读取附件") from None
            total += len(data)
            require(total <= ATTACHMENT_LIMIT, "单次附件总计不能超过 16 MB")
            is_image = (data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8\xff")
                        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"))
            parsed.append((name, data, is_image))
        return parsed

    def _uploads(self, files, turn_id):
        parsed = self._parse_uploads(files)
        if not parsed:
            return []
        folder = self.root / "attachments" / turn_id
        require(_local_path(folder), "附件目录不能重定向")
        folder.mkdir(parents=True, mode=0o700, exist_ok=False)
        answer = []
        try:
            for i, (name, data, is_image) in enumerate(parsed):
                slot = folder / str(i)
                slot.mkdir(mode=0o700)
                answer.append(dict(name=name, size=len(data), image=is_image,
                                   sha256=hashlib.sha256(data).hexdigest()))
                with (slot / name).open("xb") as f:
                    f.write(data)
            return answer
        except Exception:
            self._discard_uploads(turn_id, answer)
            raise

    def _verified_attachment(self, source, idx, meta):
        """Check the stored upload against the bytes read from one safe file descriptor."""
        try:
            self._validate_request_id(source)
            require(isinstance(meta, dict) and type(idx) is int and 0 <= idx < 8)
            name, size = meta.get("name"), meta.get("size")
            require(_attachment_name(name) == name and type(size) is int and 0 <= size <= ATTACHMENT_LIMIT)
            relative = f"attachments/{source}/{idx}/{name}"
            require(workspace._root(self.root) == self.root)
            file = workspace._regular(self.root, relative)
            require(file and file[1].st_nlink == 1 and file[1].st_size == size)
            content = workspace._read(file, size)
            current = workspace._regular(self.root, relative)
            require(current and os.path.samestat(current[1], file[1]) and current[1].st_size == size
                    and current[1].st_nlink == 1 and len(content) == size)
            version = hashlib.sha256(content).hexdigest()
            # Historical records have no digest. A present, invalid digest is never optional.
            require("sha256" not in meta or meta["sha256"] == version)
            return file[0], content, version
        except (OSError, RuntimeError, ValueError, workspace._Unavailable):
            raise ValueError("附件不存在或已变更，请检查后重新发送") from None

    def attachment(self, tid, idx):
        """Return a validated path for a submitted turn or acknowledged steer only."""
        return self.read_attachment(tid, idx)[0]

    def read_attachment(self, tid, idx, *, queued_chat=None):
        self._validate_request_id(tid)
        with self.lock:
            if queued_chat is not None:
                self._validate_request_id(queued_chat)
                row = self.db.execute("SELECT content FROM outbox WHERE chat=? AND id=?",
                                      (queued_chat, tid)).fetchone()
            else:
                row = self.db.execute("SELECT content FROM turns WHERE id=?", (tid,)).fetchone()
                if row is None:
                    row = self.db.execute("""
                        SELECT item.value AS content
                        FROM turns t, json_each(CASE WHEN json_valid(t.content) THEN t.content END,
                                                '$.steers') AS item
                        WHERE CASE WHEN item.type='object' THEN json_extract(item.value, '$.id') END=? LIMIT 1
                    """, (tid,)).fetchone()
            require(row is not None, "找不到此附件")
            item = json.loads(row["content"])
            files = item["files"]
            require(type(idx) is int and 0 <= idx < len(files))
            source = tid if queued_chat is not None else item.get("_sourceFiles", tid)
        result = self._verified_attachment(source, idx, files[idx])
        if queued_chat is not None:
            # The upload may have been cancelled or accepted during the disk read.
            with self.lock:
                require(self.db.execute("SELECT 1 FROM outbox WHERE chat=? AND id=?",
                                        (queued_chat, tid)).fetchone(), "找不到此附件")
        return result

    def _check_turn(self, cid, expected):
        running = self.running.get(cid)
        require(not running or (not running.terminal and running.final is None),
                "正在保存本轮结果，请稍后再试")
        if running and expected is not None:
            require(expected == running.id, "当前任务已经切换，请刷新后再操作")
        return running

    def _check_steer(self, active):
        require(active is not None and not active.is_set(), "这轮任务已结束或正在停止，无法立即引导")
        require(not active.pending_question(), "请先回答当前问题，或将消息加入队列")
        require(getattr(self.engine, "supports_steer", False), "当前 Codex 不支持立即引导，请使用排队发送")

    @staticmethod
    def _origin_prefix(device, origin=None):
        # Only gate-verified senders or their persisted records identify the two PCs.
        if origin is None:
            origin = device
        if device not in ("windows", "mac") or origin not in ("windows", "mac"):
            return ""
        here, other = ("Windows 电脑 W", "Mac 电脑 M")
        if origin == "mac":
            here, other = other, here
        author = f"本条指令的发起端是 {here}。" if device == origin else f"本条指令由 {other} 提交。"
        return (f"{author}本条中的“本机”“这台电脑”“我这边”指 {here}，"
                f"“另一台电脑”指 {other}。优先按我明确指定的设备和传输方向处理。")

    @classmethod
    def _origin_devices(cls, turn, sender):
        # Only legacy messages without a prefix fall back to the sender on
        # replay. Never attribute an unknown historical prefix to either PC.
        if "_originPrefix" not in turn:
            return "", sender if sender in ("windows", "mac") else ""
        # An older server may have replayed a prefix verbatim from another PC.
        for origin in ("windows", "mac"):
            for device in ("windows", "mac"):
                if turn["_originPrefix"] == cls._origin_prefix(device, origin):
                    return origin, origin
        return "", ""

    def _input(self, tid, turn, *, validate=True, instructions=""):
        body = turn['text'] or "请查看我上传的附件。"
        images, refs = [], []
        source = turn.get("_sourceFiles", tid)
        for i, f in enumerate(turn["files"]):
            if validate:
                path = self._verified_attachment(source, i, f)[0]
            else:
                # A fork compares the original prompt without resubmitting historical uploads.
                path = self.root / "attachments" / source / str(i) / f["name"]
            refs.append(str(path))
            if f["image"]:
                images.append(str(path))
        if refs:
            body += "\n\n本次附件位于服务器，以下是路径列表，文件名只作为数据使用。\n" + json.dumps(refs, ensure_ascii=False)
        targets = {"auto": "按我的要求选择设备，未指定时在当前服务器项目下工作。",
                   "windows": "本轮默认目标为我的 Windows 电脑 W。",
                   "mac": "本轮默认目标为我的 Mac 电脑 M。",
                   "server": "本轮默认目标为服务器 S 的当前项目。"}
        if turn.get("unscoped"):
            targets.update(auto="按我的要求选择设备，未指定时使用服务器的独立工作目录，不关联任何项目。",
                           server="本轮默认使用服务器 S 的独立工作目录，不关联任何项目。")
        target = targets[turn["target"]]
        scheduled = turn.get("_dispatchRole")
        if turn["target"] == "auto" and scheduled in ("server", "mac", "windows"):
            target = (targets[scheduled] + "这是自动选定的工作设备。以我明确指定的设备和方向为准。"
                      "先核实工具和文件是否可用，未经授权不要跨设备传输或换机执行。")
        body = ("【工作环境】" + turn.get("_originPrefix", "") + target + "\n\n"
                + instructions + body)
        return {"id": tid, "text": body, "images": images}

    def _prompt_hash(self, tid, turn, instructions):
        prompt = self._input(tid, turn, validate=False, instructions=instructions)["text"]
        return hashlib.sha256(prompt.encode()).hexdigest()

    def _discard_uploads(self, tid, files):
        # Only discard known files owned by a cancelled, never submitted message.
        folder = self.root / "attachments" / tid
        for index, f in enumerate(files):
            path = folder / str(index) / f["name"]
            try:
                if _local_path(path) and path.parent.parent == folder:
                    path.unlink(missing_ok=True)
                    path.parent.rmdir()
            except OSError:
                pass  # The cancelled row is already gone; never delete unknown contents.
        if _local_path(folder):
            try:
                folder.rmdir()
            except OSError:
                pass

    def _activate(self, cid, tid, device, message, cwd, remote, *, queued=False, placement_source=""):
        """Called with the lock held. Moving a queued message into history is atomic."""
        now = time.time()
        # History uses (created, rowid) as its cursor. A backwards clock
        # adjustment must not make the new worker appear to own an older turn.
        latest = self.db.execute("SELECT created, c.updated FROM turns t JOIN chats c ON c.id=t.chat "
                                 "WHERE t.chat=? ORDER BY t.created DESC,t.rowid DESC LIMIT 1", (cid,)).fetchone()
        if latest:
            now = max(now, latest["created"] or now, latest["updated"] or now)
        turn = dict(message, answer="", tools=[], steers=[], error="", state="running")
        turn.setdefault("_originPrefix", self._origin_prefix(device))
        # Capture once at activation, including when a queued message starts.
        # A missing remote ID must still be verifiable without storing a second
        # copy of private instructions in the message history.
        instructions = employees.prompt(self, tid, turn, personalization.prompt(self.db), activate=True)
        if instructions:
            turn["_promptHash"] = self._prompt_hash(tid, turn, instructions)
        if queued:
            # Only this message was approved. Other paused messages may be
            # unconfirmed steers that reached the model before a disconnect.
            self.db.execute("DELETE FROM outbox WHERE chat=? AND id=?", (cid, tid))
        self.db.execute("UPDATE chats SET status='running',updated=?,target=?,model=?,effort=? "
                        "WHERE id=?", (now, turn["target"], turn["model"], turn["effort"], cid))
        self.db.execute("INSERT INTO turns VALUES(?,?,?,?,?)", (tid, cid, now, device, json.dumps(turn)))
        if self.tasks:
            digest = turn.get("_promptHash") or self._prompt_hash(tid, turn, instructions)
            self.tasks.activated(cid, tid, device, turn, now, digest)
            dispatch = getattr(getattr(self, "workflows", None), "dispatch", None)
            if dispatch:
                dispatch.admit(tid, device, turn, source=placement_source, queued=queued)
        return tid, turn, cwd, remote, instructions, agents.limit(self.db)["value"]

    def _launch(self, cid, job):
        tid, turn, cwd, remote, instructions, agent_limit = job
        # A plan or a fork may have been submitted from a different computer.
        # Keep the same reference point the desktop shows for this turn.
        origin, _ = self._origin_devices(turn, "")
        active = self.running[cid] = ActiveTurn(tid, origin=origin)
        try:
            threading.Thread(target=self._run, name="turn-"+tid[:8], daemon=True,
                             args=(cid, tid, turn, active, cwd, remote, instructions, agent_limit)).start()
        except (OSError, RuntimeError):
            # The turn was persisted but its worker never started.
            turn.update(state="error", error="无法启动任务，请稍后重试", _localOnly=True)
            self._end_turn(cid, active, turn)
            return
        self.tick()

    def _pause(self, cid, *, restarting=False):
        self.db.execute("UPDATE outbox SET paused=1,status='queued' WHERE chat=?", (cid,))
        if self.tasks and not restarting:
            self.tasks.queue_changed(cid)

    def _head_id(self, cid):
        latest = self.db.execute("SELECT id FROM turns WHERE chat=? "
                                 "ORDER BY created DESC,rowid DESC LIMIT 1", (cid,)).fetchone()
        return latest["id"] if latest else ""

    def _stamp_pending(self, cid, tid, message, *, raw=False):
        # Older clients send the content version but not the intended neighbor
        # or the idle conversation head. Only honor an unambiguous old request.
        ids = [r["id"] for r in self.db.execute(
            "SELECT id FROM outbox WHERE chat=? ORDER BY position", (cid,))]
        i = ids.index(tid) if tid in ids else len(ids)
        message["_queueVersion"] = uid()
        message["_queueContext"] = dict(turn=self._head_id(cid),
                                        up=ids[i-1] if i else None,
                                        down=ids[i+1] if i+1 < len(ids) else None)
        if raw and message["text"] != message["text"].strip():
            message["_queueContext"]["rawEdges"] = True

    def _insert_pending(self, cid, tid, device, message, steer, *, raw=False, answer_origin=None):
        n, last, paused = self.db.execute(
            "SELECT count(*),coalesce(max(position),0),coalesce(max(paused),0) "
            "FROM outbox WHERE chat=?", (cid,)).fetchone()
        # One extra slot lets a pending question unblock a full queue. Only a
        # validated answer can use it, never an ordinary follow-up or steer.
        require(n < 32 or (n == 32 and steer and answer_origin is not None),
                "本对话已有 32 条待发消息，请先处理队列")
        message = dict(message, _originPrefix=self._origin_prefix(device, answer_origin))
        self._stamp_pending(cid, tid, message, raw=raw)
        if steer:
            message["_queueContext"]["attempted"] = True
        # Fresh steering uploads were verified before taking the writer
        # lock. In-flight question replies do not carry attachments.
        packet = self._input(tid, message, validate=False) if steer else None
        self.db.execute("INSERT INTO outbox VALUES(?,?,?,?,?,?,?,?)",
                        (tid, cid, time.time(), device, json.dumps(message, ensure_ascii=False), last+1,
                         "steering" if steer else "queued", paused))
        if self.tasks:
            self.tasks.queue_changed(cid, tid)
        return packet

    _validate_request_id = staticmethod(validate_request_id)

    def _receipt(self, device, request_id, digest=None):
        row = self.db.execute(
            "SELECT chat, digest FROM send_receipts WHERE device=? AND request_id=?",
            (device, request_id)).fetchone()
        if not row:
            return ""
        if digest is not None and digest != row["digest"]:
            raise ValueError("该请求编号已用于不同的消息")
        return row["chat"]

    def receipt(self, device, request_id):
        """Return a local acceptance receipt, not a claim of model completion."""
        self._validate_request_id(request_id)
        with self.lock:
            return self._receipt(device, request_id)

    def fork(self, req, device):
        """Copy a conversation prefix, optionally replacing one user turn on the copy."""
        _check_message_source(req)
        rid = req.get("requestId")
        self._validate_request_id(rid)
        action = clean(req.get("action"), 12)
        require(action in ("fork", "edit", "editSource", "retry"))
        if action == "editSource":
            require(req.get("expectedOrigin") in ("windows", "mac"), "请核对原消息中的设备指代")
        else:
            require("expectedOrigin" not in req, "请核对分支操作和设备指代")
        keep = req.get("keepFiles", True)
        require(type(keep) is bool and (action in ("edit", "editSource") or keep))
        parent, anchor = clean(req.get("chat"), 32), clean(req.get("turn"), 32)
        key = device, rid
        digest = hashlib.sha256(b"fork\0" + json.dumps(
            req, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).digest()
        with self.changed:
            require(self.changed.wait_for(lambda: key not in self.forking, timeout=90),
                    "正在创建分支，请稍后核对")
            previous = self._receipt(device, rid, digest)
            if previous:
                return previous
            if action in ("edit", "editSource"):
                require(isinstance(req.get("text"), str), "请明确提供编辑后的消息正文")
            self._check_compacting(parent)
            self.forking[key] = parent
            self.tick()
        try:
            return self._branch(parent, anchor, action, req, device, rid, digest)
        finally:
            with self.changed:
                del self.forking[key]
                self.tick()

    @contextmanager
    def _branch_write(self):
        # The remote fork may already exist. Retain the request reservation
        # while waiting for a local writer, but release self.lock between tries.
        timeout = self.db.execute("PRAGMA busy_timeout").fetchone()[0]
        deadline = time.monotonic() + timeout / 1000
        wait = threading.Condition(self.lock)
        while True:
            with self._interactive_write(reject=False), self.db:
                try:
                    self.db.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as error:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not _write_blocked(error, locks_only=True):
                        raise
                else:
                    yield
                    return
            wait.wait(timeout=min(.05, remaining))

    def _branch(self, parent, anchor, action, req, device, rid, digest):
        with self.lock:
            source = self._chat(parent)
            require(not source["archived"], "请先恢复归档的对话")
            cwd = self.project_path(source["project"])
            anchor_row = self.db.execute("SELECT created,rowid FROM turns WHERE chat=? AND id=?",
                                         (parent, anchor)).fetchone()
            require(anchor_row, "找不到选中的消息")
            rows = self.db.execute("""
                SELECT t.id,t.created,t.device,t.content,r.remote FROM turns t
                LEFT JOIN remote_turns r ON r.turn=t.id
                WHERE t.chat=? AND (t.created,t.rowid) <= (?,?) ORDER BY t.created,t.rowid
            """, (parent, *anchor_row)).fetchall()
        selected = json.loads(rows[-1]["content"])
        anchor_remote = rows[-1]["remote"]
        require(selected["state"] != "running", "请等这一轮结束再创建分支")
        replacement = None
        if action == "fork":
            require(selected["state"] == "done", "请选择一轮已完成的回复")
        else:
            original_device = rows.pop()["device"]
            origin = None
            if action in ("retry", "editSource"):
                _, origin = self._origin_devices(selected, original_device)
                if not origin and selected.get("_originPrefix", "") != "":
                    raise ChangeConflict("无法确认原消息中的“本机”。请编辑消息并写明设备后再发送")
                if origin and device not in ("mac", "windows"):
                    raise ChangeConflict("无法确认当前设备，请重新连接后再试")
                if action == "editSource":
                    if req["expectedOrigin"] != origin:
                        raise ChangeConflict("无法核对原消息中的设备指代，请重新打开消息")
                    action = "edit"
            text = _prompt_text(req.get("text")) if action == "edit" else selected["text"]
            files = selected["files"] if req.get("keepFiles", True) else []
            require(text or files, "请输入消息或保留原附件")
            replacement = dict(text=text, files=files, model=selected["model"], effort=selected["effort"],
                               target=selected["target"], collaboration=selected.get("collaboration","default"))
            if source["project"] == self.unscoped:
                replacement["unscoped"] = True
            if selected.get("fast") is True:
                replacement["fast"] = True
            if origin is not None:
                # Rebuild only the new instruction. Copied history stays verbatim.
                replacement["_originPrefix"] = self._origin_prefix(device, origin)
            if files:
                replacement["_sourceFiles"] = selected.get("_sourceFiles", anchor)
                self._input(anchor, replacement)

        # Collect immutable, settled turns before calling the CLI. A slow fork
        # must not hold up streaming, state reads or cancellation in other chats.
        history, copies, linked = [], [], []
        for row in rows:
            t = json.loads(row["content"])
            require(t["state"] != "running", "历史记录仍在更新")
            if t["files"]:
                t.setdefault("_sourceFiles", row["id"])
            prompt = self._input(row["id"], t, validate=False)["text"]
            entry = dict(remoteTurn=row["remote"], text=prompt, state=t["state"])
            if row["remote"] is None:
                if "_promptHash" in t:
                    entry["promptHash"] = t["_promptHash"]
                elif t.get("_memoryPrefix"):
                    # Match legacy history locally without forwarding the old preferences.
                    entry["promptHash"] = self._prompt_hash(row["id"], t, t["_memoryPrefix"])
            # Keep failed attempts visible in the local history. A worker
            # that never tried turn/start has no counterpart to fork.
            if not (t.get("_localOnly") is True and row["remote"] is None
                    and t["state"] in ("error", "stopped")):
                linked.append(len(copies))
                history.append(entry)
            deliveries.detach(t)
            _strip_legacy_fields(t)
            copies.append((uid(), row["created"], row["device"], json.dumps(t, ensure_ascii=False)))

        branch_id, remote, ids = uid(), None, [None] * len(copies)
        if history:
            require(source["remote"] and callable(getattr(self.engine,"fork",None)),
                    "这段历史缺少可核对的 Codex 线程")
            # An edit excludes the selected turn. Its known remote ID can
            # still establish the boundary after an unconfirmed submission.
            uncertain_tail = (replacement is not None and not history[-1]["remoteTurn"]
                              and history[-1]["state"] in ("error", "stopped"))
            boundary = anchor_remote if uncertain_tail else None
            if boundary:
                history[-1]["nextRemoteTurn"] = boundary
            elif (uncertain_tail and selected["state"] in ("error", "stopped")
                  and selected.get("_localOnly") is not True):
                # Two lost acknowledgements with the same input can match
                # either remote turn. Never copy the retry target as its own
                # predecessor, even if only one matching record is visible.
                raise ValueError("Codex 无法核对这段历史，原对话保持不变。请重新选择轮次或稍后重试。")
            try:
                result = self.engine.fork(thread_id=source["remote"], cwd=cwd, history=history)
            except (RuntimeError, OSError, TimeoutError):
                raise ValueError("Codex 无法核对这段历史，原对话保持不变。请重新选择轮次或稍后重试。") from None
            remote, matched = result.get("thread"), result.get("turns")
            invalid = "分支历史校验失败，请选择其他轮次"
            require(isinstance(matched, list) and len(matched) == len(history), invalid)
            require(all((isinstance(x, str) and x.strip()) or
                        (x is None and not h["remoteTurn"] and h["state"] in ("error", "stopped"))
                        for x, h in zip(matched, history)), invalid)
            known = [value for value in matched if value]
            require((matched[-1] or boundary) and len(set(known)) == len(known), invalid)
            if known:
                require(isinstance(remote, str) and remote.strip() and remote != source["remote"], invalid)
            else:
                require(boundary and remote is None, invalid)
            for index, remote_id in zip(linked, matched):
                ids[index] = remote_id
                if remote_id is None:
                    # A verified gap also has no remote turn in the new thread.
                    tid, created, origin, content = copies[index]
                    body = dict(json.loads(content), _localOnly=True)
                    copies[index] = tid, created, origin, json.dumps(body, ensure_ascii=False)
        label = {"fork":"分支", "edit":"编辑", "retry":"重试"}[action]
        title = " · ".join((label, " ".join((replacement or selected)["text"].split())[:58]
                           or source["title"][:58]))
        with self.lock:
            with self._branch_write():
                current = self._chat(parent)
                require(not current["archived"], "原对话已归档")
                require(current["project"] == source["project"] and cwd == self.project_path(source["project"]),
                        "项目路径已变更")
                require(not remote or not self.db.execute("SELECT 1 FROM chats WHERE remote=?", (remote,)).fetchone(),
                        "不能复用已有对话作为新分支")
                self.db.execute("INSERT INTO chats(id,project,title,model,effort,target,updated,status,remote,scene) "
                                "VALUES(?,?,?,?,?,?,?,?,?,?)", (branch_id, source["project"], title, selected["model"],
                                selected["effort"], selected["target"], time.time(), "done", remote,
                                secrets.randbelow(_SCENE_COUNT)))
                self.db.execute("INSERT INTO branches VALUES(?,?,?,?,?)",
                                (branch_id,parent,anchor,action,len(copies)))
                for (tid,created,origin,content), remote_id in zip(copies,ids):
                    self.db.execute("INSERT INTO turns VALUES(?,?,?,?,?)", (tid,branch_id,created,origin,content))
                    if remote_id:
                        self.db.execute("INSERT INTO remote_turns VALUES(?,?)", (tid,remote_id))
                if replacement:
                    job = self._activate(branch_id, uid(), device, replacement, cwd, remote,
                                         placement_source=anchor if action == "retry" else "")
                self.db.execute("INSERT INTO send_receipts VALUES(?,?,?,?)", (device,rid,digest,branch_id))
            if replacement:
                self._launch(branch_id,job)
            else:
                self.tick()
        return branch_id

    @contextmanager
    def _stage_uploads(self, req):
        # Slow storage must not delay stop or watch in other conversations.
        # A second client may win while we write. Its receipt and the observed
        # turn are checked under the lock before we commit these files.
        tid, incoming = uid(), req.get("files", [])
        with (self._upload_slots if incoming else nullcontext()), ExitStack() as cleanup:
            files = self._uploads(incoming, tid)
            if files:
                cleanup.callback(self._discard_uploads, tid, files)
                if clean(req.get("mode"), 12) == "steer":
                    for index, meta in enumerate(files):
                        self._verified_attachment(tid, index, meta)
            yield tid, files, cleanup.pop_all

    def send(self, req, device, *, on_accept=None):
        _check_message_source(req)
        request_id = req.get("requestId")
        if "requestId" in req:
            self._validate_request_id(request_id)
            digest = hashlib.sha256(json.dumps(
                req, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()).digest()
            if req.get("files"):
                with self.lock:
                    previous = self._receipt(device, request_id, digest)
                    if previous:
                        return previous  # No disk space is needed to replay a receipt.
        with self._stage_uploads(req) as (tid, files, keep_uploads), self.lock:
            if request_id:
                require((device, request_id) not in self.forking, "该请求编号正在用于创建分支")
                previous = self._receipt(device, request_id, digest)
                if previous:
                    return previous
            text = _prompt_text(req.get("text"))
            mode = clean(req.get("mode"), 12, "send")
            if mode == "implement":
                # Older servers must reject this operation. Keep the wire body intact for retries.
                self._validate_request_id(req.get("proposalTurn"))
                mode = "send"
            options = _message_options(req)
            require(options["collaboration"] == "default" or getattr(self.engine, "supports_collaboration", False),
                    "当前服务暂不支持计划模式")
            if options.get("fast"):
                require(mode != "steer", "引导消息沿用当前轮的速度，请在下一轮开启加速")
                require(getattr(self.engine, "supports_fast", False), "当前服务不支持加速，请关闭加速后重试")
            require(mode in {"send", "queue", "steer"})
            require(text or req.get("files"), "请输入消息或添加文件")
            cid = clean(req.get("chat"), 32)
            chat = self._chat(cid) if cid else None
            require(not chat or not chat['archived'], "请先恢复归档的对话")
            if "scene" in req:
                require(not chat, "请通过场景菜单修改已有对话的办公室")
                _validate_scene(req["scene"])
            self._check_compacting(cid)
            # An intervening turn can already have finished while a client was
            # uploading. Compare with the same history head exposed by snapshot.
            if mode == "send" and "proposalTurn" not in req and "expectedTurn" in req:
                if req["expectedTurn"] != self._head_id(cid):
                    raise ChangeConflict("对话已更新，请核对最新消息后再发送")
            active = self._check_turn(cid, req.get("expectedTurn"))
            if "proposalTurn" in req:
                latest = self.db.execute("SELECT id,device,content FROM turns WHERE chat=? "
                                         "ORDER BY created DESC,rowid DESC LIMIT 1", (cid,)).fetchone()
                plan = json.loads(latest["content"]) if latest else {}
                require(not active and mode == "send" and chat and chat["status"] == "done"
                        and latest and latest["id"] == clean(req["proposalTurn"], 32)
                        and plan.get("proposed"),
                        "计划已变更或已开始执行，请检查最新对话")
                # The plan owns the target and relative device names, even when
                # another client starts it with different composer preferences.
                _, origin = self._origin_devices(plan, latest["device"])
                if not origin and plan.get("_originPrefix", "") != "":
                    raise ChangeConflict("无法确认计划中的“本机”。请写明设备后重新发送")
                if origin and device not in ("mac", "windows"):
                    raise ChangeConflict("无法确认当前设备，请重新连接后再试")
                options["target"] = _message_options({"target": plan.get("target")})["target"]
                options["_originPrefix"] = self._origin_prefix(device, origin)
            if mode == "steer":
                self._check_steer(active)
            if active:
                require(mode != "send", "这个对话还有任务在执行")
                require(not active.is_set(), "任务正在停止，请稍后再发")
            elif mode == "queue":
                # The upload may have raced a stop, a failure, or a handoff on
                # another device. Only a clean finish of the observed turn is safe.
                latest = self.db.execute("SELECT id FROM turns WHERE chat=? "
                                         "ORDER BY created DESC,rowid DESC LIMIT 1", (cid,)).fetchone()
                require(chat and chat["status"] == "done" and latest
                        and latest["id"] == req.get("expectedTurn")
                        and not self.db.execute("SELECT 1 FROM outbox WHERE chat=? LIMIT 1", (cid,)).fetchone(),
                        "任务已变更或队列已暂停，请检查对话后重新发送")
            pid = chat["project"] if chat else clean(req.get("project"), 32)
            if chat and "project" in req and req["project"] != pid:
                raise ChangeConflict("当前对话与所选工作目录不匹配，请新建对话")
            cwd = self.project_path(pid)
            message = dict(text=text, files=files, **options)
            if pid == self.unscoped:
                message["unscoped"] = True
            cid = cid or uid()
            with self._interactive_write(reject=on_accept is None), self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if not chat:
                    title = " ".join(text.split())[:42] or files[0]["name"][:42]
                    scene = req["scene"] if "scene" in req else secrets.randbelow(_SCENE_COUNT)
                    self.db.execute("INSERT INTO chats(id,project,title,scene) VALUES(?,?,?,?)",
                                    (cid, pid, title, scene))
                if active:
                    packet = self._insert_pending(cid, tid, device, message, mode == "steer", raw=True)
                else:
                    job = self._activate(cid, tid, device, message, cwd, chat and chat["remote"],
                                         placement_source=req.get("proposalTurn", ""))
                if request_id:
                    self.db.execute("INSERT INTO send_receipts VALUES(?,?,?,?)",
                                    (device, request_id, digest, cid))
                if on_accept is not None:
                    # Local channels bind the exact turn in this same transaction.
                    on_accept(self.db, cid, tid)
            keep_uploads()
            # The engine must never see an instruction whose receipt can still roll back.
            if active:
                if packet:
                    active.steer(packet)
                self.tick()
            else:
                self._launch(cid, job)
            return cid

    def _checked_pending(self, cid, tid=None):
        """Read attachment bytes with neither the store lock nor a SQLite writer held."""
        with self.lock:
            if tid is None:
                row = self.db.execute("SELECT * FROM outbox WHERE chat=? AND status='queued' "
                                      "AND paused=0 ORDER BY position LIMIT 1", (cid,)).fetchone()
            else:
                row = self.db.execute("SELECT * FROM outbox WHERE chat=? AND id=?", (cid, tid)).fetchone()
        if row is not None:
            try:
                self._input(row["id"], _pending_body(row))
            except ValueError:
                with self.lock:
                    self._check_queue_row(row)  # A cancellation may have removed its files.
                raise
        return row

    def _next_job(self, cid, row):
        chat = self._chat(cid)
        require(not chat["archived"], "请先恢复归档的对话")
        cwd = self.project_path(chat["project"])
        message = _pending_body(row)
        if chat["project"] == self.unscoped:
            message["unscoped"] = True
        message.pop("_queueVersion", None)
        message.pop("_queueContext", None)
        # Callers compare the full row with the one whose files were checked.
        # The new worker verifies the bytes again immediately before sending.
        return self._activate(cid, row["id"], row["device"], message, cwd, chat["remote"],
                              queued=True)

    def _check_queue_row(self, row):
        current = self.db.execute("SELECT * FROM outbox WHERE chat=? AND id=?",
                                  (row["chat"], row["id"])).fetchone()
        if current != row:
            raise ChangeConflict("这条待发消息已修改、移除或发送，请先核对最新内容")

    @contextmanager
    def _queue_write(self, row):
        # Another connection can commit during validation. Compare the entire
        # SQLite row, including status, pause and position outside _queueVersion.
        with self._interactive_write(), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._check_queue_row(row)
            yield

    def queued(self, req, device=None):
        _check_message_source(req)
        cid, tid = clean(req.get("chat"), 32), clean(req.get("id"), 32)
        action = clean(req.get("action"), 10)
        raw_edit = action == "editRaw"
        if raw_edit:
            require("expectedVersion" in req, "请核对最新队列版本")
            require(isinstance(req.get("text"), str), "请明确提供待发消息正文")
            action = "edit"
        if action in ("run", "steer"):
            checked = self._checked_pending(cid, tid)
        with self.lock:
            chat = self._chat(cid)
            require(not chat['archived'], "请先恢复归档的对话")
            row = self.db.execute("SELECT * FROM outbox WHERE chat=? AND id=?", (cid, tid)).fetchone()
            if action in ("run", "steer") and row != checked:
                raise ChangeConflict("这条待发消息已修改、移除或发送，请先核对最新内容")
            message = _pending_body(row, display=True) if row is not None else None
            if "expectedVersion" in req and (
                    row is None or req["expectedVersion"] != _queue_version(row, message)):
                raise ChangeConflict("这条待发消息已修改、移除或发送，请先核对最新内容")
            require(row is not None, "这条消息已发送或已取消")
            if message.get("unavailable") and (action != "cancel" or "expectedVersion" not in req):
                raise ChangeConflict(_PENDING_UNREADABLE)
            context = message.get("_queueContext", {})
            if action in ("run", "steer"):
                if "expectedTurn" in req:
                    if req["expectedTurn"] != self._head_id(cid):
                        raise ChangeConflict("对话已更新，请核对最新消息后再发送")
                elif device is not None and context.get("turn") != self._head_id(cid):
                    raise ChangeConflict("无法核对原任务，请升级 Jarvis 后再发送")
                if device is not None and "expectedVersion" not in req and context.get("attempted"):
                    raise ChangeConflict("这条消息曾尝试引导，请升级 Jarvis 并核对执行结果")
            active = self._check_turn(cid, req.get("expectedTurn"))
            require(row["status"] == "queued", "这条消息正在引导当前任务")
            if action == "cancel":
                with self._queue_write(row):
                    self.db.execute("DELETE FROM outbox WHERE id=?", (tid,))
                    if self.tasks:
                        self.tasks.dequeue(tid)
            elif action == "edit":
                if raw_edit:
                    message["text"] = _prompt_text(req.get("text"))
                else:
                    # Older servers can omit rawEdges. Check the text before trimming.
                    formatted = context.get("rawEdges") or message["text"] != message["text"].strip()
                    submitted = req.get("text")
                    text = clean(submitted, 150000)
                    text.encode("utf-8")
                    if formatted and (submitted is None or (text and text != submitted)):
                        raise ChangeConflict("待发消息含首尾空白，请更新 Jarvis 后再编辑")
                    require(submitted is not None, "请明确提供待发消息正文")
                    message["text"] = text
                require(message["text"] or message["files"], "消息不能为空")
                author = device if device is not None else row["device"]
                message["_originPrefix"] = self._origin_prefix(author)
                with self._queue_write(row):
                    self._stamp_pending(cid, tid, message, raw=raw_edit)
                    self.db.execute("UPDATE outbox SET content=?,device=? WHERE id=?",
                                    (json.dumps(message, ensure_ascii=False), author, tid))
                    if self.tasks:
                        self.tasks.queue_changed(cid, tid)
            elif action in ("up", "down"):
                with self._queue_write(row):
                    direction = "< ? ORDER BY position DESC" if action == "up" else "> ? ORDER BY position ASC"
                    other = self.db.execute("SELECT * FROM outbox WHERE chat=? AND position " + direction +
                                            " LIMIT 1", (cid, row["position"])).fetchone()
                    if "expectedNeighbor" in req:
                        if not other or req["expectedNeighbor"] != other["id"]:
                            raise ChangeConflict("队列顺序已变化，请核对相邻消息后再移动")
                    elif device is not None and (not other or context.get(action) != other["id"]):
                        raise ChangeConflict("无法核对相邻消息，请升级 Jarvis 后再移动")
                    require(other is not None, "已到队列边界")
                    require(other["status"] == "queued", "不能移动正在引导的消息")
                    _pending_body(other)  # Do not move another item across an unreadable one.
                    self.db.execute("UPDATE outbox SET position=CASE WHEN id=? THEN ? ELSE ? END "
                                    "WHERE id IN (?,?)", (tid, other["position"], row["position"], tid, other["id"]))
            elif action == "steer":
                self._check_steer(active)
                message.setdefault("_originPrefix", self._origin_prefix(row["device"]))
                if chat["project"] == self.unscoped:
                    message["unscoped"] = True
                packet = self._input(tid, message, validate=False)
                # An unconfirmed steer may already have reached the model.
                # Consume the observed version before exposing the RPC packet.
                message["_queueVersion"] = uid()
                message.setdefault("_queueContext", {})["attempted"] = True
                with self._queue_write(row):
                    self.db.execute("UPDATE outbox SET status='steering',content=? WHERE id=?",
                                    (json.dumps(message, ensure_ascii=False), tid))
                    if self.tasks:
                        self.tasks.queue_changed(cid, tid)
                active.steer(packet)
            elif action == "run":
                self._check_compacting(cid)
                require(not active, "已有任务执行中，可以选择立即引导")
                with self._queue_write(row):
                    job = self._next_job(cid, row)
                self._launch(cid, job)
                return
            else:
                raise ValueError("未知队列操作")
            self.tick()
            if raw_edit:
                return message["_queueVersion"]
        if action == "cancel" and message["files"]:
            # The queue row can no longer be activated. Removing its dedicated
            # upload directory must not hold up readers or cancellation.
            self._discard_uploads(tid, message["files"])

    def stop(self, cid, expected_turn=None):
        with self.lock:
            active = self._check_turn(cid, expected_turn)
            if active:
                try:
                    if self.tasks:
                        self.tasks.stopping(active)
                finally:
                    # Keep the existing stop path responsive even when a
                    # full disk prevents accepting a durable receipt.
                    active.set()
                    self.tick()

    def _question_changed(self, active):
        # The receipt and its delivery update can outlive the input RPC.
        active.had_question = True
        if self.tasks:
            self.tasks.question(active)
        self.tick()

    def _running_head(self, cid, active):
        # Called inside the write transaction. A different server process
        # may already have recovered this chat or started a successor.
        return self.db.execute("""
            SELECT project FROM chats WHERE id=? AND status='running' AND
                (SELECT id FROM turns WHERE chat=chats.id
                 ORDER BY created DESC,rowid DESC LIMIT 1)=?
        """, (cid, active.id)).fetchone()

    def _owns_question_turn(self, cid, active):
        if self._running_head(cid, active):
            return True
        if not active.is_set():
            # Release only this obsolete local waiter. The new owner controls
            # the persisted turn and its queue.
            active.set()
            self.tick()
        return False

    def answer(self, req, device):
        """Only the first response to the current, still-live request may win."""
        _check_message_source(req)
        cid = clean(req.get("chat"), 32)
        with self.changed:
            active = self.running.get(cid)
            question = active.pending_question() if active else None
            # Older clients identify the request by its random ID alone.
            # Newer ones also pin the observed turn, including across handoff.
            require(question and question["id"] == clean(req.get("id"), 32)
                    and ("expectedTurn" not in req or req["expectedTurn"] == active.id),
                    "问题已在另一端回答或不再有效")
            submitted = req.get("answers")
            questions = question["questions"]
            require(isinstance(submitted, dict) and set(submitted) == {q["id"] for q in questions},
                    "请回答全部问题")
            answers = {}
            for q in questions:
                item = submitted[q["id"]]
                values = item.get("answers") if isinstance(item, dict) else None
                require(isinstance(values, list) and len(values) == 1, "每个问题需要一条回答")
                value = clean(values[0], 8000)
                try:
                    value.encode("utf-8")
                except UnicodeEncodeError:
                    raise ValueError("消息包含无效字符") from None
                choices = {o["label"].strip() for o in q.get("options") or ()}
                require(value and (not choices or q.get("isOther") or value in choices),
                        "请选择有效选项或补充回答")
                answers[q["id"]] = {"answers": [value]}
            if question is not active.question:
                # The asynchronous form is a message, not an RPC. Deliver the
                # reply on the running turn and reuse the durable steering ack.
                chat = self._chat(cid)
                text = "\n".join(q["question"] + "\n" + answers[q["id"]]["answers"][0]
                                 for q in questions)
                message = dict(text=text, files=[], target=chat["target"] or "auto",
                               model=chat["model"] or "", effort=chat["effort"] or "",
                               collaboration=question["collaboration"])
                if chat["project"] == self.unscoped:
                    message["unscoped"] = True
                with self._interactive_write(), self.db:
                    self.db.execute("BEGIN IMMEDIATE")
                    require(self._owns_question_turn(cid, active), "问题已在另一端回答或不再有效")
                    packet = self._insert_pending(cid, uid(), device, message, True,
                                                  answer_origin=active.origin)
                active.async_questions.popitem(last=False)
                active.steer(packet)
            else:
                if active.record_answer is not None:
                    active.record_answer(answers, device)
                active.response = answers, device
            self._question_changed(active)

    def _ack(self, cid, active, turn, data):
        qid = data["id"]
        if qid in active.acks or ("attempt" in data and data["attempt"] != active.attempts.get(qid)):
            return False
        row = self.db.execute("SELECT * FROM outbox WHERE chat=? AND id=? AND status='steering'",
                              (cid, qid)).fetchone()
        if not row:
            return False
        message = _pending_body(row, display=True)
        active.acks[qid] = data.get("ok") is True and not message.get("unavailable")
        if active.acks[qid]:
            turn["steers"].append(dict(id=qid, device=row["device"], created=row["created"],
                                        text=message["text"], files=message["files"], target=message["target"]))
        active.attempts.pop(qid, None)
        return True

    def _write_events(self, cid, active):
        if active.remote is not None:
            self.db.execute("UPDATE chats SET remote=? WHERE id=?", (active.remote, cid))
        if active.remote_turn is not None:
            self.db.execute("INSERT OR REPLACE INTO remote_turns VALUES(?,?)", (active.id, active.remote_turn))
        for qid, accepted in active.acks.items():
            if accepted:
                self.db.execute("DELETE FROM outbox WHERE id=? AND chat=? AND status='steering'", (qid, cid))
                if self.tasks:
                    self.tasks.dequeue(qid, active.id)
            else:
                self.db.execute("UPDATE outbox SET status='queued' WHERE id=? AND chat=?", (qid, cid))
                self.db.execute("UPDATE outbox SET paused=1 WHERE chat=?", (cid,))
                if self.tasks:
                    self.tasks.queue_changed(cid)

    def _handoff(self, cid, active):
        """Select a successor in the same transaction as the terminal result."""
        state = active.final["state"]
        self._finish(cid, active.id, state, active.ended)
        held = self.db.execute("SELECT 1 FROM outbox WHERE chat=? AND "
                               "(status='steering' OR paused=1)", (cid,)).fetchone()
        if state != "done" or held:
            # A shutdown before turn/start can restore the same untouched
            # head. Retain which queue rows were already held by the user.
            self._pause(cid, restarting=getattr(active, "restarting", False))
        else:
            row = self.db.execute("SELECT * FROM outbox WHERE chat=? ORDER BY position LIMIT 1",
                                  (cid,)).fetchone()
            if row:
                try:
                    if row != active.checked_next:
                        self._pause(cid)
                        return
                    return self._next_job(cid, row)
                except (ValueError, OSError):
                    self._pause(cid)

    def _persist_turn(self, cid, active, turn=None):
        """Under self.lock. A busy writer must not block reads or engine callbacks."""
        if self.db.in_transaction:
            return False
        final = active.final is not None
        superseded = False
        if final:
            turn = active.final
        events = active.remote is not None or active.remote_turn is not None or bool(active.acks)
        timeout = self.db.execute("PRAGMA busy_timeout").fetchone()[0]
        self.db.execute("PRAGMA busy_timeout=0")
        try:
            with self.db:
                if final or active.had_question or events or active.subagents or self.tasks:
                    self.db.execute("BEGIN IMMEDIATE")
                if final:
                    head = self._running_head(cid, active)
                    superseded = head is None
                elif active.had_question and not self._owns_question_turn(cid, active):
                    # Neither a late answer nor a delayed delivery receipt may
                    # turn a recovered, stopped record back into a running one.
                    return False
                if superseded:
                    agents.clear_name_uses(self.db, active.id)
                else:
                    if events:
                        self._write_events(cid, active)
                    agents_changed = agents.write(self.db, cid, active.id, active.subagents, active.final, store=self)
                    if turn is not None:
                        self.db.execute("UPDATE turns SET content=? WHERE id=?",
                                        (json.dumps(turn, ensure_ascii=False), active.id))
                    if self.tasks:
                        self.tasks.persist(cid, active, turn, agents_changed)
                    if final:
                        job = self._handoff(cid, active)
        except sqlite3.OperationalError as exc:
            if _write_blocked(exc):
                return False
            raise
        finally:
            self.db.execute(f"PRAGMA busy_timeout={timeout}")
        # Nothing is consumed in memory and no engine is launched until commit.
        if superseded:
            del self.running[cid]
            self.tick()
            return True
        active.remote = active.remote_turn = None
        active.acks.clear()
        active.task_tools.clear()
        active.hidden_workers.clear()
        # Publish the last snapshot only. Its ordered name changes must also
        # survive a blocked write, and are discarded with the committed batch.
        agents.publish(self._agent_signals, cid, active.id, active.subagents)
        active.subagents.clear()
        if agents_changed:
            self._agent_rev = uid()
        if final:
            del self.running[cid]
            if turn["tools"] or turn.get("diff"):
                self.file_versions[head["project"]] = self.revision + 1
            if job:
                self._launch(cid, job)
                return True
        if turn is not None or agents_changed:
            self.tick()
        return True

    def _end_turn(self, cid, active, turn):
        active.final = turn
        active.ended = time.time()
        if not self._persist_turn(cid, active):
            self.tick()  # Expose the saving state, without declaring success.

    def _flush_finished(self):
        # A watch or snapshot also recovers results whose worker failed to start.
        for cid, active in list(self.running.items()):
            if active.final is not None:
                self._persist_turn(cid, active)

    def _run(self, cid, tid, turn, cancel, cwd, remote, instructions, agent_limit):
        started = time.monotonic()
        tool_starts = {}
        seen_agents = {}
        reports = deliveries.Reports(cwd)
        parts, commentary = {}, set()

        def ask(questions, ended=None, on_delivery=None, item_id=None):
            with self.changed:
                def live():
                    return (self.running.get(cid) is cancel and cancel.final is None
                            and not cancel.terminal and not cancel.is_set()
                            and not (ended and ended.is_set()))

                if not live() or cancel.question:
                    return None
                if item_id:
                    # The same item can also appear as an async agent message.
                    # A live RPC supersedes its unsent copy, never an answer.
                    if item_id in cancel.asked and item_id not in cancel.async_questions:
                        return False
                    cancel.asked.add(item_id)
                    cancel.async_questions.pop(item_id, None)
                reply = None

                def record(answers, device):
                    # Keep the receipt even if the RPC expires before the
                    # question worker wakes up. Do not accept a failed save.
                    nonlocal reply
                    items = [{"question": q["question"], "answer": answers[q["id"]]["answers"][0]}
                             for q in questions]
                    entry = dict(device=device, items=items, created=time.time(), delivery="received")
                    replies = [*turn.get("replies", ()), entry]
                    require(self._persist_turn(cid, cancel, dict(turn, replies=replies)),
                            "暂时无法保存回答，问题仍在时请核对后重试")
                    turn["replies"], reply = replies, entry

                def delivered(status):
                    with self.lock:
                        if reply is not None and self.running.get(cid) is cancel and cancel.final is None:
                            reply["delivery"] = status
                            flush()

                if on_delivery is not None:
                    on_delivery(delivered)
                cancel.record_answer = record
                cancel.question = {"id": uid(), "questions": questions}
                cancel.question_ended = ended
                self._question_changed(cancel)
                try:
                    while live() and not cancel.response:
                        self.changed.wait(timeout=.2)
                    if not live():
                        return None
                    return cancel.response[0]
                finally:
                    cancel.record_answer = None
                    cancel.question = cancel.response = cancel.question_ended = None
                    self._question_changed(cancel)

        def message(kind, data):
            # A provider may announce an item's phase only after its final delta.
            # Keep boundaries in memory so moving it never involves text matching.
            key = data.get("itemId")
            fragment = parts.setdefault(key, {"text": "", "position": len(turn["tools"])})
            if kind == "commentary":
                if data.get("enabled", True):
                    commentary.add(key)
                else:
                    commentary.discard(key)
            elif data.get("replace") is True:
                fragment["text"] = data["text"]
            else:
                fragment["text"] += data["text"]
            if not commentary:
                turn["answer"] = "".join(p["text"] for p in parts.values())
                if not next(iter(parts.values()))["text"]:
                    turn["answer"] = turn["answer"].removeprefix("\n\n")
                turn.pop("progress", None)
                return
            turn["progress"] = [
                {"position": p["position"], "text": p["text"].removeprefix("\n\n")}
                for k, p in parts.items() if k in commentary and p["text"].strip()
            ]
            turn["answer"] = "".join(p["text"] for k, p in parts.items()
                                     if k not in commentary).removeprefix("\n\n")

        # One lazy worker per streaming turn. A burst keeps the original deadline
        # even if the engine then waits indefinitely for a tool or user input.
        wake = threading.Condition(self.lock)
        worker = None
        pending = False
        deadline = 0.0

        def defer():
            nonlocal pending, worker
            if not pending:
                pending = True
                if worker is None:
                    worker = threading.Thread(target=flush_tail, name="flush-"+tid[:8], daemon=True)
                    worker.start()
                else:
                    wake.notify()

        def flush():
            nonlocal pending, deadline
            if self._persist_turn(cid, cancel, turn):
                pending = False
            else:
                defer()
            deadline = time.monotonic() + .09

        def flush_tail():
            with wake:
                while self.running.get(cid) is cancel and cancel.final is None and not cancel.is_set():
                    if not pending:
                        wake.wait()
                    elif (delay := deadline - time.monotonic()) > 0:
                        wake.wait(delay)
                    else:
                        flush()

        def emit(kind, data):
            with self.lock:
                if self.running.get(cid) is not cancel or cancel.final is not None:
                    return  # A late callback must not affect a later turn.
                _check_event_text(data)
                if kind == "terminal":
                    # The engine can still emit final items or outstanding acks.
                    # Starting now, a stop cannot change the observed outcome.
                    if not cancel.is_set():
                        cancel.terminal = True
                        if data.get("status") in ("completed", "failed", "interrupted"):
                            cancel.confirmed = data["status"]
                        self.tick()
                    return
                if kind == "steer":
                    if self._ack(cid, cancel, turn, data):
                        flush()
                    return
                if kind == "withdraw_question":
                    if cancel.async_questions.pop(data["itemId"], None) is not None:
                        self._question_changed(cancel)
                    return
                if kind == "rpc_question":
                    # Do not flash an async form between two RPC answers. The
                    # next RPC may even be the source of that same form.
                    before = cancel.pending_question()
                    cancel.rpc_pending = data["pending"]
                    item_id = data.get("itemId")
                    if item_id and cancel.async_questions.pop(item_id, None) is not None:
                        cancel.asked.discard(item_id)
                    if cancel.pending_question() is not before:
                        self._question_changed(cancel)
                    return
                if kind == "async_question":
                    if (not cancel.is_set() and getattr(self.engine, "supports_steer", False)
                            and data.get("questions") and data["itemId"] not in cancel.asked):
                        cancel.asked.add(data["itemId"])
                        cancel.async_questions[data["itemId"]] = dict(
                            id=uid(), questions=data["questions"],
                            collaboration=turn.get("collaboration", "default"))
                        self._question_changed(cancel)
                    return
                if kind in ("thread", "turn_id"):
                    if kind == "thread":
                        cancel.remote = data["id"]
                    else:
                        cancel.remote_turn = data["id"]
                    if pending:
                        flush()
                    elif not self._persist_turn(cid, cancel):
                        defer()
                    return
                hidden = (kind == "agent_hidden" or kind == "agent_tool" and (
                    data["tool"].get("commandHidden") or data["tool"].get("outputHidden")))
                if hidden and self.snapshots:
                    self.snapshots.redact(tid)
                if hidden:
                    reports.conceal()
                # Stopping a turn suppresses new progress, but a privacy
                # correction for an already published worker must still land.
                withdrawal = kind == "subagent" and data.get("redacted") is True
                if cancel.is_set() and not hidden and not withdrawal and not (
                        kind == "tool" and (data.get("commandHidden") or data.get("outputHidden"))):
                    return
                if kind in ('delta', 'commentary'):
                    message(kind, data)
                elif kind == 'tool':
                    tool = _record_tool(turn, data, tool_starts)
                    if deliveries.restricted_tool(tool):
                        reports.conceal()
                    if self.tasks and data.get("kind"):
                        self.tasks.tool(cancel, tool)
                elif kind in ("agent_tool", "agent_hidden") and self.tasks:
                    if kind == "agent_tool":
                        self.tasks.tool(cancel, data["tool"], data["agent"])
                    else:
                        cancel.hidden_workers.add(data["agent"])
                elif kind == 'subagent':
                    if not agents.record(data, seen_agents, cancel.subagents):
                        return
                    reports.observe(seen_agents[data["id"]])
                elif kind == 'usage':
                    turn['usage'] = data
                elif kind == 'plan':
                    turn['plan'] = data
                elif kind == 'proposed':
                    if data["text"].strip():
                        # A superseded optional prompt may still be promoted to
                        # an RPC. Only answers already submitted must stay seen.
                        cancel.asked.difference_update(cancel.async_questions)
                        if cancel.async_questions:
                            cancel.async_questions.clear()
                            self._question_changed(cancel)
                    turn['proposed'] = data["text"]
                elif kind == 'diff':
                    turn['diff'] = data.get('text', '')[:180000]
                else:
                    return
                if (hidden or withdrawal or kind == 'plan' or (kind == 'tool' and not reports.current)
                        or time.monotonic() >= deadline):
                    flush()
                else:
                    defer()
            # Enqueue bounded capture work outside the Store lock. A lost
            # checkpoint can only remove the option to restore this change.
            if kind == "tool" and snapshot and data.get("kind") == "files" and data.get("status") == "done":
                with suppress(Exception):
                    snapshot.checkpoint(tid, data)

        outcome, error = "error", "本轮任务未能完成，请检查 Codex 连接后重试"
        snapshot = None
        evidence = None
        error_guard = RoleGuard()
        try:
            if self.tasks:
                dispatch = getattr(getattr(self, "workflows", None), "dispatch", None)
                if dispatch:
                    dispatch.prepare(cid, cancel, turn, instructions)
                while self.tasks.prepare(cid, cancel) and dispatch and turn.get("_dispatchRole"):
                    # The peer dropped after selection. Recheck the original
                    # assignment on reconnect before opening the engine.
                    dispatch.prepare(cid, cancel, turn, instructions)
                started = time.monotonic()
                cancel.before_submit = lambda: self.tasks.submitting(cid, cancel)
            if cancel.is_set():
                return
            packet = self._input(tid, turn, instructions=instructions)
            options = {"steering": cancel.steering} if getattr(self.engine, "supports_steer", False) else {}
            if getattr(self.engine, "supports_agent_limit", False):
                options["agent_limit"] = agent_limit
            if getattr(self.engine, "supports_employee_roles", False) and turn.get("_employeeMatch"):
                def resolve_employee():
                    nonlocal error_guard
                    with self.lock:
                        require(self.running.get(cid) is cancel, "任务状态已变化，请刷新后重试")
                        profiles = employees.role_plan(self, tid, turn)
                        if profiles:
                            error_guard = RoleGuard(profiles)
                        return profiles
                options["employee_plan"] = resolve_employee
            if getattr(self.engine, "supports_collaboration", False):
                options.update(collaboration=turn.get("collaboration", "default"), ask=ask)
            if turn.get("fast") is True:
                if not getattr(self.engine, "supports_fast", False):
                    raise RuntimeError("当前服务不支持加速，请关闭加速后重试")
                options["fast"] = True
            if not cancel.is_set():
                snapshot = self.snapshots
                if snapshot:
                    snapshot.begin(cid, tid, cwd)
                bridge = getattr(self, "resource_bridge", None)
                writable = turn.get("collaboration", "default") == "default"
                with (self.tasks.pin(cancel) if self.tasks else nullcontext()), \
                        (bridge.turn(cid, cancel, cwd, writable=writable) if bridge else nullcontext()):
                    if not getattr(self.engine, "supports_submission_event", False):
                        cancel.on_submitting()  # Uninstrumented engines may submit immediately.
                    if writable and not cancel.is_set():
                        with suppress(Exception):
                            evidence = deliveries.begin(self, cid, tid, cwd)
                            if evidence:
                                reports.bind(self, cid, tid, turn, evidence, flush)
                    if not cancel.is_set():
                        self.engine.run(cwd=cwd, thread_id=remote, text=packet["text"], model=turn["model"] or None,
                                        effort=turn["effort"] or None, images=packet["images"], emit=emit,
                                        cancel=cancel, **options)
                        with self.lock:
                            reports.finish()
                        if evidence:
                            evidence.finish()
            if not turn["answer"] and not turn["tools"] and not turn.get("proposed") and not cancel.is_set():
                raise RuntimeError("没有收到模型回复，请重试")
            outcome, error = "done", ""
            if not cancel.is_set():
                # An unavailable attachment pauses the queue, without losing
                # the answer or opening a transaction across disk I/O.
                with suppress(ValueError, OSError):
                    cancel.checked_next = self._checked_pending(cid)
        except Exception as e:
            if isinstance(e, RuntimeError):
                with suppress(UnicodeEncodeError):
                    detail = str(e)
                    if (not error_guard.blocked(detail) and
                            not any(line.strip() in detail for line in instructions.splitlines()
                                    if len(line.strip()) >= 6)):
                        detail = detail[:500]
                        detail.encode("utf-8")
                        error = detail
        finally:
            # Seal every worker window, including failed or stopped parents.
            # File evidence is optional and must never override the answer.
            with self.lock:
                reports.finish()
            if evidence and not evidence.ended:
                with suppress(Exception):
                    evidence.finish()
            state = "stopped" if cancel.is_set() and not cancel.terminal else outcome
            if snapshot:
                # Snapshotting cannot change a confirmed model outcome. Do not
                # hold the Store lock while checking the project's filesystem.
                with suppress(Exception):
                    snapshot.finish(tid, dict(turn, state=state, error=error))
            items = []
            with suppress(Exception):
                items = deliveries.record(self, cid, tid, dict(turn, state=state), cwd,
                                          evidence=evidence, reports=reports)
            with self.changed:
                turn["state"], turn["error"] = outcome, error
                turn["duration"] = round(time.monotonic() - started, 2)
                if cancel.is_set() and not cancel.terminal:
                    turn["state"], turn["error"] = "stopped", ""
                if not cancel.submitted and turn["state"] in ("error", "stopped"):
                    turn["_localOnly"] = True
                _finish_tools(turn)
                wake.notify()  # A late stream flush must not overwrite the frozen result.
                try:
                    deliveries.seal(self, cid, tid, turn, items, evidence, reports)
                except Exception:
                    turn.pop("_deliveries", None)
                self._end_turn(cid, cancel, turn)
                # Retain ownership until commit. A watch or snapshot can complete
                # the same write during backoff, even after a long external lock.
                delay = .05
                while self.running.get(cid) is cancel:
                    if self.changed.wait_for(lambda: self.running.get(cid) is not cancel, timeout=delay):
                        break
                    self._persist_turn(cid, cancel)
                    delay = min(delay * 4, .75)
