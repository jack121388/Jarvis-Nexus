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
    DAY, DESKTOP, LABELS, LINK_STATES, MOBILE, PROGRESS_PERIODS, ROLES, SIGNAL_STATES, category,
    defaults, metric_state, mobile_text, options, quiet, relevant, report, summary, task_alert,
)
from ._notification_startup import Startup


def _digest(*items):
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()[:32]


def _batch_digest(batch):
    # Time since the last update changes even when the pending batch is
    # identical. Keep the old receipt identity across minute boundaries.
    return _digest({k: v for k, v in batch.items() if k != "idleMinutes"})


def _principal(channel, peer):
    return _digest(channel, peer) if peer else ""


def _workflow_key(run_id):
    # The journal appends the retry count to a 32-character run ID. Keep
    # separate receipts, but let a batch recognize successive outcomes.
    match = re.fullmatch(r"([a-f0-9]{32})\.([1-9][0-9]?)", run_id)
    if match:
        return "workflow/" + _digest(match[1]) + "/" + match[2]
    return "workflow/" + _digest(run_id)


class _CheckingConsent(RuntimeError):
    pass


def _desktop(item):
    # A pre-upgrade desktop can still render the generic decision message.
    # Neither a workflow identifier nor an arbitrary reason is sent to it.
    if item and item["kind"] in ("workflow_timeout", "workflow_waiting"):
        return dict(item, kind="decision", workflowNotice=item["kind"])
    return item


