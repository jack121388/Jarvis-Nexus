"""Persist placement limits separately from prompts, telemetry and device grants."""
from __future__ import annotations

import json

from ..values import require
from ._dispatch_registry import ROLES
from ._placement_rules import ENVIRONMENTS, PROFILES, Intent, constraints


CHANGED = "设备或任务状态已变化，请核对后重试"
SCHEMA = """
CREATE TABLE IF NOT EXISTS dispatch_constraints(
 task TEXT PRIMARY KEY REFERENCES dispatch_jobs(task) ON DELETE CASCADE,
 local_only INTEGER NOT NULL CHECK(local_only IN (0,1)),
 min_vram INTEGER NOT NULL CHECK(min_vram>=0),
 min_free_vram INTEGER NOT NULL CHECK(min_free_vram>=0));
"""


def job_for(db, tid):
    # Include the limits in Dispatch's snapshot comparison at final admission.
    return db.execute("""
        SELECT j.*, c.local_only, c.min_vram, c.min_free_vram
        FROM dispatch_jobs j LEFT JOIN dispatch_constraints c ON c.task=j.task
        WHERE j.task=?
    """, (tid,)).fetchone()


def source_job(db, tid, source, target):
    """Accept the exact predecessor or the explicit retry fork's anchor only."""
    pair = db.execute("""
        SELECT a.chat,b.chat FROM turns a JOIN turns b ON b.id=? WHERE a.id=?
    """, (tid, source)).fetchone()
    require(pair is not None, CHANGED)
    if pair[0] == pair[1]:
        head = db.execute("""
            SELECT id FROM turns WHERE chat=? ORDER BY created DESC,rowid DESC LIMIT 2
        """, (pair[0],))
        require([r[0] for r in head] == [tid, source], CHANGED)
    else:
        require(db.execute("""
            SELECT 1 FROM branches WHERE chat=? AND parent=? AND fork_turn=? AND action='retry'
        """, (pair[1], pair[0], source)).fetchone(), CHANGED)
    previous = job_for(db, source)
    if previous is not None:
        require(previous["profile"] in (*PROFILES, "manual", "default")
                and target == (previous["selected"] if previous["profile"] == "manual" else "auto"), CHANGED)
    else:
        # A historical copy cannot silently acquire fresh registration pins.
        row = db.execute("SELECT content FROM turns WHERE id=?", (source,)).fetchone()
        require(not _body(row).get("_dispatchRole"), CHANGED)
    return previous


def _body(row):
    try:
        original = json.loads(row["content"])
    except (ValueError, TypeError, RecursionError):
        raise ValueError(CHANGED) from None
    require(type(original) is dict and type(original.get("text")) is str, CHANGED)
    return original


def confirmed_plan(db, tid, source):
    """Recover only the user's plan request after explicit confirmation."""
    row = db.execute("""
        SELECT p.content FROM turns p JOIN turns t ON t.chat=p.chat
        WHERE t.id=? AND p.id=?
    """, (tid, source)).fetchone()
    if row:
        plan = _body(row)
        if (plan.get("collaboration") == "plan" and plan.get("state") == "done"
                and type(plan.get("proposed")) is str and plan["proposed"].strip()):
            # Generated text, historical tool output and attachment names never
            # provide device instructions. Only the original request is classified.
            return dict(text=plan["text"], files=plan.get("files", ()))


def record(db, tid, intent):
    if intent.profile in PROFILES:
        db.execute("""
            INSERT INTO dispatch_constraints(task,local_only,min_vram,min_free_vram)
            VALUES(?,?,?,?)
        """, (tid, int(intent.local_only), intent.min_vram, intent.min_free_vram))


def _saved(job):
    local, total, free = job["local_only"], job["min_vram"], job["min_free_vram"]
    if local is None and total is None and free is None:
        return None
    require(local in (0, 1) and all(type(n) is int and 0 <= n < 2**63 for n in (total, free)), CHANGED)
    return dict(local_only=bool(local), min_vram=total, min_free_vram=free)


def _legacy(db, job):
    """Recover a pre-upgrade turn only through reciprocal task-center links."""
    seen = set()
    for _ in range(128):
        tid = job["task"]
        require(tid not in seen, CHANGED)
        seen.add(tid)
        saved = _saved(job)
        if saved is not None:
            return saved
        row = db.execute("""
            SELECT t.chat, t.parent, r.content FROM task_center t JOIN turns r
                ON r.id=t.id AND r.chat=t.chat WHERE t.id=? AND t.turn=t.id AND t.kind='turn'
        """, (tid,)).fetchone()
        require(row is not None, CHANGED)
        if not row["parent"]:
            original = _body(row)
            # An orphan continuation has no reliable original instruction.
            from ..tasks.recovery import _RESUME
            require(original["text"] != _RESUME, CHANGED)
            return constraints(original)
        parent = job_for(db, row["parent"])
        require(parent is not None and db.execute("""
            SELECT 1 FROM task_center WHERE id=? AND turn=id AND kind='turn' AND chat=? AND successor=?
        """, (row["parent"], row["chat"], tid)).fetchone(), CHANGED)
        require(all(parent[k] == job[k] for k in ("profile", "environment", "source", "pins"))
                and (not parent["selected"] or parent["selected"] == (job["selected"] or job["fixed"])),
                CHANGED)
        job = parent
    raise ValueError(CHANGED)


def restore(db, job):
    require(job["profile"] in PROFILES and job["environment"] in ENVIRONMENTS
            and all(job[key] in ("", *ROLES) for key in ("source", "fixed", "selected"))
            and (not job["selected"] or not job["fixed"] or job["selected"] == job["fixed"]), CHANGED)
    limits = _saved(job)
    if limits is None:
        limits = _legacy(db, job)
    return Intent(job["profile"], job["environment"], job["source"], job["selected"] or job["fixed"],
                  bool(job["long_job"]), **limits)
