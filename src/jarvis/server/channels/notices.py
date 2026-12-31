"""Bound-owner notices. Only local operators can enqueue, never an AI answer."""

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time


# Check the running version as well as the schema. Older servers ignore this
# ledger after a rollback and their 'uncertain' receipts have no claim time.
CLAIM_LEDGER_VERSION = 1


def notice_id(peer, key):
    # Reserve a namespace for opted-in task alerts. A queued alert can outlive
    # both the quiet hours configuration and its owner's consent.
    digest = hashlib.sha256((peer + "\0" + key).encode()).hexdigest()
    return ("alert-" if key.startswith("jarvis.alert.") else "") + digest


def prepare(db):
    db.execute("""CREATE TABLE IF NOT EXISTS notices(
        id TEXT PRIMARY KEY, peer TEXT NOT NULL, created INTEGER NOT NULL,
        body TEXT, status TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS notice_replies(
        turn TEXT NOT NULL, question TEXT NOT NULL, at INTEGER NOT NULL,
        PRIMARY KEY(turn,question))""")
    # Keep the original five-column notices layout for older positional INSERTs.
    db.execute("""CREATE TABLE IF NOT EXISTS notice_claims(
        id TEXT PRIMARY KEY NOT NULL, claimed INTEGER NOT NULL)""")


def replied(db, turn, question=""):
    """Record a direct reply claim in the same commit as its pending row."""
    db.execute("INSERT OR REPLACE INTO notice_replies VALUES(?,?,?)", (turn, question, int(time.time())))


def _bound(g):
    return (bool(g.peer)
            and (not hasattr(g.store, "channel_peers") or g.store.channel_peers.get(g.channel) == g.peer)
            and (not hasattr(g.store, "channel_generations")
                 or g.store.channel_generations.get(g.channel) == g.generation))


def authorized(g):
    return not g.ending() and _bound(g)


class _ReplyWindow:
    """In-process handover only. Do not serialize reply credentials or expose them in repr."""

    def __init__(self, g, context):
        self.owner = (g.generation, g.peer)
        self.context = context


def _expire(db, now):
    # Keep a receipt beyond the message lifetime, without retaining its body.
    db.execute("UPDATE notices SET body=NULL,status='expired' WHERE status='queued' AND created<=?",
               (now - 7 * 86400,))
    db.execute("DELETE FROM notices WHERE created<=?", (now - 90 * 86400,))
    db.execute("DELETE FROM notice_replies WHERE at<?", (now - 86400,))


def queue_notice(store, channel, key, text):
    with store.lock:
        peer = store.channel_peers.get(channel)
    if not peer:
        return "unbound"
    return enqueue_notice(store.root, channel, key, text, expected_peer=peer)


def enqueue_notice(root, channel, key, text, *, expected_peer=None):
    """Queue one short plain-text notice. A repeated key never replays a claim."""
    if (not isinstance(text, str) or not text.strip() or "\0" in text
            or len(text.encode("utf-8")) > 3000):
        raise ValueError("invalid notice")
    return _notice(root, channel, key, text, expected_peer)


def notice_status(root, channel, key):
    return _notice(root, channel, key, None, None)


def _notice(root, channel, key, text, expected_peer):
    from .gateway import _database

    if (channel not in ("weixin", "dingtalk") or not isinstance(key, str)
            or not re.fullmatch(r"[A-Za-z0-9_.:@/-]{1,160}", key)):
        raise ValueError("invalid notice key")
    path = Path(root) / (channel + ".db")
    if not path.exists():
        return "unbound"
    if path.parent.resolve() != path.parent.absolute():
        raise PermissionError
    with closing(_database(path)) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='binding'").fetchone():
            return "unbound"
        row = db.execute("SELECT peer FROM binding").fetchall()
        if len(row) != 1 or not row[0][0] or (expected_peer is not None and row[0][0] != expected_peer):
            return "unbound"
        peer = row[0][0]
        token = notice_id(peer, key)
        prepare(db)
        now = int(time.time())
        _expire(db, now)
        current = db.execute("SELECT status FROM notices WHERE id=? AND peer=?", (token, peer)).fetchone()
        if current:
            return current[0]
        if text is None:
            return "missing"
        if db.execute("SELECT count(*) FROM notices WHERE status='queued'").fetchone()[0] >= 32:
            return "full"
        db.execute("INSERT INTO notices VALUES(?,?,?,?,'queued')", (token, peer, now, text))
        return "queued"


