"""Atomic state changes for claims, dependencies, controls and receipts."""

import json

from ...resources.protocol import ResourceError
from ..values import uid
from .steps import recipe_checkpoint
from .store import TERMINAL, journal_object
from .validation import document


_STEP_CODES = frozenset("""
    offline denied changed uncertain unavailable failed invalid limits waiting checking interrupted
    unsupported health_ok health_unavailable backup_ok sync_ok verify_ok checksum file_conflict
    file_changed file_unavailable file_unsupported file_limit file_io recipe_approval recipe_running
    recipe_failed recipe_ok recipe_timeout recipe_unverified notice_pending notice_unavailable completed service_disabled
    recipe_absent recipe_cancel_upgrade
    service_approval service_busy service_backoff service_unverified service_pending service_uncertain
    service_restarted service_healthy service_revoked
    github_event_required github_fetch_unavailable github_fetch_limited github_source_invalid
    github_archive_optin github_archive_limit github_archive_budget github_archive_busy
    github_source_mismatch github_recipe_unsupported
""".split())
_REPORT = {"files", "bytes", "unchanged", "directories", "cpu", "memory", "disk", "checks",
           "source_files", "source_bytes"}
_STOPPED = ("recipe_timeout", "recipe_unverified")


def submitted(row):
    """A retained or unreadable dispatch intent keeps the recipe root reserved."""
    if row["action"] not in ("build", "test") or not row["verify"]:
        return False
    checkpoint = journal_object(row["checkpoint"])
    if checkpoint is None:
        return True
    try:
        return recipe_checkpoint(checkpoint, "snapshot" in checkpoint)[1]
    except ResourceError:
        # A truncated intent cannot establish that no call was sent.
        return True


def _result(value, verifying):
    if type(value) is dict:
        status = value.get("status")
        if status in ("completed", "failed", "waiting_device", "waiting_user", "running") or (
                status == "ready" and verifying):
            code, delay, report = value.get("code"), value.get("delay"), value.get("report")
            if type(code) is not str or code not in _STEP_CODES:
                code = {"waiting_device": "offline", "waiting_user": "uncertain",
                        "ready": "checking", "running": "checking"}.get(status, status)
            if type(delay) is not int or not 1 <= delay <= 3600:
                delay = 5
            if type(report) is not dict or not report.keys() <= _REPORT or not all(
                    type(number) is int and 0 <= number <= 2**53 for number in report.values()):
                report = {}
            return status, code, delay, report
    return "waiting_user", "uncertain", 5, {}


def record(repo, row, result, now, *, verifying=False, admitted=True, event_role=None):
    """A lost answer can only lead to verification, never an automatic replay."""
    status, code, delay, report = _result(result, verifying)
    if submitted(row) and (status == "ready" or status == "failed" and code != "recipe_failed"):
        # Losing access to a receipt does not prove that the remote run failed.
        status, code, report = "waiting_user", "uncertain", {}
    if (status == "waiting_user" and code not in _STOPPED and submitted(row)
            and repo.run(row["run"])["control"] == "cancel"):
        # Keep the scope across restarts until the host supplies a terminal
        # receipt or durably refuses a missing attempt.
        status, code, delay = "waiting_device", "checking", 15
    due, ended = None, None
    verify = bool(row["verify"] or admitted)
    if status == "ready":
        status, verify, due = "queued", False, now
    elif status in ("waiting_device", "running"):
        if admitted and status == "waiting_device" and code == "unavailable":
            # An interrupted read can outlive a connection or server process.
            # Back off using the same durable delay as clock recovery.
            previous = repo.db.execute("SELECT seconds FROM workflow_retry_delays WHERE step=?",
                                       (row["key"],)).fetchone()
            if previous:
                delay = max(delay, min(300, 2 * previous["seconds"]))
        due = now + delay
    elif status in TERMINAL:
        ended = now
    changed = repo.db.execute("""
        UPDATE workflow_steps SET status=?,reason=?,due=?,ended=?,verify=?,report=?,lease=''
        WHERE key=? AND lease=?
    """, (status, code, due, ended, int(verify), document(report), row["key"], row["lease"]))
    if changed.rowcount != 1:
        return
    if status in ("running", "waiting_device"):
        # Repeated offline observations need not advance the public run version.
        # Retain their actual delay so a restart can identify a clock rollback.
        repo.db.execute("""
            INSERT INTO workflow_retry_delays(step,seconds) VALUES(?,?)
            ON CONFLICT(step) DO UPDATE SET seconds=excluded.seconds WHERE seconds<>excluded.seconds
        """, (row["key"], delay))
    elif status != "queued":
        # A verifier can return ready without contacting the host. Preserve
        # the delay until execution receives an answer or reaches a boundary.
        repo.db.execute("DELETE FROM workflow_retry_delays WHERE step=?", (row["key"],))
    if row["status"] != status or row["reason"] != code:
        repo.log(row["run"], now, code, row["id"], role=event_role)
    reconcile(repo, row["run"], now)


