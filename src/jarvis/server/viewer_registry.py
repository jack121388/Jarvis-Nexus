"""One sponsored, desktop-only Linux viewer. Never part of the device inventory."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import threading
import time

from . import enrollment, setup
from .values import require, validate_request_id


_TTL = 300


def _checked(record):
    if (not isinstance(record, dict) or set(record) != {"version", "server", "sponsor", "viewer"}
            or type(record["version"]) is not int or record["version"] != 1
            or not setup._matches(setup._PIN, record["server"])):
        raise ValueError
    sponsor, viewer = record["sponsor"], record["viewer"]
    for entry in (sponsor, viewer):
        if (not isinstance(entry, dict) or set(entry) != {"id", "install", "fingerprint"}
                or not setup._matches(setup._PIN, entry["fingerprint"])
                or not setup._matches(setup._INSTALL, entry["install"])):
            raise ValueError
    if (not setup._device(sponsor) or viewer["id"] != "linux"
            or len({record["server"], sponsor["fingerprint"], viewer["fingerprint"]}) != 3
            or sponsor["install"] == viewer["install"]):
        raise ValueError
    return record


def _name(path):
    return path.name + ".linux-viewer"


def _read(parent, name):
    # Keep setup's no-follow, owner, single-link and inode checks. Only a
    # private sidecar, including after a manual restore, can confer access.
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or not 0 < info.st_size <= 4096:
        raise ValueError
    raw = setup._read(parent, name)
    after = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not os.path.samestat(info, after) or info.st_ctime_ns != after.st_ctime_ns or len(raw) != info.st_size:
        raise ValueError
    return _checked(json.loads(raw.decode("utf-8"), object_pairs_hook=setup._unique))


def _active(record, server, peers):
    if record is None or record["server"] != server or record["sponsor"] not in peers.values():
        return False
    viewer = record["viewer"]
    return (viewer["fingerprint"] not in peers
            and all(viewer["install"] != peer["install"] for peer in peers.values()))


def active_install(parent, path, config):
    """Reserve only a live viewer's installation ID under setup's writer lock."""
    try:
        record = _read(parent, _name(path))
    except (KeyError, TypeError, ValueError, OSError, RuntimeError, RecursionError):
        # As in Registry._refresh, an invalid sidecar disables only the viewer.
        return None
    peers = {d["fingerprint"]: d for d in config["devices"]}
    if _active(record, config["server"], peers):
        return record["viewer"]["install"]
    return None


def _binding(record):
    encoded = json.dumps(["Jarvis Linux Viewer 1", record], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


class _Issuance:
    """A cancel can still win while OpenSSL is working or setup holds its lock."""

    def __init__(self, sponsor, tag, deadline):
        self.sponsor = sponsor
        self.tag = tag
        self.deadline = deadline
        self._lock = threading.Lock()
        self._cancelled = self._published = False

    def cancel(self, owner, tag):
        with self._lock:
            if self._published or self.sponsor != owner or self.tag != tag:
                return False
            self._cancelled = True
            return True

    def publish(self, parent, pending, name):
        with self._lock:
            if self._cancelled or time.monotonic() >= self.deadline:
                raise PermissionError
            os.replace(pending, name, src_dir_fd=parent, dst_dir_fd=parent)
            self._published = True


class Registry:
    """Gate protects the in-memory state. Never wait for the writer lock while holding Gate."""

    def __init__(self, path, server, disconnect):
        self._path = path
        self._name = _name(path)
        self._server = server
        self._disconnect = disconnect
        self._record = self._invite = self.token = None
        self._seen = float("-inf")
        self.issuing = None

    def _replace(self, record):
        if record == self._record:
            return
        if self._record:
            self._disconnect(self.pin)
        self._record = record
        self.token = secrets.token_urlsafe(32) if record else None
        self._seen = float("-inf")
        self._invite = None

    @property
    def pin(self):
        return self._record["viewer"]["fingerprint"] if self._record else None

    def inventory_changed(self, peers):
        if not _active(self._record, self._server, peers):
            self._replace(None)
        if self._invite and self._invite[0] not in peers.values():
            self._invite = None

    def _refresh(self, peers):
        try:
            with enrollment.directory(self._path.parent) as parent:
                record = _read(parent, self._name)
        except (KeyError, TypeError, ValueError, OSError, RuntimeError, RecursionError):
            self._replace(None)
            self._invite = None
            return False
        self._replace(record if _active(record, self._server, peers) else None)
        return True

    def identify(self, peer, peers, *, seen):
        # A fourth field means the request arrived on a multiplexed device
        # session. A viewer may only send HTTP over its own mTLS connection.
        if len(peer) != 3 or not self._refresh(peers) or not self._record or self.pin != peer[2]:
            raise PermissionError
        if seen:
            self._seen = time.monotonic()
        return "linux"

    @property
    def sponsor(self):
        return self._record["sponsor"]["id"] if self._record else ""

    def _status(self):
        return dict(registered=bool(self._record), sponsor=self.sponsor,
                    online=bool(self._record) and self._seen > time.monotonic() - 45,
                    binding=_binding(self._record) if self._record else "")

    def manage(self, owner, request, peers):
        require(isinstance(request, dict))
        safe = self._refresh(peers)
        if request == {"action": "status"}:
            return self._status()
        if request.get("action") == "cancel" and set(request) == {"action", "id"}:
            validate_request_id(request["id"])
            if self._record or (self.issuing and not self.issuing.cancel(owner, request["id"])):
                return None
            if self._invite and self._invite[:2] == (owner, request["id"]):
                self._invite = None
            return {"ok": True}
        require(request.get("confirm") is True and request == {"action": "invite", "confirm": True})
        if not safe:
            raise RuntimeError("Invalid viewer registry")
        if self._record or self.issuing:
            return None
        tag, secret = secrets.token_hex(16), secrets.token_urlsafe(32)
        self._invite = (owner, tag, time.monotonic() + _TTL, hashlib.sha256(secret.encode()).digest())
        return dict(id=tag, ttl=_TTL, secret=secret, server=self._server, role="linux")

    def confirm_revoke(self, request, peers):
        require(request.get("confirm") is True and set(request) == {"action", "binding", "confirm"}
                and setup._matches(setup._PIN, request["binding"]))
        self._refresh(peers)
        if self._record and secrets.compare_digest(_binding(self._record), request["binding"]):
            return self._record

    def revoke(self, snapshot, record):
        with setup._writer(self._path) as parent:
            if setup._read(parent, self._path.name) != snapshot or _read(parent, self._name) != record:
                return False
            os.unlink(self._name, dir_fd=parent)
            os.fsync(parent)
        return True

    def consume(self, peers, install, digest):
        invite = self._invite
        if (not invite or time.monotonic() >= invite[2] or not secrets.compare_digest(digest, invite[3])
                or not setup._matches(setup._INSTALL, install) or invite[0] not in peers.values()
                or any(peer["install"] == install for peer in peers.values())):
            raise PermissionError
        self._invite = None
        self.issuing = _Issuance(*invite[:3])
        return self.issuing

    def issue(self, snapshot, claim, install):
        # Recheck the server and the exact sponsor under setup's directory
        # lock. A stale grant may be replaced, never a live registration.
        with setup._writer(self._path) as parent:
            if setup._read(parent, self._path.name) != snapshot:
                raise PermissionError
            config = setup.checked(json.loads(snapshot, object_pairs_hook=setup._unique))
            peers = {d["fingerprint"]: d for d in config["devices"]}
            previous = _read(parent, self._name)
            if (config["server"] != self._server or claim.sponsor not in peers.values()
                    or _active(previous, self._server, peers)):
                raise PermissionError
            pin, credentials = enrollment.issue_viewer(parent, self._server, install)
            viewer = dict(id="linux", install=install, fingerprint=pin)
            record = _checked(dict(version=1, server=self._server, sponsor=claim.sponsor, viewer=viewer))
            if not _active(record, self._server, peers):
                raise PermissionError
            pending = ".viewer-" + secrets.token_hex(16)
            enrollment.write_new(parent, pending, (json.dumps(record, indent=2) + "\n").encode())
            try:
                if setup._read(parent, self._path.name) != snapshot or _read(parent, self._name) != previous:
                    raise PermissionError
                claim.publish(parent, pending, self._name)
            except BaseException:
                os.unlink(pending, dir_fd=parent)
                raise
            os.fsync(parent)
        return dict(ok=True, port=config["port"], changed=True, credentials=credentials)
