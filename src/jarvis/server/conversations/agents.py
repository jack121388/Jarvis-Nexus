"""Latest public state of each worker, scoped to a local Jarvis chat."""
from collections import Counter
from itertools import count
import json
import re
import time

from ...agent_names import MAX_NAME_LENGTH, MAX_NAMES, clean_names, name_key
from ..codex.engine import MAX_PARALLEL_AGENTS, _HIDDEN, _tool_text
from ..values import require, uid
from . import employees


_LIVE = "status IN ('pending','running','waiting')"
_ACTIVE = ("pending", "running", "waiting")
_STATES = _ACTIVE + ("done", "error", "stopped", "unknown")
_EVENTS = ("task", "message", "tool", "status", "result")
_EMPLOYEE = dict(employeeId="", occupation="auto", avatar=0, preferredDevice="auto")
_SUMMARY = ("chat,turn,id,parentId,name,alias,role,model,task,status,activity,updated,started,"
            + ",".join(_EMPLOYEE))
_OFFICE = ("chat,turn,id,parentId,name,alias,role,status,updated,started," + ",".join(_EMPLOYEE))
_REDACTED = """EXISTS(SELECT 1 FROM subagent_withdrawals AS w
                       WHERE w.chat=subagents.chat AND w.turn=subagents.turn
                         AND w.agent=subagents.id AND w.active=1) AS redacted"""
_ID = re.compile("[0-9a-f]{32}")
_STAFF = re.compile("jarvis_staff_[0-9a-f]{24}")
_PRIVATE_ROLE = re.compile(r"(?i)jarvis[-_]staff[-_]|【Jarvis 员工岗位指令")
_UNKNOWN_ROLE = "jarvis_staff_"
_KEEP = ("parentId", "name", "role", "model", "task")
_RECENT = 100
_SIGNAL_TTL = 8
_SIGNAL_LIMIT = 2048
# Relative order only. Several lifecycle events can have the same timestamp.
_ARRIVAL = count()


