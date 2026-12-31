"""Host-only source approvals and durable receipts for fixed workflow recipes."""
from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time

from . import _recipe_artifacts as artifacts, _recipe_artifacts_store as vault
from . import _recipe_runner, _reviewed_sources as reviewed, _workflow_source as wire, protocol
from ._recipe_artifacts_capture import Capture
from ._recipe_sources import RECIPES, Snapshot, capture, project, project_identity, system_tools, tools_for
from ._reviewed_sources import SourceProposal
from .files_paths import directory, regular, require
from .protocol import ResourceError


_DB = "recipes.sqlite3"
_RUN_SECONDS = 90
_INSPECT_SECONDS = 20
_ACTIONS = {"check": {"root", "recipe"}, "run": {"root", "recipe", "key"},
            "status": {"root", "recipe", "key"}, "retire": {"root", "recipe", "key"},
            "capabilities": set()}
_READ = ("artifacts", "artifact_read")
_V1 = ("run_v1", *_READ)
for _method in _V1:
    _ACTIONS[_method] = _ACTIONS["run"] | {"context"}
_ACTIONS["artifact_read"] |= {"id", "offset", "limit"}
_PINNED = {method + "_pinned": method for method in ("check", "run", "status", "retire", *_V1)}
_REVISION = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_KEY = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_TOKEN = re.compile(r"[0-9a-f]{32}")
_TERMINAL = {"completed": ("verified",), "failed": ("recipe_failed",),
             "uncertain": ("interrupted", "timeout", "verification", "revoked")}


def _sha(*items):
    return sha256("\0".join(items).encode()).hexdigest()


def _source_stamp(identity, frame_sha, tools):
    return _sha("jarvis.github.v1", identity, frame_sha, _recipe_runner._WORKER,
                *(part for tool in tools for part in tool))


def _result(status, code="", count=0):
    return {"status": status, "code": code, "count": count}


@dataclass(frozen=True)
class Proposal:
    session: tuple
    root: str
    recipe: str
    digest: str
    stamp: str
    files: tuple
    size: int
    omitted: int
    tools: tuple
    previous: str


