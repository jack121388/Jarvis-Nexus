"""Task Center read model and authenticated, idempotent controls."""

from contextlib import closing
import hashlib
import json
import sqlite3
import time

from ..values import require, validate_request_id
from . import _run_page, deliveries
from .journal import ACTIVE, CHILD, MOBILE, OUTCOME, PEERS, ROLES, STATES, body_of, public, tool_code
from .recovery import Recovery, _CHANGED, _UNCERTAIN, _UNBOUND


_QUERY = "任务筛选条件无效"
_NOT_FOUND = "找不到该任务，请刷新任务列表"
_REVIEW = "请先核对任务详情并确认操作"
_STATUS = {
    "queued": "排队中", "running": "执行中", "waiting_device": "等待设备",
    "waiting_user": "等待用户", "paused": "已暂停", "failed": "失败",
    "completed": "已完成", "cancelled": "已取消", "unknown": "结果未确认",
}
_MESSAGE = {
    "accepted": "已加入待发队列", "started": "已开始执行", "offline": "等待原执行设备重新上线",
    "online": "原执行设备已上线，继续执行", "question": "请在对话中回答问题",
    "answered": "已结束本次提问", "paused": "已暂停并保留检查点", "resumed": "已从检查点继续",
    "failed": "任务未完成，请核对已有结果", "completed": "任务已完成", "cancelled": "任务已取消",
    "interrupted": "本次执行已中断", "uncertain": "上次执行结果尚未确认",
    "review": "请核对任务和对话中的最新记录", "unbound": _UNBOUND,
    "steered": "消息已用于引导本轮任务", "recovered": "已核对并恢复远端完成结果",
    "submitted": "已进入提交阶段", "confirmed": "已收到远端任务编号", "pausing": "正在暂停任务",
    "cancelling": "正在取消任务", "checking": "正在核对上次执行结果",
    "continued": "后续工作已转入关联任务", "restarted": "已记录恢复检查点", "plan": "执行计划已更新",
}
_TOOL = {
    "command": "运行命令", "read": "读取文件", "list": "列出目录", "search": "搜索内容",
    "files": "编辑文件", "mcp": "调用工具", "tool": "使用工具", "agent": "协作任务",
    "image": "处理图片", "imageView": "查看图片", "imageGeneration": "生成图片",
    "context": "压缩上下文", "spawnAgent": "启动子任务", "sendInput": "补充子任务指令",
    "resumeAgent": "恢复子任务", "wait": "等待子任务", "closeAgent": "关闭子任务",
    "sendMessage": "发送协作消息", "followupTask": "继续子任务", "interruptAgent": "中断子任务",
    "listAgents": "查看子任务",
}
_JOIN = """ FROM task_center t JOIN chats c ON c.id=t.chat JOIN projects p ON p.id=c.project """
_SELECT = """
    SELECT t.*,c.title,c.project,c.archived,c.status AS chat_status,p.name AS project_name,
           (SELECT id FROM turns WHERE chat=t.chat ORDER BY created DESC,rowid DESC LIMIT 1) AS head,
           (SELECT status FROM outbox WHERE id=t.id) AS pending,
           CASE WHEN t.kind='queued' THEN EXISTS(
               SELECT 1 FROM outbox WHERE chat=t.chat AND id<>t.id AND paused=1) END AS held,
           EXISTS(SELECT 1 FROM chat_compactions WHERE chat=t.chat AND state='running') AS compacting
""" + _JOIN


def _actions(row):
    status = row["status"]
    if (row["kind"] == "agent" or row["archived"] or row["compacting"]
            or row["control"] or row["successor"]):
        return []
    if row["kind"] == "queued":
        if row["pending"] != "queued":
            return []
        if status == "queued":
            return ["pause", "cancel"]
        if status == "paused":
            if row["submitted"] or row["held"] and row["chat_status"] == "running":
                return ["cancel"]
            return ["continue", "cancel"]
        return []
    if row["head"] != row["id"]:
        return ["cancel"] if status in ACTIVE else []
    if row["chat_status"] == "running":
        return ["pause", "cancel"] if status in ("running", "waiting_device", "waiting_user") else []
    if row["code"] == "unbound":
        return ["cancel"]
    if status in ("waiting_user", "paused"):
        return ["continue", "cancel"]
    if status in ("failed", "cancelled"):
        return ["retry"]
    if status in ("waiting_device", "queued"):
        return ["pause", "cancel"]
    return []