def recover(db):
    """Run with the store's interruption recovery in a single transaction."""
    # Seed both fresh installations and upgrades without resetting a saved limit.
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS agent_settings(
          id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL,
          parallel INTEGER NOT NULL CHECK(parallel BETWEEN 1 AND {MAX_PARALLEL_AGENTS}))
    """)
    db.execute("INSERT OR IGNORE INTO agent_settings(id,revision,parallel) VALUES(1,0,?)",
               (MAX_PARALLEL_AGENTS,))
    # Editing the roster and changing the parallel limit are independent writes.
    db.execute("""
        CREATE TABLE IF NOT EXISTS agent_names(
          id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, names TEXT NOT NULL)
    """)
    db.execute("INSERT OR IGNORE INTO agent_names(id,revision,names) VALUES(1,0,'[]')")
    employees.recover(db)
    # A worker can change names on resumption, overwriting its last snapshot.
    # Keep each assignment on the turn's write connection until the turn ends.
    # TEMP data rolls back with the parent write and disappears on restart.
    db.execute("""
        CREATE TEMP TABLE IF NOT EXISTS subagent_name_uses(
          turn TEXT NOT NULL, slot TEXT NOT NULL, agent TEXT NOT NULL,
          PRIMARY KEY(turn,slot,agent)) WITHOUT ROWID
    """)
    db.execute("DELETE FROM temp.subagent_name_uses")  # Recovery also ends turns on a reused connection.
    # Only a boolean distinction is needed to protect real roles from
    # provisional name rotation. Never put the private role handle in SQL.
    db.execute("""
        CREATE TEMP TABLE IF NOT EXISTS subagent_role_claims(
          turn TEXT NOT NULL, agent TEXT NOT NULL, PRIMARY KEY(turn,agent)) WITHOUT ROWID
    """)
    db.execute("DELETE FROM temp.subagent_role_claims")
    db.execute("""
        CREATE TABLE IF NOT EXISTS subagents(
          chat TEXT NOT NULL REFERENCES chats(id), turn TEXT NOT NULL REFERENCES turns(id),
          id TEXT NOT NULL, parentId TEXT NOT NULL, name TEXT NOT NULL, role TEXT NOT NULL,
          model TEXT NOT NULL, task TEXT NOT NULL, status TEXT NOT NULL, activity TEXT NOT NULL,
          updated REAL NOT NULL, result TEXT NOT NULL, events TEXT NOT NULL, started REAL,
          alias TEXT NOT NULL DEFAULT '',
          PRIMARY KEY(chat,id))
    """)
    columns = {c[1] for c in db.execute("PRAGMA table_info(subagents)")}
    if "started" not in columns:
        # Earlier records have no reliable start time. Keep it unknown.
        db.execute("ALTER TABLE subagents ADD COLUMN started REAL")
    if "alias" not in columns:
        db.execute("ALTER TABLE subagents ADD COLUMN alias TEXT NOT NULL DEFAULT ''")
    for field, default in _EMPLOYEE.items():
        if field not in columns:
            kind = "INTEGER" if isinstance(default, int) else "TEXT"
            db.execute(f"ALTER TABLE subagents ADD COLUMN {field} {kind} NOT NULL DEFAULT {default!r}")
    db.execute(f"CREATE INDEX IF NOT EXISTS subagents_live ON subagents(updated) WHERE {_LIVE}")
    db.execute(f"CREATE INDEX IF NOT EXISTS subagents_recent ON subagents(updated) WHERE NOT ({_LIVE})")
    db.execute(f"CREATE INDEX IF NOT EXISTS subagents_office ON subagents(chat,turn,updated) WHERE NOT ({_LIVE})")
    # One content-free marker per withdrawn job. Keep the marker if the
    # worker resumes before the client polls, even in the same transaction.
    db.execute("""
        CREATE TABLE IF NOT EXISTS subagent_withdrawals(
          chat TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
          turn TEXT NOT NULL REFERENCES turns(id) ON DELETE CASCADE,
          agent TEXT NOT NULL, marker TEXT NOT NULL, active INTEGER NOT NULL,
          PRIMARY KEY(chat,turn,agent)) WITHOUT ROWID
    """)
    db.execute("CREATE INDEX IF NOT EXISTS subagent_withdrawals_agent ON subagent_withdrawals(chat,agent)")
    db.execute(f"UPDATE subagents SET status='stopped',activity=?,updated=? WHERE {_LIVE}",
               ("服务已重启，跟踪已停止", time.time()))


def limit(db):
    revision, value = db.execute("SELECT revision,parallel FROM agent_settings WHERE id=1").fetchone()
    return dict(revision=revision, value=value, maximum=MAX_PARALLEL_AGENTS)


def save_limit(db, req):
    require(isinstance(req, dict) and set(req) == {"revision", "value"})
    require(type(req["revision"]) is int and 0 <= req["revision"] < 2**53)
    require(type(req["value"]) is int and 1 <= req["value"] <= MAX_PARALLEL_AGENTS,
            f"子 Agent 并行上限须为 1 到 {MAX_PARALLEL_AGENTS} 的整数")
    db.execute("""UPDATE agent_settings SET parallel=:value,revision=revision+1
                  WHERE id=1 AND revision=:revision AND parallel<>:value""", req)
    current = limit(db)
    return current if current["value"] == req["value"] else None


def names(db):
    revision, value = db.execute("SELECT revision,names FROM agent_names WHERE id=1").fetchone()
    return dict(revision=revision, names=json.loads(value), maximum=MAX_NAMES, maxLength=MAX_NAME_LENGTH)


def save_names(db, req):
    require(isinstance(req, dict) and set(req) == {"revision", "names"})
    require(type(req["revision"]) is int and 0 <= req["revision"] < 2**53)
    roster = clean_names(req["names"])
    changed = employees.save_names(db, req["revision"], roster)
    current = names(db)
    if current["revision"] != req["revision"] + changed or current["names"] != roster:
        return None
    return current


def _text(value, limit):
    if not isinstance(value, str) or "\0" in value:
        return ""
    # Keep the broad prefix check for identity fields only. Public file
    # names with the same prefix are handled by the shared tool filters.
    return _HIDDEN if value == _UNKNOWN_ROLE else _tool_text(value, limit)


def _visible(value):
    # Visibility flags must be checked before projecting away the envelope.
    return (isinstance(value, dict) and value.get("isSecret", False) is False
            and value.get("visibility") not in ("private", "hidden", "secret", "internal")
            and not any(value.get(k) for k in ("moderation", "hidden", "isHidden", "private", "isPrivate")))


def _name_state(row):
    # Waiting and tool progress keep the same reservation. Only an unknown
    # status needs a timestamp to distinguish metadata from an ended task.
    status = "running" if row["status"] in _ACTIVE else row["status"]
    return status, row["name"], row["observed"], row["started"] if status == "unknown" else None


def record(data, seen, pending):
    """Accept only bounded, public fields. Event histories are full snapshots."""
    if not _visible(data):
        return False
    key = data.get("id")
    parent = data.get("parentId", "")
    if (not isinstance(key, str) or not _ID.fullmatch(key) or data.get("status") not in _STATES
            or not isinstance(parent, str) or parent == key or (parent and not _ID.fullmatch(parent))):
        return False
    events = data.get("events")
    history = []
    for event in events[-40:] if isinstance(events, list) else ():
        if _visible(event) and event.get("kind") in _EVENTS and event.get("status") in _STATES:
            text = _text(event.get("text"), 2048)
            if text:
                history.append(dict(kind=event["kind"], status=event["status"], text=text))
    # Extract the verified role before the general preview filter conceals
    # it. A missing update keeps its prior evidence within this turn only.
    previous = seen.get(key)
    staff = (previous or {}).get("_employeeRole", "")
    raw = data.get("role")
    if isinstance(raw, str) and _PRIVATE_ROLE.search(raw):
        staff = raw if _STAFF.fullmatch(raw) and (not staff or staff == raw) else _UNKNOWN_ROLE
    # For a private role, only the resolved employee can supply a name.
    # A stale nickname must not impersonate a current employee on fallback.
    name = "" if staff else _text(data.get("name"), 128)
    row = dict(id=key, parentId=parent, status=data["status"], name=name,
               role="" if staff else _text(raw, 128), model=_text(data.get("model"), 128),
               task=_text(data.get("task"), 2048), activity=_text(data.get("activity"), 512),
               result=_text(data.get("result"), 8192),
               events=json.dumps(history, ensure_ascii=False, separators=(",", ":")))
    # A list or wait in a later turn may repeat an outcome without its history.
    # Track work even when the start and completion arrive in the same flush.
    row["observed"] = (row["status"] not in _ACTIVE and
                       all(e["kind"] in ("status", "result") and e["status"] not in _ACTIVE for e in history))
    if staff:
        row["_employeeRole"] = staff
    # Only the public projection can retract an earlier result. Never
    # project an isSecret envelope, even to obtain a worker identifier.
    redacted = data.get("redacted", False) is not False
    if redacted:
        row.update(redacted=True, activity=_HIDDEN, task=_HIDDEN, result="", events="[]")
    elif row["result"] and data.get("verifiedResult") is True:
        row["_verified"] = True
    withdrawals = data.get("withdrawals")
    if type(withdrawals) is int and withdrawals > 0:
        row["_withdrawals"] = withdrawals
    # A verified child turn can supply its original timestamp. On older
    # servers keep the first live observation, even across a batched flush.
    started = data.get("started")
    now = time.time()
    signal = {}
    if data.get("device") in ("mac", "windows", "server"):
        signal["device"] = data["device"]
    peer, at = data.get("peer"), data.get("peerAt")
    if (isinstance(peer, str) and peer != key and (peer == "boss" or _ID.fullmatch(peer))
            and type(at) in (int, float) and 0 < at <= now and now - at < _SIGNAL_TTL):
        signal.update(peer=peer, peerAt=at)
        report = _text(data.get("report"), 512)
        prefix = report.rstrip("…").strip()
        if (prefix and report != _HIDDEN and row["status"] == "done"
                and row["result"] != _HIDDEN and row["result"].startswith(prefix)):
            signal["report"] = report
    elif row["status"] == "done" and not parent and not peer and row["result"] != _HIDDEN:
        # A preview can only quote the public final answer of this worker.
        # Keep it in the existing ephemeral channel, never in chat history.
        preview = _text(data.get("completionPreview"), 512)
        prefix = preview.removesuffix("…").strip()
        if prefix and preview != _HIDDEN and row["result"].startswith(prefix):
            signal["completionPreview"] = preview
    if signal and not redacted:
        row["_signal"] = signal
    if type(started) not in (int, float) or not 0 < started <= now:
        if previous and (previous["status"] in _ACTIVE or row["status"] not in _ACTIVE):
            started = previous["started"]
        else:
            started = now if row["status"] in _ACTIVE else None
    row["started"] = started
    if previous:
        row["observed"] &= previous["observed"]
        for field in _KEEP:
            if not staff or field not in ("name", "role"):
                row[field] = row[field] or previous[field]
        if row == previous:
            return False
    # Keep one full snapshot per worker. Only changes that affect name
    # allocation need their order preserved across workers within this flush.
    # Keep them out of seen, which survives a successful commit.
    seen[key] = row
    changes = pending[key].get("_changes", []) if key in pending else []
    state = _name_state(row)
    if not changes or changes[-1][1] != state:
        changes.append((next(_ARRIVAL), state))
    withdrawn = (pending.get(key, {}).get("_withdrawn", False)
                 or redacted and not (previous or {}).get("redacted")
                 or row.get("_withdrawals", 0) > (previous or {}).get("_withdrawals", 0))
    pending[key] = dict(row, _changes=changes, _withdrawn=withdrawn)
    return True


def _display_name(row):
    return row["alias"] or row["name"] or "子 Agent " + row["id"][:6]


def _joining(old, row):
    if old is None:
        return True
    if row["status"] in _ACTIVE:
        return old["status"] not in _ACTIVE
    # A metadata-only notification can precede a task completed in one flush.
    return (old["status"] == "unknown" and old["turn"] == row["turn"] and old["started"] is None
            and not old["alias"] and row["status"] != "unknown")


def _allocate(db, turn, prior, changes, pending, store):
    """Replay the batch against the live names in the parent write transaction."""
    roster = None
    occupied, assigned = Counter(), Counter()
    uses = Counter()
    # Several provisional workers can receive their first real titles in
    # one flush. Release their reservations together so they can swap slots.
    provisional = set()
    reported = set()
    for key, old in prior.items():
        record = pending[key]
        if record.get("_employeeRole") and not record["observed"]:
            reported.add(key)
            continue
        if (old and old["turn"] == turn and old["status"] in _ACTIVE and not old["task"]
                and not record.get("redacted") and record.get("task") != _HIDDEN
                and (record.get("task") or not old["role"] and record.get("role"))):
            provisional.add(key)
    # Keep real role assignments stable. Ordinary guesses can be corrected
    # within this turn only, including if definitive metadata arrives late.
    placeholders = {}
    plan = employees.schedule(db, store, turn) if provisional or reported else None
    claimed = set()
    if reported:
        db.executemany("INSERT OR IGNORE INTO temp.subagent_role_claims VALUES(?,?)",
                       ((turn, key) for key in reported))
        eligible = {p["_roleAlias"]: p["id"] for p in plan[0].values() if "_roleAlias" in p}
        for key in reported:
            old = prior[key]
            employee = eligible.get(pending[key]["_employeeRole"], "")
            if employee and pending[key]["status"] in _ACTIVE:
                claimed.add(employee)
            if old and old["turn"] == turn and old["employeeId"] != employee:
                provisional.add(key)
    if plan and plan[0] and (claimed or provisional and not plan[1][0]):
        for item in db.execute(f"""
                SELECT id,alias,name,employeeId,occupation,avatar,preferredDevice,status,started,task,role
                FROM subagents WHERE turn=? AND {_LIVE} AND alias<>'' AND NOT EXISTS (
                    SELECT 1 FROM temp.subagent_role_claims AS r
                    WHERE r.turn=subagents.turn AND r.agent=subagents.id)
        """, (turn,)):
            key = item["id"]
            # An actual role takes precedence over a guessed name in the
            # same turn, even when that earlier guess already had a title.
            displaced = item["employeeId"] in claimed
            if key in prior:
                if displaced and not pending[key]["observed"]:
                    provisional.add(key)
            elif displaced or not plan[1][0] and not item["task"] and not item["role"]:
                placeholders[key] = prior[key] = dict(item, turn=turn)
                provisional.add(key)
                changes.append((next(_ARRIVAL), key, (item["status"], item["name"], False, item["started"])))
    for key in provisional:
        old = prior[key]
        if old["status"] in _ACTIVE:
            occupied[name_key(_display_name(old))] -= 1
            assigned[old["employeeId"]] -= 1
        if old["alias"]:
            db.execute("DELETE FROM temp.subagent_name_uses WHERE turn=? AND slot=? AND agent=?",
                       (turn, name_key(old["alias"]), key))
    changes.sort()
    for _, key, (status, name, observed, started) in changes:
        old = prior[key]
        fallback = old["name"] if old and key not in reported else ""
        row = dict(id=key, status=status, name=name or fallback,
                   alias=old["alias"] if old else "", turn=turn, started=started)
        row.update({k: old[k] for k in _EMPLOYEE} if old else _EMPLOYEE)
        late = key in provisional
        if late:
            provisional.remove(key)
        elif old and old["status"] in _ACTIVE:
            occupied[name_key(_display_name(old))] -= 1
            assigned[old["employeeId"]] -= 1
        if not observed and (_joining(old, row) or late):
            if roster is None:
                roster, context = plan or employees.schedule(db, store, turn)
                if roster:
                    uses.update(dict(db.execute("""
                        SELECT slot,count(*) FROM temp.subagent_name_uses
                        WHERE turn=? GROUP BY slot
                    """, (turn,))))
                # Changes before the first arrival (including departures)
                # already contributed their deltas to the counter.
                for active in db.execute(f"SELECT id,alias,name,employeeId FROM subagents WHERE {_LIVE}"):
                    occupied[name_key(_display_name(active))] += 1
                    assigned[active["employeeId"]] += 1
            # Re-resolve resumptions by identity, including renamed profiles
            # and revoked device registrations. An alias is not an identity.
            free = (slot for slot, profile in roster.items()
                    if not occupied[slot] and not assigned[profile["id"]]
                    and (key in reported or profile["id"] not in claimed))
            choice = employees.choose(roster, context, pending.get(key, placeholders.get(key, {})), free, uses,
                                      previous="" if late and key not in placeholders else row["employeeId"])
            if choice is None:
                row.update(_EMPLOYEE, alias="")
            else:
                profile = roster[choice]
                row.update(alias=profile["name"], employeeId=profile["id"],
                           occupation=profile["occupation"], avatar=profile["avatar"],
                           preferredDevice=profile["device"])
            if row["alias"]:
                slot = name_key(row["alias"])
                # Reusing a worker's own name does not count as another hire.
                uses[slot] += db.execute("""
                    INSERT OR IGNORE INTO temp.subagent_name_uses(turn,slot,agent) VALUES(?,?,?)
                """, (turn, slot, key)).rowcount
        if status in _ACTIVE:
            occupied[name_key(_display_name(row))] += 1
            assigned[row["employeeId"]] += 1
        prior[key] = row
    for key, old in placeholders.items():
        row = prior[key]
        if any(row[k] != old[k] for k in ("alias", *_EMPLOYEE)):
            db.execute("""UPDATE subagents SET alias=:alias,employeeId=:employeeId,occupation=:occupation,
                          avatar=:avatar,preferredDevice=:preferredDevice WHERE turn=:turn AND id=:id""", row)


def clear_name_uses(db, turn):
    """End a turn's rotation, including when a newer head superseded it."""
    db.execute("DELETE FROM temp.subagent_role_claims WHERE turn=?", (turn,))
    if db.execute("SELECT 1 FROM temp.subagent_name_uses WHERE turn=? LIMIT 1", (turn,)).fetchone():
        db.execute("DELETE FROM temp.subagent_name_uses WHERE turn=?", (turn,))


