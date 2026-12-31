"""Keep cold-start workflow outcomes private until a saved phone pairing is checked."""

import sqlite3
import time

from ._notification_rules import DAY, MOBILE


class Startup:
    """Called under Store.lock. No gateway DB, reply hook or delivery claim lives here."""

    def __init__(self, service, workflow_key):
        self.service, self.db = service, service.db
        self.workflow_key = workflow_key
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS notification_startup(
                route TEXT NOT NULL, owner TEXT NOT NULL, revision TEXT NOT NULL,
                key TEXT NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL, role TEXT NOT NULL,
                PRIMARY KEY(route,key));
            DELETE FROM notification_startup WHERE revision<>(SELECT revision FROM notification_settings)
                OR NOT EXISTS(SELECT 1 FROM notification_routes r
                    WHERE r.route=notification_startup.route AND r.owner=notification_startup.owner);
        """)
        self.unchecked = {
            row["route"]: row["owner"] for row in self.db.execute("SELECT route,owner FROM notification_routes")
            if row["route"] in MOBILE and row["owner"]
        }

    def hold(self, revision, key, now, kind, role):
        """Join the workflow commit, retaining only a fixed event and opaque identifiers."""
        for channel, owner in self.unchecked.items():
            if not owner or self.service.store.channel_peers.get(channel):
                continue
            self.db.execute("""
                INSERT OR IGNORE INTO notification_startup(route,owner,revision,key,at,kind,role)
                SELECT route,owner,?,?,?,?,? FROM notification_routes WHERE route=? AND owner=?
            """, (revision, key, now, kind, role, channel, owner))
        # Two possible copies of each of the feed's 2048 entries.
        self.db.execute("""DELETE FROM notification_startup WHERE at<? OR rowid<=(
            SELECT rowid FROM notification_startup ORDER BY rowid DESC LIMIT 1 OFFSET 4096)
        """, (now - DAY,))

    def _prune_waits(self):
        # A server rolled back to an older version may resolve a wait without
        # knowing about this journal. Compare opaque keys, never store run IDs.
        waits = self.db.execute("""SELECT DISTINCT key,kind FROM notification_startup
            WHERE kind IN ('workflow_waiting','workflow_timeout')""").fetchall()
        if not waits:
            return
        active = set()
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflow_runs'").fetchone():
            for row in self.db.execute("""SELECT id,reason FROM workflow_runs
                    WHERE ended IS NULL AND status='waiting_user' AND control=''"""):
                kind = "workflow_timeout" if row["reason"] == "recipe_timeout" else "workflow_waiting"
                active.add((self.workflow_key(row["id"]) + "/wait", kind))
        self.db.executemany("DELETE FROM notification_startup WHERE key=? AND kind=?",
                            (tuple(row) for row in waits if tuple(row) not in active))

    def _release(self, channel, owner):
        route = self.service._route(channel)
        if not route or route["owner"] != owner:
            return
        record, settings = self.service._settings()
        if "workflow" not in settings["events"]:
            return
        self._prune_waits()
        self.db.execute("""
            INSERT OR IGNORE INTO notification_feed(key,at,kind,role,task)
            SELECT key,at,kind,role,'' FROM notification_startup
            WHERE route=? AND owner=? AND revision=? AND at>=?
            ORDER BY rowid
        """, (channel, owner, record["revision"], max(route["since"], time.time() - DAY)))
        # One shared event serves both routes. A later gateway must not
        # replay an already consumed alert after the feed has been pruned.
        self.db.execute("""DELETE FROM notification_startup
            WHERE key IN (SELECT key FROM notification_feed)""")

    def before_event(self):
        """An older outcome cannot follow a newer retry if the first release was busy."""
        for channel, owner in self.unchecked.items():
            if owner and self.service._owner(channel) == owner:
                self._release(channel, owner)

    def checked(self, channel):
        """Resolve the first pairing before a new workflow can commit."""
        if channel not in self.unchecked or self.service._stop.is_set():
            return
        owner = self.service._owner(channel)
        if not owner or self.unchecked[channel] != owner:
            # A later reconnect cannot revive a lost pairing even if the
            # first attempt to remove its journal hits a busy database.
            self.unchecked[channel] = ""
        try:
            if self.db.execute("SELECT 1 FROM notification_startup WHERE route=?", (channel,)).fetchone():
                with self.service._write():
                    if self.unchecked[channel]:
                        self._release(channel, owner)
                    self.db.execute("DELETE FROM notification_startup WHERE route=?", (channel,))
            del self.unchecked[channel]
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            # A busy journal cannot disable the channel supervisor. The
            # notification worker retries before processing its next batch.
            return

    def retry(self):
        for channel, owner in tuple(self.unchecked.items()):
            if not owner or self.service.store.channel_peers.get(channel):
                self.checked(channel)
