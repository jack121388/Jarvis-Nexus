"""Bind authenticated private chats to the server's existing Store."""

from __future__ import annotations

from ..values import require, validate_request_id


# Only these fixed identifiers enter SQL. Keep the original DingTalk schema
# so an existing binding can continue its conversation without migration.
_CHANNELS = {
    "dingtalk": ("dingtalk_turns", "dingtalk_current", "钉钉"),
    "weixin": ("weixin_turns", "weixin_current", "微信"),
}
_QUESTION = "这轮任务需要你回答问题，请在 Jarvis 桌面端继续。"
_CURRENT_CHAT = object()
_STATUS = {
    "running": "这轮任务正在执行。",
    "waiting": _QUESTION,
    "stopping": "正在停止这轮任务。",
    "done": "这轮任务已完成。",
    "stopped": "这轮任务已停止。",
    "error": "这轮任务未完成，请在 Jarvis 桌面端查看。",
}


class SessionBusy(ValueError):
    """The desktop still owns this chat. Keep the original phone request."""


class ConversationChanged(ValueError):
    """A queued request must never fall through to a different chat."""


def set_peer(store, channel, peer, *, stop=None):
    """Keep the active binding in memory. Never expose it in a snapshot."""
    if not hasattr(store, "channel_peers"):
        return
    if peer is not None:
        validate_request_id(peer)
    with store.lock:
        if (stop is not None and stop.is_set()) or store.channel_peers.get(channel) == peer:
            return
        store.channel_peers[channel] = peer
        store.tick()


def chat_origins(store):
    """Read receipts once at startup. Forks copy turn origins but not receipts."""
    origins = {}
    for channel, (table, _, _) in _CHANNELS.items():
        if not store._has_table(table):
            continue
        for row in store.db.execute(f"SELECT DISTINCT chat FROM {table} "
                                    "WHERE chat IS NOT NULL AND turn IS NOT NULL"):
            origins[row["chat"]] = channel
    return origins


