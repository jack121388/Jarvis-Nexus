"""Immutable receipts saved in the successful turn, never a second file store."""
from __future__ import annotations

import json
import re
import time

from ..values import require, uid, validate_request_id
from . import _delivery_files as files, _snapshot_files as safety


_PAGE = 12
_ID = re.compile("[a-f0-9]{32}")
_HASH = re.compile("[a-f0-9]{64}")
# Match the partial index exactly. Unreadable legacy messages must not block startup.
_PRESENT = ("CASE WHEN json_valid(content) THEN CASE WHEN json_extract(content,'$.state')='done' "
            "THEN json_array_length(content,'$._deliveries') END END BETWEEN 1 AND "
            + str(files.MAX_FILES))
_SELECT = ("SELECT id, json_extract(content,'$._deliveries') AS records FROM turns "
           "WHERE chat=? AND " + _PRESENT)
_ORDER = " ORDER BY created DESC,rowid DESC"


def install(db):
    db.execute("CREATE INDEX IF NOT EXISTS by_delivery ON turns(chat,created) WHERE " + _PRESENT)


def record(store, cid, tid, turn, cwd):
    """Prepare metadata outside the write transaction. Store commits it with the final answer."""
    answer = turn.get("answer")
    if (turn.get("state") != "done" or not isinstance(answer, str) or not answer.strip()
            or safety.redacted(turn)):
        return []
    paths = list(files.nominated(cwd, answer))
    if not paths:
        return []
    with store.lock:
        row = store.db.execute("SELECT project FROM chats JOIN turns ON chat=chats.id "
                               "WHERE chat=? AND turns.id=?", (cid, tid)).fetchone()
        if not row or store.project_path(row["project"]) != str(cwd):
            return []
    result, budget = [], 64 << 20
    deadline = time.monotonic() + 4
    at = time.time()
    for path in paths:
        if len(result) >= files.MAX_FILES or time.monotonic() >= deadline:
            break
        try:
            attrs, payload = files.read(cwd, path, budget=budget)
        except ValueError:
            continue
        budget -= len(payload)
        del payload
        result.append(dict(attrs, id=uid(), at=at))
    return result


def _valid(items):
    if not isinstance(items, list) or not 0 < len(items) <= files.MAX_FILES:
        return False
    try:
        return (all(isinstance(it, dict) and _ID.fullmatch(it["id"]) and files.eligible(it["path"])
                    and type(it["size"]) is int and 0 <= it["size"] <= files.LIMIT
                    and type(it["at"]) in (float, int) and 0 < it["at"] < 253402300800
                    and all(_HASH.fullmatch(it[key]) for key in ("version", "root", "parent", "sha256"))
                    for it in items) and len({it["id"] for it in items}) == len(items))
    except (KeyError, TypeError, ValueError):
        return False


def count(body):
    items = body.get("_deliveries")
    return len(items) if body.get("state") == "done" and _valid(items) else 0


def publish(body):
    """History, search and session state never include paths, hashes or file identities."""
    n = count(body)
    body.pop("_deliveries", None)
    body.pop("deliveryCount", None)
    if n:
        body["deliveryCount"] = n


def _items(row):
    if row:
        try:
            items = json.loads(row["records"])
        except (TypeError, ValueError, RecursionError):
            return []
        if _valid(items):
            return items
    return []


def summary(store, cid):
    """Only the newest delivery is needed to draw the current office."""
    row = store.db.execute(_SELECT + _ORDER + " LIMIT 1", (cid,)).fetchone()
    items = _items(row)
    return dict(chat=cid, turn=row["id"], count=len(items)) if items else {}


def _page(db, cid, pid, turn, before):
    sql, args = _SELECT, [cid]
    if turn:
        sql += " AND id=?"
        args.append(turn)
    elif before:
        cursor = db.execute("SELECT created,rowid FROM turns WHERE chat=? AND id=? AND " + _PRESENT,
                            (cid, before)).fetchone()
        require(cursor, files.UNAVAILABLE)
        sql += " AND (created,rowid)<(?,?)"
        args.extend(cursor)
    rows = db.execute(sql + _ORDER + " LIMIT ?", (*args, _PAGE + 1)).fetchall()
    items = []
    for row in rows[:_PAGE]:
        for entry in _items(row):
            items.append(dict(turn=row["id"], name=entry["path"].rsplit("/", 1)[-1],
                              **{k: entry[k] for k in ("id", "at", "size", "sha256")}))
    return dict(chat=cid, project=pid, items=items, before=rows[_PAGE - 1]["id"] if len(rows) > _PAGE else "")


def _get(db, cid, turn, key):
    row = db.execute(_SELECT + " AND id=?", (cid, turn)).fetchone()
    item = next((it for it in _items(row) if it["id"] == key), None)
    require(item, files.UNAVAILABLE)
    return item


def handle(store, device, req, *, authorize=None):
    """The only read argument identifying a file is a receipt ID, never a path."""
    if authorize:
        authorize()
    require(device in ("windows", "mac") and isinstance(req, dict))
    keys = {"action", "chat", "project"}
    action = req.get("action")
    require(action == "list" and set(req) in (keys, keys | {"turn"}, keys | {"before"})
            or action == "read" and set(req) == keys | {"turn", "id"})
    for key in req.keys() - {"action"}:
        validate_request_id(req[key])
    cid, pid, turn = req["chat"], req["project"], req.get("turn")
    with store.lock:
        require(store._chat(cid)["project"] == pid, files.UNAVAILABLE)
        if action == "list":
            result = _page(store.db, cid, pid, turn, req.get("before"))
        else:
            item = _get(store.db, cid, turn, req["id"])
            cwd = store.project_path(pid)
    if action == "read":
        _, result = files.read(cwd, item["path"], expected=item)
        # A project can be retired or a task redacted during the disk read.
        with store.lock:
            require(store._chat(cid)["project"] == pid and store.project_path(pid) == cwd
                    and _get(store.db, cid, turn, req["id"]) == item, files.UNAVAILABLE)
    if authorize:
        authorize()
    return result
