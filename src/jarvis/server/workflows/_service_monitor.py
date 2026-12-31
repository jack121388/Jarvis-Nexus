"""One registration can keep the fixed server probes alive after disconnect."""
from __future__ import annotations

from ..values import require, uid
from ._maintenance_log import BLOCKED, FAULTS, digest


# Separate from maintenance_profiles. Old releases use positional INSERTs.
# Mirror their revision so a configuration change on an older server can
# invalidate, but never silently reinstate, this additional consent.
_SCHEMA = """
    CREATE TABLE IF NOT EXISTS maintenance_background(
        id INTEGER PRIMARY KEY CHECK(id=1), device TEXT NOT NULL,
        scope TEXT NOT NULL, revision TEXT NOT NULL, token TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT '', candidate TEXT NOT NULL DEFAULT '',
        since REAL NOT NULL DEFAULT 0, announced INTEGER NOT NULL DEFAULT 0)
"""


class Monitor:
    """Use only under Store.lock. This grant never authorizes a resource call."""

    def __init__(self, maintenance):
        self.service = maintenance
        self.db = maintenance.db
        self._stamp = self._withdrawn = None
        self._pending = {}
        self._initializing = False
        with maintenance.store.lock:
            self.db.execute(_SCHEMA)
            self.current()  # Record the live withdrawal counter before clients reconnect.

    def _row(self):
        return self.db.execute("SELECT * FROM maintenance_background WHERE id=1").fetchone()

    def _identity(self, device, scope):
        owner = self.service
        host = owner.store.resources
        pins = owner._pins(device)
        if (not owner._matches(pins) or digest(pins) != scope
                or not host.available("server")):
            return "", None
        lease = getattr(getattr(host, "transport", None), "task_status", None)
        if callable(lease):
            state, stamp = lease(device, pins[device])
        else:
            state, stamp = host.status(device), None
        return state, (host, getattr(host, "epoch", None), stamp)

    def current(self):
        """A missing socket is normal. A changed identity or explicit denial is final."""
        row = self._row()
        if not row or self.service._stop.is_set() or row["token"] == self._withdrawn:
            return None
        device = row["device"]
        profile = self.service._profile(device, row["scope"])
        if (device in ("mac", "windows") and profile["enabled"]
                and profile["revision"] == row["revision"]):
            state, stamp = self._identity(device, row["scope"])
            # The first resource heartbeat during startup may precede the UI.
            if state in ("offline", "server", "initializing"):
                current = row["token"], stamp
                if self._stamp is None or self._stamp == current:
                    self._stamp = current
                    self._initializing = state == "initializing"
                    return row
        if not self.service._stop.is_set():
            self._withdrawn = row["token"]
        return None

    def active(self, token):
        row = self.current()
        return bool(row and row["token"] == token and not self._initializing)

    def reportable(self, token):
        row = self.current()
        if not row or row["token"] != token:
            return False
        # A desktop sends its initial state before its sharing grant is
        # attached. Neither send nor consume a queued alert in this interval.
        return None if self._initializing else True

    def block(self, profile):
        # Even a blocked SQLite writer cannot extend a withdrawn grant in this
        # process. The periodic sampler also retries retiring the durable row.
        row = self._row()
        if row and row["scope"] == profile["scope"]:
            self._withdrawn = row["token"]

    def prune(self):
        if self._withdrawn:
            self.db.execute("DELETE FROM maintenance_background WHERE token=?", (self._withdrawn,))

    def refresh(self):
        if not self.current() and self._withdrawn and self._row():
            with self.service._write():
                self.prune()

    def carry(self, previous, profile):
        if previous and previous["scope"] == profile["scope"]:
            self.db.execute("UPDATE maintenance_background SET revision=? WHERE token=?",
                            (profile["revision"], previous["token"]))

    def challenge(self, profile):
        """Bind the confirmation to its UI snapshot and continuous sharing grant."""
        device = profile["device"]
        state, stamp = self._identity(device, profile["scope"])
        if state != "server" or not profile["enabled"]:
            self._pending.pop(device, None)
            return ""
        binding = profile["scope"], profile["revision"], stamp
        if self._pending.get(device, (None,))[0] != binding:
            self._pending[device] = binding, uid()
        return self._pending[device][1]

    def grant(self, profile, challenge):
        require(profile["enabled"] and not self._row(), BLOCKED)
        require(challenge and challenge == self.challenge(profile), BLOCKED)
        token = uid()
        self.db.execute("""INSERT INTO maintenance_background(id,device,scope,revision,token)
                           VALUES(1,?,?,?,?)""", (profile["device"], profile["scope"],
                                                 profile["revision"], token))
        (_, _, stamp), _ = self._pending.pop(profile["device"])
        self._stamp = token, stamp
        require(self.active(token), BLOCKED)
        return token

    def view(self, profile):
        row = self.current()
        mode = "off" if not row else "owner" if row["scope"] == profile["scope"] else "other"
        if not row and self._withdrawn:
            pending = self._row()
            if (pending and pending["token"] == self._withdrawn
                    and pending["scope"] == profile["scope"]):
                mode = "stopping"
        alerts = getattr(self.service.store, "notifications", None)
        return dict(mode=mode, reports=bool(alerts and alerts.service_reports()),
                    challenge=self.challenge(profile) if mode == "off" else "")

    def observe(self, token, states, now):
        """Two spaced samples per transition. A missing optional unit is not a fault."""
        row = self.current()
        require(row and row["token"] == token, BLOCKED)
        codes = set(states.values())
        if codes.intersection(FAULTS):
            value = "fault"
        elif (codes.intersection({"active", "verified"})
              and codes <= {"verified", "active", "missing", "inactive"}):
            value = "ok"
        else:
            value = ""  # A transitional or empty response cannot confirm recovery.
        state, announced = row["state"], row["announced"]
        candidate, since = row["candidate"], row["since"]
        if not value or state == value:
            candidate, since = "", 0.
        elif value != candidate or not 0 <= now - since <= 1830:
            candidate, since = value, now
        elif now - since >= 45:
            alerts = getattr(self.service.store, "notifications", None)
            report = bool(alerts and (value == "fault" or announced)
                          and alerts.service_change(token, value == "fault", now))
            announced = int(report and value == "fault")
            state, candidate, since = value, "", 0.
        self.db.execute("""UPDATE maintenance_background SET state=?,candidate=?,since=?,announced=?
                           WHERE token=?""", (state, candidate, since, announced, token))