def _version(row):
    # Invalidate a queue approval when another device advanced its owner chat.
    parts = [row[k] or "" for k in ("version", "head", "chat_status", "pending")]
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:32]


def _review(row):
    return bool(row["kind"] != "agent" and not row["successor"] and (
        row["code"] in ("unbound", "uncertain", "review") or
        row["submitted"] and row["status"] in ("paused", "failed", "cancelled")))


def _reason(row):
    if row["control"]:
        code = {"pause": "pausing", "cancel": "cancelling", "lost": "offline",
                "changed": "unbound"}.get(row["control"], "restarted")
        return _MESSAGE[code]
    if row["successor"]:
        return _MESSAGE["continued"]
    if row["kind"] == "turn" and row["head"] != row["id"] and row["status"] in ACTIVE:
        return "对话已有后续内容，请在原对话中核对任务"
    if row["kind"] == "queued" and row["held"] and row["chat_status"] == "running" and row["status"] == "paused":
        return "还有其他待发消息已暂停，请等当前任务结束后逐条继续"
    if row["kind"] == "agent":
        return _STATUS[CHILD.get(row["agent_state"], "unknown")]
    return _MESSAGE.get(row["code"], "")


def _checkpoint(row):
    if row["kind"] == "agent":
        return "已保存员工最后一次上报的状态"
    if row["successor"]:
        return "检查点已用于关联任务"
    if row["kind"] == "queued":
        if row["code"] == "steered":
            return _MESSAGE["steered"]
        if not row["pending"]:
            return ""
        return "引导结果未确认，请在对话中核对" if row["submitted"] else "待发消息已保存，尚未提交"
    if row["status"] == "completed":
        return "结果已保存到所属对话"
    if row["confirmed"] in ("failed", "interrupted"):
        return "已确认上一轮结束，继续时只处理未完成的工作"
    if not row["submitted"]:
        return "指令尚未提交到执行引擎"
    if row["status"] in ("running", "waiting_user") and row["chat_status"] == "running":
        return "已保存最新执行记录"
    return "可能已执行部分操作，继续前需要核对结果"


def _staff(db, rows):
    owners = {r["turn"] for r in rows if r["kind"] == "turn"}
    groups = {}
    if owners:
        marks = ",".join("?" for _ in owners)
        for r in db.execute(f"""SELECT id, turn, agent, staff_name, staff_role, role, agent_state
            FROM task_center WHERE kind='agent' AND turn IN ({marks}) ORDER BY created,id""", tuple(owners)):
            groups.setdefault(r["turn"], []).append(r)
    return groups


def _summary(row, groups, unscoped, now):
    staff = [row] if row["kind"] == "agent" else groups.get(row["id"], ())
    result = {k: row[k] for k in ("id", "chat", "project", "name", "kind", "status", "turn",
                                  "parent", "device", "role", "target", "created", "started",
                                  "updated", "ended", "elapsed")}
    if (row["status"] in ("running", "waiting_user") and row["started"] is not None
            and row["ended"] is None and row["chat_status"] == "running"):
        result["elapsed"] = max(0., round(now - row["started"], 2))
    result.update(name=public(row["name"], 128), chatTitle=public(row["title"], 160),
                  projectName="不在项目中工作" if row["project"] == unscoped else public(row["project_name"]),
                  progress=dict(done=row["done"], total=row["total"]) if row["total"] else None,
                  actions=_actions(row), version=_version(row), reason=_reason(row), review=_review(row),
                  staff=[dict(id=s["agent"], name=public(s["staff_name"], 128), role=public(s["staff_role"], 128),
                              status=CHILD.get(s["agent_state"], "unknown"), device=s["role"]) for s in staff])
    return result


def _log(row):
    kind, code = row["kind"], row["code"]
    if kind == "tool":
        return dict(at=row["at"], text=_TOOL.get(code, "使用工具"), outcome=_STATUS.get(row["status"], ""))
    text = _STATUS.get(row["status"], "") if kind == "agent" else _MESSAGE.get(code, "")
    return dict(at=row["at"], text=text)


