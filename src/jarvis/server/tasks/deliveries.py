"""Immutable receipts for final answers and independently verified worker results."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3
import time
from typing import NamedTuple

from ...agent_names import name_key
from ..codex.agents import _PRIVATE_ROLE
from ..codex.engine import _HIDDEN
from ..values import require, uid, validate_request_id
from . import _delivery_downloads as downloads, _delivery_files as files, _snapshot_files as safety
from ._delivery_checkpoints import Checkpoint, recover
from ._delivery_downloads import begin
from .journal import public, worker_id


_PAGE = 12
_ID = re.compile("[a-f0-9]{32}")
_HASH = re.compile("[a-f0-9]{64}")
# Match the partial index exactly. Unreadable legacy messages must not block startup.
_PRESENT = ("CASE WHEN json_valid(content) THEN CASE WHEN json_extract(content,'$.state')='done' "
            "OR (json_extract(content,'$.state') IN ('error','stopped') "
            "AND json_extract(content,'$._deliveries[0].workerTurn')=id) "
            "THEN json_array_length(content,'$._deliveries') END END BETWEEN 1 AND "
            + str(files.MAX_FILES))
_SELECT = ("SELECT id, json_extract(content,'$.state') AS state, "
           "json_extract(content,'$._deliveries') AS records FROM turns "
           "WHERE chat=? AND " + _PRESENT)
_ORDER = " ORDER BY created DESC,rowid DESC"


def install(db):
    # Older servers can keep using their completed-only partial index on rollback.
    db.execute("CREATE INDEX IF NOT EXISTS by_delivery_v2 ON turns(chat,created) WHERE " + _PRESENT)


class _Claim(NamedTuple):
    name: str
    worker: str
    at: int
    binary: bool


class Reports:
    """Verified final messages from this execution only, never replayed wait/list results."""

    def __init__(self, cwd):
        self.cwd = cwd
        self.answers = {}
        self.excluded = set()
        self.current = True
        self.ended = None
        self._checkpoint = None

    def bind(self, store, cid, tid, turn, evidence, flush):
        self._checkpoint = Checkpoint(self, store, cid, tid, turn, evidence, flush)

    def conceal(self):
        self.current = False
        if self._checkpoint:
            self._checkpoint.clear()

    def observe(self, row):
        key = row["id"]
        old = self.answers.get(key)
        excluded = len(self.excluded)
        self._observe(row)
        new = self.answers.get(key)
        if (self._checkpoint and self.current and (len(self.excluded) != excluded or
                old != new and ((old and old[2]) or (new and new[2])))):
            self._checkpoint.changed(key, new)

    def _observe(self, row):
        if self.ended is not None:
            # The writer will reject receipts prepared during a late correction.
            self.conceal()
            return
        key, text = row["id"], row["result"]
        prior = self.answers.pop(key, None)
        if row.get("redacted") or row["status"] in ("error", "stopped"):
            # Keep no withdrawn result. Exclude even an echo in the parent,
            # without losing the other workers' independently verified files.
            if prior or row.get("_verified"):
                for binary in (False, True):
                    self.excluded.update(hash(Path(name)) for name in files.nominated(
                        self.cwd, prior[0] if prior else text, downloads=binary))
            elif row.get("redacted"):
                self.conceal()
            return
        if row.get("_verified") and not row["observed"] and text:
            # A status or acknowledgement may follow the first public final
            # message. It cannot extend the worker's file creation window.
            at = prior[1] if prior and prior[0] == text else time.time_ns()
            self.answers[key] = text, at, row["status"] == "done"

    def finish(self):
        if self.ended is None:
            self.ended = time.time_ns()

    def claims(self, tid, deadline):
        claims = {}
        for agent, (answer, at, done) in self.answers.items():
            if time.monotonic() >= deadline:
                return {}
            if not done or public(answer, 8192) == _HIDDEN:
                continue
            owner = worker_id(tid, agent)
            ordinary = list(files.nominated(self.cwd, answer, worker=True))
            binaries = list(files.nominated(self.cwd, answer, downloads=True))
            for name in dict.fromkeys(ordinary + binaries):
                path = Path(name)
                if hash(path) in self.excluded:
                    continue
                # Never assign a shared path to whichever employee finished last.
                if path in claims:
                    if claims[path] and claims[path].worker != owner:
                        claims[path] = None
                elif len(claims) < 48:
                    claims[path] = _Claim(name, owner, at, name in binaries)
        return {path: claim for path, claim in claims.items() if claim}


def restricted_tool(tool):
    try:
        return safety.redacted(dict(tools=[tool]))
    except (AttributeError, TypeError, ValueError):
        return True


def record(store, cid, tid, turn, cwd, *, evidence=None, reports=None, skip=()):
    """Prepare metadata outside the write transaction. Store commits it with the final answer."""
    state, answer = turn.get("state"), turn.get("answer", "")
    if (state not in ("done", "error", "stopped") or not isinstance(answer, str)
            or safety.redacted(turn) or answer == _HIDDEN
            or reports and not reports.current):
        return []
    if state != "done":
        # Never use a partial parent message as evidence of a delivered file.
        if public(answer, 8192) == _HIDDEN:
            return []
        answer = ""
    deadline = time.monotonic() + 4
    paths = list(files.nominated(cwd, answer))
    requested = list(files.nominated(cwd, answer, downloads=True)) if evidence and "](" in answer else []
    if reports and reports.excluded:
        paths = [p for p in paths if hash(Path(p)) not in reports.excluded]
        requested = [p for p in requested if hash(Path(p)) not in reports.excluded]
    claims = {}
    if reports and reports.answers and evidence and public(answer, 8192) != _HIDDEN:
        claims = reports.claims(tid, deadline)
        for path in skip:
            claims.pop(path, None)
    if not paths and not requested and not claims:
        return []
    known = {}
    with store.lock:
        row = store.db.execute("SELECT project,turns.created FROM chats JOIN turns ON chat=chats.id "
                               "WHERE chat=? AND turns.id=?", (cid, tid)).fetchone()
        if not row or store.project_path(row["project"]) != str(cwd):
            return []
        if claims and downloads.consistent(store, evidence, cid, tid, row["project"], turn):
            paths = list({Path(name): name for name in paths + [c.name for c in claims.values()]}.values())
            requested = list({Path(name): name for name in requested +
                              [c.name for c in claims.values() if c.binary]}.values())
        else:
            claims = {}
        if requested and not downloads.active(store, evidence, cid, tid, row["project"], turn):
            requested = []
        if requested and evidence.capture.index.artifacts:
            # An earlier immutable receipt can prove an in-place, same-size edit
            # only when its entire original file version matches the baseline.
            for prior in store.db.execute(_SELECT + _ORDER + " LIMIT 8", (cid,)):
                for item in _items(prior):
                    if item["path"] in requested:
                        known[item["path"], item["version"], item["parent"], item["root"]] = item["sha256"]
    result, budget = [], 64 << 20
    at = time.time()
    for path in paths:
        if len(result) >= files.MAX_FILES or time.monotonic() >= deadline:
            break
        claim = claims.get(Path(path))
        started = None
        if claim:
            # Some filesystems round writes down to the previous clock tick.
            # Only the inventory can prove a name was absent before submission.
            started = (int(row["created"] * 1_000_000_000) if evidence.capture.index.missing(path)
                       else evidence.started)
        try:
            attrs, payload = files.read(cwd, path, budget=budget,
                                        reported=claim.at if claim else reports and reports.ended,
                                        started=started,
                                        root=evidence.capture.identity if evidence else None)
        except ValueError:
            continue
        budget -= len(payload)
        del payload
        if claim:
            attrs["worker"] = claim.worker
        result.append(dict(attrs, id=uid(), at=at))
    if requested:
        allowance, extra = downloads.Budget(deadline), []
        added = downloads.additions(turn, evidence.capture.root)
        ordinary = {item["path"] for item in result}
        for path in requested:
            if len(result) + len(extra) >= files.MAX_FILES or time.monotonic() >= deadline:
                break
            if path in ordinary:
                continue
            claim = claims.get(Path(path))
            try:
                attrs = downloads.capture(cwd, path, evidence, known, added, allowance,
                                          reported=claim.at if claim else None)
            except ValueError:
                continue
            if claim:
                attrs["worker"] = claim.worker
            extra.append(dict(attrs, id=uid(), at=at))
        with store.lock:
            if extra and downloads.active(store, evidence, cid, tid, row["project"], turn):
                result.extend(extra)
    if claims:
        with store.lock:
            if not downloads.consistent(store, evidence, cid, tid, row["project"], turn):
                result = [it for it in result if "worker" not in it]
    if state != "done":
        result = [dict(item, workerTurn=tid) for item in result if "worker" in item]
    return result


def seal(store, cid, tid, turn, items, evidence, reports):
    """Replace latent checkpoints under Store.lock. The parent may have stopped during I/O."""
    turn.pop("_deliveries", None)
    if not items or not reports.current or safety.redacted(turn) or turn.get("answer") == _HIDDEN:
        return
    if any("worker" in item or item.get("downloadOnly") for item in items):
        if not evidence or not downloads.consistent(store, evidence, cid, tid, evidence.capture.project, turn):
            items = [item for item in items if "worker" not in item and not item.get("downloadOnly")]
    if turn.get("state") in ("error", "stopped"):
        items = [dict(item, workerTurn=tid) for item in items if "worker" in item]
    if turn.get("state") in ("done", "error", "stopped") and _valid(items):
        turn["_deliveries"] = items


def detach(turn):
    """A fork has no matching worker execution or future withdrawal stream."""
    items = turn.get("_deliveries")
    if not items:
        return
    retained = [item for item in items if "workerTurn" not in item] if _valid(items) else []
    if retained and turn.get("state") == "done":
        turn["_deliveries"] = retained
    else:
        turn.pop("_deliveries", None)


def reconcile(turn, outcome):
    """Only keep receipts recorded before interruption. Never rebuild from the disk or answer."""
    if not turn.get("_deliveries"):
        return
    if (outcome.get("hidden") or outcome.get("concealed") or turn.get("answer") == _HIDDEN
            or any(restricted_tool(tool) for tool in outcome.get("tools", ()))
            or safety.redacted(turn) or not count(turn)):
        turn.pop("_deliveries", None)


def _valid(items):
    if not isinstance(items, list) or not 0 < len(items) <= files.MAX_FILES:
        return False
    try:
        return (all(isinstance(it, dict) and _ID.fullmatch(it["id"])
                    and ("worker" not in it or _ID.fullmatch(it["worker"]))
                    and ("workerTurn" not in it or "worker" in it and _ID.fullmatch(it["workerTurn"]))
                    and type(it["size"]) is int
                    and (downloads.valid(it) if "downloadOnly" in it else
                         files.eligible(it["path"]) and 0 <= it["size"] <= files.LIMIT)
                    and type(it["at"]) in (float, int) and 0 < it["at"] < 253402300800
                    and all(_HASH.fullmatch(it[key]) for key in ("version", "root", "parent", "sha256"))
                    for it in items) and len({it["id"] for it in items}) == len(items)
                and sum(it["size"] for it in items if it.get("downloadOnly")) <= downloads.LIMIT)
    except (KeyError, TypeError, ValueError):
        return False


def count(body):
    items = body.get("_deliveries")
    if not _valid(items):
        return 0
    if body.get("state") == "done":
        return len(items)
    if (body.get("state") in ("stopped", "error") and all("workerTurn" in it for it in items)
            and len({it["workerTurn"] for it in items}) == 1):
        return len(items)
    return 0


def publish(body):
    """History, search and session state never include paths, hashes or file identities."""
    n = count(body)
    body.pop("_deliveries", None)
    body.pop("deliveryCount", None)
    body.pop("workerDeliveries", None)
    if n:
        body["deliveryCount"] = n
        if body.get("state") != "done":
            body["workerDeliveries"] = True


def _items(row):
    if row:
        try:
            items = json.loads(row["records"])
        except (TypeError, ValueError, RecursionError):
            return []
        if (count(dict(state=row["state"], _deliveries=items))
                and all(it.get("workerTurn", row["id"]) == row["id"] for it in items)):
            return items
    return []


def summary(store, cid):
    """Only the newest delivery is needed to draw the current office."""
    row = store.db.execute(_SELECT + _ORDER + " LIMIT 1", (cid,)).fetchone()
    items = _items(row)
    return dict(chat=cid, turn=row["id"], count=len(items)) if items else {}


def _sources(db, cid, receipts):
    """Resolve only this page's assignments, never the current roster or a later use of the worker."""
    keys = {owner or tid for tid, _, owner in receipts}
    if not keys:
        return []
    # Drive the join from at most 192 keys instead of scanning every task in
    # a long-running chat. The withdrawal lookup also uses its primary key.
    marks = ",".join("(?)" for _ in keys)
    try:
        rows = db.execute(f"""
            WITH requested(id) AS (VALUES {marks})
            SELECT t.id,t.turn,t.kind,t.agent,t.staff_name
            FROM requested r CROSS JOIN task_center t ON t.id=r.id
            WHERE t.chat=? AND t.status='completed'
            AND ((t.kind='turn' AND t.turn=t.id) OR
                 (t.kind='agent' AND t.parent=t.turn AND t.agent_state='done'
                  AND t.agent_result NOT IN ('',?) AND NOT EXISTS (
                      SELECT 1 FROM subagent_withdrawals w
                      WHERE w.chat=t.chat AND w.turn=t.turn AND w.agent=t.agent AND w.active=1)))
        """, (*keys, cid, _HIDDEN)).fetchall()
    except sqlite3.OperationalError:
        # Attribution is optional on a store without the task projections.
        return []
    verified = {}
    for key, tid, kind, agent, name in rows:
        if kind == "turn":
            verified[tid, None] = dict(kind="turn")
        elif (isinstance(tid, str) and _ID.fullmatch(tid) and isinstance(agent, str) and _ID.fullmatch(agent)
              and worker_id(tid, agent) == key
              and isinstance(name, str) and 0 < len(name) <= 128 and name.isprintable()
              and name.strip() not in ("", _HIDDEN) and public(name, 128) == name
              and not _PRIVATE_ROLE.search(name)):
            verified[tid, key] = dict(kind="agent", name=name.strip())

    # Numbers distinguish same-named assignments on this page. Never expose a
    # worker ID or suggest that the current office's display order is historic.
    groups = {}
    for tid, _, owner in receipts:
        source = verified.get((tid, owner))
        if source and owner:
            group = groups.setdefault(name_key(source["name"]), {})
            group.setdefault(owner, source)
    for group in groups.values():
        if len(group) > 1:
            for index, source in enumerate(group.values(), 1):
                source["number"] = index
    return [dict(turn=tid, id=key, **verified[tid, owner])
            for tid, key, owner in receipts if (tid, owner) in verified]


