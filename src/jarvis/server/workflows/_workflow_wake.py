"""One best-effort request for an explicitly selected, offline workflow dependency."""

import json
import logging
import sqlite3
import threading
import time

from ...resources import protocol
from . import steps
from .validation import document, identifier, roles, validate


# Gate.online retains a last-seen heartbeat for 45 seconds. Leave enough
# headroom for a scheduler tick after that expires, even on a busy server.
_PRESENCE_WINDOW = 60.


def _waiting(db, job):
    """Only the current, unsubmitted frontier may request a wake. Called under Store.lock."""
    row = db.execute("""
        SELECT w.version,r.definition FROM workflow_steps s
        JOIN workflow_runs r ON r.id=s.run JOIN workflows w ON w.id=r.workflow
        WHERE s.key=? AND s.run=? AND s.id=? AND s.action=? AND s.role=?
          AND s.status='waiting_device' AND s.reason='offline' AND s.due IS NOT NULL
          AND s.lease='' AND s.verify=0 AND s.retry=0 AND s.attempts=0
          AND s.checkpoint='{}' AND s.started IS NULL AND s.ended IS NULL
          AND r.workflow=? AND r.generation=? AND r.owner=? AND r.pins=?
          AND r.control='' AND r.retries=0 AND r.ended IS NULL
          AND r.status IN ('queued','running','waiting_device')
          AND w.latest=r.id AND w.owner=r.owner AND w.generation=r.generation
          AND w.pins=r.pins AND w.definition=r.definition AND w.reason<>'changed'
          AND (r.trigger='manual' OR (r.trigger=w.trigger AND (w.enabled=1
               OR w.reason='expired' AND w.trigger IN ('once','task'))))
          AND NOT EXISTS (SELECT 1 FROM workflow_steps p WHERE p.run=r.id
                          AND p.status IN ('waiting_user','failed'))
    """, (identifier(job.key), job.run, job.step["id"], job.step["action"], job.step["role"],
          job.workflow, job.generation, job.device, document(job.pins))).fetchone()
    return tuple(row) if row else None


def _grants(job, target, *, allow_recent=False):
    """Read only local registration and withdrawal state. Never take the journal lock here."""
    host = job.host
    status = getattr(getattr(host, "transport", None), "task_status", None)
    if (not callable(status) or job.scheduler.stopped.is_set() or not job.registered()
            or getattr(host, "role", None) != "server"
            or not host.enabled or host.epoch != job.epoch or not host.available("server")):
        return None
    # A missing resource heartbeat can also mean that an online desktop is
    # negotiating its sharing grant. Presence and live links can only veto.
    online = getattr(job.store, "online", None)
    link = getattr(job.store, "link_status", None)
    recent = online().get(target) if callable(online) else False
    if (recent is not False and not (allow_recent and recent is True and callable(link))
            or callable(link) and link(target) not in ("https", "offline", "disconnected")):
        return None
    stamps = {}
    for role, pin in job.pins.items():
        if role == "server":
            continue
        state, stamp = status(role, pin)
        if (stamp is None or state not in ("server", "offline") or host.status(role) != state
                or role == target and (state != "offline" or host.available(role))):
            return None
        stamps[role] = stamp
    return stamps, recent


class WakeRequests:
    """Bound work to one worker per desktop, independently of step and trigger slots."""

    def __init__(self, store):
        self.store = store
        self._pending = {}
        self._deferred = {}
        self._next = {}

    def _current(self, job, token):
        try:
            return _waiting(self.store.db, job) == token
        except (sqlite3.Error, ValueError):
            return False

    def refresh(self):
        for job, token, revoked in self._pending.values():
            if not revoked.is_set() and not self._current(job, token):
                revoked.set()
        for target, (job, token, *_) in tuple(self._deferred.items()):
            if not self._current(job, token):
                del self._deferred[target]

    def reconsider(self, now):
        # Only an unattempted first wait can be here. Consume its in-memory
        # entry before launching. Never reconstruct these on restart.
        for target, entry in tuple(self._deferred.items()):
            job, token, stamps, until, deadline = self._deferred.pop(target)
            if now >= until or time.monotonic() >= deadline:
                continue
            try:
                current = _grants(job, target, allow_recent=True)
                if current is None or current[0] != stamps:
                    continue
                if current[1]:
                    self._deferred[target] = entry
                elif self._current(job, token):
                    self._launch(job, token, target, current)
            except Exception:
                logging.warning("workflow_wake_unavailable")

    def offer(self, job):
        # Only the fixed execution role and explicit copy destination qualify.
        try:
            required = {job.step["role"], *steps.roles(job.step)}
            now = time.monotonic()
            targets = [role for role in protocol.SIBLING if role in required
                       and role not in self._pending and role not in self._deferred
                       and now >= self._next.get(role, 0.)]
            if (not targets or not required <= job.pins.keys()
                    or job.device not in protocol.SIBLING or not job.active()
                    or job.step["params"].get("fetch") == "github" and not job.github_revision):
                return
            token = _waiting(self.store.db, job)
            if not token:
                return
            for target in targets:
                grants = _grants(job, target, allow_recent=True)
                if grants is None:
                    continue
                if grants[1]:
                    self._deferred[target] = (job, token, grants[0], time.time() + _PRESENCE_WINDOW,
                                              now + _PRESENCE_WINDOW)
                else:
                    self._launch(job, token, target, grants)
        except Exception:
            # Optional power support cannot change a committed workflow result.
            logging.warning("workflow_wake_unavailable")

    def _launch(self, job, token, target, grants):
        revoked = threading.Event()
        self._pending[target] = job, token, revoked
        try:
            threading.Thread(target=self._invoke, args=(job, token[1], target, grants, revoked),
                             name="Jarvis workflow wake", daemon=True).start()
        except (RuntimeError, OSError):
            del self._pending[target]

    def _invoke(self, job, raw, target, grants, revoked):
        def active():
            # Scheduler retires job.cancelled on ordinary step completion.
            # This separate guard lives only as long as the committed wait.
            return (not revoked.is_set() and _grants(job, target) == grants
                    and not revoked.is_set() and not job.scheduler.stopped.is_set())

        try:
            from ...resources.power import wake_required

            # Schedule validation can read time zone data. Keep it off the writer.
            definition = validate(json.loads(raw))
            if (document(definition) != raw or not roles(definition) <= job.pins.keys()
                    or job.step not in definition["steps"]):
                return
            # The relay alone can verify the current desktop opt-in, network,
            # profile lifetime and rate limits. Never retry a lost receipt.
            with protocol.pinned(job.pins), protocol.guarded(active):
                if protocol.authorized():
                    wake_required(job.host, target, job.pins[target])
        except (protocol.ResourceError, OSError):
            pass
        except Exception:
            logging.warning("workflow_wake_unavailable")
        finally:
            with self.store.lock:
                self._next[target] = time.monotonic() + 300.
                del self._pending[target]