def _saved_logs(body):
    """Legacy turns or aged-out events still have a public tool summary."""
    tools = body.get("tools")
    entries = []
    for tool in tools[-200:] if isinstance(tools, list) else ():
        if not isinstance(tool, dict):
            continue
        start, status = tool.get("startedAt"), tool.get("status")
        at = start / 1000 if type(start) in (int, float) and 0 < start < 253402300800000 else None
        state = OUTCOME.get(status, "unknown") if isinstance(status, str) else "unknown"
        entries.append(dict(at=at, text=_TOOL.get(tool_code(tool), "使用工具"), outcome=_STATUS[state]))
    return entries


class Tasks(Recovery):
    def _list(self, req, *, include_runs=False):
        require(set(req) <= {"action", "query", "chat", "kind", "status", "role",
                             "offset", "limit", "anchor"}, _QUERY)
        query, chat, kind, status, role, anchor = (req.get(k, "") for k in
                                                   ("query", "chat", "kind", "status", "role", "anchor"))
        limit, offset = req.get("limit", 50), req.get("offset", 0)
        require(isinstance(query, str) and len(query) <= 160 and "\0" not in query
                and (kind in ("", "turn", "queued", "agent") or include_runs and kind == "workflow")
                and status in ("", "active", *STATES)
                and role in ("", *ROLES) and type(limit) is int and 1 <= limit <= 100
                and type(offset) is int and 0 <= offset < 2**53, _QUERY)
        if chat != "":
            validate_request_id(chat)
        if anchor != "":
            run_key = include_runs and isinstance(anchor, str) and anchor.startswith("run:")
            validate_request_id(anchor[4:] if run_key else anchor)
        try:
            query.encode("utf-8")
        except UnicodeError:
            raise ValueError(_QUERY) from None
        clauses, args = ["1"], []
        for field, selected in (("chat", chat), ("kind", kind), ("role", role)):
            if selected:
                clauses.append(f"t.{field}=?")
                args.append(selected)
        query = query.strip().casefold()
        if query:
            clauses.append("""(instr(t.id,?) OR instr(fold(t.name),?) OR instr(fold(c.title),?)
                OR instr(fold(p.name),?) OR instr(fold(t.staff_name),?) OR
                EXISTS(SELECT 1 FROM task_center s WHERE s.turn=t.id AND s.kind='agent'
                       AND instr(fold(s.staff_name),?)))""")
            args.extend([query] * 6)
        where = " WHERE " + " AND ".join(clauses)
        counts = dict.fromkeys(STATES, 0)
        # A separate read-only WAL snapshot keeps literal history searches and
        # count queries off the Store writer. No message bodies on list pages.
        uri = (self.store.root / "jarvis.db").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            # A literal query must not reveal a hidden legacy name or title
            # indirectly through the result count.
            db.create_function("fold", 1, lambda value: public(value, 160).casefold())
            db.execute("BEGIN")
            source = _JOIN if query else " FROM task_center t"
            if include_runs and not chat and kind in ("", "workflow"):
                keys, page = _run_page.page(db, (source + where, args), query, role, kind,
                                            status, offset, limit, anchor)
                items = _run_page.summaries(db, keys)
                ids = [key for key in keys if key not in items]
                now = time.time()
                if ids:
                    marks = ",".join("?" for _ in ids)
                    tasks = db.execute(_SELECT + f" WHERE t.id IN ({marks})", ids).fetchall()
                    groups = _staff(db, tasks)
                    for row in tasks:
                        items[row["id"]] = _summary(row, groups, self.store.unscoped, now)
                return dict(items=[items[key] for key in keys], now=now, **page)
            for row in db.execute("SELECT t.status,count(*)" + source + where + " GROUP BY t.status", args):
                counts[row[0]] = row[1]
            if status == "active":
                where += " AND t.status IN (?,?,?,?,?)"
                args.extend(ACTIVE)
                total = sum(counts[s] for s in ACTIVE)
            elif status:
                where += " AND t.status=?"
                args.append(status)
                total = counts[status]
            else:
                total = sum(counts.values())
            found = False
            if anchor:
                record = db.execute("SELECT t.updated" + source + where + " AND t.id=?", (*args, anchor)).fetchone()
                offset = 0
                if record:
                    found = True
                    rank = db.execute("SELECT count(*)" + source + where + " AND (t.updated,t.id)>(?,?)",
                                      (*args, record[0], anchor)).fetchone()[0]
                    offset = rank // limit * limit
            rows = db.execute(_SELECT + where + " ORDER BY t.updated DESC,t.id DESC LIMIT ? OFFSET ?",
                              (*args, limit, offset)).fetchall()
            groups = _staff(db, rows)
        now = time.time()
        return dict(items=[_summary(r, groups, self.store.unscoped, now) for r in rows],
                    total=total, counts=counts, now=now, offset=offset, anchorFound=found)

    def _get(self, tid):
        row = self.db.execute(_SELECT + " WHERE t.id=?", (tid,)).fetchone()
        require(row, _NOT_FOUND)
        return row

    def _detail(self, tid):
        row = self._get(tid)
        now = time.time()
        groups = _staff(self.db, (row,))
        item = _summary(row, groups, self.store.unscoped, now)
        active = self.store.running.get(row["chat"])
        if active and active.id == tid and (active.terminal or active.final is not None or active.is_set()):
            item["actions"] = []
        logs = self.db.execute("""SELECT at,kind,code,status FROM task_events
            WHERE task=? ORDER BY seq DESC LIMIT 200""", (tid,)).fetchall()
        links = [dict(kind="agent", id=r["id"], title=public(r["staff_name"], 128)) for r in groups.get(tid, ())]
        for key in (row["parent"], row["successor"]):
            if key and (linked := self._row(key)):
                links.append(dict(kind="task", id=key, title=public(linked["name"], 128)))
        result = public(row["agent_result"], 4096)
        history = [_log(log) for log in reversed(logs)]
        if row["kind"] == "turn":
            data = self.db.execute("SELECT content FROM turns WHERE id=?", (tid,)).fetchone()
            if data:
                body = body_of(data)
                if amount := deliveries.count(body):
                    item["deliveryCount"] = amount
                    if body.get("state") != "done":
                        item["workerDeliveries"] = True
                result = public(body.get("answer") or body.get("proposed"), 8192)
                if not history:
                    history = _saved_logs(body)
        elif row["kind"] == "agent" and row["agent_state"] == "done" and result:
            owner = self.db.execute(deliveries._SELECT + " AND id=?", (row["chat"], row["turn"])).fetchone()
            ids = [it["id"] for it in deliveries._items(owner) if it.get("worker") == tid]
            if ids:
                # Older clients reserve deliveryCount for whole turns.
                item["deliveryIds"] = ids
        item.update(checkpoint=_checkpoint(row), logs=history,
                    links=links, result=result)
        return dict(task=item, now=now)

    def _receipt(self, device, req, digest):
        row = self.db.execute("SELECT digest,result FROM task_controls WHERE device=? AND request_id=?",
                              (device, req["requestId"])).fetchone()
        if row:
            require(row["digest"] == digest, "此请求编号已用于其他任务操作")
            return self._detail(row["result"])

    def _validate(self, row, req):
        action = req["action"]
        require(_version(row) == req["version"] and action in _actions(row), _CHANGED)
        if action != "continue" or _review(row):
            require(req.get("confirm") is True, _REVIEW)
        if action in ("continue", "retry"):
            if row["target"] in PEERS:
                require(row["binding"] and self._binding(row["target"]) == row["binding"], _UNBOUND)
            if row["device"] in PEERS and row["sender_binding"]:
                require(self._binding(row["device"]) == row["sender_binding"], _UNBOUND)

    def _queue_action(self, row, action, checked):
        from ..conversations.store import _pending_body
        cid, tid = row["chat"], row["id"]
        current = self.db.execute("SELECT * FROM outbox WHERE chat=? AND id=?", (cid, tid)).fetchone()
        require(current and current["status"] == "queued", _CHANGED)
        if action == "cancel":
            self.db.execute("DELETE FROM outbox WHERE id=?", (tid,))
            self.dequeue(tid)
            return None, _pending_body(current, display=True)["files"]
        if action == "pause":
            self.db.execute("UPDATE outbox SET paused=1 WHERE chat=? AND status='queued'", (cid,))
        else:
            require(current == checked and not row["submitted"], _CHANGED)
            active = self.store._check_turn(cid, row["head"])
            if not active:
                return self.store._next_job(cid, current), []
            require(not active.is_set(), _CHANGED)
            self.db.execute("UPDATE outbox SET paused=0 WHERE id=?", (tid,))
        self.queue_changed(cid)
        return None, []

    def _mutate(self, device, req, authorize, on_accept):
        require(set(req) <= {"action", "id", "version", "requestId", "confirm"}
                and type(req.get("confirm", False)) is bool)
        validate_request_id(req.get("requestId"))
        validate_request_id(req.get("version"))
        digest = hashlib.sha256(json.dumps(req, sort_keys=True).encode()).digest()
        tid, action = req["id"], req["action"]
        store = self.store
        probe = checked = outcome = None
        with store.lock:
            if authorize:
                authorize()
            if prior := self._receipt(device, req, digest):
                return prior
            row = self._get(tid)
            self._validate(row, req)
            cid = row["chat"]
            if row["kind"] == "turn" and row["submitted"] and action in ("retry", "continue"):
                probe = self._probe(row)
        # Do not hold the Store lock while checking attachments or querying
        # remote history. Recheck the exact version and grant before mutation.
        if probe:
            outcome = self._inspect(probe)
        elif row["kind"] == "queued" and action == "continue":
            checked = store._checked_pending(cid, tid)

        job = stop = None
        cleanup = []
        result = tid
        with store.lock:
            if authorize:
                authorize()
            if prior := self._receipt(device, req, digest):
                return prior
            require(not self.closed.is_set(), _CHANGED)
            with self._write():
                row = self._get(tid)
                self._validate(row, req)
                if row["kind"] == "queued":
                    job, cleanup = self._queue_action(row, action, checked)
                elif action in ("pause", "cancel"):
                    if row["head"] == tid:
                        stop = store._check_turn(cid, tid)
                    if stop:
                        require(not stop.is_set(), _CHANGED)
                        self._intent(row, action)
                    else:
                        status = "paused" if action == "pause" else "cancelled"
                        self._transition(row, status, status)
                        if row["head"] == tid:
                            store._pause(cid)
                else:
                    if probe:
                        require(self._probe(row) == probe, _CHANGED)
                        if outcome:
                            row = self._apply_inspection(row, outcome)
                        elif callable(getattr(store.engine, "inspect_turn", None)):
                            raise ValueError(_UNCERTAIN)
                    if row["status"] != "completed":
                        job = self._followup(row, device)
                        result = job[0]
                    # A verified completion also needs a durable phone receipt,
                    # even though no successor was submitted.
                    if on_accept is not None:
                        on_accept(self.db, cid, result)
                self.db.execute("INSERT INTO task_controls VALUES(?,?,?,?)",
                                (device, req["requestId"], digest, result))
            if stop:
                stop.set()
            if job:
                store._launch(cid, job)
            else:
                store.tick()
            response = self._detail(result)
        if cleanup:
            store._discard_uploads(tid, cleanup)
        return response

    def handle(self, device, req, *, authorize=None, on_accept=None):
        require(device in ("mac", "windows", "dev", *MOBILE) and isinstance(req, dict))
        require(device not in MOBILE or callable(authorize), "消息渠道绑定已失效")
        action = req.get("action")
        require(action in ("list", "detail", "pause", "continue", "cancel", "retry"))
        if action != "list":
            validate_request_id(req.get("id"))
        if action == "list" and "includeRuns" in req:
            # Older clients and the two chat channels retain a task-only projection.
            # Use exactly the workflow reader's registration checks on either side
            # of the potentially long, lock-free SQLite read.
            req = req.copy()
            require(req.pop("includeRuns") is True and device in PEERS and callable(authorize), _QUERY)
            with self.store.lock:
                service = getattr(self.store, "workflows", None)
                require(service is not None, _QUERY)
                owner = service._viewer(device, authorize)[1][device]
            page = self._list(req, include_runs=True)
            with self.store.lock:
                require(self.store.workflows is service and
                        service._viewer(device, authorize)[1][device] == owner, "设备授权已失效")
            return page
        if action in ("list", "detail"):
            with self.store.lock:
                if authorize:
                    authorize()
                if action == "detail":
                    require(set(req) == {"action", "id"})
                    return self._detail(req["id"])
            return self._list(req)
        return self._mutate(device, req, authorize, on_accept)
