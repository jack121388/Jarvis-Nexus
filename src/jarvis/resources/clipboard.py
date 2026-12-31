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
        self._file = root / "sharing.json"
        self._lock = threading.RLock()
        self._receiver = self._grant = self._partial = None
        self._delivering = self._closed = False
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
        try:
            if self._file.is_symlink():
                return None
            with self._file.open("rb") as stream:
                raw = stream.read(1025)
            if len(raw) > 1024:
                return None
            item = json.loads(raw)
            if (isinstance(item, dict) and item.keys() == {"peer", "automatic", "local", "identity"}
                    and item.get("peer") == DESKTOP[self.role]
                    and type(item.get("automatic")) is bool
                    and all(protocol.valid_binding(item[k]) for k in ("local", "identity"))):
                return item
        except (OSError, ValueError, KeyError, RecursionError):
            pass
        return None

    def save(self, item):
        if not item:
            self._file.unlink(missing_ok=True)
            return
        self._file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self._file.parent, delete=False)
        try:
            with temporary:
                json.dump(item, temporary)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary.name, self._file)
        finally:
            Path(temporary.name).unlink(missing_ok=True)

    def attach(self, receiver):
        with self._lock:
            if not self._closed:
                self._receiver = receiver

    def enable(self, peer, identity, automatic, local=""):
        if (self.role not in DESKTOP or DESKTOP[self.role] != peer
                or not protocol.valid_binding(identity) or type(automatic) is not bool):
            raise ResourceError("denied")
        with self._lock:
            if not self._enabled or self._closed or not self._receiver:
                return None
            if self._identity and (not protocol.valid_binding(local)
                                   or self._identity(self.role) != local or self._identity(peer) != identity):
                self.revoke(peer)
                return None
            current = self._grant
            if not current or (current.identity, current.automatic, current.local) != (identity, automatic, local):
                self._partial = None
                self._grant = Grant(peer, identity, automatic, local)
            return self._grant

    def revoke(self, peer):
        with self._lock:
            if self._grant and self._grant.peer == peer:
                self._grant = self._partial = None
                self._seen.clear()

    def active(self, grant):
        with self._lock:
            return (grant is not None and self._grant is grant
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
            if self._delivering:
                raise ResourceError("busy")
            if event in self._seen:
                raise ResourceError("changed")
            # Permit one unfinished image. A new first chunk replaces an interrupted upload.
            self.expire()
            metadata = event, kind, automatic, total
            if offset == 0:
                self._partial = (time.monotonic() + 120, metadata, bytearray())
            if not self._partial or self._partial[1] != metadata or len(self._partial[2]) != offset:
                raise ResourceError("changed")
            buffer = self._partial[2]
            buffer.extend(data)
            if len(buffer) < total:
                return {"offset": len(buffer)}, b""
            self._partial = None
            self._seen[event] = None
            if len(self._seen) > 256:
                self._seen.popitem(last=False)
            self._delivering = True
        # The callback may decode an image or wait briefly for the desktop event loop.
        # Never hold a service lock across it. Revocation invalidates even a queued delivery.
        try:
            if not self.active(grant) or not protocol.authorized():
                raise ResourceError("denied")
            receiver(grant, kind, bytes(buffer))
            return {"offset": total}, b""
        finally:
            with self._lock:
                self._delivering = False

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
        with protocol.pinned(pins):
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
