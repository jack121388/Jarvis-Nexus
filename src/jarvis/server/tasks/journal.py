"""Small, content-free task events and durable projections of Store transactions."""

import hashlib
import json
import re
import time

from ..codex import engine
from ..codex.agents import _device
from ..values import uid
from .timeline import _hidden, clean_summary, file_summary


STATES = ("queued", "running", "waiting_device", "waiting_user", "paused",
          "failed", "completed", "cancelled")
ACTIVE = STATES[:5]
ROLES = ("server", "mac", "windows")
PEERS = ("mac", "windows")
MOBILE = ("dingtalk", "weixin")
ID = re.compile(r"[0-9a-f]{32}")
BINDING = re.compile(r"[0-9a-f]{64}")
OUTCOME = {"done": "completed", "error": "failed", "stopped": "cancelled"}
CHILD = dict(OUTCOME, pending="queued", waiting="waiting_user", running="running", unknown="unknown")
_SENSITIVE = re.compile(
    r"(?i)[\ud800-\udfff]|(?<!\w)(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|AKIA)[\w-]{6,}|"
    r"(?:密码|密碼|密钥|密鑰|口令|令牌|验证码|驗證碼|私钥|私鑰|授权码|授權碼)"
    r"(?:\s*(?:为|是|[:：=]|\d{4,})|\s+[\w+/.-]{4,})|"
    r"\b(?:password|api[_-]?key|token|secret|otp)\s+[\w+/.-]{6,}|"
    r"(?:passwd|passcode|credential|session[_-]?id|private[_-]?key|(?:\b|_)(?:pwd|otp|totp|pin))"
    r"[\"']?\s*[:：=]|\b[a-z][a-z0-9+.-]{0,24}://[^\s/@:]+:[^\s/@]+@|[\u202a-\u202e\u2066-\u2069]"
)
_TERMINAL = STATES[5:]
_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_center(
 id TEXT PRIMARY KEY, chat TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
 kind TEXT NOT NULL, turn TEXT NOT NULL DEFAULT '', agent TEXT NOT NULL DEFAULT '',
 parent TEXT NOT NULL DEFAULT '', successor TEXT NOT NULL DEFAULT '',
 device TEXT NOT NULL, target TEXT NOT NULL, role TEXT NOT NULL DEFAULT '',
 sender_binding TEXT NOT NULL DEFAULT '', binding TEXT NOT NULL DEFAULT '',
 name TEXT NOT NULL, staff_name TEXT NOT NULL DEFAULT '', staff_role TEXT NOT NULL DEFAULT '',
 agent_result TEXT NOT NULL DEFAULT '', agent_state TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL, code TEXT NOT NULL, version TEXT NOT NULL,
 created REAL NOT NULL, started REAL, updated REAL NOT NULL, ended REAL, elapsed REAL,
 done INTEGER, total INTEGER, submitted INTEGER NOT NULL DEFAULT 0,
 control TEXT NOT NULL DEFAULT '', confirmed TEXT NOT NULL DEFAULT '',
 question TEXT NOT NULL DEFAULT '', queue_version TEXT NOT NULL DEFAULT '',
 prompt_hash TEXT NOT NULL DEFAULT '', attempt INTEGER NOT NULL DEFAULT 0, wake INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS task_chat ON task_center(chat, updated);
CREATE INDEX IF NOT EXISTS task_recent ON task_center(updated DESC,id DESC);
CREATE INDEX IF NOT EXISTS task_state ON task_center(status,updated);
CREATE INDEX IF NOT EXISTS task_owner ON task_center(turn,kind,agent);
CREATE INDEX IF NOT EXISTS task_agent ON task_center(chat,agent);
CREATE TABLE IF NOT EXISTS task_events(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,
 task TEXT NOT NULL, chat TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
 turn TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, role TEXT NOT NULL,
 agent TEXT NOT NULL, code TEXT NOT NULL, files TEXT NOT NULL DEFAULT '',
 tool_id TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS task_log ON task_events(task,seq);
CREATE INDEX IF NOT EXISTS task_tool ON task_events(turn,agent,tool_id) WHERE tool_id!='';
CREATE INDEX IF NOT EXISTS task_history ON task_events(chat,seq);
CREATE TABLE IF NOT EXISTS task_controls(
 device TEXT NOT NULL, request_id TEXT NOT NULL, digest BLOB NOT NULL,
 result TEXT NOT NULL REFERENCES task_center(id) ON DELETE CASCADE,
 PRIMARY KEY(device,request_id));
CREATE INDEX IF NOT EXISTS task_control_result ON task_controls(result);
"""


def public(value, size=100):
    """Only preview ordinary, single-purpose public fields, never serialized events."""
    if not isinstance(value, str) or not value:
        return ""
    if _SENSITIVE.search(value):
        return engine._HIDDEN
    return engine._tool_text(value, size).replace("\0", "")


def title(body):
    text = public(body.get("text"), 96)
    return " ".join(text.split()) or ("附件任务" if body.get("files") else "未命名任务")


def body_of(row):
    try:
        value = json.loads(row["content"])
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError, TypeError):
        pass
    return {}


def progress(body):
    plan = body.get("plan")
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if (isinstance(steps, list) and steps and len(steps) <= 100
            and all(isinstance(step, dict) and step.get("status") in
                    ("pending", "inProgress", "completed") for step in steps)):
        return sum(step["status"] == "completed" for step in steps), len(steps)
    return None, None


def seconds(value):
    if type(value) in (int, float) and 0 <= value < 253402300800:
        return value


def worker_id(tid, agent):
    # A child can be reused by later turns in the same conversation.
    return hashlib.sha256(("task-v1/" + tid + "/" + agent).encode()).hexdigest()[:32]


def tool_code(tool):
    kind = tool.get("kind")
    if kind == "agent" and isinstance(tool.get("operation"), str) and tool["operation"] in engine._AGENT_ACTIONS:
        return tool["operation"]
    if kind == "image" and isinstance(tool.get("label"), str):
        return {"查看图片": "imageView", "生成图片": "imageGeneration"}.get(tool.get("label"), kind)
    if kind == "command" and not tool.get("commandHidden") and isinstance(tool.get("action"), str):
        return {"读取文件": "read", "列出目录": "list", "搜索内容": "search"}.get(tool.get("action"), kind)
    return kind if kind in engine._TOOL_KINDS.values() else "tool"


def tool_role(tool):
    if tool.get("device") in ROLES:
        return tool["device"]
    if not tool.get("commandHidden") and not tool.get("commandTruncated"):
        return _device(tool) or "server"
    return "server"


def _queue_stamp(row):
    if not isinstance(row["device"], str) or not isinstance(row["content"], str):
        return ""
    return hashlib.sha256((row["device"] + "\0" + row["content"]).encode()).hexdigest()


class Journal:
    """Hooks called inside the existing Store write transaction. Never commit here."""

    def __init__(self, store):
        self.store, self.db = store, store.db
        with store.lock:
            self.db.executescript(_SCHEMA)
            self._history()

    def _row(self, task):
        return self.db.execute("SELECT * FROM task_center WHERE id=?", (task,)).fetchone()

    def _insert(self, **values):
        values["version"] = uid()
        names = ",".join(values)
        marks = ",".join("?" for _ in values)
        self.db.execute(f"INSERT INTO task_center({names}) VALUES({marks})", tuple(values.values()))
        return self._row(values["id"])

    def _change(self, row, *, controls=False, **values):
        changes = {k: v for k, v in values.items() if row[k] != v}
        if not changes:
            return row
        if controls:
            changes["version"] = uid()
        fields = ",".join(k + "=?" for k in changes)
        self.db.execute(f"UPDATE task_center SET {fields} WHERE id=?", (*changes.values(), row["id"]))
        return self._row(row["id"])

    def _event(self, row, kind, code, *, status=None, role=None, tool_id="", files="", at=None):
        seq = self.db.execute("""
            INSERT INTO task_events(at,task,chat,turn,kind,status,role,agent,code,files,tool_id)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (at or time.time(), row["id"], row["chat"], row["turn"], kind, status or row["status"],
             row["role"] if role is None else role, row["agent"], code, files, tool_id)).lastrowid
        if seq > 20000 and seq % 256 == 0:
            self.db.execute("DELETE FROM task_events WHERE seq<=?", (seq - 20000,))

    def events(self, after=0, limit=200):
        with self.store.lock:
            rows = self.db.execute("""
                SELECT seq,at,task,chat,turn,kind,status,role,agent,code,files FROM task_events
                WHERE seq>? ORDER BY seq LIMIT ?""", (after, min(max(limit, 1), 1000)))
            events = [dict(row) for row in rows]
        # Apply current path policy to records created by older releases too.
        for event in events:
            if event["files"]:
                allowed = event["kind"] == "tool" and event["code"] == "files" and event["status"] == "completed"
                event["files"] = clean_summary(event["files"]) if allowed else ""
        return events

    def _transition(self, row, status, code, **fields):
        if (row["status"], row["code"]) == (status, code) and all(row[k] == v for k, v in fields.items()):
            return row
        now = time.time()
        fields.setdefault("updated", now)
        fields.setdefault("question", "")
        if status in _TERMINAL:
            fields.setdefault("ended", now)
        row = self._change(row, controls=True, status=status, code=code, **fields)
        self._event(row, "status", code, at=now)
        return row

    def _history(self):
        # Seed only executions. A forked prefix is a historical copy of an
        # existing task and must never acquire independent controls or alerts.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            branches = {r["chat"]: r["prefix_count"] for r in self.db.execute(
                "SELECT chat,prefix_count FROM branches")}
            copies = set()
            for cid, count in branches.items():
                copies.update(r[0] for r in self.db.execute(
                    "SELECT id FROM turns WHERE chat=? ORDER BY created,rowid LIMIT ?", (cid, count)))
            rows = self.db.execute("""
                SELECT t.* FROM turns t LEFT JOIN task_center c ON c.id=t.id
                WHERE c.id IS NULL""")
            for row in rows:
                tid = row["id"]
                if (not isinstance(tid, str) or not ID.fullmatch(tid) or tid in copies
                        or not isinstance(row["chat"], str) or not ID.fullmatch(row["chat"])):
                    continue
                body = body_of(row)
                state = body.get("state")
                status = OUTCOME.get(state, "failed") if isinstance(state, str) else "failed"
                code = status
                interrupted = state == "stopped" and body.get("_legacyInterrupted") is True
                if interrupted:
                    # No durable submission boundary before this version. Require
                    # explicit review and a verified outcome before any continuation.
                    status, code = "waiting_user", "review"
                    del body["_legacyInterrupted"]
                    self.db.execute("UPDATE turns SET content=? WHERE id=?", (json.dumps(body), tid))
                when, duration = seconds(row["created"]) or 0, seconds(body.get("duration"))
                ended = when + duration if duration is not None else None
                done, total = progress(body)
                role = "server"
                for tool in body.get("tools") if isinstance(body.get("tools"), list) else ():
                    if isinstance(tool, dict) and tool_role(tool) in PEERS:
                        role = tool_role(tool)
                target = body.get("target") if body.get("target") in ROLES else "auto"
                device = row["device"] if row["device"] in (*ROLES, *MOBILE, "dev") else ""
                self._insert(id=tid, chat=row["chat"], turn=tid, kind="turn", device=device,
                             name=title(body), target=target, role=role, status=status, code=code,
                             created=when, started=when, ended=ended, elapsed=duration, updated=ended or when,
                             submitted=int(interrupted or body.get("_localOnly") is not True), done=done, total=total,
                             confirmed="completed" if state == "done" else "")
            for row in self.db.execute("""
                    SELECT s.* FROM subagents s LEFT JOIN task_center t
                    ON t.turn=s.turn AND t.kind='agent' AND t.agent=s.id
                    WHERE t.id IS NULL OR t.agent_state IN ('pending','running','waiting')"""):
                self._agent(row, history=True)
            for row in self.db.execute("SELECT * FROM outbox"):
                if self._row(row["id"]) is None:
                    self.queued(row, history=True)

    def queued(self, row, *, history=False):
        body = body_of(row)
        stamp = _queue_stamp(row)
        attempting = (row["status"] == "steering" or isinstance(body.get("_queueContext"), dict)
                      and body["_queueContext"].get("attempted") is True)
        status = "paused" if row["paused"] and row["status"] != "steering" else "queued"
        code = "review" if attempting else "paused" if status == "paused" else "accepted"
        old = self._row(row["id"])
        if old and (old["queue_version"], old["status"], old["code"]) == (stamp, status, code):
            return
        target = body.get("target") if body.get("target") in ROLES else "auto"
        fields = dict(device=row["device"], target=target, name=title(body), queue_version=stamp,
                      submitted=int(attempting), updated=time.time() if old else row["created"])
        if not old or old["queue_version"] != stamp:
            fields.update(self._bindings(row["device"], target))
        if old:
            self._transition(old, status, code, **fields)
        else:
            task = self._insert(id=row["id"], chat=row["chat"], kind="queued", status=status,
                                code=code, created=row["created"], **fields)
            if not history:
                self._event(task, "status", code)
        if not history and not attempting and (not old or old["queue_version"] != stamp):
            dispatch = getattr(getattr(self.store, "workflows", None), "dispatch", None)
            if dispatch:
                dispatch.admit(row["id"], row["device"], body)

    def queue_changed(self, cid, tid=None):
        if tid is None:
            for row in self.db.execute("SELECT * FROM outbox WHERE chat=?", (cid,)):
                self.queued(row)
            return
        row = self.db.execute("SELECT * FROM outbox WHERE chat=? AND id=?", (cid, tid)).fetchone()
        if row:
            self.queued(row)

    def dequeue(self, tid, owner=""):
        row = self._row(tid)
        if row and row["kind"] == "queued":
            if owner:
                self._transition(row, "completed", "steered", turn=owner, parent=owner)
            else:
                self._transition(row, "cancelled", "cancelled")

    def activated(self, cid, tid, device, turn, now, prompt_hash):
        row = self._row(tid)
        target = turn["target"]
        fields = dict(kind="turn", turn=tid, device=device, target=target, name=title(turn),
                      started=now, updated=now, role="server", prompt_hash=prompt_hash, submitted=0,
                      queue_version="")
        if row:
            # Preserve the enrolment approved when the user queued the message.
            self._transition(row, "running", "started", **fields)
        else:
            task = self._insert(id=tid, chat=cid, status="running", code="started", created=now,
                                **self._bindings(device, target), **fields)
            self._event(task, "status", "started")

    def _agent(self, item, signal=None, *, history=False):
        parent = self._row(item["turn"])
        if not parent:
            return
        key = worker_id(item["turn"], item["id"])
        old = self._row(key)
        device = (signal or {}).get("device")
        role = device if device in ROLES else old["role"] if old else ""
        started = seconds(item["started"])
        state = CHILD.get(item["status"], "unknown")
        status = "failed" if state == "unknown" else state
        when = seconds(item["updated"]) or parent["updated"]
        ended = when if status in _TERMINAL else None
        name = public(item["alias"] or item["name"], 128) or "子 Agent " + item["id"][:6]
        fields = dict(name=" ".join(public(item["task"], 96).split()) or name,
                      staff_name=name, staff_role=public(item["role"], 128), agent_state=item["status"],
                      agent_result=public(item["result"], 4096), role=role, device=parent["device"],
                      started=started, updated=when, ended=ended,
                      elapsed=max(0., ended - started) if started and ended else None, status=status,
                      code="uncertain" if state == "unknown" else status)
        if old:
            row = self._change(old, controls=True, **fields)
        else:
            row = self._insert(id=key, chat=item["chat"], kind="agent", turn=item["turn"],
                               parent=item["turn"], agent=item["id"], target=parent["target"],
                               created=started or when, **fields)
        if not history and (not old or old["agent_state"] != item["status"] or old["role"] != role):
            self._event(row, "agent", "agent", status=state)

    @staticmethod
    def tool(active, item, agent=""):
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            return
        key = hashlib.sha256(item["id"].encode()).hexdigest()[:32]
        prior = active.task_seen.get((agent, key))
        # A subsequent replay of an earlier public event cannot undo a
        # withdrawal received for this tool ID during the same turn.
        hidden = _hidden(item) or (prior and prior[3])
        code = tool_code(item)
        if hidden:
            code = item.get("kind") if item.get("kind") in engine._TOOL_KINDS.values() else "tool"
        state = item.get("status")
        status = OUTCOME.get(state, "running" if state == "running" else "unknown")
        role = tool_role(item)
        files = file_summary(item) if code == "files" and not hidden else ""
        marker = (code, status, role, bool(hidden), files)
        if prior != marker:
            active.task_seen[agent, key] = marker
            active.task_tools.append((time.time(), agent, key, *marker))

    def _tools(self, row, active):
        for at, agent, key, code, status, role, hidden, files in active.task_tools:
            if hidden:
                self.db.execute("UPDATE task_events SET files='' WHERE turn=? AND agent=? "
                                "AND tool_id=? AND tool_id!=''", (row["turn"], agent, key))
            source = self._row(worker_id(row["turn"], agent)) if agent else row
            if source:
                self._event(source, "tool", code, role=role, status=status, at=at, tool_id=key, files=files)
                if agent and (not source["role"] or role in PEERS):
                    self._change(source, role=role)
                if role in PEERS and row["role"] != role:
                    row = self._change(row, role=role)
        return row

    def recovered_tools(self, row, tools, concealed):
        # A terminal snapshot may confirm a previously unknown tool result or
        # withdraw a file listing streamed before a disconnect.
        tid = row["id"]
        concealed = set(concealed)
        for key in concealed:
            digest = hashlib.sha256(key.encode()).hexdigest()[:32]
            self.db.execute("UPDATE task_events SET files='' WHERE turn=? AND agent='' "
                            "AND tool_id=? AND tool_id!=''", (tid, digest))
        for tool in tools:
            if not isinstance(tool, dict) or not isinstance(tool.get("id"), str):
                continue
            digest = hashlib.sha256(tool["id"].encode()).hexdigest()[:32]
            status = OUTCOME.get(tool.get("status"), "unknown")
            role = tool_role(tool)
            if role in PEERS:
                row = self._change(row, role=role)
            hidden = tool["id"] in concealed or _hidden(tool)
            files = "" if hidden else file_summary(tool)
            if hidden:
                self.db.execute("UPDATE task_events SET files='' WHERE turn=? AND agent='' "
                                "AND tool_id=? AND tool_id!=''", (tid, digest))
            previous = self.db.execute("SELECT status FROM task_events WHERE turn=? AND agent='' "
                                       "AND tool_id=? AND tool_id!='' ORDER BY seq DESC LIMIT 1",
                                       (tid, digest)).fetchone()
            if not previous or previous[0] != status:
                self._event(row, "tool", tool_code(tool), role=role, status=status,
                            tool_id=digest, files=files)
        return row

    def _end_tools(self, row, stopped=False):
        # The parent can finish before a command or child supplies its exit
        # status. Record that loss of observation without fabricating success.
        latest = self.db.execute("""
            SELECT agent,tool_id,status,role,code FROM task_events WHERE seq IN (
                SELECT max(seq) FROM task_events WHERE turn=? AND tool_id!=''
                GROUP BY agent,tool_id) AND status='running'""", (row["turn"],)).fetchall()
        for tool in latest:
            agent = tool["agent"]
            owner = self._row(worker_id(row["turn"], agent)) if agent else row
            if owner:
                self._event(owner, "tool", tool["code"], role=tool["role"], tool_id=tool["tool_id"],
                            status="cancelled" if stopped else "unknown")

    def persist(self, cid, active, turn, agents_changed):
        row = self._row(active.id)
        if not row:
            return
        if agents_changed:
            if active.final is not None:
                items = self.db.execute("SELECT * FROM subagents WHERE chat=? AND turn=?", (cid, active.id))
            else:
                items = [self.db.execute("SELECT * FROM subagents WHERE chat=? AND id=? AND turn=?",
                                         (cid, key, active.id)).fetchone() for key in active.subagents]
            for item in items:
                if item:
                    signal = active.subagents.get(item["id"], {}).get("_signal")
                    self._agent(item, signal)
                    if signal and signal.get("device") in PEERS:
                        row = self._change(row, role=signal["device"])
        row = self._tools(row, active)
        for agent in active.hidden_workers:
            self.db.execute("UPDATE task_events SET files='' WHERE turn=? AND agent=? AND files!=''",
                            (row["turn"], agent))
            self.db.execute("UPDATE task_center SET name=?,agent_result='' WHERE turn=? AND agent=?",
                            (engine._HIDDEN, row["turn"], agent))
        if active.remote_turn is not None:
            if not row["submitted"]:
                row = self._change(row, submitted=1)
            self._event(row, "checkpoint", "confirmed")
        if turn is not None:
            done, total = progress(turn)
            if (done, total) != (row["done"], row["total"]):
                row = self._change(row, done=done, total=total)
                self._event(row, "plan", "plan")
        if active.final is not None:
            self._end_tools(row, active.final["state"] == "stopped")
            self._final(row, active)
        elif turn is not None or active.task_tools or agents_changed:
            now = time.time()
            if now - row["updated"] >= 1:
                self._change(row, updated=now)
