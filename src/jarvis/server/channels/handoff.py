"""Owner-selected desktop conversations and explicitly approved phone relays."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re

from . import _mobile_relay as relay, _phone_retry as retry, phone_questions as questions
from .phone_questions import PhoneError, check


COMMAND = 4
HELP = ("手机接续桌面对话\n"
        "/任务 或 /tasks 查看进行中的任务。桌面待发消息请在桌面端核对\n"
        "/对话 或 /chats 查看桌面对话，可在命令后加页码\n"
        "/切换 标题 或 /接管 #编号 进入对话（/switch、/takeover）\n"
        "/继续 要求 或 /continue 继续当前对话，也可直接发送文字\n"
        "/恢复 或 /resume 核对并继续已暂停的任务\n"
        "/状态 失败任务 查看当前对话的最新失败主任务\n"
        "/状态 重试任务 核对尚未提交的失败任务，按提示确认。/重试 仍用于附件\n"
        "/问题 或 /question 查看提问\n"
        "/选择 问题码 编号 或 /回答 问题码 文字（/choose、/answer）\n"
        "/默认 或 /default 回到原手机对话\n" + relay.HELP + "\n"
        "/status、/result、/stop、/new、/help 同样可用。")
STALE = "对话已更新、已归档或无法访问。请发送 /对话 重新选择，或发送 /默认。"
BUSY = "正在切换对话，这条消息未执行。请等切换确认后重新发送。"
UNBOUND = "任务的设备或接管授权已变化，无法自动继续。请在桌面端核对这轮任务。"
WAITING = ("这条消息未执行，也未排队。发送 /问题 查看问题和回答格式。"
           "若问题来自桌面端的新任务，请先发送 /对话 接管该轮任务。")
_LEGACY = {"/help": "/帮助", "/status": "/状态", "/stop": "/停止", "/result": "/结果", "/new": "/新对话"}
_ACTIONS = {
    **relay.ACTIONS,
    "/任务": "tasks", "/tasks": "tasks",
    "/对话": "chats", "/chats": "chats",
    "/切换": "switch", "/接管": "switch", "/switch": "switch", "/takeover": "switch",
    "/默认": "default", "/default": "default",
    "/继续": "continue", "/continue": "continue",
    "/恢复": "resume", "/resume": "resume",
    "/问题": "question", "/question": "question",
    "/选择": "choose", "/choose": "choose",
    "/回答": "answer", "/answer": "answer",
}
_STATUS = {"running": "执行中", "waiting_user": "待回答或核对", "waiting_device": "等待设备",
           "paused": "已暂停", "queued": "排队中", "failed": "未完成", "completed": "已完成",
           "cancelled": "已取消", "done": "已完成", "error": "未完成", "stopped": "已停止",
           "unbound": "授权已变化"}
_DEVICES = {"windows": "Windows", "mac": "Mac", "server": "服务器"}
_SIZE = 8

# Forks retain the desktop turn's device and content, including phone
# answers, but assign new turn IDs without copying the owner's receipts.
# Restrict the JSON inspection to branches. Ordinary chats use only indexes.
_UNOWNED_BRANCH = """
    SELECT 1 FROM branches b JOIN turns x ON x.chat=b.chat
    LEFT JOIN channel_dispatch d ON d.turn=x.id
    WHERE b.chat=c.id AND d.turn IS NULL AND x.device IN ('windows','mac')
      AND CASE WHEN NOT json_valid(x.content) THEN 1 ELSE
        EXISTS(SELECT 1 FROM json_each(x.content,'$.replies') a
               WHERE CASE WHEN a.type='object' THEN json_extract(a.value,'$.device') END
                     IN ('dingtalk','weixin'))
        OR EXISTS(SELECT 1 FROM json_each(x.content,'$.steers') a
                  WHERE CASE WHEN a.type='object' THEN json_extract(a.value,'$.device') END
                        IN ('dingtalk','weixin'))
      END