def _page(db, cid, pid, turn, before, include_downloads=False):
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
    items, receipts = [], []
    for row in rows[:_PAGE]:
        for entry in _items(row):
            fields = {}
            if entry.get("downloadOnly"):
                if not include_downloads:
                    continue
                fields.update(downloadOnly=True, kind=entry["kind"], chunkSize=downloads.CHUNK)
            items.append(dict(turn=row["id"], name=entry["path"].rsplit("/", 1)[-1], **fields,
                              **{k: entry[k] for k in ("id", "at", "size", "sha256")}))
            receipts.append((row["id"], entry["id"], entry.get("worker")))
    result = dict(chat=cid, project=pid, items=items, before=rows[_PAGE - 1]["id"] if len(rows) > _PAGE else "")
    # Old clients validate receipt fields strictly, but ignore optional page metadata.
    if include_downloads and (sources := _sources(db, cid, receipts)):
        result["sources"] = sources
    if turn and items and rows[0]["state"] != "done":
        result["workerDeliveries"] = True
    return result


def _get(db, cid, turn, key):
    row = db.execute(_SELECT + " AND id=?", (cid, turn)).fetchone()
    item = next((it for it in _items(row) if it["id"] == key), None)
    require(item, files.UNAVAILABLE)
    return item


def handle(store, device, req, *, authorize=None):
    """The only read argument identifying a file is a receipt ID, never a path."""
    if authorize is not None and (not callable(authorize) or authorize() is False):
        raise PermissionError
    require(device in ("windows", "mac") and isinstance(req, dict))
    keys = {"action", "chat", "project"}
    action = req.get("action")
    if action == "list" and "downloads" in req:
        require(req["downloads"] is True)
        keys.add("downloads")
    require(action == "list" and set(req) in (keys, keys | {"turn"}, keys | {"before"})
            or action == "read" and set(req) == keys | {"turn", "id"}
            or action == "chunk" and set(req) == keys | {"turn", "id", "offset", "confirm"})
    if (action == "chunk" or "downloads" in req) and not callable(authorize):
        raise PermissionError
    if action == "chunk":
        require(req["confirm"] is True, files.UNAVAILABLE)
    for key in req.keys() - {"action", "downloads", "offset", "confirm"}:
        validate_request_id(req[key])
    cid, pid, turn = req["chat"], req["project"], req.get("turn")
    with store.lock:
        require(store._chat(cid)["project"] == pid, files.UNAVAILABLE)
        if action == "list":
            result = _page(store.db, cid, pid, turn, req.get("before"), req.get("downloads", False))
        else:
            item = _get(store.db, cid, turn, req["id"])
            require(bool(item.get("downloadOnly")) == (action == "chunk"), files.UNAVAILABLE)
            cwd = store.project_path(pid)
    if action != "list":
        if action == "chunk":
            result = downloads.chunk(cwd, item, req["offset"])
        else:
            _, result = files.read(cwd, item["path"], expected=item)
        # A project can be retired or a task redacted during the disk read.
        with store.lock:
            require(store._chat(cid)["project"] == pid and store.project_path(pid) == cwd
                    and _get(store.db, cid, turn, req["id"]) == item, files.UNAVAILABLE)
    if authorize is not None and authorize() is False:
        raise PermissionError
    return result