def write(db, chat, turn, pending, final, *, store=None):
    """Commit agent snapshots with the parent turn and retain them for retry on failure."""
    prior, changes, rows = {}, [], []
    for key, record in pending.items():
        # A follow-up can reference an existing worker with only its local ID.
        fields = "*" if record["observed"] else _SUMMARY
        old = db.execute(f"""
            SELECT {fields},{_REDACTED},
                   EXISTS(SELECT 1 FROM subagent_withdrawals w
                          WHERE w.chat=subagents.chat AND w.agent=subagents.id) AS had_withdrawal
            FROM subagents WHERE chat=? AND id=?
        """, (chat, key)).fetchone()
        row = dict(record, chat=chat, turn=turn, alias=old["alias"] if old else "")
        staff = row.pop("_employeeRole", "")
        row.pop("_signal", None)
        row.pop("_withdrawals", None)
        redacted = row.pop("redacted", False)
        withdrawn = row.pop("_withdrawn", False)
        verified = row.pop("_verified", False)
        history = row.pop("_changes", None)
        observed = row.pop("observed")
        protected = withdrawn or old and old["had_withdrawal"]
        if protected and not redacted:
            # A restart can separate a withdrawal from a later wait/list
            # echo. Even after a legitimate resume, accept only an actual
            # public child message. Do not republish an unverified hint.
            if not verified and (observed or row["result"]):
                record.pop("_signal", None)
                if observed and not withdrawn:
                    continue
                row["result"] = ""
            events = [e for e in json.loads(row["events"]) if e["kind"] != "result"
                      or verified and e["text"] == row["result"][:2048]]
            row["events"] = json.dumps(events, ensure_ascii=False, separators=(",", ":"))
        if old:
            for field in _KEEP:
                # A resumed thread's previous title belongs to another turn.
                # Do not let it suppress the new worker's first real title.
                if staff and field in ("name", "role"):
                    continue
                if field != "task" or observed or old["turn"] == turn:
                    row[field] = row[field] or old[field]
            if (observed and not redacted and not protected
                    and old["status"] not in _ACTIVE and row["status"] in (old["status"], "unknown")
                    and row["task"] == old["task"]):
                row.update(turn=old["turn"], started=old["started"], status=old["status"],
                           activity=old["activity"] or row["activity"],
                           result=old["result"] or row["result"],
                           events=old["events"] if old["events"] != "[]" else row["events"])
                if all(old[k] == v for k, v in row.items()):
                    continue
        # Do not hold all previous results and event histories while allocating.
        prior[key] = {k: old[k] for k in ("id", "name", "alias", "status", "turn", "started",
                                          "task", "role", *_EMPLOYEE)} if old else None
        if history:
            changes.extend((order, key, state) for order, state in history)
        else:
            # Older callers may pass a single snapshot without a change list.
            changes.append((next(_ARRIVAL), key, _name_state(record)))
        was_hidden = bool(old and old["turn"] == row["turn"] and old["redacted"])
        rows.append((row, redacted, withdrawn, was_hidden))
    _allocate(db, turn, prior, changes, pending, store)
    # Only changes to public snapshots should wake agent feeds.
    before = db.total_changes
    for row, redacted, withdrawn, was_hidden in rows:
        if withdrawn or redacted and not was_hidden:
            db.execute("INSERT OR REPLACE INTO subagent_withdrawals(chat,turn,agent,marker,active) "
                       "VALUES(?,?,?,?,?)", (chat, row["turn"], row["id"], uid(), int(redacted)))
        elif was_hidden and not redacted:
            db.execute("UPDATE subagent_withdrawals SET active=0 WHERE chat=? AND turn=? AND agent=?",
                       (chat, row["turn"], row["id"]))
        row.update({k: prior[row["id"]][k] for k in ("alias", *_EMPLOYEE)})
        row["updated"] = time.time()
        db.execute(f"""
            INSERT OR REPLACE INTO subagents({_SUMMARY},result,events)
            VALUES(:chat,:turn,:id,:parentId,:name,:alias,:role,:model,:task,:status,:activity,:updated,
                   :started,:employeeId,:occupation,:avatar,:preferredDevice,:result,:events)
        """, row)
    if final:
        # A successful parent is not proof that a worker finished successfully.
        stopped = final["state"] == "stopped"
        db.execute(f"UPDATE subagents SET status=?,activity=?,updated=? WHERE chat=? AND turn=? AND {_LIVE}",
                   ("stopped" if stopped else "unknown", "主任务已停止" if stopped else "主任务已结束，结果未确认",
                    time.time(), chat, turn))
    changed = db.total_changes != before
    if final:
        clear_name_uses(db, turn)
    return changed


