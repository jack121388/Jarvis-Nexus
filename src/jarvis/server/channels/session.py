"""Bind authenticated private chats to the server's existing Store."""

from __future__ import annotations

from . import _mobile_relay as relay, _phone_retry as retry
from .handoff import Handoff, STALE, UNBOUND, review_focus
from .phone_questions import check
from ..values import require, validate_request_id


# Only these fixed identifiers enter SQL. Keep the original DingTalk schema
# so an existing binding can continue its conversation without migration.
_CHANNELS = {
    "dingtalk": ("dingtalk_turns", "dingtalk_current", "钉钉"),
    "weixin": ("weixin_turns", "weixin_current", "微信"),
}
_QUESTION = "这轮任务需要你回答问题，请发送 /问题。"
_CURRENT_CHAT = object()
_STATUS = {
    "running": "这轮任务正在执行。",
    "queued": "这轮任务已排队。",
    "waiting_device": "这轮任务正在等待设备上线。",
    "unbound": UNBOUND,
    "paused": "这轮任务已暂停。发送 /恢复 查看继续方式。",
    "review": "这轮任务需要核对结果。发送 /恢复 查看当前状态。",
    "waiting": _QUESTION,
    "stopping": "正在停止这轮任务。",
    "done": "这轮任务已完成。",
    "stopped": "这轮任务已停止。",
    "error": "这轮任务未完成。发送 /状态 失败任务 核对当前任务，或在桌面端查看。",
}


class SessionBusy(ValueError):
    """The desktop still owns this chat. Keep the original phone request."""


class ConversationChanged(ValueError):
    """A queued request must never fall through to a different chat."""


def set_peer(store, channel, peer, *, stop=None, closed=None, generation="", initializing=False):
    """Keep the active binding in memory. Never expose it in a snapshot."""
    if not hasattr(store, "channel_peers"):
        return
    if peer is not None:
        validate_request_id(peer)
    with store.lock:
        flags = tuple(flag for flag in (stop, closed) if flag is not None)
        if any(flag.is_set() for flag in flags):
            return
        if not hasattr(store, "channel_generations"):
            store.channel_generations = {}
        if not hasattr(store, "_channel_stops"):
            store._channel_stops = {}
        checked = getattr(getattr(store, "notifications", None), "channel_checked", None)
        unchanged = (store.channel_peers.get(channel) == peer
                     and store.channel_generations.get(channel, "") == generation)
        if unchanged and not initializing and callable(checked):
            # An initial check with no pairing is also a final answer.
            checked(channel)
        if unchanged and store._channel_stops.get(channel, ()) == flags:
            return
        if hasattr(store, "db") and hasattr(store, "_has_table") and store._has_table("channel_focus"):
            # Any transition, even unbind followed by the same credentials,
            # permanently retires both halves of a pending or active relay.
            relay.retire(store)
        retry.clear(store, channel)
        store._channel_stops[channel] = flags
        if unchanged:
            return
        if (generation and store.channel_generations.get(channel) != generation
                and hasattr(store, "db") and store._has_table("channel_focus")):
            with store._interactive_write(reject=False), store.db:
                store.db.execute("BEGIN IMMEDIATE")
                store.db.execute("DELETE FROM channel_focus WHERE channel=? AND (generation<>? OR peer IS NOT ?)",
                                 (channel, generation, peer))
                review_focus(store.db, channel)
                table = _CHANNELS[channel][0]
                if peer and store._has_table(table):
                    store.db.execute(f"""UPDATE {table} SET current=0 WHERE peer=? AND current=1 AND EXISTS(
                        SELECT 1 FROM channel_dispatch d WHERE d.turn={table}.turn AND d.generation<>?)
                    """, (peer, generation))
        # A retired worker may briefly leave a reply window for a same-owner
        # reconnect. Even a temporary unbind retires that window irrevocably.
        getattr(store, "_channel_reply_windows", {}).pop(channel, None)
        store.channel_peers[channel] = peer
        store.channel_generations[channel] = generation
        if not initializing and callable(checked):
            checked(channel)
        store.tick()