def control(repo, run, action, now):
    """Issue a request under the same transaction that will consume its version."""
    rid = run["id"]
    repo.log(rid, now, action)
    if action in ("pause", "cancel"):
        repo.db.execute("UPDATE workflow_runs SET control=? WHERE id=?", (action, rid))
        if action == "cancel":
            # Give a newly requested cancellation one immediate receipt check.
            # Subsequent transport failures still use the normal backoff.
            repo.db.execute("""
                UPDATE workflow_steps SET due=? WHERE run=? AND status='waiting_device'
                    AND action IN ('build','test') AND reason='unavailable'
                    AND verify=1 AND lease='' AND due>?
            """, (now, rid, now))
            repo.db.execute("""
                UPDATE workflows SET enabled=0,next=NULL,updated=?,version=? WHERE id=?
            """, (now, uid(), run["workflow"]))
    elif action in ("retry", "review"):
        if action == "retry":
            repo.db.execute("UPDATE workflow_runs SET retries=retries+1,ended=NULL WHERE id=?", (rid,))
            repo.db.execute("""
                UPDATE workflow_steps SET status='queued',reason='',due=NULL
                WHERE run=? AND status='paused' AND reason='blocked'
            """, (rid,))
        repo.db.execute("""
            UPDATE workflow_steps SET status='queued',verify=1,reason='checking',
                ended=NULL,retry=CASE WHEN ? THEN 1 ELSE retry END,due=?
            WHERE run=? AND status=?
        """, (action == "retry", now, rid, "failed" if action == "retry" else "waiting_user"))
    # Resume reconsiders the same ready set without altering any completed step.
    reconcile(repo, rid, now, force=True)


def revoke(repo, flow, now):
    repo.db.execute("""
        UPDATE workflows SET enabled=0,reason='changed',next=NULL,updated=?,version=? WHERE id=?
    """, (now, uid(), flow["id"]))
    if flow["latest"]:
        run = repo.run(flow["latest"])
        if run["status"] not in TERMINAL:
            repo.db.execute("UPDATE workflow_runs SET control='revoked' WHERE id=?", (run["id"],))
            reconcile(repo, run["id"], now, force=True)


def _frontier(repo, run, rows, complete, now):
    """Expose a step only after all predecessors have durable success receipts."""
    needs = {s["id"]: s["needs"] for s in json.loads(run["definition"])["steps"]}
    ready = False
    for row in rows:
        if row["status"] == "queued" and complete.issuperset(needs[row["id"]]):
            ready = True
            if row["due"] is None and not row["lease"]:
                repo.db.execute("UPDATE workflow_steps SET due=? WHERE key=?", (now, row["key"]))
    return ready


def _cancel_pending(repo, rows, now):
    """Stop new work, but do not free a submitted recipe's root while it can still be running."""
    pending = False
    for row in rows:
        if row["lease"] or row["ended"] is not None:
            continue
        if submitted(row) and not (row["status"] == "waiting_user" and row["reason"] in _STOPPED):
            pending = True
            if row["status"] not in ("running", "waiting_device") or row["due"] is None:
                repo.db.execute("""
                    UPDATE workflow_steps SET status='running',due=?,retry=0,reason='checking'
                    WHERE key=? AND lease='' AND ended IS NULL
                """, (now, row["key"]))
        else:
            repo.db.execute("""
                UPDATE workflow_steps SET status='cancelled',due=NULL,ended=?,reason='cancelled'
                WHERE key=? AND lease='' AND ended IS NULL
            """, (now, row["key"]))
    return pending


