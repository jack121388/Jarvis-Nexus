"""A short-lived, owner-bound review of a failed, never-submitted main turn."""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from typing import NamedTuple

from . import _mobile_relay as relay
from .phone_questions import PhoneError, check
from ...resources.protocol import ResourceError


# Released servers refuse extra arguments on /状态. Their relay filter
# also rejects a misplaced JXR1- code, while RT- cannot match a relay proof.
ACTIONS = {"失败任务": "failed_task", "重试任务": "retry_task"}
EXPIRED = "重试确认已失效。请发送 /状态 失败任务 核对当前任务，再发送 /状态 重试任务。"
_DESKTOP = "手机未重试。请在桌面端任务中心搜索上方编号（不含 #），核对执行记录。"
_CODE = re.compile(r"JXR1-RT-[a-f0-9]{12}", re.I | re.ASCII)
_TTL = 300
_PEERS = ("windows", "mac")
_DEVICES = {"windows": "Windows", "mac": "Mac", "server": "服务器", "auto": "自动选择"}


class _Scope(NamedTuple):
    owner: tuple
    revision: tuple
    attachments: int
    grants: tuple


class _Approval(NamedTuple):
    proof: str
    version: str
    expires: float
    scope: _Scope


def contains_code(text):
    # A pasted approval, even inside a prompt, must never become model input.
    return "jxr1-rt-" in text.casefold()


def confirmation(verb, args):
    if verb == "failed_task":
        check(not args, "发送 /状态 失败任务 查看当前对话的最新主任务。")
        return ""
    if not args:
        return ""
    parts = args.split()
    check(len(parts) == 2 and _CODE.fullmatch(parts[0]) and parts[1] == "确认", EXPIRED)
    # Store only the digest in the channel queue. A restart loses any unused
    # challenge but can still match a transaction that already committed.
    return _digest(parts[0].lower())


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def clear(store, channel):
    getattr(store, "_phone_retry_reviews", {}).pop(channel, None)