class Delivery:
    """Use only a recently authenticated inbound hook of this live gateway."""

    def __init__(self, gateway, deliver, direct_replies=set):
        self.gateway = gateway
        self.deliver = deliver
        self.direct_replies = direct_replies
        self.context = None
        self.next_purge = 0
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self._run, name=gateway.channel + "-notices", daemon=True)

    def remember(self, hook, expires):
        # Called under the channel lock, after the sender and generation check.
        if not self.context or expires >= self.context[1]:
            self.context = (hook, expires)
            self.wake.set()

    def retire(self):
        # The supervisor can replace a failed worker without replacing the
        # owner. A deliberate stop, auth error or config change must not hand
        # over a callback. This runs after joining the sender and receiver.
        context, self.context = self.context, None
        g = self.gateway
        if not context or not g.generation or g.stop.is_set() or not g.valid(*context):
            return
        if not hasattr(g.store, "channel_generations"):
            return
        with g.store.lock:
            if not g.stop.is_set() and _bound(g):
                if not hasattr(g.store, "_channel_reply_windows"):
                    g.store._channel_reply_windows = {}
                g.store._channel_reply_windows[g.channel] = _ReplyWindow(g, context)

    def restore(self):
        # Consume once, after checking the database binding and before
        # considering pending messages with potentially newer reply windows.
        g = self.gateway
        if not getattr(g.store, "_channel_reply_windows", None):
            return
        with g.store.lock:
            if authorized(g):
                window = g.store._channel_reply_windows.pop(g.channel, None)
                if (window and window.owner == (g.generation, g.peer)
                        and g.valid(*window.context)):
                    self.remember(*window.context)

    def _claim(self):
        g = self.gateway
        with g.lock, g.db as db:
            if time.monotonic() >= self.next_purge:
                _expire(db, int(time.time()))
                self.next_purge = time.monotonic() + 3600
            if not self.context or not authorized(g):
                return
            if not g.valid(*self.context):
                self.context = None
                return
            row = db.execute("""
                SELECT id,body,created FROM notices n
                JOIN binding b ON b.peer=n.peer AND b.generation=?
                WHERE n.peer=? AND status='queued' ORDER BY n.id LIKE 'alert-%', n.rowid LIMIT 1
            """, (g.generation, g.peer)).fetchone()
            if not row:
                return
            if row["created"] <= time.time() - 7 * 86400:
                _expire(db, int(time.time()))
                return
            direct = self.direct_replies()
            if direct is None:
                return
            if row["id"].startswith("alert-"):
                service = getattr(g.store, "notifications", None)
                if service is None:
                    return
                direct.update(tuple(item) for item in db.execute("SELECT turn,question FROM notice_replies"))
                policy, text = service.mobile_plan(g.channel, g.peer, row["id"], direct=direct)
                if policy == "expire":
                    db.execute("UPDATE notices SET body=NULL,status='expired' WHERE id=? AND status='queued'",
                               (row["id"],))
                    self.wake.set()
                if policy != "allow":
                    return
                row = dict(row, body=text)
            # Death or timeout here must not replay a possibly delivered notice.
            # Record activity independently of enqueue time, which anchors TTL.
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            if db.execute("UPDATE notices SET body=NULL,status='uncertain' WHERE id=? AND status='queued'",
                          (row["id"],)).rowcount:
                db.execute("INSERT INTO notice_claims(id,claimed) VALUES(?,?)", (row["id"], int(time.time())))
                return row, self.context

    def _send(self):
        claim = self._claim()
        if not claim:
            return
        row, context = claim
        status = "uncertain"
        try:
            if authorized(self.gateway) and self.gateway.valid(*context):
                result = self.deliver(*context, row["body"])
                if result in ("accepted", "failed"):
                    status = result
        except Exception:
            # Never report a provider URL, credential or notice text.
            pass
        return row["id"], status

    def _finish(self, token, status):
        g = self.gateway
        with g.lock, g.db as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE notices SET status=? WHERE id=? AND peer=? AND status='uncertain'",
                       (status, token, g.peer))
            db.execute("DELETE FROM notice_claims WHERE id=?", (token,))

    def _run(self):
        g = self.gateway
        starting = True
        receipt = None
        while not g.ending():
            self.wake.clear()
            try:
                if starting:
                    # Only the exclusive channel worker may retire interrupted
                    # claims. CLI readers also run prepare() during live sends.
                    with g.lock, g.db as db:
                        db.execute("DELETE FROM notice_claims")
                    starting = False
                if receipt is None:
                    receipt = self._send()
                if receipt is not None:
                    # A storage failure retries only this write, never the send.
                    self._finish(*receipt)
                    accepted = receipt[1] == "accepted"
                    receipt = None
                    g.report("sent" if accepted else "send_failed")
            except sqlite3.Error:
                g.report("storage_error")
            self.wake.wait(2)


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--channel", required=True, choices=("weixin", "dingtalk"))
    parser.add_argument("--key", required=True)
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--root", type=Path, default=Path.home() / ".local/share/jarvis")
    args = parser.parse_args()
    try:
        if args.status:
            state = notice_status(args.root, args.channel, args.key)
        else:
            text = sys.stdin.buffer.read(3001).decode("utf-8")
            state = enqueue_notice(args.root, args.channel, args.key, text)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        state = "error"
    print(json.dumps({"status": state}))
    return 0 if state in ("accepted", "queued") else 1


if __name__ == "__main__":
    raise SystemExit(main())