def publish(signals, chat, turn, pending):
    # Called only after the parent transaction commits. Keep transient
    # animation data out of historical rows, backups and restarted sessions.
    for key, record in pending.items():
        signals.pop((chat, key), None)
        if record.get("_signal"):
            signals[chat, key] = (turn, record["_signal"])
            if len(signals) > _SIGNAL_LIMIT:
                signals.popitem(last=False)


def active_count(db):
    return db.execute(f"SELECT count(*) FROM subagents WHERE {_LIVE}").fetchone()[0]


def withdraw_turn(db, chat, turn):
    """Revoke in-flight previews in the same transaction as a hidden recovery."""
    db.execute("""
        INSERT OR REPLACE INTO subagent_withdrawals(chat,turn,agent,marker,active)
        SELECT chat,turn,id,lower(hex(randomblob(16))),1 FROM subagents WHERE chat=? AND turn=?
    """, (chat, turn))


def _public(row, signals, now):
    item = dict(row)
    if not item.get("employeeId"):
        for key in _EMPLOYEE:
            item.pop(key, None)
    if type(item["started"]) not in (int, float) or not 0 < item["started"] <= item["updated"]:
        item["started"] = None
    item["name"] = _display_name(item)
    if item.pop("redacted", False):
        # Recovery can redact an already committed worker independently of
        # the animation cache. A cached peer or preview is never authoritative.
        item["redacted"] = True
        if "task" in item:
            item.update(task=_HIDDEN, activity=_HIDDEN)
        if "result" in item:
            item.update(result="", events="[]")
        return item
    if signals:
        latest = signals.get((item["chat"], item["id"]))
        if latest and latest[0] == item["turn"]:
            signal = latest[1]
            at = signal.get("peerAt")
            if at and at <= item["updated"] and 0 <= now - at < _SIGNAL_TTL:
                item.update({k: signal[k] for k in ("peer", "peerAt", "device", "report") if k in signal})
            elif (not at and item["status"] == "done" and not item["parentId"]
                  and "completionPreview" in signal and 0 <= now - item["updated"] < _SIGNAL_TTL):
                item["completionPreview"] = signal["completionPreview"]
                if "device" in signal:
                    item["device"] = signal["device"]
            elif "device" in signal and item["status"] in _ACTIVE:
                item["device"] = signal["device"]
    return item