def turn_authorized(store, channel, cid, tid):
    """Recheck the exact binding before a deferred turn starts. Caller holds Store.lock."""
    peer = store.channel_peers.get(channel)
    if channel not in _CHANNELS or not peer or not store._has_table("channel_dispatch"):
        return False
    generation = getattr(store, "channel_generations", {}).get(channel, "")
    row = store.db.execute("""
        SELECT d.ticket FROM channel_dispatch d JOIN turns t ON t.id=d.turn AND t.device=d.channel
        JOIN chats c ON c.id=t.chat AND c.archived=0
        WHERE d.channel=? AND d.peer=? AND d.generation=? AND t.chat=? AND t.id=?
    """, (channel, peer, generation, cid, tid)).fetchone()
    if not row or not row["ticket"]:
        return bool(row)
    focus = store.db.execute("SELECT ticket,chat,turn FROM channel_focus WHERE channel=? AND peer=? AND generation=?",
                             (channel, peer, generation)).fetchone()
    focus = relay.resolve(store, channel, peer, generation, focus)
    return bool(focus and (focus["ticket"], focus["chat"], focus["turn"]) == (row["ticket"], cid, tid)
                and (not relay.is_route(row["ticket"]) or store._head_id(cid) == tid))


def chat_origins(store):
    """Read receipts once at startup. Forks copy turn origins but not receipts."""
    origins = {}
    for channel, (table, _, _) in _CHANNELS.items():
        if not store._has_table(table):
            continue
        for row in store.db.execute(f"SELECT DISTINCT r.chat FROM {table} r "
                                    "WHERE r.chat IS NOT NULL AND r.turn IS NOT NULL AND "
                                    "(SELECT device FROM turns WHERE chat=r.chat "
                                    "ORDER BY created,rowid LIMIT 1)=?", (channel,)):
            origins[row["chat"]] = channel
    return origins


def current_chats(store):
    """Use the per-peer index and exactly the same target as the phone."""
    active = set()
    for cid in getattr(store, "_phone_selections", ()):
        store.channel_origins.pop(cid, None)
    store._phone_selections = set()
    has_focus = store._has_table("channel_focus")
    for channel, peer in store.channel_peers.items():
        table = _CHANNELS[channel][0]
        if peer and store._has_table(table):
            if has_focus:
                generation = getattr(store, "channel_generations", {}).get(channel, "")
                focus = store.db.execute("SELECT chat,turn,ticket FROM channel_focus "
                                         "WHERE channel=? AND peer=? AND generation=?",
                                         (channel, peer, generation)).fetchone()
                focus = relay.resolve(store, channel, peer, generation, focus)
                if focus:
                    if focus["chat"] and focus["turn"] and store._head_id(focus["chat"]) == focus["turn"]:
                        if relay.is_route(focus["ticket"]):
                            # The snapshot has a single origin badge. The
                            # original phone still owns this default chat.
                            active.add(focus["chat"])
                            continue
                        if focus["chat"] not in store.channel_origins:
                            store._phone_selections.add(focus["chat"])
                        store.channel_origins[focus["chat"]] = channel
                        active.add(focus["chat"])
                    continue
            row = _current(store.db, table, channel, peer)
            if row:
                store.channel_origins[row["chat"]] = channel
                active.add(row["chat"])
    return active


def _current(db, table, channel, peer):
    return db.execute(f"""
        SELECT r.chat,r.turn FROM {table} r
        JOIN chats c ON c.id=r.chat AND c.archived=0
        JOIN turns t ON t.id=r.turn AND t.chat=r.chat AND t.device=?
        WHERE r.peer=? AND r.current=1
    """, (channel, peer)).fetchone()


