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
CREATE TABLE IF NOT EXISTS dispatch_resources(
 task TEXT PRIMARY KEY REFERENCES dispatch_constraints(task) ON DELETE CASCADE,
 min_ram INTEGER NOT NULL CHECK(min_ram>=0),
 min_free_ram INTEGER NOT NULL CHECK(min_free_ram>=0),
 preferred TEXT NOT NULL CHECK(preferred IN ('','server','windows','mac')),
 manual_profile TEXT NOT NULL);
"""


def job_for(db, tid):
    # Include the limits in Dispatch's snapshot comparison at final admission.
    return db.execute("""
        SELECT j.*, c.local_only, c.min_vram, c.min_free_vram,
               r.min_ram, r.min_free_ram, r.preferred, r.manual_profile
        FROM dispatch_jobs j LEFT JOIN dispatch_constraints c ON c.task=j.task
        LEFT JOIN dispatch_resources r ON r.task=c.task
        WHERE j.task=?
    """, (tid,)).fetchone()


def _retry_anchor(db, tid):
    # The only replacement is the first turn after the exact copied prefix.
    # Later messages on a retry branch are independent requests.
    row = db.execute("""
        SELECT b.fork_turn FROM turns t JOIN branches b ON b.chat=t.chat
        JOIN turns p ON p.id=b.fork_turn AND p.chat=b.parent
        WHERE t.id=? AND b.action='retry' AND b.parent<>t.chat
          AND b.prefix_count=(SELECT count(*) FROM turns r WHERE r.chat=t.chat
                              AND (r.created,r.rowid)<(t.created,t.rowid))
    """, (tid,)).fetchone()
    return row[0] if row else ""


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
        require(_retry_anchor(db, tid) == source, CHANGED)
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


def record(db, tid, intent, *, manual=False):
    if intent.profile in PROFILES:
        db.execute("""
            INSERT INTO dispatch_constraints(task,local_only,min_vram,min_free_vram)
            VALUES(?,?,?,?)
        """, (tid, int(intent.local_only), intent.min_vram, intent.min_free_vram))
        db.execute("""
            INSERT INTO dispatch_resources(task,min_ram,min_free_ram,preferred,manual_profile)
            VALUES(?,?,?,?,?)
        """, (tid, intent.min_ram, intent.min_free_ram, intent.preferred,
              intent.profile if manual else ""))


def _original_limits(job):
    local, total, free = job["local_only"], job["min_vram"], job["min_free_vram"]
    if local is None and total is None and free is None:
        return None
    require(local in (0, 1) and all(type(n) is int and 0 <= n < 2**63 for n in (total, free)), CHANGED)
    return dict(local_only=bool(local), min_vram=total, min_free_vram=free)


def _saved(job):
    original = _original_limits(job)
    ram, free = job["min_ram"], job["min_free_ram"]
    if ram is None and free is None:
        return None
    require(original is not None and job["preferred"] in ("", *ROLES)
            and all(type(n) is int and 0 <= n < 2**63 for n in (ram, free)), CHANGED)
    return dict(original, min_ram=ram, min_free_ram=free, preferred=job["preferred"])


def owner(db, job):
    """Find the saved decision or the user's request across verified continuations."""
    seen = set()
    for _ in range(128):
        tid = job["task"]
        require(tid not in seen, CHANGED)
        seen.add(tid)
        if _saved(job) is not None:
            return job, None, ""
        row = db.execute("""
            SELECT t.chat, t.parent, r.content, r.device FROM task_center t JOIN turns r
                ON r.id=t.id AND r.chat=t.chat WHERE t.id=? AND t.turn=t.id AND t.kind='turn'
        """, (tid,)).fetchone()
        require(row is not None, CHANGED)
        previous = row["parent"] or _retry_anchor(db, tid)
        if not previous:
            original = _body(row)
            # An orphan continuation has no reliable original instruction.
            from ..tasks.recovery import _RESUME
            expected = job["selected"] if job["profile"] == "manual" else "auto"
            require(original["text"] != _RESUME and original.get("target", "auto") == expected, CHANGED)
            return job, original, row["device"]
        if row["parent"]:
            require(db.execute("""
                SELECT 1 FROM task_center WHERE id=? AND turn=id AND kind='turn' AND chat=? AND successor=?
            """, (previous, row["chat"], tid)).fetchone(), CHANGED)
        parent = job_for(db, previous)
        require(parent is not None and parent["profile"] == job["profile"] and parent["pins"] == job["pins"]
                and (not parent["selected"] or parent["selected"] == (job["selected"] or job["fixed"])),
                CHANGED)
        # A downgraded service writes bare manual rows even below an existing
        # manual snapshot. It must still preserve the user's exact selection.
        if job["profile"] == "manual":
            require(job["selected"] in ROLES and parent["selected"] == job["selected"], CHANGED)
        else:
            require(all(parent[k] == job[k] for k in ("environment", "source")), CHANGED)
        job = parent
    raise ValueError(CHANGED)


def _legacy(db, job):
    ancestor, original, _ = owner(db, job)
    if original is None:
        return _saved(ancestor)
    # A 2.3–2.12 snapshot already owns the source and GPU limits.
    # Only recover the missing system-memory limits from its owner.
    limits = constraints(original, system=True)
    limits.update(_original_limits(ancestor) or {})
    return limits


def restore(db, job):
    manual = job["profile"] == "manual"
    profile = job["manual_profile"] if manual else job["profile"]
    require(profile in PROFILES and job["environment"] in ENVIRONMENTS
            and (manual and job["selected"] in ROLES or not manual and not job["manual_profile"])
            and all(job[key] in ("", *ROLES) for key in ("source", "fixed", "selected"))
            and (not job["selected"] or not job["fixed"] or job["selected"] == job["fixed"]), CHANGED)
    limits = _saved(job)
    if limits is None:
        limits = _legacy(db, job)
    return Intent(profile, job["environment"], job["source"], job["selected"] or job["fixed"],
                  bool(job["long_job"]), **limits)
