"""Push-only clipboard exchange. No RPC can read a clipboard or its history."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from uuid import uuid4

from . import protocol
from .protocol import ResourceError

DESKTOP = protocol.SIBLING
CHUNK = 1024 * 1024
LIMITS = {"text": CHUNK, "html": CHUNK, "files": CHUNK, "image": 16 * CHUNK}
_ID = re.compile("[0-9a-f]{32}")
_SCHEMA = 2
_stores = {}
_stores_lock = threading.Lock()


def _stamp(path):
    try:
        info = path.lstat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    except FileNotFoundError:
        return ()


def _remove(path):
    path.unlink(missing_ok=True)
    if _stamp(path):
        raise PermissionError


def _unique(pairs):
    item = dict(pairs)
    if len(item) != len(pairs):
        raise ValueError
    return item


def _read(path):
    if path.is_symlink():
        return None
    with path.open("rb") as stream:
        raw = stream.read(1025)
    return json.loads(raw, object_pairs_hook=_unique) if len(raw) <= 1024 else None


def _valid(item, role):
    return (isinstance(item, dict) and item.keys() == {"peer", "automatic", "local", "identity"}
            and role in DESKTOP and item["peer"] == DESKTOP[role]
            and type(item["automatic"]) is bool
            and all(protocol.valid_binding(item[k]) for k in ("local", "identity")))


def _legacy(path):
    """True for an old grant, None when the file cannot be inspected."""
    try:
        item = _read(path)
    except FileNotFoundError:
        return False
    except (OSError, ValueError, RecursionError):
        return None
    return any(_valid(item, role) for role in DESKTOP)


class _Sharing:
    """One setting per private enrollment directory, across hub replacements."""

    def __init__(self, path):
        self.path = path
        self.marker = path.with_name("sharing.disabled")
        self.gate = threading.Lock()
        self.writer = threading.Lock()
        self.version, self.activity = object(), object()
        self.paused = False
        self.pending = None
        self.legacy_pending = False
        try:
            self.denied = bool(_stamp(self.marker))
            if self.denied:
                self.pending = _stamp(self.path), True
                self.legacy_pending = _legacy(self.path) is not False
        except OSError:
            self.denied = True
            self.legacy_pending = True

    def _mark_disabled(self):
        if not _stamp(self.marker):
            with self.marker.open("xb") as marker:
                marker.write(b"off\n")
                marker.flush()
                os.fsync(marker.fileno())

    def retire(self, version, *, retry=False):
        # Called with the writer lock. A retry from a retired hub must
        # never remove a grant that has since been explicitly reapproved.
        if self.version is not version:
            return
        if retry:
            if not self.pending:
                return
            # Another process can approve a new setting while the old
            # file is locked. Never clean up a replacement on its behalf.
            original, marked = self.pending
            if original is None:
                # Never erase a file we could not identify at withdrawal.
                self._mark_disabled()
                self.pending = None
                return
            if _stamp(self.path) != original or (marked and not _stamp(self.marker)):
                self.pending = None
                self.legacy_pending = bool(_stamp(self.marker)) and _legacy(self.path) is not False
                return
        try:
            _remove(self.path)
        except OSError:
            # A locked file may still be readable on the next launch.
            # Persist a separate denial without storing either registration.
            try:
                original = _stamp(self.path)
            except OSError:
                original = None
            legacy = _legacy(self.path)
            self.legacy_pending = legacy is not False
            # A pre-marker reader would still accept a legacy grant. Some
            # filesystems permit an atomic replacement even if unlink failed.
            if legacy and original:
                try:
                    self._replace(version, {"schema": _SCHEMA, "disabled": True}, original=original)
                    self.legacy_pending = False
                    original = _stamp(self.path)
                except (OSError, ValueError, RecursionError):
                    pass
            self.pending = original, False
            self._mark_disabled()
            self.pending = (original, True) if original is not None else None
        else:
            self.pending = None
            self.legacy_pending = False

    def _replace(self, version, record, *, original=None, migrating=False):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                                delete=False)
        try:
            with temporary:
                json.dump(record, temporary)
                temporary.flush()
                os.fsync(temporary.fileno())
            if (self.version is not version or (original is not None and _stamp(self.path) != original)
                    or (migrating and _stamp(self.marker))):
                raise PermissionError
            os.replace(temporary.name, self.path)
            if self.version is not version or _read(self.path) != record:
                raise PermissionError
        except BaseException:
            Path(temporary.name).unlink(missing_ok=True)
            raise

    def publish(self, version, item):
        # Older clients require exactly four keys and ignore sharing.disabled.
        # They must never restore a grant from this file, even while locked.
        self._replace(version, dict(item, schema=_SCHEMA))
        if _stamp(self.marker):
            _remove(self.marker)
        self.legacy_pending = False


@dataclass(frozen=True, eq=False)
class Grant:
    peer: str
    identity: str
    automatic: bool
    local: str
    generation: str = field(default_factory=lambda: uuid4().hex)


class Service:
    """Only the local desktop can install a receiver and grant a registered peer access."""

    def __init__(self, root: Path, role: str):
        self.role = role
        path = Path(os.path.abspath(root / "sharing.json"))
        with _stores_lock:
            if path not in _stores:
                _stores[path] = _Sharing(path)
            self._sharing = _stores[path]
        self._version = self._sharing.version
        self._activity = None
        self._lock = threading.RLock()
        self._receiver = self._grant = self._partial = None
        self._delivering = None
        self._closed = False
        self._identity = None
        self._enabled = True
        self._seen = OrderedDict()

    def set_identity(self, callback):
        # The resource host installs its binding callback before enabling the endpoint.
        with self._lock:
            self.set_enabled(False)
            self._identity = callback

    def set_enabled(self, enabled):
        with self._lock:
            self._enabled = enabled is True
            if not self._enabled:
                self.revoke(DESKTOP.get(self.role))

    def preference(self):
        """Persist only consent pinned to both registrations. No clip data or content hashes."""
        version, store = self._version, self._sharing
        if not self.current():
            if store.legacy_pending:
                self.retry_removal()
            return None
        with store.writer:
            if not self.current() or self._version is not version:
                return None
            original = None
            try:
                stamp = _stamp(store.path)
                if not stamp:
                    return None
                item = _read(store.path)
                if _valid(item, self.role):
                    # A migration preserves exactly the prior permission. It
                    # cannot dismiss a denial or revive an interrupted save.
                    original = stamp
                    store._replace(version, dict(item, schema=_SCHEMA), original=stamp, migrating=True)
                elif isinstance(item, dict) and type(item.get("schema")) is int and item["schema"] == _SCHEMA:
                    del item["schema"]
                else:
                    return None
                if _stamp(store.marker):
                    self._invalidate(expected=version)
                elif _valid(item, self.role) and self.current() and self._version is version:
                    return item
            except FileNotFoundError:
                if original is not None:
                    self._deny_migration(version, original)
            except OSError:
                self._deny_migration(version, original)
            except (ValueError, RecursionError):
                if original is not None:
                    self._deny_migration(version, original)
            return None

    def _deny_migration(self, version, original):
        """Fail closed. Never delete a replacement or an unidentified file."""
        store = self._sharing
        disabled = self._invalidate(expected=version)
        if disabled is None:
            return
        try:
            if original is not None:
                if _stamp(store.path) == original:
                    store.retire(disabled)
                return
            store.legacy_pending = True
            store.pending = None, False
            store.retire(disabled, retry=True)
        except OSError:
            # No permission to change either file. Keep the live denial
            # and retry only against the original file when identifiable.
            store.legacy_pending = True

    def legacy_pending(self):
        return self._sharing.legacy_pending

    def current(self):
        return not self._closed and not self._sharing.denied and self._version is self._sharing.version

    def paused(self):
        return self._sharing.paused

    def pause(self, paused):
        store = self._sharing
        with store.gate:
            if self._closed or self._version is not store.version or paused == store.paused:
                return
            store.paused = bool(paused)
            store.activity = object()
        self.revoke(DESKTOP.get(self.role))

    def retry_removal(self):
        store = self._sharing
        version = self._version
        if self._closed or not store.pending or not store.writer.acquire(blocking=False):
            return
        try:
            store.retire(version, retry=True)
        except OSError:
            pass
        finally:
            store.writer.release()

    def _invalidate(self, *, enabling=False, expected=None):
        store = self._sharing
        with store.gate:
            if (self._closed or self._version is not store.version
                    or (expected is not None and self._version is not expected)):
                if enabling:
                    raise PermissionError
                return
            # Invalidate every old grant before waiting for a writer or
            # touching the disk, even if neither file can be changed.
            store.denied = True
            version = self._version = store.version = object()
        self.revoke(DESKTOP.get(self.role))
        return version

    def forget(self):
        version = self._invalidate()
        if version is not None:
            with self._sharing.writer:
                self._sharing.retire(version)

    def save(self, item):
        if not _valid(item, self.role):
            return self.forget()
        store = self._sharing
        version = self._invalidate(enabling=True)
        with store.writer:
            try:
                if self._closed or store.version is not version:
                    raise PermissionError
                store.publish(version, item)
                with store.gate:
                    if self._closed or store.version is not version:
                        raise PermissionError
                    store.denied, store.pending = False, None
            except (OSError, ValueError, RecursionError):
                store.retire(version)
                raise PermissionError from None

    def attach(self, receiver):
        with self._lock:
            if not self._closed:
                self._receiver = receiver

    def enable(self, peer, identity, automatic, local=""):
        if (self.role not in DESKTOP or DESKTOP[self.role] != peer
                or not protocol.valid_binding(identity) or type(automatic) is not bool):
            raise ResourceError("denied")
        with self._lock:
            if not self._enabled or not self.current() or self.paused() or not self._receiver:
                return None
            if self._identity and (not protocol.valid_binding(local)
                                   or self._identity(self.role) != local or self._identity(peer) != identity):
                self.revoke(peer)
                return None
            current = self._grant
            if (not current or self._activity is not self._sharing.activity
                    or (current.identity, current.automatic, current.local) != (identity, automatic, local)):
                self._partial = None
                self._activity = self._sharing.activity
                self._grant = Grant(peer, identity, automatic, local)
            return self._grant

    def revoke(self, peer):
        with self._lock:
            if self._grant and self._grant.peer == peer:
                self._grant = self._partial = None
                self._seen.clear()

    def active(self, grant):
        with self._lock:
            return (grant is not None and self._grant is grant and self.current()
                    and not self.paused() and self._activity is self._sharing.activity
                    and (not self._identity or (self._identity(self.role) == grant.local
                                                and self._identity(grant.peer) == grant.identity)))

    def close(self):
        with self._lock:
            self._closed = True
            self._grant = self._partial = self._receiver = None
            self._seen.clear()

    def expire(self):
        with self._lock:
            if self._partial and self._partial[0] <= time.monotonic():
                self._partial = None

    @property
    def delivery_started(self):
        """Local first-chunk arrival time during the single receiver callback."""
        return self._delivering

    def dispatch(self, source, action, params, data=b""):
        if self.role not in DESKTOP or action not in ("ready", "push"):
            raise ResourceError("unsupported")
        if not protocol.authorized():
            raise ResourceError("denied")
        with self._lock:
            grant, receiver = self._grant, self._receiver
            if not self.active(grant) or grant.peer != source or grant.identity != protocol.registration(source):
                raise ResourceError("denied")
            if not isinstance(params, dict) or type(params.get("automatic")) is not bool or type(data) is not bytes:
                raise ResourceError("invalid")
            if params["automatic"] and not grant.automatic:
                raise ResourceError("denied")
            if action == "ready":
                if params.keys() != {"automatic"} or data:
                    raise ResourceError("invalid")
                return {"generation": grant.generation}, b""
            if params.keys() != {"event", "kind", "automatic", "total", "offset", "generation"}:
                raise ResourceError("invalid")
            if params["generation"] != grant.generation:
                raise ResourceError("denied")
            event, kind, automatic = params["event"], params["kind"], params["automatic"]
            total, offset = params["total"], params["offset"]
            if (not isinstance(event, str) or not _ID.fullmatch(event)
                    or not isinstance(kind, str) or kind not in LIMITS
                    or type(total) is not int or not 0 < total <= LIMITS[kind]
                    or type(offset) is not int or not 0 <= offset < total
                    or len(data) != min(CHUNK, total - offset)):
                raise ResourceError("invalid")
            if self._delivering is not None:
                raise ResourceError("busy")
            if event in self._seen:
                raise ResourceError("changed")
            # Permit one unfinished image. A new first chunk replaces an interrupted upload.
            self.expire()
            metadata = event, kind, automatic, total
            if offset == 0:
                started = time.monotonic()
                self._partial = (started + 120, metadata, bytearray(), started)
            if not self._partial or self._partial[1] != metadata or len(self._partial[2]) != offset:
                raise ResourceError("changed")
            buffer = self._partial[2]
            buffer.extend(data)
            if len(buffer) < total:
                return {"offset": len(buffer)}, b""
            self._delivering = self._partial[3]
            self._partial = None
            self._seen[event] = None
            if len(self._seen) > 256:
                self._seen.popitem(last=False)
        # The callback may decode an image or wait briefly for the desktop event loop.
        # Never hold a service lock across it. Revocation invalidates even a queued delivery.
        try:
            if not self.active(grant) or not protocol.authorized():
                raise ResourceError("denied")
            receiver(grant, kind, bytes(buffer))
            return {"offset": total}, b""
        finally:
            with self._lock:
                self._delivering = None

    def send(self, call, grant, kind, payload, automatic, cancelled):
        if not isinstance(kind, str) or kind not in LIMITS or type(automatic) is not bool or type(payload) is not bytes:
            raise ResourceError("invalid")
        if not self.active(grant) or cancelled.is_set() or (automatic and not grant.automatic):
            raise ResourceError("denied")
        if not 0 < len(payload) <= LIMITS[kind]:
            raise ResourceError("too_large")
        params = {"event": uuid4().hex, "kind": kind, "automatic": automatic, "total": len(payload)}
        pins = {grant.peer: grant.identity}
        if grant.local:
            pins[self.role] = grant.local
        # A call can wait for a channel after the per-chunk checks below.
        # Keep cancellation and consent in scope through the actual wire I/O.
        with protocol.pinned(pins), protocol.guarded(lambda: self.active(grant) and not cancelled.is_set()):
            # A peer must opt in before any clipboard bytes can leave this computer.
            state, _ = call(grant.peer, "clipboard.ready", {"automatic": automatic})
            generation = state.get("generation")
            if not isinstance(generation, str) or not _ID.fullmatch(generation):
                raise ResourceError("denied")
            params["generation"] = generation
            for offset in range(0, len(payload), CHUNK):
                if cancelled.is_set() or not self.active(grant):
                    raise ResourceError("denied")
                block = payload[offset:offset + CHUNK]
                result, _ = call(grant.peer, "clipboard.push", dict(params, offset=offset), block)
                if result.get("offset") != offset + len(block):
                    raise ResourceError("changed")