class Session:
    """Each peer has one current pointer. Older deliveries keep their own turn."""

    def __init__(self, store, channel="dingtalk", *, generation="", live=None):
        require(type(channel) is str and channel in _CHANNELS, "不支持的消息渠道。")
        self._table, index, self._name = _CHANNELS[channel]
        self._channel = channel
        self._missing = f"当前没有{self._name}任务。"
        self.store = store
        with store.lock:
            # Deleted conversations leave a receipt so a delayed delivery cannot
            # execute an old instruction again. No prompts or credentials here.
            store.db.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table}(
                    request_id TEXT PRIMARY KEY, peer TEXT NOT NULL,
                    chat TEXT REFERENCES chats(id) ON DELETE SET NULL,
                    turn TEXT UNIQUE REFERENCES turns(id) ON DELETE SET NULL,
                    current INTEGER NOT NULL)
            """)
            store.db.execute(f"""
                CREATE UNIQUE INDEX IF NOT EXISTS {index}
                ON {self._table}(peer) WHERE current=1
            """)
            self.handoff = Handoff(self, generation, live)

    def _default(self, peer):
        validate_request_id(peer)
        return _current(self.store.db, self._table, self._channel, peer)

    def deferred_authorized(self, cid, tid):
        return turn_authorized(self.store, self._channel, cid, tid)

    def relay_followup(self, peer, cid, tid):
        # The initiating phone still owns its last result. Do not expose a
        # receiver's later text, question, file or selection to that phone.
        head = self.store._head_id(cid)
        if not head or head == tid:
            return False
        return bool(self.store.db.execute(f"""
            SELECT 1 FROM {self._table} r JOIN channel_dispatch d ON d.turn=?
            WHERE r.peer=? AND r.current=1 AND r.chat=? AND r.turn=?
            AND d.channel<>? AND d.ticket GLOB 'relay-*'
        """, (head, peer, cid, tid, self._channel)).fetchone())

    def _current(self, peer):
        if self.handoff.live is not None:
            self.handoff.authorize(peer)
        focus = self.handoff.selected(peer)
        if focus:
            return focus["chat"], focus["turn"]
        default = self._default(peer)
        return tuple(default) if default else None

    def record(self, db, peer, rid, route, chat, turn):
        """Publish either a new default receipt or a delegated turn, never both."""
        self.handoff.bind(db, peer, route, chat, turn)
        if not route:
            db.execute(f"UPDATE {self._table} SET current=0 WHERE peer=? AND current=1", (peer,))
        db.execute(f"INSERT INTO {self._table}(request_id,peer,chat,turn,current) VALUES(?,?,?,?,?)",
                   (rid, peer, chat, turn, not route))

    def destination(self, peer, *, after_stop=False):
        """Capture the phone's destination and any desktop question together."""
        with self.store.lock:
            current = self._current(peer)
            if not current:
                return "", False
            cid, tid = current
            active = self.store.running.get(cid)
            # A single phone poll can contain a stop followed by a new task.
            # A phone stop never dismisses a question from a desktop turn.
            stopping = after_stop and active and active.id == tid
            waiting = bool(active and not stopping and active.pending_question())
            if waiting:
                check(not self.relay_followup(peer, cid, tid), relay.FOLLOWUP)
            return cid, waiting

    def submit(self, peer: str, rid: str, text: str, *, recover_only=False,
               expected_chat=_CURRENT_CHAT, can_start=None, files=None,
               expected_route=_CURRENT_CHAT, expected_turn=None) -> tuple[str, str] | None:
        validate_request_id(peer)
        validate_request_id(rid)
        require(isinstance(text, str) and text.strip(), "请输入消息。")
        check(not relay.contains_code(text), relay.DENIED)
        store = self.store
        with store.lock:
            if self.handoff.live is not None:
                self.handoff.authorize(peer)
            # Check before selecting a destination. A duplicate may arrive
            # after a reset, a subsequent turn, or a restart.
            previous = store.db.execute(f"""
                SELECT r.chat,r.turn,d.ticket,d.channel,d.peer,d.generation,
                       CASE WHEN json_valid(t.content) THEN json_extract(t.content,'$.text') END AS prompt
                FROM {self._table} r LEFT JOIN turns t
                  ON t.id=r.turn AND t.chat=r.chat AND t.device=? AND r.peer=?
                LEFT JOIN channel_dispatch d ON d.turn=r.turn
                WHERE r.request_id=?
            """, (self._channel, peer, rid)).fetchone()
            if previous:
                # Pre-handoff receipts have no dispatch. Newer receipts must
                # still belong to this binding, even when the peer ID survives
                # a credential rotation. Never revive a different selection.
                ticket = previous["ticket"]
                require(previous["prompt"] == text and (
                    ticket is None or (previous["channel"] == self._channel and previous["peer"] == peer
                                       and previous["generation"] == self.handoff.generation)),
                    "无法重复提交这条消息。")
                if expected_route is not _CURRENT_CHAT:
                    check((ticket or "") == (expected_route or "").partition(":")[0], STALE)
                if expected_chat is not _CURRENT_CHAT and expected_chat:
                    check(previous["chat"] == expected_chat, STALE)
                if relay.is_route(ticket):
                    check(self.handoff.route(peer) == ticket + ":" + previous["turn"], relay.EXPIRED)
                return previous["chat"], previous["turn"]
            if recover_only:
                return None

            current = self._current(peer)
            route = self.handoff.route(peer)
            check(not files or not relay.is_route(route), relay.TEXT_ONLY)
            if expected_route is not _CURRENT_CHAT:
                check(route == expected_route, STALE)
            if expected_chat is not _CURRENT_CHAT and expected_chat != (current[0] if current else ""):
                raise ConversationChanged("无法确认原对话，这条消息未执行。请在桌面端核对，或发送 /新对话 重新开始。")
            req = dict(text=text, requestId=rid)
            if current:
                cid, tid = current
                head = tid if route else store._head_id(cid)
                if not route and expected_chat is not _CURRENT_CHAT and expected_turn is None:
                    # Upgraded queues have a chat ID but no observed head.
                    # A matching phone receipt is the only known destination.
                    expected_turn = tid
                if not route and expected_turn is not None:
                    check(head == expected_turn, STALE)
                active = store.running.get(cid)
                if active and active.pending_question():
                    raise SessionBusy("消息已排队。请先发送 /问题 回答当前问题。")
                if (active or store.db.execute("SELECT 1 FROM outbox WHERE chat=? LIMIT 1", (cid,)).fetchone()
                        or store.db.execute("SELECT 1 FROM chat_compactions WHERE chat=? AND state='running'",
                                            (cid,)).fetchone()):
                    raise SessionBusy("消息已排队，正在等待原对话空闲。请在 Jarvis 桌面端查看任务和待发消息。")
                req.update(chat=cid, expectedTurn=head)
                if route:
                    chat = store._chat(cid)
                    req.update(target=chat["target"] or "auto",
                               model=chat["model"] or "", effort=chat["effort"] or "")
                # A desktop can also enter plan mode in a phone's default
                # chat. Continuing a discussion never authorizes implementation.
                plan = store.db.execute("""
                    SELECT CASE WHEN json_valid(content) THEN json_extract(content,'$.collaboration') END
                    FROM turns WHERE id=? AND chat=?
                """, (head, cid)).fetchone()
                if plan and plan[0] == "plan":
                    req["collaboration"] = "plan"
            else:
                req["project"] = store.unscoped

            def bind(db, chat, turn):
                if self.handoff.live is not None:
                    self.handoff.authorize(peer)
                if files and not route:
                    # This callback shares the transaction that publishes the
                    # turn. The destination may have changed while staging.
                    live = self._default(peer)
                    if ((live["chat"] if live else "") != req.get("chat", "")
                            or store.channel_peers.get(self._channel) != peer
                            or (can_start is not None and not can_start())):
                        raise ConversationChanged("附件未提交。请核对对话和绑定后重新发送。")
                if can_start is not None:
                    check(can_start(), "这条消息已过期或已取消。")
                self.record(db, peer, rid, route, chat, turn)

            # A slow store lock may have outlived the reply credential.
            if can_start is not None and not can_start():
                return None
            if files:
                req["files"] = files
            else:
                store.send(req, self._channel, on_accept=bind)
        if files:
            # Never wait on upload slots while owning Store.lock. Other
            # uploaders need it to commit and relinquish their slots.
            store.send(req, self._channel, on_accept=bind)
        with store.lock:
            accepted = store.db.execute(f"SELECT chat,turn FROM {self._table} WHERE request_id=? AND peer=?",
                                        (rid, peer)).fetchone()
            require(accepted, "未能确认这条消息，请在 Jarvis 桌面端检查。")
            if not route:
                store.channel_origins[accepted["chat"]] = self._channel
            return accepted["chat"], accepted["turn"]

    def reset(self, peer: str) -> str:
        validate_request_id(peer)
        with self.store.lock:
            if self.handoff.live is not None:
                self.handoff.authorize(peer)
            with self.store._interactive_write(reject=False), self.store.db:
                self.store.db.execute("BEGIN IMMEDIATE")
                released = self.handoff.release(peer)
                changed = self.store.db.execute(f"UPDATE {self._table} SET current=0 "
                                                "WHERE peer=? AND current=1", (peer,))
            if changed.rowcount or released:
                self.store.tick()
        return "下条消息将开启新对话，原对话已保留。"

    def _read(self, cid, tid):
        # A desktop user can continue the same chat. Its newest turn may have
        # nothing to do with the request being delivered to this channel.
        peer = self.store.channel_peers.get(self._channel)
        if self.handoff.live is not None:
            self.handoff.authorize(peer)
        focus = self.handoff.focus(peer)
        selected = focus and (cid, tid) == (focus["chat"], focus["turn"])
        if selected:
            self.handoff._bound(focus)
            if relay.is_route(focus["ticket"]):
                check(self.store._head_id(cid) == tid, relay.EXPIRED)
        if not selected and not self.store.db.execute(f"""
            SELECT 1 FROM {self._table} r JOIN turns t ON t.id=r.turn AND t.chat=r.chat AND t.device=?
            LEFT JOIN channel_dispatch d ON d.turn=r.turn
            WHERE r.chat=? AND r.turn=? AND (? IS NULL OR r.peer=?)
              AND (d.turn IS NULL OR (d.ticket='' AND d.generation=?))
        """, (self._channel, cid, tid, peer, peer, self.handoff.generation)).fetchone():
            return "missing", self._missing
        active = self.store.running.get(cid)
        task_state = self.handoff.task_state(cid, tid, display=True)
        if task_state == "unbound":
            return task_state, UNBOUND
        if active and active.id == tid:
            if active.is_set():
                return "stopping", None
            if task_state == "waiting_device":
                return task_state, None
            return ("waiting" if active.pending_question() else "running"), None
        if task_state in ("queued", "waiting_device"):
            return task_state, None
        if task_state == "cancelled":
            return "stopped", _STATUS["stopped"]
        if task_state in ("paused", "waiting_user"):
            state = "paused" if task_state == "paused" else "review"
            return state, _STATUS[state]
        row = self.store.db.execute("""
            SELECT CASE WHEN json_valid(t.content) THEN json_extract(t.content,'$.state') END AS state,
                   CASE WHEN json_valid(t.content) THEN json_extract(t.content,'$.answer') END AS answer,
                   CASE WHEN json_valid(t.content) THEN json_extract(t.content,'$.proposed') END AS proposed
            FROM turns t JOIN chats c ON c.id=t.chat AND c.archived=0
            WHERE t.chat=? AND t.id=?
        """, (cid, tid)).fetchone()
        if not row:
            return "missing", self._missing
        if row["state"] == "done":
            answer = row["answer"]
            proposal = row["proposed"]
            if isinstance(proposal, str) and proposal.strip():
                if not isinstance(answer, str) or not answer.strip():
                    return "done", "计划草案\n" + proposal
                if proposal.strip() not in answer:
                    answer += "\n\n计划草案\n" + proposal
            if isinstance(answer, str) and answer.strip():
                return "done", answer
            return "done", "这轮任务已完成，没有文字回复。请在 Jarvis 桌面端查看。"
        state = "stopped" if row["state"] == "stopped" else "error"
        return state, _STATUS[state]

    def result(self, cid: str, tid: str) -> str | None:
        with self.store.lock:
            return self._read(cid, tid)[1]

    def completed(self, cid: str, tid: str) -> bool:
        with self.store.lock:
            return self._read(cid, tid)[0] == "done"

    def notice(self, cid: str, tid: str) -> tuple[str, str] | None:
        with self.store.lock:
            peer = self.store.channel_peers.get(self._channel)
            return self.handoff.notice(peer, cid, tid) if peer else None

    def status(self, peer: str) -> str:
        with self.store.lock:
            current = self._current(peer)
            if not current:
                return self._missing
            if self.relay_followup(peer, *current):
                return relay.FOLLOWUP
            notice = self.handoff.notice(peer, *current) if self.handoff.live is not None else None
            state = self._read(*current)[0]
            return self.handoff.heading(peer) + (notice[1] if notice else _STATUS.get(state, self._missing))

    def latest(self, peer: str) -> str:
        with self.store.lock:
            current = self._current(peer)
            if not current:
                return self._missing
            state, answer = self._read(*current)
            return answer or _STATUS[state]

    def output(self, peer: str):
        """Only the selected, completed turn can nominate deliverables."""
        with self.store.lock:
            current = self._current(peer)
            if not current or self.store.channel_peers.get(self._channel) != peer:
                return None
            if relay.is_route(self.handoff.route(peer)):
                return None
            state, answer = self._read(*current)
            if state == "done":
                project = self.store._chat(current[0])["project"]
                return current[0], current[1], self.store.project_path(project), answer

    def _cancel_deferred(self, peer, current, route, rid):
        """Cancel only the exact waiting head, using Task Center's durable receipt."""
        cid, tid = current
        tasks = getattr(self.store, "tasks", None)
        if not tasks or self.handoff.task_state(cid, tid) not in ("queued", "waiting_device"):
            return False

        def bound():
            self.handoff.authorize(peer)
            check(self._current(peer) == current and self.handoff.route(peer) == route
                  and self.store._head_id(cid) == tid and cid not in self.store.running, STALE)
            if not route:
                check(turn_authorized(self.store, self._channel, cid, tid), STALE)

        task = tasks.handle(self._channel, dict(action="detail", id=tid), authorize=bound)["task"]
        check(task["chat"] == cid and task["turn"] == tid and task["kind"] == "turn"
              and "cancel" in task["actions"] and task["status"] in ("queued", "waiting_device"), STALE)
        request = dict(action="cancel", id=tid, version=task["version"], requestId=rid, confirm=True)
        result = tasks.handle(self._channel, request, authorize=bound)["task"]
        check(result["id"] == tid and result["status"] == "cancelled", STALE)
        return True

    def stop(self, peer: str, *, expected: tuple[str, str] | None = None,
             expected_route=_CURRENT_CHAT, request_id=None) -> str:
        with self.store.lock:
            if self.handoff.live is not None:
                self.handoff.authorize(peer)
            current = self._current(peer)
            if not current or (expected is not None and tuple(current) != expected):
                return self._missing
            cid, tid = current
            if expected_route is not _CURRENT_CHAT:
                check(self.handoff.route(peer) == expected_route, STALE)
            active = self.store.running.get(cid)
            if not active or active.id != tid:
                if (not active and expected and expected_route is not _CURRENT_CHAT and request_id
                        and self._cancel_deferred(peer, current, expected_route, request_id)):
                    return _STATUS["stopped"]
                if self._read(cid, tid)[0] == "stopped":
                    return _STATUS["stopped"]
                return f"当前没有可停止的{self._name}任务。"
            if active.terminal or active.final is not None:
                return "正在保存这轮任务的结果。"
            if not active.is_set():
                self.store.stop(cid, expected_turn=tid)
            return _STATUS["stopping"]
