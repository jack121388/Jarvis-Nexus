"""Execution boundaries, interruption handling and read-only outcome checks."""

from contextlib import contextmanager, nullcontext, suppress
import hashlib
import json
import queue
import sqlite3
import threading
import time

from ..conversations import agents, employees, personalization
from ..values import require, uid
from .journal import BINDING, MOBILE, PEERS, Journal, body_of


_CHANGED = "任务状态已变化，请刷新后重试"
_UNCERTAIN = "尚未核实上一轮结果，已保留检查点。请稍后再核对。"
_NEW_HEAD = "对话已有后续内容，请打开对话核对后继续"
_UNBOUND = "设备已解绑或授权已变化，请核对设备后重新发送"
_RESUME = (
    "继续上一轮尚未完成的任务。先核实当前文件、外部操作和已有结果，保留已完成的工作。"
    "不要重复已执行的操作。如果某项更改、发送或其他有副作用的操作无法确认结果，"
    "请先向我说明并等待确认，不要重做。"
)


class _WakeHost:
    """Scope both relay checks and any authorized send to this exact live task."""

    def __init__(self, host, allowed):
        self._host, self._allowed = host, allowed
        self.role, self.transport = host.role, host.transport
        self.binding = host.binding

    @property
    def epoch(self):
        return self._host.epoch

    @property
    def enabled(self):
        return self._host.enabled and self._allowed()

    def call(self, role, action, params, data=b""):
        if not self._allowed():
            from ...resources.protocol import ResourceError
            raise ResourceError("denied")
        return self._host.call(role, action, params, data)