def reconcile(repo, rid, now, *, force=False):
    run, rows = repo.run(rid), repo.steps(rid)
    complete = {row["id"] for row in rows if row["status"] == "completed"}
    done = len(complete)
    controls = run["control"]
    pending = {row["status"]: row["reason"] for row in rows if row["status"] != "completed"}
    if any(row["status"] == "waiting_user" and row["reason"] == "recipe_timeout" for row in rows):
        pending["waiting_user"] = "recipe_timeout"
    reason = ""
    # While pausing, keep polling submitted operations to a known boundary.
    # Parking a pending restart receipt would block unrelated runs indefinitely.
    draining = controls == "cancel" and _cancel_pending(repo, rows, now)
    if controls and (draining or any(row["lease"] for row in rows)
                     or controls == "pause" and ("running" in pending or any(
                         row["status"] == "waiting_device" and submitted(row) for row in rows))):
        status = "running"
        reason = {"pause": "paused", "cancel": "cancelled", "revoked": "changed"}[controls]
    elif controls in ("cancel", "revoked"):
        status, reason = ("failed", "changed") if controls == "revoked" else ("cancelled", "cancelled")
        controls = ""
        repo.db.execute("""
            UPDATE workflow_steps SET status='cancelled',due=NULL,ended=?,reason=?
            WHERE run=? AND ended IS NULL
        """, (now, reason, rid))
    elif done == len(rows):
        status, controls = "completed", ""
    elif controls == "pause":
        status, reason, controls = "paused", "paused", ""
    elif any(row["lease"] for row in rows) or "running" in pending:
        status = "running"
        if "failed" not in pending and "waiting_user" not in pending:
            _frontier(repo, run, rows, complete, now)
    elif "waiting_user" in pending:
        status, reason = "waiting_user", pending["waiting_user"]
    elif "failed" in pending:
        # A different branch can have failed while this one was losing a
        # receipt. Keep its verification alive and block the next occurrence.
        checks = {row["status"] for row in rows if row["verify"] and row["ended"] is None}
        if "queued" in checks:
            status, reason = "queued", "checking"
        elif "waiting_device" in checks:
            status, reason = "waiting_device", pending["waiting_device"]
        else:
            status, reason = "failed", pending["failed"]
            repo.db.execute("""
                UPDATE workflow_steps SET status='paused',due=NULL,reason='blocked'
                WHERE run=? AND ended IS NULL
            """, (rid,))
    elif _frontier(repo, run, rows, complete, now):
        status = "queued"
    else:
        status, reason = "waiting_device", pending.get("waiting_device", "offline")

    if not force and (status, reason, controls, done) == (
            run["status"], run["reason"], run["control"], run["done"]):
        return
    repo.db.execute("""
        UPDATE workflow_runs SET status=?,reason=?,control=?,version=?,done=?,updated=?,ended=?
        WHERE id=?
    """, (status, reason, controls, uid(), done, now, now if status in TERMINAL else None, rid))
    if status != run["status"]:
        repo.log(rid, now, status)
    notifications = getattr(repo.store, "notifications", None)
    waiting = getattr(notifications, "workflow_wait", None)
    if callable(waiting):
        if status == "waiting_user":
            roles = {row["role"] for row in rows if row["status"] == "waiting_user" and row["role"] != "auto"}
            waiting(rid, "timeout" if reason == "recipe_timeout" else "waiting",
                    role=next(iter(roles)) if len(roles) == 1 else "")
        elif ((run["status"] == "waiting_user" and "waiting_user" not in pending)
              or status in TERMINAL or controls in ("cancel", "revoked")):
            waiting(rid, "")
    if status in ("completed", "failed") and reason != "changed":
        if notifications is not None:
            # The notification journal joins this SQLite transaction. A user
            # retry is a separate outcome but has its own stable deduplication key.
            key = rid + ("." + str(run["retries"]) if run["retries"] else "")
            roles = {r["role"] for r in rows if r["role"] != "auto"}
            notifications.workflow(key, status, role=next(iter(roles)) if len(roles) == 1 else "")