class Review:
    """Called under Store.lock. Use local evidence only, with no remote probes."""

    def __init__(self, handoff, peer, plan):
        self.handoff, self.store = handoff, handoff.store
        self.channel, self.peer = handoff.channel, peer
        self.cid, self.tid = plan["chat"], plan["turn"]
        self.route, self.proof = plan["route"], plan["confirmation"]
        self.view = plan["action"] == "failed_task"

    def owned(self, tid):
        h, session = self.handoff, self.handoff.session
        h.authorize(self.peer)
        check(h.generation and not relay.is_route(self.route) and self.store._head_id(self.cid) == tid
              and session._current(self.peer) == (self.cid, tid), EXPIRED)
        if self.route:
            ticket = self.route.partition(":")[0]
            check(h.route(self.peer) == ticket + ":" + tid
                  and h._rows(self.peer, "c.id=? AND t.id=?", (self.cid, tid), 1), EXPIRED)
        else:
            check(not h.route(self.peer), EXPIRED)
        if not self.route or tid != self.tid:
            check(session.deferred_authorized(self.cid, tid), EXPIRED)

    def _grants(self, row):
        tasks = self.store.tasks
        sender, target = row["device"], row["target"]
        check(sender in (*_PEERS, self.channel) and target in _DEVICES and row["sender_binding"]
              and tasks._binding(sender) == row["sender_binding"], EXPIRED)
        host = getattr(self.store, "resources", None)
        dispatch = getattr(getattr(self.store, "workflows", None), "dispatch", None)
        pins = dispatch.pins(self.tid) if dispatch else {}
        check(isinstance(pins, dict), EXPIRED)
        # Automatic placement may choose another originally enrolled peer.
        # The scheduler retains those pins. A preview cannot expand that set.
        stamps = []
        for role in dict.fromkeys((sender, target, *pins)):
            if role == "server" and role in pins:
                check(host and host.binding(role) == pins[role], EXPIRED)
            if role not in _PEERS:
                continue
            pin = tasks._binding(role)
            status = getattr(getattr(host, "transport", None), "task_status", None)
            check(pin and (role != target or row["binding"] == pin) and callable(status)
                  and (role not in pins or pins[role] == pin), EXPIRED)
            state, stamp = status(role, pin)
            check(stamp is not None and (state == "server" or role != target and state == "offline"), EXPIRED)
            stamps.append((role, pin, stamp))
        return host, getattr(host, "epoch", None), pins, tuple(stamps)

    def _scope(self):
        db, tasks = self.store.db, self.store.tasks
        row = tasks._row(self.tid)
        check(row and row["chat"] == self.cid and row["turn"] == self.tid and row["kind"] == "turn"
              and row["status"] == row["code"] == "failed" and not row["submitted"]
              and not any(row[k] for k in ("confirmed", "control", "successor", "question", "wake"))
              and self.cid not in self.store.running and not tasks.closed.is_set()
              and self.cid not in self.store.forking.values(), EXPIRED)
        if row["device"] == self.channel:
            check(self.handoff.session.deferred_authorized(self.cid, self.tid), EXPIRED)
        else:
            check(self.route and row["device"] in _PEERS, EXPIRED)
        record = db.execute("""
            SELECT t.content,c.project,c.remote,c.target,c.model,c.effort FROM turns t
            JOIN chats c ON c.id=t.chat AND c.archived=0 AND c.status='error'
            WHERE t.id=? AND t.chat=? AND t.device=?
              AND NOT EXISTS (SELECT 1 FROM outbox WHERE chat=t.chat)
              AND NOT EXISTS (SELECT 1 FROM chat_compactions WHERE chat=t.chat AND state='running')
              AND NOT EXISTS (SELECT 1 FROM subagents WHERE chat=t.chat AND turn=t.id)
              AND NOT EXISTS (SELECT 1 FROM task_center WHERE turn=t.id AND kind='agent')
              AND NOT EXISTS (SELECT 1 FROM task_events WHERE turn=t.id AND kind IN ('agent','tool','plan'))
        """, (self.tid, self.cid, row["device"])).fetchone()
        check(record, EXPIRED)
        from ..conversations import employees, personalization
        from ..tasks.journal import body_of
        turn = body_of(record)
        # Task Center also enforces _local at admission. Never infer safety
        # from a missing reply, a canceled run or an error string.
        check(turn.get("state") == "error" and turn.get("_localOnly") is True
              and tasks._local(self.tid, turn) and tasks._availability(row) == "ready"
              and all(isinstance(item, dict) and isinstance(item.get("sha256"), str)
                      and re.fullmatch("[0-9a-f]{64}", item["sha256"]) for item in turn["files"]), EXPIRED)
        # A migrated row without a verifiable original prompt, or a changed
        # roster / personalization, needs desktop review. Rebuild without I/O.
        marker = turn.get("_employeeMatch")
        check(isinstance(marker, str) and marker.startswith("v2:")
              and turn.get("target") == row["target"]
              and not contains_code(turn["text"]), EXPIRED)
        instructions = employees.prompt(self.store, self.tid, turn, personalization.prompt(db))
        check(row["prompt_hash"] == self.store._prompt_hash(self.tid, turn, instructions), EXPIRED)
        owner = (self.channel, self.peer, self.handoff.generation, self.cid, self.tid, self.route)
        # Archive followed by unarchive must not restore an outstanding review.
        revision = (row["version"], row["name"], row["prompt_hash"], _digest(record["content"]), tuple(record)[1:],
                    self.store._generations.get(("archived", self.cid)))
        return _Scope(owner, revision, len(turn["files"]), self._grants(row))

    def prepare(self, task, name):
        """Return a read-only reply, or None for an independently verified confirmation."""
        if self.proof:
            check(not self.view and task["status"] == "failed" and "retry" in task["actions"]
                  and not task["review"], EXPIRED)
            self.check(version=task["version"])
            return None
        if task["status"] != "failed":
            if task["review"]:
                return f"任务 #{self.tid} 的执行结果需要核对。\n" + _DESKTOP
            return "当前对话的最新主任务没有失败。发送 /状态 查看进度。"
        device = _DEVICES.get(task.get("target"), "请在桌面端核对")
        if relay.contains_code(name):
            name = "请在桌面端核对任务内容"
        heading = f"失败任务 #{self.tid}\n「{name}」\n目标设备 · {device}\n"
        try:
            check("retry" in task["actions"] and not task["review"], EXPIRED)
            scope = self._scope()
        except (AttributeError, KeyError, OSError, ResourceError, TypeError, ValueError):
            return heading + _DESKTOP
        if self.view:
            return heading + "指令尚未提交。发送 /状态 重试任务 核对重试内容。"
        code = "JXR1-RT-" + secrets.token_hex(6)
        if not hasattr(self.store, "_phone_retry_reviews"):
            self.store._phone_retry_reviews = {}
        self.store._phone_retry_reviews[self.channel] = _Approval(
            _digest(code.lower()), task["version"], time.monotonic() + _TTL, scope)
        files = f"及 {scope.attachments} 个原附件" if scope.attachments else ""
        return (heading + f"指令尚未提交。将沿用原设置，新建一轮并提交原指令{files}。\n"
                f"如同意，请在 5 分钟内发送 /状态 重试任务 {code} 确认")

    def check(self, *, version=None, accepting=False):
        review = getattr(self.store, "_phone_retry_reviews", {}).get(self.channel)
        check(review and self.proof and not self.store.tasks.closed.is_set()
              and secrets.compare_digest(review.proof, self.proof)
              and (version is None or version == review.version)
              and time.monotonic() < review.expires, EXPIRED)
        try:
            if accepting:
                # _activate has moved the head in this transaction. The phone
                # receipt still points at the old one until Session.record.
                check(self._grants(self.store.tasks._row(self.tid)) == review.scope.grants, EXPIRED)
            else:
                self.owned(self.tid)
                check(self._scope() == review.scope, EXPIRED)
        except (AttributeError, KeyError, OSError, ResourceError, TypeError, ValueError):
            clear(self.store, self.channel)
            raise PhoneError(EXPIRED) from None