_FEED = """
    SELECT n.seq,n.at,n.kind,n.role,n.task,n.key,n.source,
           t.status,t.code,t.device,t.question,t.control,t.started,t.updated
    FROM notification_feed n LEFT JOIN task_center t ON t.id=n.task
        AND EXISTS(SELECT 1 FROM chats c WHERE c.id=t.chat AND c.archived=0)
"""
_SCHEMA = """
    CREATE TABLE IF NOT EXISTS notification_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT NOT NULL,
        settings TEXT NOT NULL, consumed INTEGER NOT NULL);
    INSERT OR IGNORE INTO notification_settings VALUES(1,'','',0);
    CREATE TABLE IF NOT EXISTS notification_limits(
        event TEXT PRIMARY KEY, edge INTEGER NOT NULL, source INTEGER NOT NULL, since REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS notification_cooldowns(
        route TEXT PRIMARY KEY, owner TEXT NOT NULL, last REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS notification_questions(
        key TEXT NOT NULL, route TEXT NOT NULL, owner TEXT NOT NULL, pending TEXT NOT NULL,
        PRIMARY KEY(key,route));
    CREATE TABLE IF NOT EXISTS notification_routes(
        route TEXT PRIMARY KEY, owner TEXT NOT NULL, since REAL NOT NULL,
        cursor INTEGER NOT NULL, last REAL NOT NULL DEFAULT 0,
        pending TEXT NOT NULL DEFAULT '', edge INTEGER NOT NULL DEFAULT 0,
        delivery TEXT NOT NULL DEFAULT '');
    CREATE TABLE IF NOT EXISTS notification_feed(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL UNIQUE,
        at REAL NOT NULL, kind TEXT NOT NULL, role TEXT NOT NULL, task TEXT NOT NULL);
    -- A queued task can outlive both bounded histories. Keep its acceptance
    -- key until activation has been consumed, including across a rollback.
    CREATE TABLE IF NOT EXISTS notification_queue_receipts(
        task TEXT PRIMARY KEY REFERENCES task_center(id) ON DELETE CASCADE);
    INSERT OR IGNORE INTO notification_queue_receipts
        SELECT n.task FROM notification_feed n JOIN task_center t ON t.id=n.task
        WHERE n.kind='accepted' AND t.kind='queued';
    CREATE TRIGGER IF NOT EXISTS keep_queue_receipt
        AFTER INSERT ON notification_feed WHEN NEW.kind='accepted' BEGIN
        INSERT OR IGNORE INTO notification_queue_receipts
            SELECT id FROM task_center WHERE id=NEW.task AND kind='queued';
    END;
    CREATE TABLE IF NOT EXISTS notification_archives(
        chat TEXT PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE, source INTEGER NOT NULL);
    -- Restoring a chat must not revive a queued alert. Fence events that
    -- have yet to enter the feed in the same transaction as the archive.
    CREATE TRIGGER IF NOT EXISTS retire_chat_alerts
        AFTER UPDATE OF archived ON chats WHEN NEW.archived<>OLD.archived BEGIN
        DELETE FROM notification_feed WHERE task IN (SELECT id FROM task_center WHERE chat=NEW.id);
        INSERT OR REPLACE INTO notification_archives
            SELECT chat,max(seq) FROM task_events
            WHERE chat=NEW.id AND seq>(SELECT consumed FROM notification_settings) GROUP BY chat;
    END;
    -- An archive predating the trigger still has feed rows that older
    -- readers can dispatch after rollback. Preserve queue receipts above.
    DELETE FROM notification_feed WHERE task<>'' AND EXISTS(
        SELECT 1 FROM task_center t JOIN chats c ON c.id=t.chat
        WHERE t.id=notification_feed.task AND c.archived=1);
    CREATE TABLE IF NOT EXISTS notification_signals(
        role TEXT NOT NULL, metric TEXT NOT NULL, binding TEXT NOT NULL, state TEXT NOT NULL,
        PRIMARY KEY(role,metric));
    CREATE TABLE IF NOT EXISTS notification_slots(
        task TEXT NOT NULL, kind TEXT NOT NULL, started REAL NOT NULL, slot INTEGER NOT NULL,
        PRIMARY KEY(task,kind));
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
            self._startup = Startup(self, _workflow_key)
            # Preserve queued receipts and cursors when upgrading an existing store.
            for table, fields in (
                ("notification_routes", {"source": "INTEGER NOT NULL DEFAULT 0",
                                         "claim_key": "TEXT NOT NULL DEFAULT ''",
                                         "claimed": "REAL NOT NULL DEFAULT 0"}),
                ("notification_feed", {"source": "INTEGER NOT NULL DEFAULT 0"}),
            ):
                columns = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
                for name, declaration in fields.items():
                    if name not in columns:
                        self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
            # Older workers also project unconsumed task events after a rollback.
            # Keep the check at the shared feed boundary, after adding source.
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS skip_retired_alerts BEFORE INSERT ON notification_feed
                WHEN NEW.task<>'' AND EXISTS(
                    SELECT 1 FROM task_center t JOIN chats c ON c.id=t.chat
                    LEFT JOIN notification_archives a ON a.chat=t.chat
                    WHERE t.id=NEW.task AND (c.archived OR NEW.source BETWEEN 1 AND a.source
                        OR (NEW.kind='accepted' AND EXISTS(
                            SELECT 1 FROM notification_queue_receipts WHERE task=NEW.task)))
                ) BEGIN
                    SELECT RAISE(IGNORE);
                END
            """)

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

    def channel_checked(self, channel):
        self._startup.checked(channel)

    def _version(self, registration, record):
        generations = getattr(self.store, "channel_generations", {})
        return _digest(registration, record["revision"], *((self._owner(c), generations.get(c)) for c in MOBILE))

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
                _desktop(report(row, row["at"], at=row["at"])) for row in recent
                if self._current(row) and relevant(row, "")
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
                    route = self._route(device)
                    item, edge = self._next(route, result["options"], now)
                    if edge:
                        require(self._owner(device) == registration and self.store.resources.available(device),
                                "设备授权已失效")
                        # A lost HTTP response must not redisplay a possibly seen
                        # system notification. It stays visible in Recent.
                        with self._write():
                            self._claim_question(route, item)
                            self._advance(device, edge, now if item else 0, "")
                        result["alert"] = _desktop(item)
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
            # No unresolved subscription may survive a new settings revision.
            self.db.execute("DELETE FROM notification_startup")
            edge = self._latest()
            source = self.db.execute("SELECT coalesce(max(seq),0) FROM task_events").fetchone()[0]
            consumed = record["consumed"] if self._enabled() else source
            for channel, enabled in selected.items():
                route = device if channel == "desktop" else channel
                if not enabled:
                    # Older servers interpret every route row as consent. Keep
                    # cooldowns separately so rollback cannot revive a channel.
                    self.db.execute("""INSERT OR REPLACE INTO notification_cooldowns
                        SELECT route,owner,max(last,CASE WHEN claim_key=pending THEN claimed ELSE 0 END)
                        FROM notification_routes WHERE route=?""", (route,))
                    self.db.execute("DELETE FROM notification_routes WHERE route=?", (route,))
                    continue
                owner, current = self._owner(route), self._route(route)
                require(owner, "请先完成手机渠道绑定")
                if not current or current["owner"] != owner:
                    self.db.execute("""INSERT OR REPLACE INTO notification_routes
                        (route,owner,since,cursor,source,last) VALUES(?,?,?,?,?,coalesce((
                            SELECT last FROM notification_cooldowns WHERE route=? AND owner=?),0))""",
                                    (route, owner, now, edge, source, route, owner))
                    self.db.execute("DELETE FROM notification_cooldowns WHERE route=?", (route,))
            if not settings["events"]:
                require(not self._enabled(), "请至少选择一类提醒")
            # Do not discard selected events when an unrelated category changes.
            # Fence both the feed and task events still waiting for the worker.
            for event in set(settings["events"]) - set(previous["events"]):
                self.db.execute("INSERT OR REPLACE INTO notification_limits VALUES(?,?,?,?)",
                                (event, edge, source, now))
            removed = set(previous["events"]) - set(settings["events"])
            if removed:
                # Older gateways do not filter queued feed rows by category.
                # Preserve acknowledged history and its deduplication keys.
                self.db.executemany("""DELETE FROM notification_feed WHERE kind=? AND
                                    seq>(SELECT min(cursor) FROM notification_routes)""",
                                    ((kind,) for kind in LABELS if category(kind) in removed))
            if not self._enabled():
                self.db.execute("DELETE FROM notification_signals")
                self._candidates.clear()
            elif previous["events"] != settings["events"]:
                # Unrelated edits must not re-announce the same sustained outage.
                keep = set(settings["events"])
                if keep.intersection({"device", "network"}):
                    keep.add("link")
                for metric in {"memory", "disk", "link"} - keep:
                    self.db.execute("DELETE FROM notification_signals WHERE metric=?", (metric,))
                    for role in ROLES:
                        self._candidates.pop((role, metric), None)
            self.db.execute("UPDATE notification_settings SET settings=?,revision=?,consumed=?",
                            (json.dumps(settings), uid(), consumed))

    def _latest(self):
        return self.db.execute("SELECT coalesce(max(seq),0) FROM notification_feed").fetchone()[0]

    def _emit(self, key, at, kind, role="", task="", *, source=0):
        require(kind in LABELS)
        if task:
            validate_request_id(task)
        self.db.execute("""INSERT OR IGNORE INTO notification_feed(key,at,kind,role,task,source)
                           VALUES(?,?,?,?,?,?)""", (key, at, kind, role if role in ROLES else "", task, source))

    def service_reports(self):
        """Use only the existing explicitly selected device channels and policy."""
        try:
            return not self._stop.is_set() and self._enabled() and "device" in self._settings()[1]["events"]
        except (KeyError, TypeError, ValueError):
            # Invalid legacy preferences must not prevent stopping checks.
            return False

    def service_change(self, token, failed, now):
        # Called by the sampler in its transaction. Store fixed status codes only.
        validate_request_id(token)
        if not self.service_reports():
            return False
        self._emit("service/" + token + "/" + uid(), now,
                   "service_attention" if failed else "service_clear", "server")
        return True

    def _current(self, row, *, dispatch=False):
        if row["kind"] in PROGRESS_PERIODS:
            # A pre-submission restart can retain the task ID and start a new
            # clock. Do not attach a delayed update to that new execution.
            delay = PROGRESS_PERIODS[row["kind"]]
            return bool(row["started"] and row["at"] >= row["started"] + delay)
        if row["kind"] in ("service_attention", "service_clear"):
            # Check again when dispatching a delayed mobile notification.
            monitor = getattr(getattr(getattr(self.store, "workflows", None), "maintenance", None),
                              "monitor", None)
            match = re.fullmatch(r"service/([a-f0-9]{32})/[a-f0-9]{32}", row["key"])
            if not match or not monitor:
                return False
            allowed = monitor.reportable(match[1])
            if dispatch and allowed is None:
                raise _CheckingConsent
            return bool(allowed)
        # One turn can cycle through an async form and a blocking RPC. Never
        # attribute a replaced form to the currently visible question.
        return (not row["key"].startswith("question/") or
                row["key"] == "question/" + _digest(row["task"], row["question"]))

    def _claim_question(self, route, item):
        if not item or item["kind"] != "question":
            return
        row = self.db.execute("SELECT question FROM task_center WHERE id=?", (item["task"],)).fetchone()
        if row and row["question"]:
            key = "question/" + _digest(item["task"], row["question"])
            self.db.execute("INSERT OR REPLACE INTO notification_questions VALUES(?,?,?,?)",
                            (key, route["route"], route["owner"], route["pending"]))

    def workflow(self, run_id, status, *, role="", task=""):
        """Trusted, terminal workflow callback. No public arbitrary alert endpoint."""
        require(isinstance(run_id, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", run_id))
        require(status in ("completed", "failed") and role in (*ROLES, ""))
        with self.store.lock:
            self._workflow_event(_workflow_key(run_id), "workflow_" + status, role, task)

    def _workflow_event(self, key, kind, role, task=""):
        if self._stop.is_set():
            return
        enabled = self._enabled()
        if not enabled and (task or not self._startup.unchecked):
            return
        record, settings = self._settings()
        if "workflow" not in settings["events"]:
            return
        now = time.time()
        with self._write():
            if key.endswith("/wait"):
                self.db.execute("DELETE FROM notification_feed WHERE key=? AND kind<>?", (key, kind))
                self.db.execute("DELETE FROM notification_startup WHERE key=? AND kind<>?", (key, kind))
            if enabled:
                self._startup.before_event()
                self._emit(key, now, kind, role, task)
            else:
                self._startup.hold(record["revision"], key, now, kind, role)

    def workflow_wait(self, run_id, state, *, role=""):
        """One pending reminder per run. Retire it in the same transaction as resolution."""
        validate_request_id(run_id)
        require(state in ("", "timeout", "waiting") and role in (*ROLES, ""))
        key = _workflow_key(run_id) + "/wait"
        with self.store.lock, self._write():
            if not state:
                self.db.execute("DELETE FROM notification_feed WHERE key=?", (key,))
                self.db.execute("DELETE FROM notification_startup WHERE key=?", (key,))
            else:
                self._workflow_event(key, "workflow_" + state, role)

    def _progress(self, kind, task, role, started, at, *, source=0):
        period = PROGRESS_PERIODS[kind]
        slot = int((at - started) // period)
        # The bounded history can be evicted by a burst while a task is still
        # in the same time slot. Keep one watermark per active task and kind.
        changed = self.db.execute("""
            INSERT INTO notification_slots(task,kind,started,slot) VALUES(?,?,?,?)
            ON CONFLICT(task,kind) DO UPDATE SET started=excluded.started,slot=excluded.slot
            WHERE started<>excluded.started OR slot<excluded.slot
        """, (task, kind, started, slot)).rowcount
        if not changed:
            return
        key = f"{kind}/{task}/{slot}"
        boundary = started + slot * period
        # Keep the original key on upgrade, but retire its previous execution.
        self.db.execute("DELETE FROM notification_feed WHERE key=? AND at<?", (key, boundary))
        self._emit(key, at if kind == "stage" else boundary, kind, role, task, source=source)

    def _consume(self, now, periodic):
        record, settings = self._settings()
        events = settings["events"]
        limits = {row["event"]: row["source"] for row in self.db.execute("SELECT * FROM notification_limits")}
        rows = self.db.execute("""
            SELECT e.seq,e.at,e.task,e.kind,e.status,e.role,e.code,t.started,t.question,
                CASE WHEN e.kind='status' AND e.code IN ('accepted','started') THEN (
                    SELECT min(a.seq) FROM task_events a WHERE a.task=e.task AND a.kind='status'
                    AND a.code IN ('accepted','started')
                ) END AS first_accept,
                CASE WHEN e.code='question' THEN (
                    SELECT max(q.seq) FROM task_events q WHERE q.task=e.task AND q.kind='status'
                ) END AS latest_status
            FROM task_events e JOIN task_center t ON t.id=e.task
            WHERE e.seq>? ORDER BY e.seq LIMIT 256
        """, (record["consumed"],)).fetchall()
        if rows or periodic:
            with self._write():
                for row in rows:
                    kind = task_alert(row)
                    if (not kind or category(kind) not in events or row["at"] < now - DAY
                            or row["seq"] <= limits.get(category(kind), 0)):
                        continue
                    key = "event/" + str(row["seq"])
                    # Enqueue and start share one receipt, even if a change of
                    # subscription removed its pending feed row on another route.
                    if kind == "accepted" and row["seq"] != row["first_accept"]:
                        continue
                    if kind in ("accepted", "completed", "failed"):
                        key = kind + "/" + row["task"]
                    elif kind == "question" and row["question"]:
                        if row["seq"] != row["latest_status"]:
                            continue
                        key = "question/" + _digest(row["task"], row["question"])
                        # A form masked by a blocking RPC can reappear behind
                        # a route's cursor. Offer it only to unserved routes.
                        self.db.execute("DELETE FROM notification_feed WHERE key=?", (key,))
                    elif kind == "stage":
                        self._progress(kind, row["task"], row["role"], row["started"], row["at"],
                                       source=row["seq"])
                        continue
                    self._emit(key, row["at"], kind, row["role"], row["task"], source=row["seq"])
                if rows:
                    self.db.execute("UPDATE notification_settings SET consumed=?", (rows[-1]["seq"],))
                if periodic:
                    if len(rows) < 256:  # An activation can still be waiting on the next page.
                        self.db.execute("""DELETE FROM notification_queue_receipts WHERE NOT EXISTS(
                            SELECT 1 FROM task_center t WHERE t.id=notification_queue_receipts.task
                            AND t.kind='queued')""")
                    self.db.execute("""DELETE FROM notification_archives
                        WHERE source<=(SELECT consumed FROM notification_settings)""")
                    if "progress" in events:
                        period = PROGRESS_PERIODS["progress"]
                        # Skip tasks already sampled in this slot so a busy
                        # server does not scan the same first 256 forever.
                        for row in self.db.execute("""
                            SELECT t.id,t.started,t.role FROM task_center t WHERE t.status='running'
                            AND t.kind='turn' AND t.control='' AND t.started>0 AND t.started<=?
                            AND NOT EXISTS(SELECT 1 FROM notification_slots s WHERE s.task=t.id
                                AND s.kind='progress' AND s.started=t.started AND t.started + (s.slot + 1) * ? > ?)
                            ORDER BY t.started,t.id LIMIT 256
                        """, (now - period, period, now)).fetchall():
                            self._progress("progress", row["id"], row["role"], row["started"], now)
                    self.db.execute("""DELETE FROM notification_slots WHERE NOT EXISTS(
                        SELECT 1 FROM task_center t WHERE t.id=notification_slots.task
                        AND t.started=notification_slots.started AND t.status NOT IN ('completed','failed','cancelled'))
                    """)
                    self.db.execute("""DELETE FROM notification_feed WHERE at<? OR seq<=(
                        SELECT seq FROM notification_feed ORDER BY seq DESC LIMIT 1 OFFSET 2048)
                        OR (task!='' AND NOT EXISTS(SELECT 1 FROM task_center WHERE id=task))
                    """, (now - 7 * DAY,))
                    self.db.execute("""DELETE FROM notification_questions WHERE NOT EXISTS(
                        SELECT 1 FROM notification_feed n WHERE n.key=notification_questions.key)""")
        return record["revision"], events, len(rows) == 256

    def _batch(self, route, edge, now, settings, direct=()):
        limits = {row["event"]: row for row in self.db.execute("SELECT * FROM notification_limits")}
        signals = {}
        rows = self.db.execute(_FEED + """
            WHERE n.seq>? AND n.seq<=? AND n.at>=? AND (n.source=0 OR n.source>?)
                AND NOT EXISTS(SELECT 1 FROM notification_questions q
                    WHERE q.key=n.key AND q.route=? AND q.owner=? AND (q.pending='' OR q.pending<>?))
            ORDER BY n.seq
        """, (route["cursor"], edge, max(route["since"], now - DAY), route["source"],
              route["route"], route["owner"], route["pending"]))

        def selected(row):
            kind, role = row["kind"], row["role"]
            event = category(kind)
            limit = limits.get(event)
            if event not in settings["events"] or (
                    limit and (row["seq"] <= limit["edge"] or row["at"] < limit["since"])):
                return False
            if kind in SIGNAL_STATES:
                # Quiet hours or an expired phone window can span a recovery,
                # withdrawal or replacement of the enrolled computer.
                metric = "link" if kind in LINK_STATES else event
                key = (role, metric)
                if key not in signals:
                    signal = self.db.execute("""SELECT binding,state FROM notification_signals
                        WHERE role=? AND metric=?""", key).fetchone()
                    current = (signal and signal["binding"] == self._owner(role)
                               and (metric == "link" or self.store.resources.status(role) in ("server", "offline")))
                    signals[key] = signal["state"] if current else None
                return signals[key] in SIGNAL_STATES[kind]
            return self._current(row, dispatch=True)

        return summary((row for row in rows if selected(row)), route["route"], direct, settings["events"], now=now)

    @staticmethod
    def _due(route, settings, now):
        return not quiet(settings, now) and (not route["last"] or now >= route["last"] + settings["interval"])

    def _next(self, route, settings, now):
        if self._due(route, settings, now):
            edge = self._latest()
            if edge > route["cursor"]:
                try:
                    return self._batch(route, edge, now, settings), edge
                except _CheckingConsent:
                    pass
        return None, 0

    def _advance(self, route, edge, now, state):
        self.db.execute("""UPDATE notification_routes SET cursor=?,pending='',edge=0,claimed=0,claim_key='',
            last=CASE WHEN ?>0 THEN ? ELSE last END,delivery=? WHERE route=?""",
                        (edge, now, now, state, route))

    def mobile_policy(self, channel, peer, token):
        return self.mobile_plan(channel, peer, token)[0]

    def mobile_plan(self, channel, peer, token, *, direct=None):
        """Check the queue key and rebuild the dispatch from the live, selected feed."""
        if self._stop.is_set() or not self.store.lock.acquire(blocking=False):
            return "defer", None
        try:
            route = self._route(channel)
            if (not route or not route["pending"] or route["owner"] != _principal(channel, peer)
                    or token != notice_id(peer, route["pending"])):
                return "expire", None
            if self.store.channel_peers.get(channel) != peer:
                return "defer", None
            now = time.time()
            settings = self._settings()[1]
            if not self._due(route, settings, now):
                return "defer", None
            batch = self._batch(route, route["edge"], now, settings)
            if not batch or (direct is None and not route["pending"].endswith("." + _batch_digest(batch))):
                return "expire", None
            if direct is not None:
                # A reply window may open hours after queueing. Include newer
                # events exactly once, omitting any covered by direct replies.
                edge = self._latest()
                batch = self._batch(route, edge, now, settings, direct)
                with self._write():
                    if not batch:
                        self._advance(channel, edge, 0, "expired")
                        return "expire", None
                    self._claim_question(route, batch)
                    self.db.execute("UPDATE notification_routes SET edge=?,claimed=?,claim_key=pending WHERE route=?",
                                    (edge, now, channel))
            return "allow", mobile_text(batch)
        except (sqlite3.Error, ValueError, KeyError, TypeError, OSError, _CheckingConsent):
            return "defer", None
        finally:
            self.store.lock.release()

    def _mobile(self, channel, now):
        with self.store.lock:
            if self.store.channel_peers.get(channel):
                self._startup.checked(channel)
            route = self._route(channel)
            if not route or route["owner"] != self._owner(channel) or self._stop.is_set():
                return
            settings = self._settings()[1]
            key = route["pending"]
            if not key:
                batch, edge = self._next(route, settings, now)
                if not edge:
                    return
                with self._write():
                    if not batch:
                        return self._advance(channel, edge, 0, route["delivery"])
                    key = "jarvis.alert." + uid() + "." + _batch_digest(batch)
                    self.db.execute("""UPDATE notification_routes SET pending=?,edge=?,claimed=0,claim_key=''
                                       WHERE route=?""",
                                    (key, edge, channel))
            peer = self.store.channel_peers.get(channel)
        # Never hold Store.lock while entering the channel DB. The persistent
        # batch key survives crashes on either side of the queue operation.
        state = channels.notice_status(self.store.root, channel, key) if route["pending"] else "missing"
        if state == "missing" and route["claim_key"] == key:
            # A replaced channel database cannot disprove a previous delivery.
            # An older server can consume it without clearing the newer fields.
            state = "uncertain"
        if state == "missing":
            verdict, text = self.mobile_plan(channel, peer, notice_id(peer, key))
            if verdict == "defer":
                return
            state = (channels.queue_notice(self.store, channel, key, text)
                     if verdict == "allow" else "expired")
        with self.store.lock:
            if self._stop.is_set():
                return
            current = self._route(channel)
            if not current or current["pending"] != key or current["owner"] != self._owner(channel):
                return
            if state in ("accepted", "uncertain", "failed"):
                with self._write():
                    # The gateway may have refreshed the batch while we were
                    # reading its receipt, including across a server restart.
                    claimed = current["claimed"] if current["claim_key"] == key else now
                    self._advance(channel, current["edge"], claimed, state)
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
            if metric == "link":
                # An offline device supplies no evidence of data-link recovery.
                # Conversely, an authenticated heartbeat proves device presence
                # even if its separate data connection has not recovered yet.
                if value == "device" and "device" not in settings["events"] and before == "network":
                    value = None
                elif value == "network" and "network" not in settings["events"] and before == "device":
                    value = "ok"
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
                if row and row["binding"] != binding:
                    # A healthy first reading on a replacement machine must
                    # never validate the old machine's delayed recovery.
                    kinds = LINK_STATES if metric == "link" else (metric + "_low", metric + "_up")
                    self.db.executemany("DELETE FROM notification_feed WHERE role=? AND kind=?",
                                        ((role, old) for old in kinds))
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
            self._startup.retry()
            if self._stop.is_set() or not self._enabled():
                return False
            revision, events, more = self._consume(now, periodic)
        if more:
            return True
        for channel in MOBILE:
            if clock >= self._check.get(channel, 0):
                try:
                    self._mobile(channel, now)
                except (sqlite3.Error, OSError, ValueError, RuntimeError):
                    # An unavailable queue cannot block the other phone or sensors.
                    pass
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
