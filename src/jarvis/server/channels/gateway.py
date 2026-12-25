"""Private channel queues. Each connection owns its own SQLite file and worker."""

import hashlib
import json
import os
import sqlite3
import stat
import threading
import time
from functools import cached_property

from .session import Session, set_peer


_HELP = ("直接发文字开始工作，后续消息会在同一对话里依次处理。\n"
         "/状态 查看进度\n/停止 停止当前任务并取消排队\n/结果 取回最近一次答复\n"
         "/新对话 开启新对话\n/帮助 查看这些命令")
_COMMANDS = {"/帮助", "/状态", "/停止", "/结果", "/新对话"}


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

    def __init__(self, root, store, on_state, stop, *, channel, generation, peer, reply, valid):
        if channel not in ("dingtalk", "weixin") or (channel == "weixin" and not peer):
            raise ValueError
        self.path = root / (channel + ".db")
        self.store, self.report, self.stop = store, on_state, stop
        self.channel, self.generation, self.peer = channel, generation, peer
        self.reply, self.valid = reply, valid
        self.lock = threading.Lock()
        self.wake = threading.Event()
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
        for thread in (self.worker, self.announcer):
            if thread.ident is not None:
                thread.join()
        self.db.close()

    def _prepare(self, db):
        db.row_factory = sqlite3.Row
        db.executescript("""
            PRAGMA secure_delete=ON;
            CREATE TABLE IF NOT EXISTS binding(generation TEXT PRIMARY KEY, peer TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS seen(rid TEXT PRIMARY KEY, received INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS pending(
                rid TEXT PRIMARY KEY, body TEXT, command INTEGER, hook TEXT, expires INTEGER,
                chat TEXT, turn TEXT, notified INTEGER DEFAULT 0, detached INTEGER DEFAULT 0,
                stop_requested INTEGER NOT NULL DEFAULT 0, receipt_pending INTEGER NOT NULL DEFAULT 0);
        """)
        if not any(row["name"] == "stop_requested" for row in db.execute("PRAGMA table_info(pending)")):
            db.execute("ALTER TABLE pending ADD COLUMN stop_requested INTEGER NOT NULL DEFAULT 0")
        # Existing tasks must never acquire a new receipt on upgrade.
        if not any(row["name"] == "receipt_pending" for row in db.execute("PRAGMA table_info(pending)")):
            db.execute("ALTER TABLE pending ADD COLUMN receipt_pending INTEGER NOT NULL DEFAULT 0")
        polling = self.channel == "weixin"
        if polling:
            db.execute("CREATE TABLE IF NOT EXISTS progress(id INTEGER PRIMARY KEY, cursor TEXT NOT NULL)")
        with db:
            prior = db.execute("SELECT generation,peer FROM binding").fetchone()
            if (prior and prior["generation"] == self.generation
                    and (not polling or prior["peer"] == self.peer)):
                self.peer = prior["peer"]
            else:
                db.execute("DELETE FROM pending")
                db.execute("DELETE FROM binding")
                db.execute("DELETE FROM seen")
                if polling:
                    db.execute("DELETE FROM progress")
                    db.execute("INSERT INTO binding VALUES(?,?)", (self.generation, self.peer))
            if polling:
                row = db.execute("SELECT cursor FROM progress WHERE id=1").fetchone()
                self.cursor = row[0] if row else ""
        set_peer(self.store, self.channel, self.peer, stop=self.stop)
        if self.peer:
            self.report("paired")

    @cached_property
    def session(self):
        # Pairing and help work without touching the shared conversation DB.
        return Session(self.store, self.channel)

    def ending(self):
        return self.stop.is_set() or self.closed.is_set()

    def _enqueue(self, rid, text, hook, expires, now, count):
        if not self.db.execute("INSERT OR IGNORE INTO seen VALUES(?,?)", (rid, now)).rowcount:
            return False
        stripped = text.strip()
        command = not text or stripped in _COMMANDS
        # Reserve three control slots and one stop slot. A poll must advance
        # even at capacity, or a stop on the next page would never arrive.
        if count >= (32 if stripped == "/停止" else 31):
            return False
        if count >= 28 and not command:
            # One busy notice covers the whole burst without retaining the
            # rejected texts or allowing any to execute on redelivery.
            if self.db.execute("SELECT 1 FROM pending WHERE command=1 AND body IS NULL").fetchone():
                return False
            command, text = True, None
        self.db.execute("INSERT INTO pending(rid,body,command,hook,expires,receipt_pending) VALUES(?,?,?,?,?,?)",
                        (rid, text.strip() if command and text else text, command, hook, expires, not command))
        return True

    def accept(self, peer, rid, text, hook, expires, *, bind=False):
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
            db.execute("DELETE FROM seen WHERE received<?", (now - 86400,))
            if not self._enqueue(rid, "" if bind else text, hook, expires, now, count):
                return True
            if bind:
                db.execute("INSERT INTO binding VALUES(?,?)", (self.generation, peer))
                db.commit()
                self.peer = peer
        if bind:
            set_peer(self.store, self.channel, peer, stop=self.stop)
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
        with self.lock, self.db as db:
            if rows:
                count = db.execute("SELECT count(*) FROM pending").fetchone()[0]
                db.execute("DELETE FROM seen WHERE received<?", (now - 86400,))
                for row in rows:
                    accepted += self._enqueue(*row, now, count + accepted)
            db.execute("INSERT OR REPLACE INTO progress(id,cursor) VALUES(1,?)", (cursor,))
            db.commit()
            self.cursor = cursor
        if accepted:
            for _ in range(accepted):
                self.report("received")
            self.receipts.set()
            self.wake.set()
        return True

    def _claim_receipt(self):
        with self.lock, self.db as db:
            row = db.execute("""
                SELECT rid,hook,expires FROM pending p WHERE receipt_pending AND NOT EXISTS (
                    SELECT 1 FROM pending WHERE body='/停止' AND rowid > p.rowid AND NOT p.detached
                ) ORDER BY rowid LIMIT 1
            """).fetchone()
            if row:
                # A timeout or a crash after sending is ambiguous. Claim once,
                # before network I/O, independently of the final delivery.
                db.execute("UPDATE pending SET receipt_pending=0 WHERE rid=?", (row["rid"],))
                db.commit()
                self.announcing = row["rid"]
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
                if not self.ending() and self.valid(row["hook"], row["expires"]):
                    ok = self.reply(row["hook"], row["expires"], "处理中")
            except Exception:
                # Provider exceptions may include private URLs or message text.
                pass
            finally:
                with self.delivered:
                    self.announcing = None
                    self.delivered.notify_all()
                self.wake.set()
            self.report("acknowledged" if ok else "ack_failed")

    def _next(self):
        # A running turn blocks subsequent prompts, not controls. Check for
        # new stops *after* replying to the previous batch and before submit.
        with self.lock:
            return self.db.execute("""
                SELECT rowid,* FROM pending WHERE chat IS NULL AND
                    (command OR NOT EXISTS (
                        SELECT 1 FROM pending WHERE (chat IS NOT NULL AND NOT detached) OR body='/停止'
                    ))
                ORDER BY CASE WHEN body='/停止' THEN 0 ELSE 1 END,rowid LIMIT 1
            """).fetchone()

    def _control(self, row):
        command = row["body"]
        if command is None:
            return "排队消息已满，超出上限的消息未执行，请稍后再发。"
        if not command:
            return "Jarvis 已绑定。直接发消息即可。发送 /帮助 查看命令。"
        if command == "/帮助":
            return _HELP
        if command == "/新对话":
            with self.lock:
                if self.db.execute("SELECT 1 FROM pending WHERE rowid<? AND chat IS NULL AND command=0",
                                   (row["rowid"],)).fetchone():
                    return "还有消息在排队。请等它们完成，或发送 /停止 取消后再开新对话。"
            result = self.session.reset(self.peer)
            with self.lock, self.db as db:
                # Older turns still receive a reply through their own hook.
                db.execute("UPDATE pending SET detached=1 WHERE chat IS NOT NULL")
            return result
        if command == "/停止":
            with self.lock, self.db as db:
                cancelled = db.execute("DELETE FROM pending WHERE rowid<? AND chat IS NULL AND command=0",
                                       (row["rowid"],)).rowcount
                # The running turn still blocks new prompts until it finishes.
                # Persist this boundary so its later 'stopped' result, even
                # after a restart, cannot cancel messages sent after /停止.
                # Don't announce a stopped task after its stop confirmation.
                db.execute("UPDATE pending SET stop_requested=1,receipt_pending=0 "
                           "WHERE chat IS NOT NULL AND NOT detached")
            result = self.session.stop(self.peer)
            return result + (f"已取消 {cancelled} 条排队消息。" if cancelled else "")
        if command == "/状态":
            return self.session.status(self.peer)
        return self.session.latest(self.peer)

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

    def _step(self, row):
        if self.ending():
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
                    if fresh and not row["notified"]:
                        note = self.session.notice(row["chat"], row["turn"])
                        if note:
                            with self.lock, self.db as db:
                                db.execute("UPDATE pending SET notified=1 WHERE rid=?", (rid,))
                            self._reply(row, note)
                    return
                failed = not self.session.completed(row["chat"], row["turn"])
            elif row["command"]:
                if fresh or row["body"] == "/停止":
                    reply = self._control(row)
                else:
                    failed = True
            else:
                # After a crash, an expired hook can still have a committed
                # turn. Recover its receipt but never start an expired prompt.
                accepted = self.session.submit(self.peer, rid, row["body"], recover_only=not fresh)
                if accepted:
                    chat, turn = accepted
                    with self.lock, self.db as db:
                        db.execute("UPDATE pending SET chat=?,turn=?,body=NULL WHERE rid=?", (chat, turn, rid))
                    return
                failed = True
        except ValueError:
            failed = True
            reply = "暂时无法处理这条消息，请在 Jarvis 桌面端查看当前对话。"
        if self.ending():
            return
        # An HTTP timeout can mean the reply arrived. Never automatically
        # resend ambiguous deliveries. The owner can explicitly use /结果.
        cancelled = []
        with self.lock, self.db as db:
            db.execute("DELETE FROM pending WHERE rid=?", (rid,))
            if failed and not row["detached"] and not row["stop_requested"]:
                if not row["command"]:
                    cancelled = self._cancel_waiting(db, 0)
                elif row["body"] == "/新对话":
                    # A failed reset must not send later prompts to the old conversation.
                    cancelled = self._cancel_waiting(db, row["rowid"])
        if cancelled and reply:
            reply += f"已取消 {len(cancelled)} 条排队消息。"
        self._reply(row, reply if fresh else None)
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
        if not self.ending():
            ok = text and self.reply(row["hook"], row["expires"], text)
            self.report("sent" if ok else "send_failed")

    def work(self):
        while not self.ending():
            self.wake.clear()
            try:
                with self.lock:
                    active = self.db.execute("""
                        SELECT * FROM pending WHERE chat IS NOT NULL AND NOT receipt_pending
                        AND rid IS NOT ? ORDER BY rowid
                    """, (self.announcing,)).fetchall()
                for row in active:
                    self._step(row)
                ready = self._next()
                if ready:
                    self._step(ready)
                else:
                    self.wake.wait(.5 if active else 1)
            except Exception:
                # SQLite and transport errors must not expose user data.
                self.report("storage_error")
                self.wake.wait(2)
