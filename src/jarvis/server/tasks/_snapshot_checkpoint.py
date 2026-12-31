"""Capture completed file tools before a crash and reconcile immutable evidence."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time

from ...resources import files_paths as fs
from ...resources.protocol import ResourceError
from ..codex import engine
from ..values import uid
from . import _snapshot_files as files, _snapshot_store as storage


def _paths(root, tool):
    """Use only the public file tool, never a shell description or the task diff."""
    key = tool.get("id")
    if (tool.get("kind") != "files" or tool.get("status") != "done"
            or tool.get("device", "server") != "server"
            or not isinstance(key, str) or not 0 < len(key) <= 256
            or not isinstance(tool.get("paths"), list) or len(tool["paths"]) > 20
            or files.redacted({"tools": [tool]})):
        return
    digest = hashlib.sha256(key.encode()).hexdigest()
    for item in tool["paths"]:
        op, value = item.get("op"), item.get("path")
        if op not in ("add", "update", "delete") or not isinstance(value, str) or len(value) > 1024:
            continue
        path = Path(value)
        if path.is_absolute():
            try:
                path = path.relative_to(root)
            except ValueError:
                continue
        if not path.anchor and files.eligible(path.as_posix()):
            yield path.as_posix(), digest, op


def observe(capture, tool):
    """Bound the synchronous callback to metadata. Never reopen a different version."""
    root = capture.root
    deadline = time.monotonic() + .05
    result = {}
    with fs.directory(root) as base:
        base.check(capture.identity)
        device = base.info.st_dev
        for name, digest, op in _paths(root, tool):
            if time.monotonic() > deadline:
                break
            path = root / name
            try:
                with fs.directory(path.parent) as folder:
                    fs.require(files.usable(folder.info, device), "denied")
                    info = folder.maybe(path.name)
                    if op == "delete":
                        fs.require(info is None, "changed")
                        stamp = "absent:" + fs.version(folder.info)
                    else:
                        fs.require(info is not None, "changed")
                        files.check_file(info, device)
                        stamp = fs.version(info)
                    folder.check()
                    result[name] = (digest, op, capture.index.missing(name), folder.id, stamp)
            except (ResourceError, OSError):
                continue
        base.check(capture.identity)
    return result


def seal(capture, marks):
    """Read only while the original process and its live capture still own the task."""
    root = capture.root
    budget, result = capture.budget, []
    with fs.directory(root) as base:
        base.check(capture.identity)
        files.check_visibility(root, [{"path": name, "after": None if mark[1] == "delete" else b""}
                                      for name, mark in marks.items()])
        base.check(capture.identity)
        for name, (digest, op, absent, parent, stamp) in marks.items():
            if capture.hidden or capture.overlap:
                return []
            path = root / name
            try:
                with fs.directory(path.parent) as folder:
                    folder.check(parent)
                    fs.require(files.usable(folder.info, base.info.st_dev), "denied")
                    if op == "delete":
                        fs.verify(folder.info, stamp.removeprefix("absent:"))
                        fs.require(folder.maybe(path.name) is None, "changed")
                        data, mode = None, 0
                    else:
                        info = fs.verify(folder.stat(path.name), stamp)
                        fs.require(info.st_size <= budget, "denied")
                        data = files.read(folder, path.name, info)
                        budget -= len(data)
                        fs.require(files.public(data, name), "denied")
                        mode = info.st_mode & 0o777
                    folder.check(parent)
                    result.append((name, digest, op, absent, data, mode, parent, stamp))
            except (ResourceError, OSError):
                continue
        base.check(capture.identity)
    return result


def save(db, tid, capture, rows):
    """The task, root, quota and the image commit share one transaction."""
    if not rows:
        return
    with db:
        if not db.execute("SELECT 1 FROM records WHERE id=? AND state='active' AND project=? AND root_id=?",
                          (tid, capture.project, capture.identity)).fetchone():
            return
        sizes = dict(db.execute("SELECT path,COALESCE(length(after),0) FROM capture_steps WHERE task=?", (tid,)))
        budget = min(capture.budget, storage.policy(db)["mib"] << 18) - sum(sizes.values())
        for row in rows:
            name, _, op, absent, data, _, parent, _ = row
            original = db.execute("SELECT parent,stamp FROM entries WHERE task=? AND path=?", (tid, name)).fetchone()
            if original:
                if absent or original[0] != parent or not original[1]:
                    continue
            elif not absent or op == "delete":
                # Excluded and unreadable files never become new additions
                # simply because the next version passes the public filters.
                continue
            size = len(data or b"")
            if (name not in sizes and len(sizes) >= files.MAX_CHANGES) or size > budget + sizes.get(name, 0):
                continue
            budget += sizes.get(name, 0) - size
            sizes[name] = size
            db.execute("INSERT OR REPLACE INTO capture_steps VALUES(?,?,?,?,?,?,?,?,?)", (tid, *row))
    storage.prune(db)


def _entries(db, tid, root, tools):
    """Join sealed results to the final reported operation. Never sample current files."""
    first, final, conflict = {}, {}, set()
    for tool in tools:
        for name, digest, op in _paths(root, tool):
            prior = final.get(name)
            if prior and ((prior[1] == "delete") != (op == "add") or prior[0] == digest):
                conflict.add(name)
            first.setdefault(name, op)
            final[name] = (digest, op)
    rows = db.execute("""
        SELECT c.*,e.before,e.old_mode,e.parent AS prior_parent,e.stamp AS prior_stamp
        FROM capture_steps c LEFT JOIN entries e ON e.task=c.task AND e.path=c.path
        WHERE c.task=? ORDER BY c.path LIMIT ?
    """, (tid, files.MAX_CHANGES))
    for row in rows:
        name, op = row["path"], row["op"]
        if name in conflict or final.get(name) != (row["tool"], op):
            continue
        old, new = row["before"], row["after"]
        if old is None:
            if not row["absent"] or first[name] != "add" or new is None:
                continue
        elif (row["absent"] or first[name] == "add" or row["prior_parent"] != row["parent"]
              or not row["prior_stamp"] or not files.public(old, name)):
            continue
        if (not row["stamp"] or (new is None) != (op == "delete")
                or (new is None) != row["stamp"].startswith("absent:")
                or new is not None and not files.public(new, name)
                or old == new and row["old_mode"] == row["new_mode"]):
            continue
        yield (uid(), name, old, new, row["old_mode"] or 0, row["new_mode"],
               row["parent"], row["stamp"], 1)


def install(store):
    # No project paths or file data in the conversation database. The decision
    # commits or rolls back with the remote inspection it refers to.
    with store.lock:
        store.db.execute("""
            CREATE TABLE IF NOT EXISTS snapshot_reviews(
                task TEXT PRIMARY KEY REFERENCES turns(id) ON DELETE CASCADE,
                decision TEXT NOT NULL)
        """)


def decide(store, tid, decision):
    store.db.execute("""
        INSERT INTO snapshot_reviews(task,decision) VALUES(?,?)
        ON CONFLICT(task) DO UPDATE SET decision=excluded.decision
        WHERE snapshot_reviews.decision='checked' OR excluded.decision='hidden'
    """, (tid, decision))


def inspected(store, tid, outcome):
    """Only trust a complete, public terminal result from task reconciliation."""
    decision = "hidden"
    try:
        source = store.db.execute("SELECT content FROM turns WHERE id=?", (tid,)).fetchone()
        previous = json.loads(source[0])
        if (not outcome.get("hidden") and not outcome.get("concealed") and not files.redacted(outcome)
                and outcome.get("answer") != engine._HIDDEN
                and previous.get("answer") != engine._HIDDEN and not files.redacted(previous)):
            if outcome.get("status") not in ("completed", "interrupted", "failed") or not isinstance(
                    outcome.get("tools"), list):
                return
            decision = "checked"
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        pass
    decide(store, tid, decision)


def reconcile(store, db, task, decision):
    """Use committed turn evidence. No project or snapshot I/O under the Store lock."""
    tid, state = task["id"], task["state"]
    if state in ("active", "applying"):
        return False
    if decision in ("hidden", "busy"):
        storage.invalidate(db, tid, decision)
        return True
    if decision != "checked" or state != "interrupted":
        return True
    with store.lock:
        row = store.db.execute("""
            SELECT t.content,c.project,k.confirmed,p.path
            FROM turns t JOIN chats c ON c.id=t.chat
            JOIN projects p ON p.id=c.project
            JOIN task_center k ON k.id=t.id AND k.chat=t.chat AND k.kind='turn'
            WHERE t.id=? AND k.submitted=1
        """, (tid,)).fetchone()
        if not row or row[1] != task["project"] or row[1] == store.unscoped:
            return True
    try:
        root = Path(row[3])
        if root.parent != store.root / "projects":
            return True
        turn = json.loads(row[0])
        states = {"completed": "done", "interrupted": "stopped", "failed": "error"}
        if (not turn.get("_revised") or turn.get("_localOnly") or turn.get("collaboration", "default") != "default"
                or row[2] not in states or turn.get("state") != states[row[2]] or turn.get("answer") == engine._HIDDEN
                or files.redacted(turn) or not isinstance(turn.get("tools"), list)):
            return True
        entries = list(_entries(db, tid, root, turn["tools"]))
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return True
    if entries:
        storage.finish(db, tid, "ready", entries, limited=True, expected="interrupted")
    return True