"""


def classic(text):
    return _LEGACY.get(text.casefold(), text)


def command(text):
    parts = text.split(None, 1)
    if len(parts) == 2 and parts[0] == "/状态":
        sub = parts[1].split(None, 1)
        if sub and sub[0] in retry.ACTIONS:
            return retry.ACTIONS[sub[0]], sub[1] if len(sub) == 2 else ""
    verb = _ACTIONS.get(parts[0].casefold()) if parts else None
    if verb not in relay.ACTIONS.values() and relay.contains_code(text):
        return "relay_invalid", ""
    return verb, parts[1] if len(parts) == 2 else ""


def prepare(db):
    # Keep a tombstone on deletion or archival. A later prompt must not
    # silently land in the default conversation, even after unarchiving.
    db.execute("""CREATE TABLE IF NOT EXISTS channel_focus(
        channel TEXT PRIMARY KEY, peer TEXT NOT NULL, generation TEXT NOT NULL, ticket TEXT NOT NULL,
        chat TEXT UNIQUE REFERENCES chats(id) ON DELETE SET NULL,
        turn TEXT REFERENCES turns(id) ON DELETE SET NULL, target TEXT NOT NULL, binding TEXT NOT NULL)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS release_channel_focus AFTER UPDATE OF archived ON chats
        WHEN NEW.archived=1 BEGIN
            UPDATE channel_focus SET chat=NULL,turn=NULL WHERE chat=NEW.id;
        END""")
    db.execute("""CREATE TABLE IF NOT EXISTS channel_dispatch(
        turn TEXT PRIMARY KEY REFERENCES turns(id) ON DELETE CASCADE, channel TEXT NOT NULL,
        peer TEXT NOT NULL, generation TEXT NOT NULL, ticket TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS channel_resolution(
        turn TEXT PRIMARY KEY REFERENCES turns(id) ON DELETE CASCADE, proof BLOB NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS by_phone_recent ON chats(updated DESC,id) WHERE archived=0")
    relay.prepare(db)


def review_focus(db, channel):
    # Revalidate a pre-upgrade selection before publishing the live binding.
    # Copied turn prefixes are immutable, so this check need not parse the
    # branch on each status poll. Keep a tombstone to prevent fallback.
    db.execute(f"""
        UPDATE channel_focus SET chat=NULL,turn=NULL WHERE channel=? AND EXISTS(
            SELECT 1 FROM chats c WHERE c.id=channel_focus.chat AND EXISTS({_UNOWNED_BRANCH}))
    """, (channel,))


def _label(text):
    # Keep copied titles from injecting line breaks or directional controls
    # into the list of commands and selectors.
    from ..tasks.journal import public
    return "".join(ch for ch in " ".join(public(text, 76).split()) if ch.isprintable())


def _title(row):
    return f"#{row['turn'][:8]} 「{_label(row['title'])}」"


def _paged(lines, page, command):
    result = "\n".join(lines[:_SIZE])
    if len(lines) > _SIZE:
        result += f"\n下一页  /{command} {page + 1}"
    return result


@dataclass
class Reply:
    text: str
    switched: bool = False
    watch: tuple[str, str] | None = None
    question: str = ""
    route: str | None = None


class Handoff:
    """Methods touching the shared conversation database run under Store.lock."""

    def __init__(self, session, generation, live):
        self.session, self.store = session, session.store
        self.channel, self.generation, self.live = session._channel, generation, live
        prepare(self.store.db)

    def authorize(self, peer):
        check(peer and self.store.channel_peers.get(self.channel) == peer
              and getattr(self.store, "channel_generations", {}).get(self.channel, "") == self.generation
              and (self.live is None or self.live()), "手机绑定已变化，请重新连接。")

    def focus(self, peer):
        row = self.store.db.execute("""
            SELECT chat,turn,ticket,target,binding FROM channel_focus WHERE channel=? AND peer=? AND generation=?
        """, (self.channel, peer, self.generation)).fetchone()
        return relay.resolve(self.store, self.channel, peer, self.generation, row)

    def _binding(self, target):
        if target not in ("mac", "windows"):
            return ""
        host = getattr(self.store, "resources", None)
        try:
            identity = host.binding(target) if host else ""
        except (OSError, ValueError):
            identity = ""
        check(isinstance(identity, str) and re.fullmatch("[0-9a-f]{64}", identity),
              "目标设备已解绑，请在桌面端核对设备。")
        return identity

    def _bound(self, focus):
        check(focus and self._binding(focus["target"]) == focus["binding"],
              "目标设备绑定已变化，请核对后重新选择对话。")

    def selected(self, peer):
        focus = self.focus(peer)
        if focus:
            self.authorize(peer)
            check(focus["chat"] and focus["turn"] and self.store._head_id(focus["chat"]) == focus["turn"],
                  relay.EXPIRED if relay.is_route(focus["ticket"]) else STALE)
            self._bound(focus)
        return focus

    def route(self, peer):
        row = self.selected(peer)
        return row["ticket"] + ":" + row["turn"] if row else None

    def release(self, peer):
        retry.clear(self.store, self.channel)
        relay.retire(self.store)
        return self.store.db.execute("DELETE FROM channel_focus WHERE channel=? AND peer=? AND generation=?",
                                     (self.channel, peer, self.generation)).rowcount

    def bind(self, db, peer, route, chat, turn):
        # Same transaction as the exact Store.send receipt. The candidate
        # turn is already the new head, so compare the previous ticket here.
        retry.clear(self.store, self.channel)
        ticket = ""
        if route:
            ticket, previous = route.split(":")
            focus = self.focus(peer)
            self._bound(focus)
            if relay.is_route(ticket):
                check((focus["ticket"], focus["chat"], focus["turn"]) == (ticket, chat, previous), relay.EXPIRED)
                relay.advance(db, ticket, chat, previous, turn)
            else:
                check(db.execute("""
                    UPDATE channel_focus SET turn=? WHERE channel=? AND peer=? AND generation=?
                    AND ticket=? AND chat=? AND turn=?
                """, (turn, self.channel, peer, self.generation, ticket, chat, previous)).rowcount, STALE)
        else:
            check(not self.focus(peer), STALE)
        db.execute("INSERT INTO channel_dispatch(turn,channel,peer,generation,ticket) VALUES(?,?,?,?,?)",
                   (turn, self.channel, peer, self.generation, ticket))

    def _rows(self, peer, where, params, limit, offset=0):
        # A desktop may also have replied in this owner's original phone
        # chat. Require a desktop turn and proof for every mobile contribution,
        # including answers on a desktop turn and legacy pre-handoff receipts.
        # Forked mobile turns have no receipt and therefore cannot qualify.
        return self.store.db.execute(f"""
            SELECT c.id AS chat,c.title,c.status,t.id AS turn,c.project,p.name AS project_name,c.target
            FROM chats c JOIN projects p ON p.id=c.project JOIN turns t ON t.id=(
                SELECT id FROM turns WHERE chat=c.id ORDER BY created DESC,rowid DESC LIMIT 1
            ) WHERE c.archived=0 AND {where}
            AND EXISTS(SELECT 1 FROM turns WHERE chat=c.id AND device IN ('windows','mac'))
            AND NOT EXISTS({_UNOWNED_BRANCH})
            AND NOT EXISTS(SELECT 1 FROM channel_focus f WHERE f.chat=c.id
                           AND (f.channel<>? OR f.peer<>? OR f.generation<>?))
            AND NOT EXISTS(SELECT 1 FROM turns x LEFT JOIN channel_dispatch d ON d.turn=x.id
                WHERE x.chat=c.id AND (
                    (d.turn IS NOT NULL AND (d.channel<>? OR d.peer<>? OR d.generation<>?))
                    OR (d.turn IS NULL AND x.device NOT IN ('windows','mac') AND NOT EXISTS(
                        SELECT 1 FROM {self.session._table} r WHERE r.turn=x.id AND r.chat=x.chat
                        AND r.peer=? AND x.device=?))))
            ORDER BY c.updated DESC,c.id LIMIT ? OFFSET ?
        """, (*params, self.channel, peer, self.generation, self.channel, peer, self.generation,
              peer, self.channel, limit, offset)).fetchall()

    def _resolve(self, peer, name):
        check(name, "请发送 /切换 对话标题 或 /接管 #编号。发送 /对话 查看列表。")
        if re.fullmatch(r"#[0-9a-fA-F]{8,32}", name):
            rows = self._rows(peer, "substr(t.id,1,?)=?", (len(name) - 1, name[1:].lower()), 2)
            if len(rows) > 1:
                choices = "\n".join(self._describe(row) + "\n/接管 #" + row["turn"] for row in rows)
                raise PhoneError("短编号重复，请使用完整编号。\n" + choices)
        else:
            rows = self._rows(peer, "c.title=?", (name,), 2)
        check(rows, "未找到可接管的对话。请发送 /对话 核对标题和编号。")
        check(len(rows) == 1, "有多个同名对话。请发送 /对话，再用 /接管 #编号 选择。")
        return rows[0]

    def _describe(self, row):
        project = "" if row["project"] == self.store.unscoped else " · " + _label(row["project_name"])
        target = _DEVICES.get(row["target"])
        device = " · 目标 " + target if target else ""
        active = self.store.running.get(row["chat"])
        state = self.task_state(row["chat"], row["turn"], display=True) or row["status"]
        if active and active.pending_question():
            state = "waiting_user"
        return _title(row) + " " + _STATUS.get(state, "未知") + project + device

    def heading(self, peer):
        focus = self.selected(peer)
        if focus:
            chat = self.store._chat(focus["chat"])
            return f"#{focus['turn'][:8]} 「{_label(chat['title'])}」\n"
        return ""

    def task_state(self, cid, tid, *, display=False):
        # Store may have sealed an interrupted turn as 'stopped' while the
        # task center still owns its deferred restart or a result review.
        if self.store._has_table("task_center"):
            row = self.store.db.execute("SELECT status,code,control,device,submitted FROM task_center "
                                        "WHERE id=? AND chat=? AND kind='turn'",
                                        (tid, cid)).fetchone()
            if not row:
                return None
            state = row["status"]
            if display and state in ("queued", "waiting_device", "waiting_user"):
                # A lost selection can precede Task Center's transition to
                # 'unbound'. Only the original dispatch can still be woken.
                if (row["code"] == "unbound" or row["control"] == "changed"
                        or (state in ("queued", "waiting_device") and row["device"] == self.channel
                            and not row["submitted"] and not self.session.deferred_authorized(cid, tid))):
                    return "unbound"
            return state

    def _question(self, cid, tid):
        active = self.store.running.get(cid)
        return active.pending_question() if active and active.id == tid else None

    def notice(self, peer, cid, tid):
        self.authorize(peer)
        current = self.session._current(peer)
        if current and tuple(current) == (cid, tid):
            question = self._question(cid, tid)
            if question:
                focus = self.focus(peer)
                ticket = focus["ticket"] if focus else ""
                return question["id"], questions.render(peer, ticket, cid, tid, question)

    def plan(self, peer, verb, args):
        """Capture identifiers on receipt. Never resolve a mutable title on retry."""
        with self.store.lock:
            self.authorize(peer)
            if verb.startswith("relay_"):
                return relay.plan(self, peer, verb, args)
            if verb in ("tasks", "chats"):
                check(not args or re.fullmatch("[1-9][0-9]{0,4}", args), "请在命令后填写有效页码。")
                return dict(action=verb, page=int(args or 1))
            if verb == "switch":
                row = self._resolve(peer, args)
                return dict(action=verb, chat=row["chat"], turn=row["turn"], title=row["title"],
                            binding=self._binding(row["target"]))
            if verb == "default":
                check(not args, "返回默认对话请发送 /默认。")
                return dict(action=verb)
            current = self.session._current(peer)
            check(current, "当前还没有对话。发送 /对话 选择，或直接发送消息开启新对话。")
            cid, tid = current
            route = self.route(peer)
            plan = dict(action=verb, chat=cid, turn=tid, route=route)
            if verb in retry.ACTIONS.values():
                check(not relay.is_route(route), "转接对话请在原渠道或桌面端核对失败任务。")
                plan["confirmation"] = retry.confirmation(verb, args)
                retry.Review(self, peer, plan).owned(tid)
            elif verb in ("answer", "choose"):
                question = self._question(cid, tid)
                plan["response"] = questions.prepare(peer, (route or "").partition(":")[0], cid, tid,
                                                     question, verb, args)
                plan["form"] = questions.signature(question)
            elif verb == "question":
                check(not args, "查看当前问题请发送 /问题。")
            elif verb == "resume":
                parts = args.casefold().split()
                check(not parts or (len(parts) == 2 and re.fullmatch(r"#[0-9a-f]{10}", parts[0])
                                    and parts[1] in ("确认", "confirm")),
                      "请先发送 /恢复 核对任务，再按提示确认。")
                plan["confirmation"] = parts[0] if parts else ""
            return plan

    def _tasks(self, peer, page, authorize):
        # Tasks owns the state machine. Keep its call outside Store.lock.
        # Filter before exposing titles, counts or selectors.
        lines, seen = [], set()
        skip, offset = (page - 1) * _SIZE, 0
        tasks = self.store.tasks
        check(tasks, "任务中心暂时不可用。请发送 /对话 查看桌面对话。")
        while len(lines) <= _SIZE:
            result = tasks.handle(self.channel, dict(action="list", status="active", offset=offset, limit=50),
                                  authorize=authorize)
            with self.store.lock:
                authorize()
                current = self.session._default(peer)
                eligible = {}
                for item in result["items"]:
                    if item.get("kind") == "queued" and item.get("device") not in ("windows", "mac"):
                        continue
                    key = item.get("id", item["turn"])
                    if key in seen:
                        continue
                    seen.add(key)
                    if item["chat"] not in eligible:
                        eligible[item["chat"]] = self._rows(peer, "c.id=?", (item["chat"],), 1)
                    rows = eligible[item["chat"]]
                    if rows:
                        if item["turn"] and item["turn"] != rows[0]["turn"]:
                            continue
                        label = _title(rows[0])
                    elif current and (current["chat"], current["turn"]) == (item["chat"], item["turn"]):
                        label = "默认对话"
                    else:
                        continue
                    if skip:
                        skip -= 1
                        continue
                    state = _STATUS.get(item["status"], "未知")
                    if (item.get("kind") == "turn" and item["status"] in ("queued", "waiting_device", "waiting_user")
                            and self.task_state(item["chat"], item["turn"], display=True) == "unbound"):
                        state = _STATUS["unbound"]
                    if item.get("kind") == "queued":
                        state = "桌面待发消息 · " + state + "（请在桌面端核对）"
                    elif item.get("kind") == "agent":
                        state = "子任务 · " + state
                    role = _DEVICES.get(item.get("role"))
                    device = " · " + role if role else ""
                    progress = item.get("progress")
                    if progress:
                        state += f" {progress['done']}/{progress['total']}"
                    name = _label(item["name"])
                    lines.append(f"{label} {state}{device} · {name}")
                    if len(lines) > _SIZE:
                        break
            offset += len(result["items"])
            if not result["items"] or offset >= result["total"]:
                break
        if not lines:
            return Reply("本页没有可接续的任务。")
        return Reply(_paged(lines, page, "任务") + "\n发送 /接管 #编号 或 /默认。")

    def _switch(self, peer, rid, plan):
        cid, tid = plan["chat"], plan["turn"]
        rows = self._rows(peer, "c.id=? AND t.id=? AND c.title=?", (cid, tid, plan["title"]), 1)
        check(rows, STALE)
        target = rows[0]["target"] or "auto"
        check(self._binding(target) == plan["binding"], STALE)
        active = self.store.running.get(cid)
        state = self.task_state(cid, tid, display=True)
        watch = (cid, tid) if state != "unbound" and (
            (active and active.id == tid) or state in ("queued", "waiting_device")) else None
        prior = self.focus(peer)
        if watch and prior and (prior["chat"], prior["turn"]) == watch and prior["binding"] == plan["binding"]:
            # Refreshing the reply hook for a waiting job must not invalidate
            # the generation that the task center verifies before submission.
            rid = prior["ticket"]
        self.store.db.execute("""
            INSERT INTO channel_focus(channel,peer,generation,ticket,chat,turn,target,binding)
                VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(channel) DO UPDATE SET peer=excluded.peer,generation=excluded.generation,
                ticket=excluded.ticket,chat=excluded.chat,turn=excluded.turn,
                target=excluded.target,binding=excluded.binding
        """, (self.channel, peer, self.generation, rid, cid, tid, target, plan["binding"]))
        retry.clear(self.store, self.channel)
        relay.retire(self.store)
        self.store.tick()
        text = "已接管 " + self._describe(rows[0])
        notice = self.notice(peer, cid, tid)
        if notice:
            text += "\n" + notice[1]
        elif state == "unbound":
            text += "\n" + UNBOUND
        elif state in ("queued", "waiting_device"):
            text += "\n发送 /状态 查看进度，或发送 /停止 取消任务。"
        elif state == "failed":
            text += "\n发送 /状态 失败任务 查看任务编号和重试条件。"
        elif state in ("paused", "waiting_user"):
            text += "\n发送 /恢复 核对任务后继续。"
        elif self.store.db.execute("SELECT 1 FROM outbox WHERE chat=? AND paused=1 LIMIT 1", (cid,)).fetchone():
            text += "\n有已暂停的待发消息，请在桌面端核对队列后继续。"
        else:
            text += "\n发送 /结果 查看答复，或直接发消息继续。"
        return Reply(text + "\n发送 /默认 返回原手机对话。", switched=True,
                     watch=watch, question=notice[0] if notice else "", route=rid + ":" + tid)

    def _resume(self, peer, rid, plan, authorize):
        """Use the same transactional receipt for continue and guarded retry."""
        review = retry.Review(self, peer, plan) if plan["action"] in retry.ACTIONS.values() else None
        cid, tid, route = plan["chat"], plan["turn"], plan["route"]
        tasks = self.store.tasks
        check(tasks, "任务中心暂时不可用，请稍后重试。")
        changed = retry.EXPIRED if review else "任务状态已变化。请重新发送 /恢复 核对任务。"

        def bound():
            authorize()
            current = self.session._current(peer)
            check(current and tuple(current) == (cid, tid) and self.route(peer) == route
                  and self.store._head_id(cid) == tid, STALE)

        scope = (self.channel, peer, self.generation, cid, tid, route or "", rid, plan["confirmation"])
        if review:
            scope = ("phone-retry-v1", *scope)
        proof = hashlib.sha256("\0".join(scope).encode()).digest()

        def bind(db, chat, turn):
            authorize()
            check(chat == cid, STALE)
            if review:
                check(turn != tid, changed)
                review.check(accepting=True)
            if turn == tid:
                # In-place recovery owns no new dispatch.
                bound()
            else:
                self.session.record(db, peer, rid, route, chat, turn)
            # Bind the approval to the *source* in the task-control transaction.
            # A successor may itself be paused and require another confirmation.
            db.execute("INSERT INTO channel_resolution(turn,proof) VALUES(?,?)", (tid, proof))

        # A crash between Store commit and channel-queue commit must recover
        # the already accepted successor without launching a second one.
        with self.store.lock:
            authorize()
            old = plan["confirmation"] and self.store.db.execute(f"""
                SELECT r.turn,s.proof FROM {self.session._table} r
                JOIN channel_dispatch d ON d.turn=r.turn AND d.peer=r.peer
                JOIN task_controls c ON c.device=d.channel AND c.request_id=r.request_id AND c.result=r.turn
                JOIN task_center t ON t.id=? AND t.chat=r.chat AND t.successor=r.turn
                LEFT JOIN channel_resolution s ON s.turn=t.id
                WHERE r.request_id=? AND r.peer=? AND r.chat=? AND d.channel=? AND d.generation=? AND d.ticket=?
            """, (tid, rid, peer, cid, self.channel, self.generation, (route or "").partition(":")[0])).fetchone()
            if old:
                # Older servers recorded only the task control and successor.
                check(old["proof"] == proof or not review and old["proof"] is None, changed)
                if review:
                    review.owned(old["turn"])
                return self._resumed(peer, cid, old["turn"])
            if not review and plan["confirmation"] and self.store.db.execute("""
                SELECT 1 FROM channel_resolution r JOIN task_controls c ON c.result=r.turn
                WHERE r.turn=? AND r.proof=? AND c.device=? AND c.request_id=?
            """, (tid, proof, self.channel, rid)).fetchone():
                bound()
                return self._resumed(peer, cid, tid)

            task = tasks.handle(self.channel, dict(action="detail", id=tid), authorize=bound)["task"]
            check(task["chat"] == cid and task["turn"] == tid and task["kind"] == "turn", STALE)
            if review:
                review.owned(tid)
                message = review.prepare(task, _label(task["name"]))
                if message is not None:
                    return Reply(message)
        if review:
            return self._apply_control(peer, rid, task, bound, bind, authorize, review)
        if "continue" not in task["actions"]:
            check(not plan["confirmation"], changed)
            with self.store.lock:
                bound()
                if self.task_state(cid, tid, display=True) == "unbound":
                    return Reply(UNBOUND)
            return Reply("当前状态为" + _STATUS.get(task["status"], "未知") +
                         "。暂时不能恢复，请发送 /状态 查看进度，或在桌面端核对任务。")
        scope = (peer, self.generation, cid, tid, route or "", task["version"])
        code = "#" + hashlib.sha256(":".join(scope).encode()).hexdigest()[:10]
        if not plan["confirmation"]:
            warning = _label(task.get("checkpoint", ""))
            if task["review"]:
                warning += "。请先确认已有结果，避免重复执行。"
            name = _label(task["name"])
            return Reply(f"将继续「{name}」。\n{warning}\n确认后发送 /恢复 {code} 确认")
        check(plan["confirmation"] == code, changed)
        return self._apply_control(peer, rid, task, bound, bind, authorize)

    def _apply_control(self, peer, rid, task, bound, bind, authorize, review=None):
        def guard():
            bound()
            if review:
                review.check()

        cid = task["chat"]
        request = dict(action="retry" if review else "continue", id=task["turn"],
                       version=task["version"], requestId=rid, confirm=True)
        try:
            result = self.store.tasks.handle(self.channel, request, authorize=guard, on_accept=bind)["task"]
        except PhoneError:
            raise
        except ValueError:
            if review:
                raise PhoneError("无法确认重试结果。请发送 /状态 或在桌面端按编号核对。") from None
            raise PhoneError("未能确认恢复结果，未自动重试。请发送 /状态 或在桌面端核对。") from None
        with self.store.lock:
            authorize()
            check(result["chat"] == cid, STALE)
            if review:
                review.owned(result["turn"])
            return self._resumed(peer, cid, result["turn"])

    def _resumed(self, peer, cid, new):
        current = self.session._current(peer)
        check(current and tuple(current) == (cid, new), STALE)
        status = self.task_state(cid, new)
        state = _STATUS.get(status, "未知")
        active = self.store.running.get(cid)
        watch = (cid, new) if (active and active.id == new) or status in ("waiting_device", "queued", "completed") else None
        return Reply(f"任务状态为{state}。发送 /结果 查看答复。", switched=True, watch=watch,
                     route=self.route(peer))

    def execute(self, peer, rid, plan, fresh):
        def authorize():
            self.authorize(peer)
            check(fresh(), "这条命令已过期，请重新发送。")

        action = plan["action"]
        if action == "tasks":
            return self._tasks(peer, plan["page"], authorize)
        if action == "resume" or action in retry.ACTIONS.values():
            return self._resume(peer, rid, plan, authorize)
        with self.store.lock:
            authorize()
            if action == "blocked":
                return Reply(plan["error"])
            if action in relay.ACTIONS.values():
                with self.store._interactive_write(reject=False), self.store.db:
                    self.store.db.execute("BEGIN IMMEDIATE")
                    text, route = relay.execute(self, peer, rid, plan)
                    authorize()
                if route or action == "relay_cancel":
                    retry.clear(self.store, self.channel)
                    self.store.tick()
                return Reply(text, switched=bool(route), route=route)
            if action == "chats":
                page = plan["page"]
                rows = self._rows(peer, "1", (), _SIZE + 1, (page - 1) * _SIZE)
                if not rows:
                    return Reply("本页没有可接管的桌面对话。")
                text = _paged([self._describe(row) for row in rows], page, "对话")
                return Reply(text + "\n发送 /接管 #编号 或 /切换 对话标题。")
            if action == "switch":
                with self.store._interactive_write(reject=False):
                    return self._switch(peer, rid, plan)
            if action == "default":
                with self.store._interactive_write(reject=False):
                    if self.release(peer):
                        self.store.tick()
                current = self.session._default(peer)
                if current:
                    title = _label(self.store._chat(current["chat"])["title"])
                    return Reply(f"已回到默认手机对话「{title}」。", switched=True)
                return Reply("已回到默认模式，下条消息将开启手机对话。", switched=True)
            cid, tid = plan["chat"], plan["turn"]
            current = self.session._current(peer)
            check(current and tuple(current) == (cid, tid) and self.route(peer) == plan["route"], STALE)
            if action == "question":
                if self.session.relay_followup(peer, cid, tid):
                    return Reply(relay.FOLLOWUP)
                notice = self.notice(peer, cid, tid)
                return Reply(notice[1] if notice else "当前没有等待回答的问题。")
            check(action in ("answer", "choose"), STALE)
            question = self._question(cid, tid)
            response = plan["response"]
            check(question and question["id"] == response["id"] and response["chat"] == cid
                  and plan.get("form") == questions.signature(question), questions.EXPIRED)
            if plan["route"]:
                # A desktop-authored turn can contain an answer submitted by
                # this phone without changing turns.device. Reserve it before
                # Store.answer commits either the RPC receipt or the steer.
                with self.store._interactive_write(reject=False):
                    self.store.db.execute("""
                        INSERT OR IGNORE INTO channel_dispatch(turn,channel,peer,generation,ticket)
                        VALUES(?,?,?,?,?)
                    """, (tid, self.channel, peer, self.generation, plan["route"].partition(":")[0]))
            try:
                self.store.answer(dict(response, expectedTurn=tid), self.channel)
            except ValueError:
                raise PhoneError("未能提交回答。请发送 /问题 核对后重试。") from None
            return Reply("回答已提交。发送 /状态 查看进度。")