def _office(db, scope, recent, signals, now, more):
    chat, turn, previous = scope
    # The global list and this supplement share one lock, revision and clock.
    # Only the omitted terminal rows of the selected turn (and the turn at
    # handoff) can be missing. Never fetch task bodies or event histories.
    rows = []
    if more:
        included = {row["id"] for row in recent if row["chat"] == chat}
        for row in db.execute(f"""
            SELECT {_OFFICE},{_REDACTED} FROM subagents
            WHERE chat=? AND turn IN (?,?) AND NOT ({_LIVE})
            ORDER BY updated DESC,rowid DESC
        """, (chat, turn, previous or turn)):
            if row["id"] not in included:
                rows.append(_public(row, signals, now))
    # A visit can wait longer than a turn or the eight-second preview TTL.
    # Send only opaque revocations for older turns of this exact chat.
    withdrawals = [list(row) for row in db.execute(
        "SELECT turn,agent,marker FROM subagent_withdrawals WHERE chat=?", (chat,))]
    return dict(chat=chat, turn=turn, previous=previous, agents=rows, withdrawals=withdrawals)


def read(db, revision, chat, agent_id, signals=None, *, office=None):
    now = time.time()
    fields = f"{_SUMMARY},{_REDACTED}"
    current = db.execute(f"SELECT {fields} FROM subagents WHERE {_LIVE} ORDER BY updated DESC,rowid DESC").fetchall()
    recent = db.execute(f"SELECT {fields} FROM subagents WHERE NOT ({_LIVE}) ORDER BY updated DESC,rowid DESC LIMIT ?",
                        (_RECENT + 1,)).fetchall()
    more = len(recent) > _RECENT
    completed = db.execute("SELECT count(*) FROM subagents").fetchone()[0] - len(current) if more else len(recent)
    detail = None
    if chat is not None:
        row = db.execute(f"SELECT {fields},result,events FROM subagents WHERE chat=? AND id=?",
                         (chat, agent_id)).fetchone()
        if row:
            detail = _public(row, signals, now)
            detail["events"] = json.loads(detail["events"])
    recent = recent[:_RECENT]
    result = dict(agents=[_public(row, signals, now) for row in current + recent], agent=detail,
                  more=more, completed=completed, rev=revision)
    if office:
        result["office"] = _office(db, office, recent, signals, now, more)
    return result
