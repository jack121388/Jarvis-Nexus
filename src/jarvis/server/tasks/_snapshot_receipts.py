"""Optional historical byte matches, independent of file-tool attribution."""
from __future__ import annotations

from collections import Counter
import hashlib
import json

from ..codex.agents import _private
from ..codex.engine import _HIDDEN
from . import _snapshot_files as files, deliveries
from .journal import public


_FIELDS = {"id", "at", "path", "size", "root", "parent", "version", "sha256", "worker", "workerTurn"}


def _turn(store, tid, project):
    return store.db.execute("""
        SELECT t.chat,t.content FROM turns t JOIN chats c ON c.id=t.chat
        WHERE t.id=? AND c.project=?
    """, (tid, project)).fetchone()


def _receipts(content, tid):
    # Running checkpoints are private. Never infer a receipt from an answer,
    # a link, an employee's current assignment or a file on disk.
    if '"_deliveries"' not in content:
        return []
    turn = json.loads(content)
    if (not deliveries.count(turn) or turn.get("_localOnly") or _private(turn)
            or turn.get("concealed") or turn.get("redacted") or files.redacted(turn)
            or not isinstance(turn.get("answer", ""), str)
            or public(turn.get("answer"), 8192) == _HIDDEN):
        return []
    items = turn["_deliveries"]
    if any(item.get("workerTurn", tid) != tid for item in items):
        return []
    return items


def _matches(db, task, items):
    # At most one indexed batch of 16 candidates. Read no other snapshot
    # payloads and never hold Store.lock while reading or hashing the blobs.
    by_path = {it["path"]: it for it in items if it["root"] == task["root_id"]}
    if not by_path:
        return {}
    marks = ",".join("?" for _ in by_path)
    rows = db.execute(f"""
        SELECT id,path,parent,stamp,after FROM entries
        WHERE task=? AND path IN ({marks}) AND length(after) BETWEEN 0 AND ?
    """, (task["id"], *by_path, files.FILE_LIMIT))
    matched = {}
    for row in rows:
        item = by_path[row["path"]]
        data = row["after"]
        if (row["parent"] == item["parent"] and row["stamp"] == item["version"]
                and isinstance(data, bytes) and len(data) == item["size"]
                and hashlib.sha256(data).hexdigest() == item["sha256"]
                and files.public(data, row["path"])):
            matched[item["id"]] = row["id"]
    return matched


def attach(store, result, task, db=None):
    """The list polls one focused turn. Only details can publish a match."""
    if not task or task["state"] != "ready":
        return
    tid, pid = task["id"], task["project"]
    with store.lock:
        original = _turn(store, tid, pid)
    if not original or not (items := _receipts(original[1], tid)):
        return
    cid = original[0]
    # Only ordinary, unambiguous receipts qualify. Use the entire public
    # delivery page to number same-named employees just as the Files dialog does.
    paths = Counter(item["path"] for item in items)
    ordinary = [it for it in items if paths[it["path"]] == 1 and it.keys() <= _FIELDS]
    if not ordinary:
        return
    eligible = {it["id"] for it in ordinary}
    keys = [(tid, it["id"], it.get("worker")) for it in items]
    matched = _matches(db, task, ordinary) if db is not None else {}
    # A withdrawal, reassignment or deletion can commit during the byte
    # comparison. Resolve public names and active withdrawals at the end.
    with store.lock:
        if original != _turn(store, tid, pid):
            return
        sources = [s for s in deliveries._sources(store.db, cid, keys) if s["id"] in eligible]
        if not sources:
            return
        revision = store._version("delivery", cid, None)
        stamp = store._version("snapshot-deliveries", tid, (cid, pid, revision, ordinary, sources))
    # The stamp also catches receipts committed after the snapshot was sealed.
    # Do not expose any receipt paths, file hashes, worker IDs or private text.
    result["deliveryCheck"] = stamp
    matches = [dict(file=matched[s["id"]], kind=s["kind"],
                    **{k: s[k] for k in ("name", "number") if k in s})
               for s in sources if s["id"] in matched]
    if matches:
        result["deliveryMatches"] = dict(task=tid, project=pid, chat=cid, revision=revision,
                                         version=task["version"], items=matches)
