"""Durable, opt-in desktop and paired-owner notifications."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import re
import sqlite3
import threading
import time

from ...resources import protocol
from .. import channels
from ..channels.notices import notice_id
from ..values import require, uid, validate_request_id
from ._notification_rules import (
    DAY, DESKTOP, LABELS, MOBILE, ROLES, category, defaults, metric_state, mobile_text,
    options, quiet, relevant, summary, task_alert,
)


def _digest(*items):
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()[:32]


def _principal(channel, peer):
    return _digest(channel, peer) if peer else ""


_FEED = """
    SELECT n.seq,n.at,n.kind,n.role,n.task,t.status,t.code,t.device
    FROM notification_feed n LEFT JOIN task_center t ON t.id=n.task
"""
_SCHEMA = """
    CREATE TABLE IF NOT EXISTS notification_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT NOT NULL,
        settings TEXT NOT NULL, consumed INTEGER NOT NULL);
    INSERT OR IGNORE INTO notification_settings VALUES(1,'','',0);
    CREATE TABLE IF NOT EXISTS notification_routes(
        route TEXT PRIMARY KEY, owner TEXT NOT NULL, since REAL NOT NULL,
        cursor INTEGER NOT NULL, last REAL NOT NULL DEFAULT 0,
        pending TEXT NOT NULL DEFAULT '', edge INTEGER NOT NULL DEFAULT 0,
        delivery TEXT NOT NULL DEFAULT '');
    CREATE TABLE IF NOT EXISTS notification_feed(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL UNIQUE,
        at REAL NOT NULL, kind TEXT NOT NULL, role TEXT NOT NULL, task TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS notification_signals(
        role TEXT NOT NULL, metric TEXT NOT NULL, binding TEXT NOT NULL, state TEXT NOT NULL,
        PRIMARY KEY(role,metric));
"""


class Notifications:
    def __init__(self, store):
        self.store, self.db = store, store.db
        self._stop = threading.Event()
        self._worker = threading.Thread(target=self._run, daemon=True, name="Jarvis alerts")
        self._measuring = {}
        self._candidates = {}
        self._check = {}
        with store.lock:
            self.db.executescript(_SCHEMA)

    def start(self):
        self._worker.start()

    def close(self):
        self._stop.set()
        if self._worker.ident is not None:
            self._worker.join(4)

    @contextmanager
    def _write(self):
        # Caller owns Store.lock. Never commit an enclosing workflow transaction.
        if self.db.in_transaction:
            yield
        else:
            with self.store._interactive_write(reject=False), self.db:
                self.db.execute("BEGIN IMMEDIATE")
                yield

    def _settings(self):
        record = self.db.execute("SELECT * FROM notification_settings").fetchone()
        value = options(json.loads(record["settings"])) if record["settings"] else defaults()
        return record, value

    def _owner(self, route):
        if route in MOBILE:
            return _principal(route, self.store.channel_peers.get(route))
        return self.store.resources.binding(route)

    def _route(self, route):
        return self.db.execute("SELECT * FROM notification_routes WHERE route=?", (route,)).fetchone()

    def _enabled(self):
        # Do not keep monitoring for a lost registration or a replaced phone owner.
        return any(row["owner"] == self._owner(row["route"])
                   for row in self.db.execute("SELECT route,owner FROM notification_routes"))

    def _version(self, registration, record):
        return _digest(registration, record["revision"], *(self._owner(c) for c in MOBILE))

    def _response(self, device, registration, *, brief=False):
        record, settings = self._settings()
        response = dict(version=self._version(registration, record), options=settings,
                        channels={}, bound={}, delivery={}, configured=bool(record["revision"]))
        for channel in ("desktop", *MOBILE):
            route = device if channel == "desktop" else channel
            owner = registration if route == device else self._owner(route)
            row = self._route(route)
            enabled = bool(owner and row and row["owner"] == owner)
            response["bound"][channel] = bool(owner)
            response["channels"][channel] = enabled
            if enabled:
                response["delivery"][channel] = row["delivery"]
        if not brief:
            recent = self.db.execute(_FEED + " WHERE n.at>=? ORDER BY n.seq DESC LIMIT 60",
                                     (time.time() - 7 * DAY,)).fetchall()
            response["recent"] = [
                {key: row[key] for key in ("at", "kind", "role", "task")} for row in recent
                if relevant(row, "")
            ][:16]
        return response

    def handle(self, device, req, *, authorize=None):
        require(device in DESKTOP and isinstance(req, dict))
        action = req.get("action")
        if action == "settings":
            require(set(req) == {"action"})
        elif action == "fetch":
            require(set(req) == {"action", "native"} and type(req["native"]) is bool)
        elif action == "save":
            require(set(req) == {"action", "version", "channels", "options"})
            validate_request_id(req["version"])
        else:
            raise ValueError("无效的通知请求")
        with self.store.lock:
            if authorize is not None:
                authorize()
            registration = self._owner(device)
            require(not self._stop.is_set() and protocol.valid_binding(registration), "设备授权已失效")
            if action == "settings":
                return self._response(device, registration)
            with protocol.pinned({device: registration}):
                require(self.store.resources.available(device), "请等待设备连接并授权")
                if action == "save":
                    self._save(device, registration, req)
                    return self._response(device, registration)
                result = self._response(device, registration, brief=True)
                if req["native"] and result["channels"]["desktop"]:
                    now = time.time()
                    item, edge = self._next(self._route(device), result["options"], now)
                    if edge:
                        require(self._owner(device) == registration and self.store.resources.available(device),
                                "设备授权已失效")
                        # A lost HTTP response must not redisplay a possibly seen
                        # system notification. It stays visible in Recent.
                        with self._write():
                            self._advance(device, edge, now if item else 0, "")
                        result["alert"] = item
                return result

    def _save(self, device, registration, req):
        record, previous = self._settings()
        require(req["version"] == self._version(registration, record),
                "通知设置或渠道绑定已变化，请重新载入")
        settings, selected = options(req["options"]), req["channels"]
        require(isinstance(selected, dict) and set(selected) == {"desktop", *MOBILE}
                and all(type(value) is bool for value in selected.values()))
        require(settings["events"] or not any(selected.values()), "请至少选择一类提醒")
        require(self._owner(device) == registration and self.store.resources.available(device),
                "设备授权已失效")
        now = time.time()
        with self._write():
            edge = self._latest()
            consumed = record["consumed"]
            if not self._enabled():
                consumed = self.db.execute("SELECT coalesce(max(seq),0) FROM task_events").fetchone()[0]
            for channel, enabled in selected.items():
                route = device if channel == "desktop" else channel
                if not enabled:
                    self.db.execute("DELETE FROM notification_routes WHERE route=?", (route,))
                    continue
                owner, current = self._owner(route), self._route(route)
                require(owner, "请先完成手机渠道绑定")
                if not current or current["owner"] != owner:
                    self.db.execute("""INSERT OR REPLACE INTO notification_routes(route,owner,since,cursor)
                                       VALUES(?,?,?,?)""", (route, owner, now, edge))
            if not settings["events"]:
                require(not self._enabled(), "请至少选择一类提醒")
            if previous["events"] != settings["events"]:
                # A stale queued body must not survive an event selection change.
                self.db.execute("""UPDATE notification_routes SET pending='',delivery='',edge=0,
                                   cursor=?,since=?""", (edge, now))
            if not self._enabled() or previous["events"] != settings["events"]:
                self.db.execute("DELETE FROM notification_signals")
                self._candidates.clear()
            self.db.execute("UPDATE notification_settings SET settings=?,revision=?,consumed=?",
                            (json.dumps(settings), uid(), consumed))

    def _latest(self):
        return self.db.execute("SELECT coalesce(max(seq),0) FROM notification_feed").fetchone()[0]

    def _emit(self, key, at, kind, role="", task=""):
        require(kind in LABELS)
        if task:
            validate_request_id(task)
        self.db.execute("""INSERT OR IGNORE INTO notification_feed(key,at,kind,role,task)
                           VALUES(?,?,?,?,?)""", (key, at, kind, role if role in ROLES else "", task))

    def workflow(self, run_id, status, *, role="", task=""):
        """Trusted, terminal workflow callback. No public arbitrary alert endpoint."""
        require(isinstance(run_id, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", run_id))
        require(status in ("completed", "failed") and role in (*ROLES, ""))
        with self.store.lock:
            if not self._stop.is_set() and self._enabled() and "workflow" in self._settings()[1]["events"]:
                with self._write():
                    self._emit("workflow/" + _digest(run_id), time.time(), "workflow_" + status, role, task)

    def _consume(self, now, periodic):
        record, settings = self._settings()
        events = settings["events"]
        rows = self.db.execute("""
            SELECT e.seq,e.at,e.task,e.kind,e.status,e.role,e.code,t.started
            FROM task_events e JOIN task_center t ON t.id=e.task
            WHERE e.seq>? ORDER BY e.seq LIMIT 256
        """, (record["consumed"],)).fetchall()
        if rows or periodic:
            with self._write():
                for row in rows:
                    kind = task_alert(row)
                    if not kind or category(kind) not in events or row["at"] < now - DAY:
                        continue
                    key = "event/" + str(row["seq"])
                    if kind == "accepted":
                        key = "accepted/" + row["task"]
                    elif kind == "stage":
                        key = "stage/{}/{}".format(row["task"], int((row["at"] - row["started"]) // 900))
                    self._emit(key, row["at"], kind, row["role"], row["task"])
                if rows:
                    self.db.execute("UPDATE notification_settings SET consumed=?", (rows[-1]["seq"],))
                if periodic:
                    if "progress" in events:
                        for row in self.db.execute("""
                            SELECT id,started,role FROM task_center WHERE status='running'
                            AND kind='turn' AND started>0 AND started<=? ORDER BY started LIMIT 256
                        """, (now - 1800,)):
                            slot = int((now - row["started"]) // 1800)
                            self._emit("progress/{}/{}".format(row["id"], slot), row["started"] + slot * 1800,
                                       "progress", row["role"], row["id"])
                    self.db.execute("""DELETE FROM notification_feed WHERE at<? OR seq<=(
                        SELECT seq FROM notification_feed ORDER BY seq DESC LIMIT 1 OFFSET 2048)
                        OR (task!='' AND NOT EXISTS(SELECT 1 FROM task_center WHERE id=task))
                    """, (now - 7 * DAY,))
        return record["revision"], events, len(rows) == 256

    def _batch(self, route, edge, now):
        rows = self.db.execute(_FEED + """
            WHERE n.seq>? AND n.seq<=? AND n.at>=? ORDER BY n.seq
        """, (route["cursor"], edge, max(route["since"], now - DAY)))
        return summary(rows, route["route"])

    @staticmethod
    def _due(route, settings, now):
        return not quiet(settings, now) and not (0 < route["last"] <= now < route["last"] + settings["interval"])

    def _next(self, route, settings, now):
        if self._due(route, settings, now):
            edge = self._latest()
            if edge > route["cursor"]:
                return self._batch(route, edge, now), edge
        return None, 0

    def _advance(self, route, edge, now, state):
        self.db.execute("""UPDATE notification_routes SET cursor=?,pending='',edge=0,
            last=CASE WHEN ?>0 THEN ? ELSE last END,delivery=? WHERE route=?""",
                        (edge, now, now, state, route))

    def mobile_policy(self, channel, peer, token):
        """Check at actual dispatch, even days after queueing. Never block a gateway."""
        if self._stop.is_set() or not self.store.lock.acquire(blocking=False):
            return "defer"
        try:
            route = self._route(channel)
            if (not route or not route["pending"] or route["owner"] != _principal(channel, peer)
                    or token != notice_id(peer, route["pending"])):
                return "expire"
            if self.store.channel_peers.get(channel) != peer:
                return "defer"
            now = time.time()
            if not self._due(route, self._settings()[1], now):
                return "defer"
            batch = self._batch(route, route["edge"], now)
            if not batch or not route["pending"].endswith("." + _digest(batch)):
                return "expire"
            # A later outcome or recovery can supersede this queued alert.
            # Unrelated activity must not indefinitely defer the same question.
            if batch["kind"] == "accepted":
                if self.db.execute("SELECT 1 FROM notification_feed WHERE seq>? AND task=? LIMIT 1",
                                   (route["edge"], batch["task"])).fetchone():
                    return "expire"
            elif not batch["task"] and category(batch["kind"]) in ("disk", "memory", "device", "network"):
                if self.db.execute("""SELECT 1 FROM notification_feed WHERE seq>? AND role=?
                                       AND kind GLOB ? LIMIT 1""",
                                   (route["edge"], batch["role"], category(batch["kind"]) + "_*")).fetchone():
                    return "expire"
            return "allow"
        except (sqlite3.Error, ValueError, KeyError, TypeError):
            return "defer"
        finally:
            self.store.lock.release()

    def _mobile(self, channel, now):
        with self.store.lock:
            route = self._route(channel)
            if not route or route["owner"] != self._owner(channel) or self._stop.is_set():
                return
            settings = self._settings()[1]
            key = route["pending"]
            if key:
                edge = route["edge"]
                batch = self._batch(route, edge, now)
            else:
                batch, edge = self._next(route, settings, now)
                if not edge:
                    return
                with self._write():
                    if not batch:
                        return self._advance(channel, edge, 0, route["delivery"])
                    key = "jarvis.alert." + uid() + "." + _digest(batch)
                    self.db.execute("UPDATE notification_routes SET pending=?,edge=? WHERE route=?",
                                    (key, edge, channel))
            peer = self.store.channel_peers.get(channel)
        # Never hold Store.lock while entering the channel DB. The persistent
        # batch key survives crashes on either side of the queue operation.
        state = channels.notice_status(self.store.root, channel, key) if route["pending"] else "missing"
        if state == "missing":
            verdict = self.mobile_policy(channel, peer, notice_id(peer, key))
            if verdict == "defer":
                return
            state = (channels.queue_notice(self.store, channel, key, mobile_text(batch))
                     if verdict == "allow" else "expired")
        with self.store.lock:
            if self._stop.is_set():
                return
            current = self._route(channel)
            if not current or current["pending"] != key or current["owner"] != self._owner(channel):
                return
            if state in ("accepted", "uncertain", "failed"):
                with self._write():
                    self._advance(channel, edge, now, state)
            elif state == "expired":
                # An obsolete question must not discard a still-current failure
                # from the same summary. Rebuild from the unconsumed cursor.
                with self._write():
                    self._advance(channel, current["cursor"], 0, state)
            elif state in ("queued", "unbound", "full") and state != current["delivery"]:
                with self._write():
                    self.db.execute("UPDATE notification_routes SET delivery=? WHERE route=?", (state, channel))

    def _observe(self, role, binding, metric, value, revision, now):
        """Persist qualified transitions. Missing sensors never imply recovery."""
        with self.store.lock:
            if self._stop.is_set() or self._owner(role) != binding:
                return
            record, settings = self._settings()
            if record["revision"] != revision or not self._enabled():
                return
            row = self.db.execute("SELECT * FROM notification_signals WHERE role=? AND metric=?",
                                  (role, metric)).fetchone()
            before = row["state"] if row and row["binding"] == binding else ""
            key = (role, metric)
            if not value or before == value:
                self._candidates.pop(key, None)
                return
            if metric == "link":
                if not before and value != "ok":
                    return  # Never invent an outage when the app first starts.
                wait = {"network": 65, "device": 15, "ok": 8}[value]
                kind = before + "_up" if value == "ok" else value + "_down"
            else:
                wait = 50
                kind = metric + ("_up" if value == "ok" else "_low")
            if before or value != "ok":
                candidate = self._candidates.get(key)
                if (not candidate or candidate[:2] != (binding, value)
                        or not 0 <= now - candidate[2] <= max(wait * 2 + 15, 60)):
                    self._candidates[key] = (binding, value, now)
                    return
                if now - candidate[2] < wait:
                    return
            self._candidates.pop(key, None)
            with self._write():
                self.db.execute("INSERT OR REPLACE INTO notification_signals VALUES(?,?,?,?)",
                                (role, metric, binding, value))
                if (before or value != "ok") and category(kind) in settings["events"]:
                    self._emit("signal/" + uid(), now, kind, role)

    def _sample(self, role, binding, metrics, revision):
        resources = self.store.resources
        snapshot = {}
        try:
            with protocol.pinned({role: binding}):
                if self._stop.is_set() or not resources.available(role):
                    return
                data, _ = resources.call(role, "stats.snapshot", {"processes": False, "history": 0})
                if isinstance(data, dict) and resources.available(role):
                    snapshot = data
        except (protocol.ResourceError, OSError, RuntimeError, ValueError):
            pass
        for metric in metrics:
            try:
                self._observe(role, binding, metric, metric_state(snapshot, metric), revision, time.time())
            except (sqlite3.Error, OSError, ValueError):
                return

    def _health(self, revision, events, now, periodic):
        devices = self.store.online() if "device" in events or "network" in events else {}
        metrics = tuple(key for key in ("memory", "disk") if key in events)
        resources = self.store.resources
        for role in ROLES:
            if self._stop.is_set():
                return
            binding = resources.binding(role)
            if not protocol.valid_binding(binding):
                continue
            if role in DESKTOP and type(devices.get(role)) is bool:
                status = resources.status(role)
                state = "device" if not devices[role] else {"offline": "network", "server": "ok"}.get(status)
                self._observe(role, binding, "link", state, revision, now)
            if periodic and metrics and resources.available(role):
                sampler = self._measuring.get(role)
                if not sampler or not sampler.is_alive():
                    # A slow remote sensor cannot stall the alert feed. Samplers
                    # are read-only and check shutdown again under Store.lock.
                    sampler = threading.Thread(target=self._sample, daemon=True, name="Jarvis alert metrics",
                                               args=(role, binding, metrics, revision))
                    self._measuring[role] = sampler
                    sampler.start()

    def _tick(self):
        now, clock = time.time(), time.monotonic()
        periodic = clock >= self._check.get("metrics", 0)
        with self.store.lock:
            if self._stop.is_set() or not self._enabled():
                return False
            revision, events, more = self._consume(now, periodic)
        if more:
            return True
        for channel in MOBILE:
            if clock >= self._check.get(channel, 0):
                self._mobile(channel, now)
                self._check[channel] = clock + 8
        if periodic or clock >= self._check.get("links", 0):
            self._health(revision, events, now, periodic)
            self._check["links"] = clock + 8
            if periodic:
                self._check["metrics"] = clock + 60
        return False

    def _run(self):
        while not self._stop.is_set():
            try:
                more = self._tick()
            except (sqlite3.Error, OSError, ValueError, RuntimeError, protocol.ResourceError):
                more = False
            self._stop.wait(0.1 if more else 3)