class Recovery(Journal):
    def __init__(self, store):
        super().__init__(store)
        self.closed = threading.Event()
        self._worker = threading.Thread(target=self._monitor, name="task-checkpoints", daemon=True)
        self._checks = queue.Queue(maxsize=16)
        self._wake_slots = threading.BoundedSemaphore(4)
        self._checking = set()
        self._next_check = {}
        self._inspector = threading.Thread(target=self._inspect_pending, name="task-review", daemon=True)
        with self.store.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._interrupted()

    @contextmanager
    def _write(self, *, reject=True):
        # Always enter from outside an existing transaction. A nested sqlite
        # connection context could otherwise commit somebody else's receipt.
        require(not self.db.in_transaction, "任务记录正在更新，请稍后重试")
        with self.store._interactive_write(reject=reject), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def start(self):
        if not self.closed.is_set() and self._worker.ident is None:
            self._inspector.start()
            self._worker.start()

    def close(self):
        if self.closed.is_set():
            return
        store = self.store
        with store.changed:
            self.closed.set()
            for active in tuple(store.running.values()):
                if active.is_set() or active.terminal or active.final is not None:
                    continue
                # A restart intent is distinct from a user cancellation.
                with suppress(ValueError, sqlite3.Error):
                    self.stopping(active, "restart")
                active.set()
            store.changed.notify_all()
            store.changed.wait_for(lambda: not store.running, timeout=6)
        for worker in (self._worker, self._inspector):
            if worker.ident is not None:
                worker.join(timeout=2)

    def _binding(self, role):
        if role in MOBILE:
            peer = self.store.channel_peers.get(role)
            generation = getattr(self.store, "channel_generations", {}).get(role, "")
            return hashlib.sha256(json.dumps([peer, generation]).encode()).hexdigest() if peer else ""
        host = getattr(self.store, "resources", None)
        if role in PEERS and host is not None:
            try:
                binding = host.binding(role)
                if isinstance(binding, str) and BINDING.fullmatch(binding):
                    return binding
            except (OSError, ValueError, PermissionError):
                pass
        return ""

    def _bindings(self, sender, target):
        return dict(sender_binding=self._binding(sender), binding=self._binding(target))

    def _availability(self, row):
        target, sender = row["target"], row["device"]
        if row["sender_binding"] and self._binding(sender) != row["sender_binding"]:
            return "changed"
        if sender in PEERS and getattr(self.store, "resources", None) and not row["sender_binding"]:
            return "changed"
        if sender in MOBILE and not row["submitted"]:
            from ..channels.session import turn_authorized
            if not row["sender_binding"] or not turn_authorized(self.store, sender, row["chat"], row["id"]):
                return "changed"
        if target not in PEERS:
            return "ready"
        host = getattr(self.store, "resources", None)
        if not row["binding"] or not host or host.binding(target) != row["binding"]:
            return "changed"
        if host.available(target):
            return "ready"
        return "offline" if host.status(target) == "offline" else "changed"

    def pin(self, active):
        if not getattr(active, "pins", None):
            return nullcontext()
        from ...resources.protocol import pinned
        return pinned(active.pins)

    def _wake(self, row, active):
        # An offline relay check can take longer than a user cancellation.
        # Do not keep the turn, Store lock or snapshot worker waiting for it.
        host = self.store.resources
        if (not all(hasattr(host, name) for name in ("role", "enabled", "epoch", "transport", "call"))
                or not self._wake_slots.acquire(blocking=False)):
            return

        def invoke():
            try:
                from ...resources.power import wake_required
                from ...resources.protocol import ResourceError, pinned

                def allowed():
                    with self.store.lock:
                        return (not self.closed.is_set() and not active.is_set()
                                and self.store.running.get(row["chat"]) is active
                                and self.store.resources is host
                                and self._availability(row) == "offline")

                try:
                    with pinned({row["target"]: row["binding"]}):
                        if allowed():
                            wake_required(_WakeHost(host, allowed), row["target"], row["binding"])
                except (OSError, ResourceError):
                    pass
            finally:
                self._wake_slots.release()

        try:
            threading.Thread(target=invoke, name="task-wake", daemon=True).start()
        except (RuntimeError, OSError):
            self._wake_slots.release()

    def prepare(self, cid, active):
        """Wait before opening Codex. Return true after an offline wait."""
        store = self.store
        while not active.is_set() and not self.closed.is_set():
            wake = False
            with store.changed:
                row = self._row(active.id)
                require(row and store.running.get(cid) is active and not row["submitted"], _CHANGED)
                state = self._availability(row)
                if state == "changed":
                    self.stopping(active, "changed")
                    active.set()
                    return
                if state == "ready":
                    active.pins = {row["target"]: row["binding"]} if row["binding"] else {}
                    if row["status"] == "waiting_device":
                        with self._write():
                            self._transition(row, "running", "online", role="server", started=time.time())
                        store.tick()
                        return True
                    return False
                if row["status"] != "waiting_device" or not row["wake"]:
                    dispatch = getattr(getattr(store, "workflows", None), "dispatch", None)
                    if dispatch:
                        dispatch.registry.offline(row["target"])
                    wake = not row["wake"]
                    with self._write():
                        self._transition(row, "waiting_device", "offline", role=row["target"],
                                         started=None, wake=1)
                    store.tick()
            if wake and not active.is_set() and not self.closed.is_set():
                self._wake(row, active)
            active.wait(.9)
        if self.closed.is_set():
            active.set()

    def submitting(self, cid, active):
        """Commit the irreversible boundary *before* writing turn/start."""
        from ..conversations.store import _write_blocked
        deadline = time.monotonic() + 8
        with self.store.changed:
            while True:
                row = self._row(active.id)
                require(not self.closed.is_set() and self.store.running.get(cid) is active
                        and not active.is_set() and row and not row["control"] and not row["submitted"],
                        _CHANGED)
                state = self._availability(row)
                if state != "ready":
                    self.stopping(active, "lost" if state == "offline" else "changed")
                    active.set()
                    raise ValueError(_UNBOUND)
                try:
                    with self._write(reject=False):
                        if active.remote is not None:
                            self.db.execute("UPDATE chats SET remote=? WHERE id=?", (active.remote, cid))
                        row = self._change(row, submitted=1, updated=time.time())
                        self._event(row, "checkpoint", "submitted")
                    return
                except sqlite3.OperationalError as error:
                    if not _write_blocked(error, locks_only=True) or time.monotonic() >= deadline:
                        raise
                    self.store.changed.wait(timeout=.1)

    def question(self, active):
        if active.is_set() or active.terminal or active.final is not None:
            return
        # A lock conflict must not discard a live question. The monitor
        # reconciles it again even if Codex is waiting indefinitely.
        with suppress(ValueError, sqlite3.OperationalError):
            row = self._row(active.id)
            question = active.pending_question()
            key = question["id"] if question else ""
            if (not row or row["question"] == key or row["control"]
                    or row["status"] not in ("running", "waiting_user")):
                return
            with self._write():
                if key:
                    self._transition(row, "waiting_user", "question", question=key)
                else:
                    self._transition(row, "running", "answered")

    def _intent(self, row, control):
        if not row or row["control"]:
            return
        row = self._change(row, controls=True, control=control, updated=time.time())
        code = {"pause": "pausing", "cancel": "cancelling"}.get(control, "restarted")
        self._event(row, "checkpoint", code)

    def stopping(self, active, control="cancel"):
        with self._write():
            self._intent(self._row(active.id), control)

    def _final(self, row, active):
        turn, control = active.final, row["control"]
        if self.closed.is_set() and not control and active.is_set():
            control = "restart"
        fields = dict(ended=active.ended, elapsed=turn.get("duration") if row["started"] else None,
                      control="", confirmed=active.confirmed, question="")
        if turn["state"] == "done":
            status, code = "completed", "completed"
            fields["confirmed"] = "completed"
        elif control == "cancel":
            status, code = "cancelled", "cancelled"
        elif control == "pause":
            status, code = "paused", "paused"
        elif control == "changed":
            status, code = "waiting_user", "unbound"
        elif control == "lost":
            status, code = "waiting_device", "offline"
            fields["role"] = row["target"]
        elif control == "restart" and not row["submitted"]:
            status, code = "queued", "interrupted"
            fields.update(started=None, ended=None, elapsed=None)
        elif control == "restart" or row["submitted"] and not active.confirmed and turn["state"] == "error":
            status, code = "waiting_user", "uncertain"
        elif turn["state"] == "stopped":
            status, code = "cancelled", "cancelled"
        else:
            status, code = "failed", "failed"
        active.restarting = status == "queued" and control == "restart"
        self._transition(row, status, code, **fields)

    def _local(self, tid, body):
        # A pre-submit flag cannot overrule contradictory evidence. Keep
        # malformed or restored legacy fragments out of automatic replay.
        return (body.get("state") in ("stopped", "error")
                and isinstance(body.get("text"), str) and isinstance(body.get("files"), list)
                and all(not body.get(k) for k in ("tools", "answer", "steers", "replies",
                                                   "proposed", "diff", "progress", "plan", "usage"))
                and not self.db.execute("SELECT 1 FROM remote_turns WHERE turn=?", (tid,)).fetchone())

    def _interrupted(self):
        # Store has closed legacy running rows and held its queue. Only work
        # with an explicit journal boundary is eligible for unattended recovery.
        for row in self.db.execute("""
                SELECT * FROM task_center WHERE kind='turn' AND
                (status IN ('running','queued','waiting_device') OR code='question' OR control!='')
                """).fetchall():
            if row["chat"] in self.store.running:
                continue
            control = row["control"]
            self._end_tools(row)
            if not row["submitted"]:
                saved = self.db.execute("SELECT content FROM turns WHERE id=?", (row["id"],)).fetchone()
                body = body_of(saved) if saved else {}
                if not self._local(row["id"], body):
                    row = self._change(row, submitted=1)
                elif not body.get("_localOnly"):
                    body["_localOnly"] = True
                    self.db.execute("UPDATE turns SET content=? WHERE id=?", (json.dumps(body), row["id"]))
            if control == "cancel":
                status, code = "cancelled", "cancelled"
            elif control == "pause":
                status, code = "paused", "paused"
            elif control == "changed":
                status, code = "waiting_user", "unbound"
            elif self.store._head_id(row["chat"]) != row["id"]:
                status, code = "failed", "review"
            elif not row["submitted"]:
                status, code = "queued", "interrupted"
            elif row["status"] == "waiting_device" or control == "lost":
                status, code = "waiting_device", "offline"
            else:
                status, code = "waiting_user", "uncertain"
            self._transition(row, status, code, control="", question="")
        for row in self.db.execute("SELECT * FROM outbox").fetchall():
            task = self._row(row["id"])
            original = self.db.execute(
                "SELECT 1 FROM task_center WHERE chat=? AND kind='turn' AND status='queued' "
                "AND code='interrupted'", (row["chat"],)).fetchone()
            if original and task and task["status"] == "queued" and not task["submitted"]:
                # Only an unattempted queue item behind an unsubmitted head.
                self.db.execute("UPDATE outbox SET paused=0 WHERE id=?", (row["id"],))
            else:
                self.queued(row)

    def _restart(self, row):
        """A pre-submit restart reclaims the original local ID, never a second send."""
        store, cid, tid = self.store, row["chat"], row["id"]
        if cid in store.running or self.closed.is_set():
            return
        if row["device"] in MOBILE and not store.channel_peers.get(row["device"]):
            return
        try:
            chat = store._chat(cid)
            require(not chat["archived"] and store._head_id(cid) == tid and not row["submitted"], _CHANGED)
            store._check_compacting(cid)
            cwd = store.project_path(chat["project"])
            turn = body_of(self.db.execute("SELECT content FROM turns WHERE id=?", (tid,)).fetchone())
            require(turn.get("state") == "stopped" and self._local(tid, turn), _UNCERTAIN)
            instructions = employees.prompt(store, tid, turn, personalization.prompt(self.db))
            require(row["prompt_hash"] and row["prompt_hash"] == store._prompt_hash(tid, turn, instructions),
                    _CHANGED)
            require(self._availability(row) != "changed", _UNBOUND)
        except (ValueError, OSError, TypeError, KeyError, AttributeError) as exc:
            with self._write():
                code = "unbound" if str(exc) == _UNBOUND else "review"
                self._transition(row, "waiting_user", code)
                store._pause(cid)
            store.tick()
            return
        turn.update(state="running", error="")
        turn.pop("_localOnly", None)
        turn.pop("duration", None)
        now = time.time()
        with self._write():
            self.db.execute("UPDATE turns SET content=? WHERE id=?", (json.dumps(turn), tid))
            self.db.execute("UPDATE chats SET status='running',updated=max(updated,?) WHERE id=?", (now, cid))
            self.db.execute("DELETE FROM chat_activity WHERE chat=? AND turn=?", (cid, tid))
            revived = self._transition(row, "running", "resumed", started=now, ended=None,
                                       elapsed=None, control="", role="server")
            self._event(revived, "checkpoint", "restarted")
        store._launch(cid, (tid, turn, cwd, chat["remote"], instructions, agents.limit(self.db)["value"]))

    def _watch_one(self, row):
        # The current row may already have finished since the monitor's scan.
        if (row["status"] not in ("running", "queued", "waiting_device")
                and not (row["status"] == "waiting_user" and row["code"] in ("question", "uncertain"))):
            return
        store, tid, cid = self.store, row["id"], row["chat"]
        active = store.running.get(cid)
        if active:
            if active.id != tid or active.is_set() or active.final is not None or active.terminal:
                return
            if row["question"] or active.pending_question():
                self.question(active)
            # Closing a client does not stop a server job. Only a required
            # execution destination or a revoked enrolment can interrupt it.
            if row["submitted"] and (row["target"] in PEERS or row["sender_binding"]):
                status = self._availability(row)
                if status != "ready":
                    self.stopping(active, "lost" if status == "offline" else "changed")
                    active.set()
                    store.tick()
            return
        if store._head_id(cid) != tid:
            with self._write():
                self._transition(row, "paused", "review")
            store.tick()
            return
        if row["status"] == "queued":
            self._restart(row)
        elif row["status"] == "waiting_device":
            if row["device"] in MOBILE and not store.channel_peers.get(row["device"]):
                return
            state = self._availability(row)
            if state == "offline":
                return
            with self._write():
                if state == "changed":
                    self._transition(row, "waiting_user", "unbound")
                elif not row["submitted"]:
                    self._transition(row, "queued", "interrupted")
                else:
                    self._transition(row, "waiting_user", "uncertain")
            store.tick()
        elif (row["code"] == "uncertain" and tid not in self._checking
              and time.monotonic() >= self._next_check.get(tid, 0)
              and callable(getattr(store.engine, "inspect_turn", None))):
            if not self._checks.full():
                self._checking.add(tid)
                self._checks.put_nowait((tid, row["version"]))

    def _monitor(self):
        while not self.closed.is_set():
            try:
                with self.store.lock:
                    rows = self.db.execute("""
                        SELECT id FROM task_center WHERE kind='turn' AND
                        (status IN ('running','waiting_device','queued') OR
                         (status='waiting_user' AND code IN ('question','uncertain')))""").fetchall()
                for item in rows:
                    if self.closed.is_set():
                        return
                    with self.store.lock:
                        row = self._row(item["id"])
                        if row and not row["control"]:
                            self._watch_one(row)
            except (sqlite3.Error, ValueError, OSError):
                pass  # Do not expose local paths, credentials or engine replies.
            self.closed.wait(1.)

    def _probe(self, row):
        """Capture a read-only CLI request while holding exactly one Store lock."""
        cid, tid = row["chat"], row["id"]
        chat = self.store._chat(cid)
        require(self.store._head_id(cid) == tid and cid not in self.store.running, _NEW_HEAD)
        self.store._check_compacting(cid)
        remote = self.db.execute("SELECT remote FROM remote_turns WHERE turn=?", (tid,)).fetchone()
        previous = self.db.execute("""
            SELECT r.remote FROM turns t LEFT JOIN remote_turns r ON r.turn=t.id
            WHERE chat=? AND t.id<>? AND CASE WHEN json_valid(t.content)
              THEN coalesce(json_extract(t.content,'$._localOnly'),0)=0 ELSE 1 END
            ORDER BY created DESC,t.rowid DESC LIMIT 1""", (cid, tid)).fetchone()
        return dict(cwd=self.store.project_path(chat["project"]), thread_id=chat["remote"],
                    turn_id=remote[0] if remote else "", previous=previous[0] if previous else "",
                    prompt_hash=row["prompt_hash"], cancel=self.closed)

    def _inspect(self, probe):
        inspect = getattr(self.store.engine, "inspect_turn", None)
        if not callable(inspect) or not probe["thread_id"] or self.closed.is_set():
            return None
        try:
            result = inspect(**probe)
            if (isinstance(result, dict) and isinstance(result.get("id"), str)
                    and 0 < len(result["id"]) <= 256 and result["id"] != probe["previous"]
                    and (not probe["turn_id"] or probe["turn_id"] == result["id"])
                    and (not result.get("hidden") or result.get("status") == "completed")
                    and result.get("status") in ("completed", "failed", "interrupted")):
                return result
        except (OSError, ValueError, RuntimeError, TimeoutError):
            pass
        return None

    def _apply_inspection(self, row, outcome):
        tid, cid = row["id"], row["chat"]
        require(self.store._head_id(cid) == tid and cid not in self.store.running, _NEW_HEAD)
        require(outcome, _UNCERTAIN)
        known = self.db.execute("SELECT remote FROM remote_turns WHERE turn=?", (tid,)).fetchone()
        require(not known or known[0] == outcome["id"], _UNCERTAIN)
        self.db.execute("INSERT OR IGNORE INTO remote_turns VALUES(?,?)", (tid, outcome["id"]))
        from ..conversations.store import _finish_tools
        status = outcome["status"]
        turn = body_of(self.db.execute("SELECT content FROM turns WHERE id=?", (tid,)).fetchone())
        require(turn, _UNCERTAIN)
        previous = turn.get("state")
        turn.pop("_localOnly", None)
        turn["state"] = {"completed": "done", "failed": "error", "interrupted": "stopped"}[status]
        turn["error"] = "任务未完成，请核对已有结果" if status == "failed" else ""
        concealed = outcome.get("concealed", ())
        if status == "completed" or concealed or outcome.get("answer") or outcome.get("proposed"):
            for field in ("progress", "proposed", "diff"):
                turn.pop(field, None)
            turn["answer"] = outcome.get("answer", "")
            if outcome.get("proposed"):
                turn["proposed"] = outcome["proposed"]
        if outcome.get("hidden"):
            from ..codex.engine import _HIDDEN
            turn.pop("plan", None)
            turn.update(answer=_HIDDEN, tools=[])
            self.db.execute("UPDATE task_events SET files='' WHERE turn=? AND files!=''", (tid,))
            self.db.execute("UPDATE task_center SET name=?,agent_result='' WHERE turn=? AND kind='agent'",
                            (_HIDDEN, tid))
            if self.db.execute("UPDATE subagents SET task=?,activity=?,result='',events='[]' "
                               "WHERE chat=? AND turn=?", (_HIDDEN, _HIDDEN, cid, tid)).rowcount:
                self.store._agent_rev = uid()
            row = self._change(row, done=None, total=None)
        elif "tools" in outcome:
            turn["tools"] = outcome["tools"]
            _finish_tools(turn)
            row = self.recovered_tools(row, turn["tools"], concealed)
        self.db.execute("UPDATE turns SET content=? WHERE id=?", (json.dumps(turn), tid))
        if previous != turn["state"]:
            self.store._finish(cid, tid, turn["state"])
        if status == "completed":
            return self._transition(row, "completed", "recovered", confirmed=status, attempt=0)
        current = "paused" if status == "interrupted" else "failed"
        return self._transition(row, current, "interrupted" if current == "paused" else "failed",
                                confirmed=status, attempt=0)

    def _inspect_pending(self):
        while not self.closed.is_set():
            try:
                tid, version = self._checks.get(timeout=.5)
            except queue.Empty:
                continue
            try:
                with self.store.lock:
                    row = self._row(tid)
                    if not row or row["version"] != version or row["code"] != "uncertain":
                        continue
                    probe = self._probe(row)
                outcome = self._inspect(probe)
                with self.store.lock:
                    if self.closed.is_set():
                        return
                    current = self._row(tid)
                    if not current or current["version"] != version:
                        continue
                    with self._write():
                        if outcome:
                            self._apply_inspection(current, outcome)
                            self._next_check.pop(tid, None)
                        else:
                            tries = current["attempt"] + 1
                            self._next_check[tid] = time.monotonic() + min(600, 10 * 2**min(tries, 6))
                            self._change(current, attempt=tries)
                        self.store.tick()
            except (sqlite3.Error, OSError, ValueError):
                self._next_check[tid] = time.monotonic() + 60
            finally:
                with self.store.lock:
                    self._checking.discard(tid)

    def _followup(self, row, device):
        """Called after positive review. Never replay an acknowledged prompt."""
        from ..conversations.store import _message_options
        store = self.store
        tid, cid = row["id"], row["chat"]
        require(not row["successor"] and store._head_id(cid) == tid and cid not in store.running, _NEW_HEAD)
        store._check_compacting(cid)
        chat = store._chat(cid)
        require(not chat["archived"], "请先恢复归档的对话")
        cwd = store.project_path(chat["project"])
        turn = body_of(self.db.execute("SELECT content FROM turns WHERE id=?", (tid,)).fetchone())
        require(turn.get("state") in ("error", "stopped"), _CHANGED)
        options = _message_options(turn)
        if row["target"] in PEERS:
            require(row["binding"] and self._binding(row["target"]) == row["binding"], _UNBOUND)
        if row["submitted"]:
            require(row["confirmed"] in ("interrupted", "failed") and chat["remote"], _UNCERTAIN)
            message = dict(options, text=_RESUME, files=[])
        else:
            require(turn.get("_localOnly") is True and self._local(tid, turn), _UNCERTAIN)
            message = dict(options, text=turn["text"], files=turn["files"])
            if turn["files"]:
                message["_sourceFiles"] = turn.get("_sourceFiles", tid)
        if chat["project"] == store.unscoped:
            message["unscoped"] = True
        origin, replay = store._origin_devices(turn, row["device"])
        if not origin and turn.get("_originPrefix"):
            raise ValueError("无法确认原任务中的设备指代，请打开对话核对")
        # A previously unscoped phone instruction must not acquire a new
        # desktop reference simply because a desktop authorized the retry.
        message["_originPrefix"] = ""
        if origin or replay in PEERS:
            message["_originPrefix"] = store._origin_prefix(device if device in PEERS else origin or replay,
                                                           origin or replay)
        new = uid()
        job = store._activate(cid, new, device, message, cwd, chat["remote"], placement_source=tid)
        self._change(self._row(new), parent=tid, name=row["name"])
        if row["status"] in ("paused", "waiting_user"):
            row = self._transition(row, "cancelled", "cancelled", successor=new)
        else:
            row = self._change(row, controls=True, successor=new)
        self._event(row, "checkpoint", "continued")
        return job
