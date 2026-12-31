"""Private channel queues. Each connection owns its own SQLite file and worker."""

import hashlib
import json
import os
import sqlite3
import stat
import threading
import time
from functools import cached_property

from . import _mobile_relay as relay, _phone_retry as retry, handoff, mobile, notices
from .phone_questions import PhoneError
from .session import ConversationChanged, Session, SessionBusy, set_peer
from ...resources.protocol import ResourceError


_HELP = ("直接发文字开始工作，后续消息会在同一对话里依次处理。\n"
         "/状态 查看进度\n/停止 停止当前任务并取消排队\n/结果 取回最近一次答复\n"
         "/新对话 开启新对话\n/文件 查看手机文件收发与 AI 附件用法\n/帮助 查看这些命令\n\n"
         + handoff.HELP)
_COMMANDS = {"/帮助", "/状态", "/停止", "/结果", "/新对话"}
_QUESTION_BLOCKED = 2  # Internal reply only. Never store the attempted answer.


def identity(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True).encode()).hexdigest()[:32]


def _database(path):
    # Reply tokens are short-lived credentials. Keep them out
    # of chat history and erase each one as soon as its delivery is claimed.
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(path.lstat(), info)
                or (os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
            raise PermissionError
    finally:
        os.close(fd)
    return sqlite3.connect(path, check_same_thread=False, timeout=1)


class Gateway:
    """Submit authenticated messages, then return each exact turn to its sender."""

    def __init__(self, root, store, on_state, stop, *, channel, generation, peer, reply, valid,
                 send_notice=None, media=None):
        if channel not in ("dingtalk", "weixin") or (channel == "weixin" and not peer):
            raise ValueError
        self.path = root / (channel + ".db")
        self.store, self.report, self.stop = store, on_state, stop
        self.channel, self.generation, self.peer = channel, generation, peer
        self.reply, self.valid = reply, valid
        self.media = media
        self.inbox = mobile.Inbox(self)
        self.notices = notices.Delivery(self, send_notice or self._send_notice, self._direct_replies)
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self._stop_waiting = threading.Event()
        self.receipts = threading.Event()
        self.delivered = threading.Condition(self.lock)
        self.announcing = None
        self.closed = threading.Event()
        self.worker = threading.Thread(target=self.work, name=channel + "-replies", daemon=True)
        self.announcer = threading.Thread(target=self._announce, name=channel + "-receipts", daemon=True)

    def __enter__(self):
        self.db = _database(self.path)
        try:
            self._prepare(self.db)
            self.notices.thread.start()
            self.announcer.start()
            self.worker.start()
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *exc):
        self.closed.set()
        self.wake.set()
        self.receipts.set()
        self.notices.wake.set()
        for thread in (self.worker, self.announcer, self.notices.thread):
            if thread.ident is not None:
                thread.join()
        self.db.close()
        self.notices.retire()
        self.inbox.cache.clear()

    def _send_notice(self, hook, expires, text):
        return "accepted" if self.reply(hook, expires, text) else "uncertain"

    def _direct_replies(self):
        """Called under the gateway lock. A pending processing receipt goes first."""
        if self.announcing or self.db.execute("SELECT 1 FROM pending WHERE receipt_pending LIMIT 1").fetchone():
            return None
        # Detached turns still receive a final reply, but no longer relay forms.
        return {(row["turn"], "" if row["detached"] else None)
                for row in self.db.execute("SELECT turn,hook,expires,detached FROM pending WHERE turn IS NOT NULL")
                if self.valid(row["hook"], row["expires"])}

    def _prepare(self, db):
        db.row_factory = sqlite3.Row
        db.executescript("""
            PRAGMA secure_delete=ON;
            CREATE TABLE IF NOT EXISTS binding(generation TEXT PRIMARY KEY, peer TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS seen(rid TEXT PRIMARY KEY, received INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS pending(
                rid TEXT PRIMARY KEY, body TEXT, command INTEGER, hook TEXT, expires INTEGER,
                chat TEXT, turn TEXT, notified INTEGER DEFAULT 0, question_ids TEXT, detached INTEGER DEFAULT 0,
                stop_requested INTEGER NOT NULL DEFAULT 0, receipt_pending INTEGER NOT NULL DEFAULT 0,
                target_chat TEXT);
        """)
        notices.prepare(db)
        mobile.prepare(db)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(pending)")}
        if "question_ids" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN question_ids TEXT")
        if "stop_requested" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN stop_requested INTEGER NOT NULL DEFAULT 0")
        # Existing tasks must never acquire a new receipt on upgrade.
        if "receipt_pending" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN receipt_pending INTEGER NOT NULL DEFAULT 0")
        if "target_chat" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN target_chat TEXT")
        if "target_turn" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN target_turn TEXT")
        if "file_task" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN file_task TEXT")
        if "file_claim" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN file_claim INTEGER NOT NULL DEFAULT 0")
        if "handoff" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN handoff TEXT")
        if "route" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN route TEXT")
        polling = self.channel == "weixin"
        if polling:
            db.execute("CREATE TABLE IF NOT EXISTS progress(id INTEGER PRIMARY KEY, cursor TEXT NOT NULL)")
        with db:
            prior = db.execute("SELECT generation,peer FROM binding").fetchone()
            if (prior and prior["generation"] == self.generation
                    and (not polling or prior["peer"] == self.peer)):
                self.peer = prior["peer"]
                if not polling:
                    # Legacy DingTalk bindings have no provider timestamp.
                    # Cut off old callbacks once, at migration. A restart must
                    # preserve both this boundary and any native pairing time.
                    started = int(time.time() * 1000)
                    db.execute("INSERT INTO seen(rid,received) SELECT ?,? WHERE NOT EXISTS "
                               "(SELECT 1 FROM seen WHERE rid GLOB 'paired:*')",
                               (f"paired:{started}", started // 1000))
            else:
                db.execute("DELETE FROM pending")
                db.execute("DELETE FROM binding")
                # A Weixin token refresh retires credentials and pending work,
                # but the same bot, owner and pairing still own the same IDs.
                if not polling or not prior or prior["peer"] != self.peer:
                    db.execute("DELETE FROM seen")
                db.execute("DELETE FROM notices")
                db.execute("DELETE FROM notice_replies")
                db.execute("DELETE FROM mobile_inbox")
                if polling:
                    db.execute("DELETE FROM progress")
                    db.execute("INSERT INTO binding VALUES(?,?)", (self.generation, self.peer))
            if polling:
                row = db.execute("SELECT cursor FROM progress WHERE id=1").fetchone()
                self.cursor = row[0] if row else ""
            # Older clients leave NULL. Only an earlier live delivery or
            # explicit reset proves the destination. Never guess from today's
            # current pointer. A committed receipt still wins in submit().
            db.execute("""
                UPDATE pending AS p SET target_chat=(
                    SELECT coalesce(q.chat,'') FROM pending q WHERE q.rowid<p.rowid
                    AND ((q.chat IS NOT NULL AND NOT q.detached) OR q.body='/新对话')
                    ORDER BY q.rowid DESC LIMIT 1
                ) WHERE p.target_chat IS NULL AND p.chat IS NULL AND p.command=0
            """)
            # Commit the downgrade barrier even if no reply worker ever starts.
            mobile.retire_legacy_deliveries(db)
        set_peer(self.store, self.channel, self.peer, stop=self.stop, closed=self.closed, generation=self.generation)
        if self.peer:
            self.notices.restore()
            # A queued delivery can survive restart. Reuse only a still-valid
            # owner hook from this exact generation, never a previous binding.
            for recent in db.execute("SELECT hook,expires FROM pending ORDER BY expires DESC"):
                if self.valid(*recent):
                    self.notices.remember(*recent)
                    break
            self.report("paired")

    @cached_property
    def session(self):
        # Pairing and help work without touching the shared conversation DB.
        return Session(self.store, self.channel, generation=self.generation,
                       live=lambda: not self.ending() and self.store.channel_peers.get(self.channel) == self.peer)

    def ending(self):
        return self.stop.is_set() or self.closed.is_set()

    def _authorized(self):
        return notices.authorized(self)

    def _enqueue(self, rid, text, hook, expires, now, count, source=None, recipient=None):
        if not self.db.execute("INSERT OR IGNORE INTO seen VALUES(?,?)", (rid, now)).rowcount:
            return False
        if source is not None:
            # Even an upload refused at a queue barrier supersedes the old
            # implicit selection. Only Inbox.plan can accept a new implicit one.
            self.inbox.need_number = True
        stripped = handoff.classic(text.strip())
        verb, args = handoff.command(stripped)
        if source is None and verb == "relay_cancel" and not args:
            # Revoke before checking queue capacity. A blocked sender must
            # not extend access merely because no reply slot is available.
            with self.store.lock:
                if not self._authorized() or not self.valid(hook, expires):
                    return False
                relay.retire(self.store)
                self.store.tick()
        revoke = source is None and stripped == "/撤销下载"
        if revoke:
            # Revoke on authenticated receipt, even if a switch, a full
            # queue or an expired reply window delays the confirmation.
            if not self._authorized() or not self.valid(hook, expires):
                return False
            self.inbox.revoke()
        command = not text or stripped in _COMMANDS
        if command:
            text = stripped
        elif verb and verb != "continue":
            command = handoff.COMMAND
        # Reserve three control slots and one stop slot. A poll must advance
        # even at capacity, or a stop on the next page would never arrive.
        if count >= (32 if stripped == "/停止" or verb == "relay_cancel" else 31):
            return False
        if stripped in ("/停止", "/新对话"):
            if source is None and self._authorized() and self.valid(hook, expires):
                with self.store.lock:
                    retry.clear(self.store, self.channel)
            # A later upload in the same poll can become the new selection.
            # Do not invalidate that newer choice again in the worker.
            self.inbox.need_number = True
            self.inbox.offer = None
        if count >= 28 and not command and not revoke:
            # One busy notice covers the whole burst without retaining the
            # rejected texts or allowing any to execute on redelivery.
            if self.db.execute("SELECT 1 FROM pending WHERE command=1 AND body IS NULL").fetchone():
                return False
            command, text = True, None
        target = observed = task = control = route = None
        try:
            # A switch is a queue barrier. Until it succeeds a follow-up may
            # belong to either conversation. Never guess, even in one poll.
            if text and not revoke and verb != "relay_cancel" and self.db.execute("""
                SELECT 1 FROM pending WHERE command=? AND chat IS NULL AND body IN ('switch','default','resume')
            """, (handoff.COMMAND,)).fetchone():
                raise PhoneError(handoff.BUSY)
            if not command and stripped and handoff.classic(stripped.split(None, 1)[0]) in _COMMANDS:
                raise PhoneError("该命令不接受附加参数。请发送 /帮助 查看用法。")
            if command == handoff.COMMAND:
                if source is not None and verb in retry.ACTIONS.values():
                    raise PhoneError("核对失败任务请单独发送文字命令。")
                control = self.session.handoff.plan(self.peer, verb, args)
                text = verb
                if verb in retry.ACTIONS.values():
                    # A previous server sees a blocked command, never a prompt.
                    # Treat a retry as a switch until its queue receipt commits.
                    text = "switch" if verb == "retry_task" else "blocked"
                    control = dict(action="blocked", error=retry.EXPIRED, retry=control)
                if verb in relay.ACTIONS.values():
                    if verb == "relay_cancel":
                        control["revoked"] = True
                    # A downgrade understands this barrier and returns a
                    # fixed error. Never treat a queued code as a prompt.
                    text = "switch"
                    control = dict(action="blocked", error=relay.EXPIRED, relay=control)
                if relay.is_route(control.get("route")):
                    route = control["route"]
            elif stripped in ("/状态", "/结果"):
                with self.store.lock:
                    selected = self.session.handoff.route(self.peer)
                    if relay.is_route(selected):
                        route = selected
            elif not command and verb == "continue" and not args:
                with self.store.lock:
                    current = self.session._current(self.peer)
                    if current:
                        state = self.session.handoff.task_state(*current)
                        if state in ("paused", "waiting_user") and current[0] not in self.store.running:
                            command, text = handoff.COMMAND, "resume"
                            control = self.session.handoff.plan(self.peer, text, "")
                        elif current[0] in self.store.running or state in ("queued", "waiting_device"):
                            command, text = True, "/状态"
                        if command:
                            selected = self.session.handoff.route(self.peer)
                            if relay.is_route(selected):
                                route = selected
            if not command and (source is not None or mobile.command(stripped)):
                task = self.inbox.plan(rid, stripped, source, recipient, now, expires)
                if task["action"] != "analysis":
                    command = mobile.COMMAND
            if stripped == "/新对话":
                task = dict(action="reset", cutoff=mobile.cutoff(self.db))
            if stripped == "/停止":
                with self.store.lock:
                    current = self.session._current(self.peer)
                    control = dict(expected=list(current) if current else ["", ""])
                    route = self.session.handoff.route(self.peer)
            if not command:
                if self.db.execute("SELECT 1 FROM pending WHERE body='/新对话'").fetchone():
                    target = ""
                else:
                    after_stop = self.db.execute("SELECT 1 FROM pending WHERE body='/停止'").fetchone() is not None
                    with self.store.lock:
                        target, waiting = self.session.destination(self.peer, after_stop=after_stop)
                        route = self.session.handoff.route(self.peer)
                        if task and relay.is_route(route):
                            raise PhoneError(relay.TEXT_ONLY)
                        if target and not route:
                            # A default chat may also be open on the desktop.
                            # Capture its visible head at receipt, before a
                            # queued text or attachment waits for a worker.
                            observed = self.store._head_id(target)
                    if waiting:
                        command, text, task = _QUESTION_BLOCKED, None, None
                if verb == "continue" and not command:
                    if not target:
                        raise PhoneError("当前还没有对话。请先发送 /对话 选择要继续的对话。")
                    # Keep the original verb in body so a literal continuation
                    # such as '/continue /stop' never becomes a queue control.
                    control = dict(prompt=args or "继续")
        except PhoneError as error:
            command, text, task = handoff.COMMAND, "blocked", None
            control = dict(action="blocked", error=str(error))
        receipt = not command or (command == mobile.COMMAND and task["action"] not in ("error", "list", "clear"))
        self.db.execute("INSERT INTO pending(rid,body,command,hook,expires,receipt_pending,target_chat,file_task,"
                        "handoff,route,target_turn) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (rid, text.strip() if command and text else text, command, hook, expires, receipt, target,
                         json.dumps(task) if task else None, json.dumps(control) if control else None, route,
                         observed))
        if text == "/停止":
            self._stop_waiting.set()
        return True

    def accept(self, peer, rid, text, hook, expires, *, bind=False, source=None, recipient=None, created=None):
        """Atomically queue a push or ignore a duplicate. False withholds the ACK on shutdown."""
        if self.ending():
            return False
        now = int(time.time())
        with self.lock, self.db as db:
            if self.ending():
                return False
            if self.peer != (None if bind else peer):
                return True
            count = db.execute("SELECT count(*) FROM pending").fetchone()[0]
            db.execute("DELETE FROM seen WHERE received<? AND rid NOT GLOB 'paired:*'", (now - 86400,))
            if created is not None and not bind:
                # DingTalk can redeliver a message after the same user has
                # paired again. Its new peer hash alone cannot prove freshness.
                boundary = db.execute("SELECT rid FROM seen WHERE rid GLOB 'paired:*'").fetchone()
                if boundary and created <= int(boundary[0].partition(":")[2]):
                    db.execute("INSERT OR IGNORE INTO seen VALUES(?,?)", (rid, now))
                    return True
            if not self._enqueue(rid, "" if bind else text, hook, expires, now, count, source, recipient):
                return True
            if bind:
                db.execute("INSERT INTO binding VALUES(?,?)", (self.generation, peer))
                if created is not None:
                    # Keep one binding boundary past normal message expiry.
                    # Changing the registration still clears both together.
                    db.execute("INSERT INTO seen VALUES(?,?)", (f"paired:{created}", now))
            db.commit()
            if bind:
                self.peer = peer
            self.notices.remember(hook, expires)
        if bind:
            set_peer(self.store, self.channel, peer, stop=self.stop, closed=self.closed, generation=self.generation)
        elif handoff.classic(text.strip()) == "/停止":
            self._interrupt()
        self.report("paired" if bind else "received")
        self.receipts.set()
        self.wake.set()
        return True

    def accept_batch(self, rows, cursor):
        """Commit one complete poll and its cursor together, including empty polls."""
        if self.ending():
            return False
        if not rows and cursor == self.cursor:
            return True
        now = int(time.time())
        accepted = 0
        interrupt = False
        latest = None
        with self.lock, self.db as db:
            if rows:
                count = db.execute("SELECT count(*) FROM pending").fetchone()[0]
                db.execute("DELETE FROM seen WHERE received<?", (now - 86400,))
                for row in rows:
                    if self._enqueue(*row[:4], now, count + accepted, *row[4:]):
                        accepted += 1
                        interrupt = interrupt or handoff.classic(row[1].strip()) == "/停止"
                        if latest is None or row[3] >= latest[1]:
                            latest = row[2:4]
            db.execute("INSERT OR REPLACE INTO progress(id,cursor) VALUES(1,?)", (cursor,))
            db.commit()
            self.cursor = cursor
            if latest:
                self.notices.remember(*latest)
        if accepted:
            if interrupt:
                self._interrupt()
            for _ in range(accepted):
                self.report("received")
            self.receipts.set()
            self.wake.set()
        return True

    def _interrupt(self):
        # A slow outbound request must not delay cancellation. The durable stop
        # remains in the queue for cleanup and confirmation by the normal worker.
        try:
            with self.lock:
                row = self.db.execute("""
                    SELECT p.chat,p.turn,s.route,s.handoff FROM pending p
                    JOIN pending s ON s.body='/停止' AND s.rowid > p.rowid AND s.route IS p.route
                    WHERE p.chat IS NOT NULL AND NOT p.detached
                    ORDER BY s.rowid LIMIT 1
                """).fetchone()
            if row:
                expected = row["chat"], row["turn"]
                if row["handoff"] and tuple(json.loads(row["handoff"])["expected"]) == expected:
                    self.session.stop(self.peer, expected=expected, expected_route=row["route"])
        except sqlite3.Error:
            self.report("storage_error")
        except (ValueError, TypeError, KeyError):
            return  # The durable stop reports an expired selection.

    def _claim_receipt(self):
        with self.lock, self.db as db:
            row = db.execute("""
                SELECT rid,hook,expires FROM pending p WHERE receipt_pending AND NOT EXISTS (
                    SELECT 1 FROM pending WHERE body='/停止' AND rowid > p.rowid AND NOT p.detached
                ) AND NOT EXISTS (
                    SELECT 1 FROM pending WHERE body='/新对话' AND rowid < p.rowid
                ) ORDER BY rowid LIMIT 1
            """).fetchone()
            if row:
                # A timeout or a crash after sending is ambiguous. Claim once,
                # before network I/O, independently of the final delivery.
                db.execute("UPDATE pending SET receipt_pending=0 WHERE rid=?", (row["rid"],))
                db.commit()
                self.announcing = row["rid"]
                self.wake.set()
            return row

    def _announce(self):
        # Neither a slow provider nor a queued turn should delay submission,
        # block /停止 or hold the shared SQLite lock.
        while not self.ending():
            self.receipts.clear()
            try:
                row = self._claim_receipt()
            except sqlite3.Error:
                self.report("storage_error")
                self.receipts.wait(1)
                continue
            if not row:
                self.receipts.wait(1)
                continue
            ok = False
            try:
                if self._authorized() and self.valid(row["hook"], row["expires"]):
                    ok = self.reply(row["hook"], row["expires"], "处理中")
            except Exception:
                # Provider exceptions may include private URLs or message text.
                pass
            finally:
                with self.delivered:
                    self.announcing = None
                    self.delivered.notify_all()
                self.wake.set()
                self.notices.wake.set()
            self.report("acknowledged" if ok else "ack_failed")

    def _next(self, *, controls_only=False):
        # A running turn blocks subsequent prompts, not controls. Check for
        # new stops *after* replying to the previous batch and before submit.
        with self.lock:
            row = self.db.execute("""
                SELECT rowid,* FROM pending WHERE chat IS NULL AND
                    (command OR (NOT ? AND NOT EXISTS (
                        SELECT 1 FROM pending WHERE (chat IS NOT NULL AND NOT detached) OR body='/停止'
                    )))
                ORDER BY CASE WHEN body='/停止' THEN 0 ELSE 1 END,rowid LIMIT 1
            """, (controls_only,)).fetchone()
            if row and row["file_task"] and (row["receipt_pending"] or self.announcing == row["rid"]):
                return None
            if row and not row["command"]:
                # The query proves there is no queued stop. A later stop
                # can revoke this selection while submit waits for Store.lock.
                self._stop_waiting.clear()
            return row

    def _waiting_before(self, row):
        with self.lock:
            return self.db.execute("SELECT 1 FROM pending WHERE rowid<? AND chat IS NULL AND command=0",
                                   (row["rowid"],)).fetchone() is not None

    def _control(self, row):
        command = row["body"]
        if row["command"] == _QUESTION_BLOCKED:
            return handoff.WAITING
        if command is None:
            return "排队消息已满，超出上限的消息未执行，请稍后再发。"
        if not command:
            return "Jarvis 已绑定。直接发消息即可。发送 /帮助 查看命令。"
        if command == "/帮助":
            return _HELP
        if command == "/新对话":
            result = self.session.reset(self.peer)
            if row["file_task"]:
                self.inbox.purge(json.loads(row["file_task"])["cutoff"])
            with self.lock, self.db as db:
                self.inbox.offer = None
                db.execute("DELETE FROM pending WHERE chat IS NOT NULL AND route IS NOT NULL")
                # Older turns still receive a reply through their own hook.
                db.execute("UPDATE pending SET detached=1 WHERE chat IS NOT NULL")
            return result
        if command == "/停止":
            if not row["handoff"]:
                raise PhoneError(handoff.STALE)
            expected = tuple(json.loads(row["handoff"])["expected"])
            with self.store.lock:
                current = self.session._current(self.peer) or ("", "")
                if tuple(current) != expected or self.session.handoff.route(self.peer) != row["route"]:
                    raise PhoneError(handoff.STALE)
            with self.lock, self.db as db:
                self.inbox.offer = None
                db.execute("""DELETE FROM mobile_inbox WHERE rid IN
                              (SELECT rid FROM pending WHERE rowid<? AND command=? AND chat IS NULL)""",
                           (row["rowid"], mobile.COMMAND))
                cancelled = db.execute("DELETE FROM pending WHERE rowid<? AND chat IS NULL AND command IN (0,?)",
                                       (row["rowid"], mobile.COMMAND)).rowcount
                # The running turn still blocks new prompts until it finishes.
                # Persist this boundary so its later 'stopped' result, even
                # after a restart, cannot cancel messages sent after /停止.
                # Don't announce a stopped task after its stop confirmation.
                db.execute("UPDATE pending SET stop_requested=1,receipt_pending=0 "
                           "WHERE chat=? AND turn=? AND route IS ? AND NOT detached", (*expected, row["route"]))
            result = self.session.stop(self.peer, expected=expected, expected_route=row["route"],
                                       request_id=row["rid"])
            # A synchronous cancellation can already be terminal here. Its
            # confirmation replaces only this exact turn's pending stop reply.
            if all(expected) and self.valid(row["hook"], row["expires"]):
                with self.store.lock:
                    terminal = self.session.handoff.task_state(*expected) == "cancelled"
                if terminal:
                    with self.lock, self.db as db:
                        db.execute("DELETE FROM pending WHERE chat=? AND turn=? AND route IS ? "
                                   "AND stop_requested AND NOT detached", (*expected, row["route"]))
            return result + (f"已取消 {cancelled} 条排队消息。" if cancelled else "")
        if command == "/状态":
            return self.session.status(self.peer)
        return self.session.latest(self.peer)

    def _handoff(self, row):
        plan = json.loads(row["handoff"])
        if plan["action"] == "blocked" and "relay" in plan:
            plan = plan["relay"]
        if plan["action"] == "blocked" and "retry" in plan:
            plan = plan["retry"]
        switches = ("switch", "default", "resume", "retry_task", "relay_code", "relay_offer", "relay_accept")
        if plan["action"] in switches and self._waiting_before(row):
            raise PhoneError("还有消息在排队。请等它们完成，或发送 /停止 取消后再切换对话。")
        result = self.session.handoff.execute(
            self.peer, row["rid"], plan, lambda: self.valid(row["hook"], row["expires"]))
        if not result.switched:
            return result.text
        with self.lock, self.db as db:
            # An old selection cannot subscribe the new one to its results.
            # Preserve ordinary phone deliveries on their original hook.
            self.inbox.offer = None
            self.inbox.need_number = True
            db.execute("DELETE FROM pending WHERE chat IS NOT NULL AND route IS NOT NULL")
            db.execute("UPDATE pending SET detached=1 WHERE chat IS NOT NULL")
            if plan["action"] == "default":
                with self.store.lock:
                    current = self.session._default(self.peer)
                if current:
                    db.execute("UPDATE pending SET detached=0 WHERE chat=? AND turn=?", tuple(current))
            if result.watch:
                cid, tid = result.watch
                # The selected desktop chat may also be this app's original
                # phone conversation. Keep one subscription per exact turn.
                db.execute("DELETE FROM pending WHERE chat=? AND turn=?", (cid, tid))
                seen = [result.question] if result.question else []
                if result.question:
                    notices.replied(db, tid, result.question)
                db.execute("""
                    UPDATE pending SET chat=?,turn=?,body=NULL,handoff=NULL,route=?,question_ids=?
                    WHERE rid=?
                """, (cid, tid, result.route, json.dumps(seen), row["rid"]))
        if result.watch:
            self._reply(row, result.text)
            return None  # Keep the exact turn and hook for later questions and completion.
        return result.text

    @staticmethod
    def _cancel_waiting(db, after):
        # A queued stop owns cancellation. A queued reset separates the
        # failed conversation from prompts intended for the next one.
        rows = db.execute("""
            SELECT rid,command,body,hook,expires FROM pending
            WHERE chat IS NULL AND rowid>? AND NOT EXISTS (SELECT 1 FROM pending WHERE body='/停止')
            ORDER BY rowid
        """, (after,))
        cancelled = []
        for pending in rows:
            if pending["body"] == "/新对话":
                break
            if not pending["command"]:
                cancelled.append(pending)
        db.executemany("DELETE FROM pending WHERE rid=?", ((item["rid"],) for item in cancelled))
        return cancelled

    def _claim_query(self, row, notice=None):
        """Under the queue transaction, combine an automatic reply with the
        next matching private query. Later explicit requests remain available.
        """
        if row["detached"] or row["stop_requested"]:
            return row, ""
        # While the question is open, _next also skips queued prompts.
        # At completion, a pending prompt can advance the selected turn.
        query = self.db.execute("""
            SELECT * FROM pending WHERE chat IS NULL AND (command OR NOT ?)
            ORDER BY CASE WHEN body='/停止' THEN 0 ELSE 1 END,rowid LIMIT 1
        """, (bool(notice),)).fetchone()
        if not query or not self.valid(query["hook"], query["expires"]):
            return row, ""
        current = row["chat"], row["turn"]
        if notice and query["command"] == handoff.COMMAND and query["body"] == "question":
            try:
                plan = json.loads(query["handoff"])
            except (ValueError, TypeError):
                return row, ""
            if (not isinstance(plan, dict) or (plan.get("chat"), plan.get("turn")) != current
                    or plan.get("route") != row["route"]):
                return row, ""
        elif query["command"] != 1 or query["body"] != ("/状态" if notice else "/结果"):
            return row, ""
        if relay.is_route(row["route"]) and query["route"] != row["route"]:
            return row, ""
        try:
            with self.store.lock:
                session = self.session
                if session._current(self.peer) != current or session.handoff.route(self.peer) != row["route"]:
                    return row, ""
                if notice and session.notice(*current) != notice:
                    return row, ""
                prefix = session.handoff.heading(self.peer) if query["body"] == "/状态" else ""
        except PhoneError:
            return row, ""
        self.db.execute("DELETE FROM pending WHERE rid=?", (query["rid"],))
        return query, prefix

    def _notify_question(self, row):
        notice = self.session.notice(row["chat"], row["turn"])
        if not notice:
            return
        question_id, note = notice
        # A blocking prompt can temporarily mask an asynchronous one. Keep
        # only the IDs already claimed, and only for this pending delivery.
        with self.lock, self.db as db:
            pending = db.execute("SELECT question_ids,notified FROM pending WHERE rid=? AND turn=?",
                                 (row["rid"], row["turn"])).fetchone()
            if not pending:
                return
            seen = json.loads(pending["question_ids"] or "[]")
            if question_id in seen:
                return
            db.execute("UPDATE pending SET notified=1,question_ids=? WHERE rid=?",
                       (json.dumps([*seen, question_id]), row["rid"]))
            notices.replied(db, row["turn"], question_id)
            # Legacy queues recorded only a boolean. Do not re-announce an
            # already claimed notice on upgrade.
            if not seen and pending["notified"]:
                return
            recipient, prefix = self._claim_query(row, notice)
        self._reply(recipient, prefix + note)

    def _step(self, row, *, waiting=None):
        """Return a wait reason only if the original chat is temporarily busy."""
        if not self._authorized():
            return
        rid = row["rid"]
        fresh = self.valid(row["hook"], row["expires"])
        reply = None
        failed = False
        try:
            if row["chat"]:
                # An expired reply token does not mean the task has finished.
                reply = self.session.result(row["chat"], row["turn"])
                if reply is None:
                    if fresh:
                        self._notify_question(row)
                    return
                failed = not self.session.completed(row["chat"], row["turn"])
                if row["detached"] and reply:
                    reply = "原手机对话回复\n" + reply
            elif row["command"] == mobile.COMMAND:
                if fresh:
                    reply = self.inbox.execute(row)
            elif row["command"] == handoff.COMMAND:
                if fresh:
                    reply = self._handoff(row)
                    if reply is None:
                        return
            elif row["command"]:
                if fresh and row["body"] == "/新对话" and self._waiting_before(row):
                    # Cancel messages intended for the rejected new chat, while
                    # preserving the older prompts that prevented the reset.
                    failed = True
                    reply = "还有消息在排队。请等它们完成，或发送 /停止 取消后再开新对话。"
                elif fresh and waiting and row["body"] == "/状态":
                    reply = waiting
                elif fresh or row["body"] == "/停止":
                    reply = self._control(row)
                else:
                    failed = True
            else:
                # After a crash, an expired hook can still have a committed
                # turn. Recover its receipt but never start an expired prompt.
                task = json.loads(row["file_task"]) if row["file_task"] else None
                prompt = task["prompt"] if task else row["body"]
                if row["handoff"]:
                    prompt = json.loads(row["handoff"])["prompt"]
                # Recover a committed attachment turn even after its temporary
                # media descriptor expired. Never download a file for a replay.
                destination = dict(expected_chat=row["target_chat"], expected_route=row["route"],
                                   expected_turn=row["target_turn"])
                accepted = self.session.submit(self.peer, rid, prompt, recover_only=True, **destination) if task else None
                if not accepted:
                    options = {"files": self.inbox.inputs(row, task)} if fresh and task else {}
                    accepted = self.session.submit(
                        self.peer, rid, prompt, recover_only=not fresh, **destination,
                        can_start=lambda: (self._authorized() and not self._stop_waiting.is_set()
                                           and self.valid(row["hook"], row["expires"])), **options)
                if accepted:
                    chat, turn = accepted
                    with self.lock, self.db as db:
                        db.execute("UPDATE pending SET chat=?,turn=?,body=NULL,file_task=NULL,handoff=NULL,"
                                   "notified=0 WHERE rid=?",
                                   (chat, turn, rid))
                        if row["route"]:
                            # Only advance siblings accepted into this same
                            # selection. Never follow a desktop-created turn.
                            route = row["route"].partition(":")[0] + ":" + turn
                            db.execute("UPDATE pending SET route=? WHERE route=? AND (command=0 OR rid=?)",
                                       (route, row["route"], rid))
                        else:
                            # Advance only siblings of this phone submission,
                            # including the first batch in a new chat. Leave
                            # newer desktop heads and reset boundaries intact.
                            db.execute("""
                                UPDATE pending AS p SET target_chat=?,target_turn=?
                                WHERE p.rowid>? AND p.command=0 AND p.chat IS NULL AND p.route IS NULL
                                AND (coalesce(p.target_chat,'')='' OR (p.target_chat=? AND p.target_turn IS ?))
                                AND NOT EXISTS (
                                    SELECT 1 FROM pending r WHERE r.body='/新对话' AND r.rowid BETWEEN ? AND p.rowid
                                )
                            """, (chat, turn, row["rowid"], chat, row["target_turn"], row["rowid"]))
                    return
                if self._stop_waiting.is_set():
                    return  # The durable stop owns cancellation and its count.
                fresh = False
                failed = True
        except SessionBusy as busy:
            return str(busy) + "发送 /停止 可取消手机排队。"
        except (ConversationChanged, PhoneError) as error:
            failed = True
            reply = str(error)
        except ResourceError as error:
            failed = True
            reply = mobile.error(error.code)
        except (OSError, KeyError, TypeError):
            if not row["file_task"]:
                raise
            failed = True
            reply = mobile.error("io")
        except ValueError:
            failed = True
            reply = "暂时无法处理这条消息，请在 Jarvis 桌面端查看当前对话。"
        if self.ending():
            return
        # An HTTP timeout can mean the reply arrived. Never automatically
        # resend ambiguous deliveries. The owner can explicitly use /结果.
        cancelled = []
        recipient = row
        with self.lock, self.db as db:
            if row["chat"] and fresh and reply:
                notices.replied(db, row["turn"])
                if not failed:
                    recipient, _ = self._claim_query(row)
            db.execute("DELETE FROM pending WHERE rid=?", (rid,))
            if failed and not row["detached"] and not row["stop_requested"]:
                if not row["command"] or (row["command"] == handoff.COMMAND and row["chat"]):
                    cancelled = self._cancel_waiting(db, 0)
                elif row["body"] == "/新对话":
                    # A failed reset must not send later prompts to the old conversation.
                    cancelled = self._cancel_waiting(db, row["rowid"])
        if row["body"] == "/新对话":
            self.receipts.set()
        if cancelled and reply:
            reply += f"已取消 {len(cancelled)} 条排队消息。"
        sent = self._reply(recipient, reply if fresh else None)
        if row["command"] == mobile.COMMAND:
            self.inbox.listed(rid, sent)
        if cancelled and not fresh:
            # Do not replay an old answer or execute dependent instructions.
            for item in reversed(cancelled):
                if self.valid(item["hook"], item["expires"]):
                    self._reply(item, f"上一条消息无法回复，已取消 {len(cancelled)} 条排队消息。请重新发送。")
                    break

    def _reply(self, row, text):
        # A submission can fail before it has a turn ID. Even that error
        # response must not overtake an already-started receipt.
        with self.delivered:
            self.delivered.wait_for(lambda: self.announcing != row["rid"])
        if text and "route" in row.keys() and relay.is_route(row["route"]):
            # The other private channel can revoke while we wait for an ACK.
            # Never release an already-rendered answer to a retired grant.
            try:
                with self.store.lock:
                    route = self.session.handoff.route(self.peer)
                    if not route or route.partition(":")[0] != row["route"].partition(":")[0]:
                        text = relay.EXPIRED
            except PhoneError:
                text = relay.EXPIRED
            if text == relay.EXPIRED and row["chat"]:
                # A queued private command may already own the same expiry
                # message. Prefer its fresh hook over a second automatic alert.
                with self.lock:
                    error = json.dumps(dict(action="blocked", error=relay.EXPIRED))
                    if any(self.valid(*hook) for hook in self.db.execute(
                            "SELECT hook,expires FROM pending WHERE command=? AND body='blocked' AND handoff=?",
                            (handoff.COMMAND, error))):
                        return False
        if self._authorized() and self.valid(row["hook"], row["expires"]):
            ok = text and self.reply(row["hook"], row["expires"], text)
            self.report("sent" if ok else "send_failed")
            return bool(ok)
        return False

    def work(self):
        while not self.ending():
            self.wake.clear()
            try:
                self.inbox.purge()
                with self.lock:
                    active = self.db.execute("""
                        SELECT * FROM pending WHERE chat IS NOT NULL AND NOT receipt_pending
                        AND rid IS NOT ? ORDER BY rowid
                    """, (self.announcing,)).fetchall()
                for row in active:
                    self._step(row)
                ready = self._next()
                # A fast submission error can delete the row. Let the receipt
                # worker claim it first, without waiting for network I/O.
                if not ready or ready["receipt_pending"]:
                    self.wake.wait(.5 if active else 1)
                    continue
                waiting = self._step(ready)
                if waiting:
                    control = self._next(controls_only=True)
                    if control:
                        self._step(control, waiting=waiting)
                        continue
                    # One durable notice, after the receipt. Keep controls
                    # responsive without retrying the blocked job in a loop.
                    with self.lock, self.db as db:
                        # A claimed receipt can still be in flight. Let its
                        # completion wake us instead of blocking the controls.
                        notify = self.announcing != ready["rid"] and db.execute("""
                            UPDATE pending SET notified=1 WHERE rid=? AND NOT notified
                            AND NOT receipt_pending AND chat IS NULL
                            AND NOT EXISTS (SELECT 1 FROM pending WHERE body='/停止')
                        """, (ready["rid"],)).rowcount
                    if notify:
                        self._reply(ready, waiting)
                    self.wake.wait(1)
            except Exception:
                # SQLite and transport errors must not expose user data.
                self.report("storage_error")
                self.wake.wait(2)