def current_chats(store):
    """Use the per-peer index and exactly the same target as the phone."""
    active = set()
    for channel, peer in store.channel_peers.items():
        table = _CHANNELS[channel][0]
        if peer and store._has_table(table):
            row = _current(store.db, table, channel, peer)
            if row:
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

    def __init__(self, store, channel="dingtalk"):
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

    def _current(self, peer):
        validate_request_id(peer)
        return _current(self.store.db, self._table, self._channel, peer)

    def destination(self, peer, *, after_stop=False):
        """Capture the phone's destination and any desktop question together."""
        with self.store.lock:
            current = self._current(peer)
            if not current:
                return "", False
            active = self.store.running.get(current["chat"])
            # A single phone poll can contain a stop followed by a new task.
            # A phone stop never dismisses a question from a desktop turn.
            stopping = after_stop and active and active.id == current["turn"]
            return current["chat"], bool(active and not stopping and active.pending_question())

    def submit(self, peer: str, rid: str, text: str, *, recover_only=False,
               expected_chat=_CURRENT_CHAT, can_start=None, files=None) -> tuple[str, str] | None:
        validate_request_id(peer)
        validate_request_id(rid)
        require(isinstance(text, str) and text.strip(), "请输入消息。")
        store = self.store
        with store.lock:
            # Check before selecting a destination. A duplicate may arrive
            # after a reset, a subsequent turn, or a restart.
            previous = store.db.execute(f"""
                SELECT r.chat,r.turn,
                       CASE WHEN json_valid(t.content) THEN json_extract(t.content,'$.text') END AS prompt
                FROM {self._table} r LEFT JOIN turns t
                  ON t.id=r.turn AND t.chat=r.chat AND t.device=? AND r.peer=?
                WHERE r.request_id=?
            """, (self._channel, peer, rid)).fetchone()
            if previous:
                require(previous["prompt"] == text, "无法重复提交这条消息。")
                return previous["chat"], previous["turn"]
            if recover_only:
                return None

            current = self._current(peer)
            if expected_chat is not _CURRENT_CHAT and expected_chat != (current["chat"] if current else ""):
                raise ConversationChanged("无法确认原对话，这条消息未执行。请在桌面端核对，或发送 /新对话 重新开始。")
            req = dict(text=text, requestId=rid)
            if current:
                cid = current["chat"]
                active = store.running.get(cid)
                if active and active.pending_question():
                    raise SessionBusy("消息已排队。请先在 Jarvis 桌面端回答当前问题。")
                if (active or store.db.execute("SELECT 1 FROM outbox WHERE chat=? LIMIT 1", (cid,)).fetchone()
                        or store.db.execute("SELECT 1 FROM chat_compactions WHERE chat=? AND state='running'",
                                            (cid,)).fetchone()):
                    raise SessionBusy("消息已排队，正在等待原对话空闲。请在 Jarvis 桌面端查看任务和待发消息。")
                req["chat"] = cid
            else:
                req["project"] = store.unscoped

            def bind(db, chat, turn):
                if files:
                    # This callback shares the transaction that publishes the
                    # turn. The destination may have changed while staging.
                    live = self._current(peer)
                    if ((live["chat"] if live else "") != req.get("chat", "")
                            or store.channel_peers.get(self._channel) != peer
                            or (can_start is not None and not can_start())):
                        raise ConversationChanged("附件未提交。请核对对话和绑定后重新发送。")
                db.execute(f"UPDATE {self._table} SET current=0 WHERE peer=? AND current=1", (peer,))
                db.execute(f"INSERT INTO {self._table}(request_id,peer,chat,turn,current) VALUES(?,?,?,?,1)",
                           (rid, peer, chat, turn))

            # A slow store lock may have outlived the reply credential.
            if can_start is not None and not can_start():
                return None
            if files:
                req["files"] = files
                if current:
                    req["expectedTurn"] = store._head_id(current["chat"])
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
            store.channel_origins[accepted["chat"]] = self._channel
            return accepted["chat"], accepted["turn"]

    def reset(self, peer: str) -> str:
        validate_request_id(peer)
        with self.store.lock:
            changed = self.store.db.execute(f"UPDATE {self._table} SET current=0 "
                                            "WHERE peer=? AND current=1", (peer,))
            if changed.rowcount:
                self.store.tick()
        return "下条消息将开启新对话，原对话已保留。"

    def _read(self, cid, tid):
        # A desktop user can continue the same chat. Its newest turn may have
        # nothing to do with the request being delivered to this channel.
        active = self.store.running.get(cid)
        if active and active.id == tid:
            if not self.store.db.execute(f"SELECT 1 FROM {self._table} WHERE chat=? AND turn=?",
                                         (cid, tid)).fetchone():
                return "missing", self._missing
            if active.is_set():
                return "stopping", None
            return ("waiting" if active.pending_question() else "running"), None
        row = self.store.db.execute(f"""
            SELECT CASE WHEN json_valid(t.content) THEN json_extract(t.content,'$.state') END AS state,
                   CASE WHEN json_valid(t.content) THEN json_extract(t.content,'$.answer') END AS answer
            FROM {self._table} r
            JOIN chats c ON c.id=r.chat AND c.archived=0
            JOIN turns t ON t.id=r.turn AND t.chat=r.chat AND t.device=?
            WHERE r.chat=? AND r.turn=?
        """, (self._channel, cid, tid)).fetchone()
        if not row:
            return "missing", self._missing
        if row["state"] == "done":
            answer = row["answer"]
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
            active = self.store.running.get(cid)
            if active and active.id == tid and (question := active.pending_question()):
                return question["id"], _QUESTION
            return None

    def status(self, peer: str) -> str:
        with self.store.lock:
            current = self._current(peer)
            return _STATUS[self._read(*current)[0]] if current else self._missing

    def latest(self, peer: str) -> str:
        with self.store.lock:
            current = self._current(peer)
            if not current:
                return self._missing
            state, answer = self._read(*current)
            return answer or _STATUS[state]

    def output(self, peer: str):
        """Only a completed mobile turn can nominate deliverables."""
        with self.store.lock:
            current = self._current(peer)
            if not current or self.store.channel_peers.get(self._channel) != peer:
                return None
            state, answer = self._read(*current)
            if state == "done":
                project = self.store._chat(current["chat"])["project"]
                return current["chat"], current["turn"], self.store.project_path(project), answer

    def stop(self, peer: str, *, expected: tuple[str, str] | None = None) -> str:
        with self.store.lock:
            current = self._current(peer)
            if not current or (expected is not None and tuple(current) != expected):
                return self._missing
            cid, tid = current
            active = self.store.running.get(cid)
            if not active or active.id != tid:
                if self._read(cid, tid)[0] == "stopped":
                    return _STATUS["stopped"]
                return f"当前没有可停止的{self._name}任务。"
            if active.terminal or active.final is not None:
                return "正在保存这轮任务的结果。"
            if not active.is_set():
                self.store.stop(cid, expected_turn=tid)
            return _STATUS["stopping"]