class Service:
    """Local approval methods are intentionally absent from the RPC allowlist."""

    def __init__(self, root: Path, role: str):
        self.root, self.role = Path(root), role
        self._identity = lambda role: ""
        self._lock = threading.RLock()
        self._slot = threading.Lock()
        self._scans = threading.BoundedSemaphore(2)
        self._enabled = self._closed = False
        self._epoch = 0
        self._active = ""

    def set_identity(self, binding):
        self._identity = binding

    def set_enabled(self, enabled):
        with self._lock:
            if not self._closed and self._enabled != bool(enabled):
                self._epoch += 1
                self._enabled = bool(enabled)

    def busy(self):
        return self._slot.locked()

    def close(self):
        with self._lock:
            self._closed = True
            self._enabled = False
            self._epoch += 1
        if self._slot.acquire(timeout=3):
            self._slot.release()

    def _session(self, *, enabled=True):
        require(not self._closed and (self._enabled or not enabled), "denied")
        session = self._identity(self.role), self._identity("server"), self._epoch
        protocol.expect(self.role, session[0])
        protocol.expect("server", session[1])
        require(protocol.authorized(), "denied")
        return session

    def _live(self, session, *, enabled=True):
        require(self._session(enabled=enabled) == session, "changed")

    @contextmanager
    def _database(self, *, write=False, enable_storage=False, prune=False):
        with self._lock, directory(self.root) as folder:
            try:
                if os.name != "nt":
                    require(os.geteuid() != 0 and folder.info.st_uid == os.geteuid()
                            and not folder.info.st_mode & 0o077, "denied")
                exists = folder.maybe(_DB) is not None
                if not exists and write:
                    with suppress(FileExistsError):
                        with folder.file(_DB, "create"):
                            pass
                        folder.sync()
                for suffix in ("", "-journal", "-wal", "-shm"):
                    info = folder.maybe(_DB + suffix)
                    if info is not None:
                        regular(info)
                        if os.name != "nt":
                            require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, "denied")
                database = str(self.root / _DB) if exists or write else ":memory:"
                db = sqlite3.connect(database, timeout=.5, isolation_level=None)
                try:
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA trusted_schema=OFF")
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute("PRAGMA secure_delete=ON")
                    db.execute("PRAGMA temp_store=MEMORY")
                    db.execute("CREATE TABLE IF NOT EXISTS grants ("
                               "id TEXT PRIMARY KEY, owner TEXT, server TEXT, root TEXT, recipe TEXT, "
                               "digest TEXT, stamp TEXT, files INTEGER, approved INTEGER, "
                               "UNIQUE(owner,server,root,recipe))")
                    db.execute("CREATE TABLE IF NOT EXISTS receipts ("
                               "id TEXT PRIMARY KEY, scope TEXT, status TEXT, code TEXT, count INTEGER)")
                    reviewed.initialize(db)
                    vault.initialize(db, enable=enable_storage)
                    if prune:
                        vault.prune(db)
                    if write:
                        db.execute("BEGIN IMMEDIATE")
                    yield db
                    if write:
                        db.commit()
                finally:
                    db.close()
            except sqlite3.Error as exc:
                raise ResourceError("busy" if isinstance(exc, sqlite3.OperationalError) else "io") from None

    @staticmethod
    def _grant(db, session, root, recipe):
        return db.execute("SELECT id,stamp,digest,EXISTS(SELECT 1 FROM artifact_opt_in "
                          "WHERE grant_id=grants.id) AS retain FROM grants "
                          "WHERE owner=? AND server=? AND root=? "
                          "AND recipe=?", (*session[:2], root, recipe)).fetchone()

    def local_state(self, *, retention=False):
        """Only the local page or setup CLI receives the actual workspace paths."""
        session = self._session(enabled=False)
        tools = system_tools()
        available = []
        for recipe in RECIPES:
            with suppress(ResourceError):
                tools_for(recipe, tools)
                available.append(recipe)
        with self._database(prune=True) as db:
            rows = [dict(r) for r in db.execute(
                "SELECT id,root,recipe,digest,files,approved FROM grants "
                "WHERE owner=? AND server=? ORDER BY approved DESC,id LIMIT 65", session[:2])]
            rows.extend(reviewed.local_entries(db, session))
            rows.sort(key=lambda r: (-r["approved"], r["id"]))
            usage = {r["id"]: vault.summary(db, r["id"]) for r in rows} if retention else {}
            self._live(session, enabled=False)
        items = []
        for row in rows:
            require(row["recipe"] in RECIPES and _TOKEN.fullmatch(row["id"])
                    and protocol.valid_binding(row["digest"])
                    and str(project(self.root, row["root"])) == row["root"]
                    and 1 <= row["files"] <= 2048, "io")
            items.append(dict(row))
            if retention:
                items[-1]["retention"] = usage[row["id"]]
        return {"items": items, "available": available, "enabled": self._enabled}

    def _capture(self, session, path, recipe, previous, deadline):
        next_live = 0.

        def check():
            nonlocal next_live
            require(time.monotonic() < deadline, "timeout")
            if time.monotonic() >= next_live:
                self._live(session)
                next_live = time.monotonic() + .05

        require(self._scans.acquire(blocking=False), "busy")
        try:
            check()
            tools = tools_for(recipe, system_tools())
            snapshot = capture(path, recipe, check)
            self._live(session)
        finally:
            self._scans.release()
        # An update that changes the command program requires another local review.
        stamp = _sha(snapshot.identity, snapshot.digest, recipe, _recipe_runner._WORKER,
                     *(part for tool in tools for part in tool))
        proposal = Proposal(session, str(path), recipe, snapshot.digest, stamp,
                            tuple(name for name, _ in snapshot.files), snapshot.size,
                            snapshot.omitted, tools, previous)
        return proposal, snapshot

    def _inspect_source(self, review):
        # Like a local folder approval, only a deliberate action in this host
        # can create trust. A server request can supply an identity, never code.
        require(not any(map(protocol.registration, protocol.ROLES)), "denied")
        session = self._session()
        require(self._scans.acquire(blocking=False), "busy")
        try:
            frame = wire.encode_review(review)
            require(review.role == self.role and (review.owner, review.server) == session[:2], "changed")
            path = project(self.root, review.root)
            require(str(path) == review.root, "changed")
            identity = project_identity(path)
            tools = tools_for(review.recipe, system_tools())
            stamp = _source_stamp(identity, sha256(frame).hexdigest(), tools)
            with self._database() as db:
                previous = reviewed.previous(db, session, review)
                prior, baseline = reviewed.baseline(db, session, self.role, review)
            self._live(session)
            return SourceProposal(session, review, tools, stamp, previous, baseline, prior), frame, identity
        finally:
            self._scans.release()

    def inspect_source(self, review):
        """Return the local tool and revision comparison. No files or grants are changed."""
        return self._inspect_source(review)[0]

    def approve_source(self, proposal, *, retain=False):
        require(type(proposal) is SourceProposal and type(retain) is bool)
        session, review = proposal.session, proposal.review
        self._live(session)
        current, frame, identity = self._inspect_source(review)
        require(current == proposal, "changed")
        with self._database(write=True, enable_storage=True, prune=True) as db:
            self._live(session)
            prior = reviewed.previous(db, session, review)
            require(prior == proposal.previous and reviewed.latest(db, review) == proposal.baseline_id, "changed")
            if prior:
                vault.clear(db, prior, revoke=True)
                db.execute("DELETE FROM recipe_sources WHERE id=?", (prior,))
            require(reviewed.count(db, session) < 64, "limit")
            grant = secrets.token_hex(16)
            reviewed.insert(db, grant, proposal, frame)
            if retain:
                db.execute("INSERT INTO artifact_opt_in VALUES(?)", (grant,))
            require(project_identity(Path(review.root)) == identity, "changed")
            self._live(session)
        return grant

    def _selected_grant(self, db, session, root, recipe, pin, *, receipt=None):
        if pin:
            row = reviewed.grant(db, session, root, recipe, pin)
            if row and (not receipt or db.execute(
                    "SELECT 1 FROM artifact_sets WHERE receipt=? AND grant_id=?",
                    (receipt, row["id"])).fetchone()):
                return row
        # Preserves locally captured, digest-matched workflows and their
        # existing receipts even if a source approval was added later.
        return self._grant(db, session, root, recipe)

    def _prepare(self, session, path, recipe, grant, pin, deadline):
        if "frame_sha" not in grant.keys():
            return self._capture(session, path, recipe, grant["id"], deadline)
        require(pin and self._scans.acquire(blocking=False), "busy")
        try:
            self._live(session)
            identity = project_identity(path)
            with self._database() as db:
                review, frame_sha = reviewed.load(db, session, self.role, str(path), recipe,
                                                  pin["origin"], grant["id"])
            require(review.commit == pin["commit"] and review.digest == pin["digest"]
                    and frame_sha == grant["frame_sha"], "changed")
            tools = tools_for(recipe, system_tools())
            stamp = _source_stamp(identity, frame_sha, tools)
            snapshot = Snapshot(identity, review.digest, review.files, review.size, 0)
            proposal = Proposal(session, str(path), recipe, snapshot.digest, stamp,
                                tuple(name for name, _ in snapshot.files), snapshot.size,
                                0, tools, grant["id"])
            self._live(session)
            require(time.monotonic() < deadline, "timeout")
            return proposal, snapshot
        finally:
            self._scans.release()

    def inspect_local(self, root, recipe):
        """Compute the exact pending scope. Do not grant on a folder selection."""
        session = self._session()
        path = project(self.root, root)
        require(type(recipe) is str and recipe in RECIPES)
        with self._database() as db:
            prior = self._grant(db, session, str(path), recipe)
        proposal, _ = self._capture(session, path, recipe, prior["id"] if prior else "",
                                    time.monotonic() + _INSPECT_SECONDS)
        return proposal

    def approve_local(self, proposal, *, retain=False):
        require(type(proposal) is Proposal and type(retain) is bool)
        self._live(proposal.session)
        require(self.inspect_local(proposal.root, proposal.recipe) == proposal, "changed")
        session = proposal.session
        with self._database(write=True, enable_storage=retain, prune=True) as db:
            self._live(session)
            prior = self._grant(db, session, proposal.root, proposal.recipe)
            require((prior["id"] if prior else "") == proposal.previous, "changed")
            if prior:
                vault.clear(db, prior["id"], revoke=True)
                db.execute("DELETE FROM grants WHERE id=?", (prior["id"],))
            require(reviewed.count(db, session) < 64, "limit")
            grant = secrets.token_hex(16)
            db.execute("INSERT INTO grants VALUES (?,?,?,?,?,?,?,?,?)",
                       (grant, *session[:2], proposal.root, proposal.recipe, proposal.digest,
                        proposal.stamp, len(proposal.files), int(time.time())))
            if retain:
                db.execute("INSERT INTO artifact_opt_in VALUES(?)", (grant,))
            self._live(session)
        return grant

    def revoke_local(self, grant):
        # A local user can always remove trust, even while sharing is turned off.
        session = self._session(enabled=False)
        require(type(grant) is str and _TOKEN.fullmatch(grant))
        with self._database(write=True) as db:
            self._live(session, enabled=False)
            cursor = db.execute("DELETE FROM grants WHERE id=? AND owner=? AND server=?",
                                (grant, *session[:2]))
            if not cursor.rowcount:
                cursor = db.execute("DELETE FROM recipe_sources WHERE id=? AND owner=? AND server=?",
                                    (grant, *session[:2]))
            require(cursor.rowcount == 1, "changed")
            vault.clear(db, grant, revoke=True)
            self._live(session, enabled=False)

    def clear_local(self, grant):
        """Purge retained bytes. This cannot grant access, revoke or repeat a command."""
        session = self._session(enabled=False)
        require(type(grant) is str and _TOKEN.fullmatch(grant))
        with self._database(write=True) as db:
            self._live(session, enabled=False)
            require(db.execute("SELECT 1 FROM grants WHERE id=? AND owner=? AND server=? UNION ALL "
                               "SELECT 1 FROM recipe_sources WHERE id=? AND owner=? AND server=?",
                               (grant, *session[:2]) * 2).fetchone(), "changed")
            count = vault.clear(db, grant)
            self._live(session, enabled=False)
        return count

    def dispatch(self, source, action, params, data=b""):
        require(source == "server", "denied")
        session = self._session()
        require(protocol.registration("server") == session[1], "denied")
        require(type(action) is str and (action in _ACTIONS or action in _PINNED), "unsupported")
        # Distinct methods force older endpoints to fail closed. A server can
        # add a constraint to a local grant, never supply sources or grant one.
        pinned = action in _PINNED
        action = _PINNED.get(action, action)
        fields = _ACTIONS[action] | ({"snapshot"} if pinned else set())
        require(type(params) is dict and set(params) == fields
                and type(data) is bytes and not data)
        if pinned:
            pin = params["snapshot"]
            require(type(pin) is dict and pin.keys() == {"origin", "commit", "digest"}
                    and protocol.valid_binding(pin["origin"]) and protocol.valid_binding(pin["digest"])
                    and type(pin["commit"]) is str and _REVISION.fullmatch(pin["commit"]))
        if action in _V1:
            artifacts.validate_request(params, read=action == "artifact_read")
        try:
            result = self._handle(session, action, params)
            try:
                self._live(session)
            except ResourceError:
                if action in ("run", "run_v1"):
                    raise ResourceError("uncertain") from None
                raise
            return result if action in _READ else (result, b"")
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            raise ResourceError("io") from None

    def _handle(self, session, action, params):
        if action == "capabilities":
            state = self.local_state()
            available = state["available"]
            approved = {row["recipe"] for row in state["items"] if "source" not in row}
            return {"available": available, "approved": [r for r in available if r in approved]}
        recipe = params["recipe"]
        require(type(recipe) is str and recipe in RECIPES)
        path = project(self.root, params["root"])
        root = str(path)
        pin = params.get("snapshot")
        if action == "check":
            with self._database() as db:
                row = self._selected_grant(db, session, root, recipe, pin)
            if not row:
                return {"approved": False}
            try:
                proposal, _ = self._prepare(session, path, recipe, row, pin,
                                            time.monotonic() + _INSPECT_SECONDS)
                with self._database() as db:
                    current = self._selected_grant(db, session, root, recipe, pin)
                approved = row == current and proposal.stamp == row["stamp"]
                if pin and row == current and proposal.digest != pin["digest"]:
                    return {"approved": False, "reason": "github_source_mismatch"}
                return {"approved": approved}
            except ResourceError as exc:
                if exc.code == "busy":
                    raise
                if pin and exc.code == "unsupported":
                    return {"approved": False, "reason": "unsupported"}
                if pin and exc.code in ("no_sources", "no_tests"):
                    return {"approved": False, "reason": "github_source_mismatch"}
                return {"approved": False}
            except OSError:
                return {"approved": False}
        require(type(params["key"]) is str and _KEY.fullmatch(params["key"]))
        key = _sha(*session[:2], params["key"])
        scope = (_sha(root, recipe, "github", pin["origin"], pin["commit"], pin["digest"])
                 if pin else _sha(root, recipe))
        if action == "retire":
            require(_TOKEN.fullmatch(params["key"]))
            return self._retire(session, key, scope)
        ticket = artifacts.ticket(params, *session[:2]) if action in _V1 else None
        with self._database(prune=action in _READ) as db:
            previous = self._receipt(db, key, scope)
            if ticket and previous:
                vault.match(db, key, ticket)
            if action in _READ:
                require(previous and previous["status"] == "completed", "not_found")
                grant = self._selected_grant(db, session, root, recipe, pin, receipt=key)
                result = vault.fetch(db, key, params, *session[:2], grant, previous["count"])
                require(grant == self._selected_grant(db, session, root, recipe, pin, receipt=key),
                        "denied")
                self._live(session)
                return result
        if previous or action == "status":
            return previous or _result("missing")
        require(self._slot.acquire(blocking=False), "busy")
        try:
            return self._run(session, key, scope, path, recipe, pin,
                             params=params if action == "run_v1" else None)
        except Exception:
            # Once an intent exists, even a busy commit cannot prove that the
            # worker never started. Only the durable receipt can resolve it.
            if self._active == key:
                raise ResourceError("uncertain") from None
            raise
        finally:
            with self._lock:
                self._active = ""
            self._slot.release()

    @staticmethod
    def _reserve(db, key, scope):
        # Both dispatch and retirement use the same durable record. Even
        # older releases recognize this as an interrupted, non-repeatable job.
        require(db.execute("SELECT count(*) FROM receipts").fetchone()[0] < 262144, "limit")
        db.execute("INSERT INTO receipts VALUES (?,?,'uncertain','interrupted',0)", (key, scope))

    def _retire(self, session, key, scope):
        """Close a missing attempt without ever starting it or replacing a real result."""
        require(self._slot.acquire(blocking=False), "busy")
        try:
            with self._database(write=True) as db:
                self._live(session)
                previous = self._receipt(db, key, scope)
                if previous:
                    return previous
                # A delayed run must recheck this key in its own write
                # transaction before launching, even if it saw no receipt earlier.
                self._reserve(db, key, scope)
                self._live(session)
                return _result("uncertain", "interrupted")
        finally:
            self._slot.release()

    def _receipt(self, db, key, scope):
        row = db.execute("SELECT * FROM receipts WHERE id=?", (key,)).fetchone()
        if row is None:
            return None
        require(row["scope"] == scope, "changed")
        status, code, count = row["status"], row["code"], row["count"]
        if status == "uncertain" and key == self._active:
            return _result("running")
        require(status in _TERMINAL and code in _TERMINAL[status] and type(count) is int
                and (1 <= count <= 1000000 if status == "completed" else count == 0), "io")
        return _result(status, code, count)

    def _run(self, session, key, scope, path, recipe, pin=None, *, params=None):
        start = time.monotonic()
        ticket = artifacts.ticket(params, *session[:2]) if params else None
        with self._database() as db:
            prior = self._receipt(db, key, scope)
            if prior:
                if ticket:
                    vault.match(db, key, ticket)
                return prior
            grant = self._selected_grant(db, session, str(path), recipe, pin)
        require(grant, "denied")
        proposal, snapshot = self._prepare(session, path, recipe, grant, pin, start + _INSPECT_SECONDS)
        require(proposal.stamp == grant["stamp"], "changed")
        # Check again on the immutable, locally captured bytes handed to the
        # runner. Approval can have changed since the earlier check RPC.
        if pin:
            require(snapshot.digest == pin["digest"], "github_source_mismatch")
        with self._database(write=True) as db:
            self._live(session)
            prior = self._receipt(db, key, scope)
            if prior:
                if ticket:
                    vault.match(db, key, ticket)
                return prior
            require(grant == self._selected_grant(db, session, str(path), recipe, pin), "changed")
            self._reserve(db, key, scope)
            if ticket:
                vault.reserve(db, key, ticket, grant)
            self._active = key
            self._live(session)

        next_grant = 0.

        def check(*, launch=False):
            nonlocal next_grant
            require(time.monotonic() < start + _RUN_SECONDS, "timeout")
            self._live(session)
            if not launch and time.monotonic() < next_grant:
                return
            if launch:
                require(tools_for(recipe, system_tools()) == proposal.tools, "changed")
                if "frame_sha" in grant.keys():
                    require(project_identity(path) == snapshot.identity, "changed")
            with self._database() as current:
                require(grant == self._selected_grant(current, session, str(path), recipe, pin), "denied")
            self._live(session)
            next_grant = time.monotonic() + .05

        collected = manifest = None
        try:
            if ticket and grant["retain"]:
                collected = Capture(snapshot, recipe, proposal.tools, _recipe_runner._WORKER)
                result = _recipe_runner.execute(self.root, snapshot, recipe, proposal.tools,
                                                 check, capture=collected)
                check(launch=True)
                if result["status"] == "completed" and not collected.limited:
                    manifest = collected.finish(params, *session[:2], result["count"], int(time.time()))
            else:
                result = _recipe_runner.execute(self.root, snapshot, recipe, proposal.tools, check)
                check()
        except ResourceError as exc:
            code = ("timeout" if exc.code == "timeout" else
                    "revoked" if exc.code in ("denied", "changed", "offline") else "verification")
            result = _result("uncertain", code)
        except Exception:
            result = _result("uncertain", "verification")

        def committing():
            require(time.monotonic() < start + _RUN_SECONDS, "timeout")
            self._live(session)

        # A cancellation must not erase evidence of a possible side effect.
        with self._database(write=True, prune=collected is not None) as db:
            if grant != self._selected_grant(db, session, str(path), recipe, pin):
                result = _result("uncertain", "revoked")
            if result["status"] == "completed" and collected is not None:
                vault.publish(db, key, collected, manifest, committing)
            cursor = db.execute("UPDATE receipts SET status=?,code=?,count=? "
                                "WHERE id=? AND scope=? AND status='uncertain'",
                                (result["status"], result["code"], result["count"], key, scope))
            require(cursor.rowcount == 1, "uncertain")
            if result["status"] == "completed" and collected is not None:
                committing()
        return result
