"""Sponsored, view-only desktop hosts. No record here is a workspace identity."""
from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import time

from ..link import hosts
from . import enrollment, setup, viewer_registry
from .values import require, validate_request_id


_TTL = 300
_LIMIT = 256 << 10
_ERRORS = (KeyError, TypeError, ValueError, OSError, RuntimeError, RecursionError)
_FIELDS = {"deviceId", "platform", "displayName", "install", "fingerprint", "sponsor", "actions"}
_SUFFIX = ".desktop-hosts"


class InventoryChanged(Exception):
    """The primary inventory changed between two reads of this snapshot."""


def _raw(parent, name):
    return setup._read(parent, name + _SUFFIX, limit=_LIMIT, private=True)


def _ref(server, row):
    fields = ["Jarvis Desktop Host 1", server, row]
    encoded = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
    return hosts.DeviceRef(row["deviceId"], hashlib.sha256(encoded).hexdigest())


def _decode(raw, server):
    if raw is None:
        return {}
    doc = json.loads(raw.decode("utf-8"), object_pairs_hook=setup._unique)
    if (not isinstance(doc, dict) or set(doc) != {"version", "server", "devices"}
            or type(doc["version"]) is not int or doc["version"] != 1
            or not server or doc["server"] != server or not isinstance(doc["devices"], list)
            or len(doc["devices"]) > hosts.MAX_HOSTS):
        raise ValueError
    rows, installs, codes = {}, set(), set()
    for row in doc["devices"]:
        if (not isinstance(row, dict) or set(row) != _FIELDS or not hosts.is_host(row["deviceId"])
                or not hosts.valid_name(row["displayName"]) or row["platform"] not in hosts.PLATFORMS
                or row["actions"] != ["desktop.view"] or not setup._matches(setup._INSTALL, row["install"])
                or not setup._matches(setup._PIN, row["fingerprint"])):
            raise ValueError
        sponsor, pin = row["sponsor"], row["fingerprint"]
        code = _ref(server, row).code
        if (not setup._device(sponsor) or set(sponsor) != {"id", "install", "fingerprint"}
                or not setup._matches(setup._PIN, sponsor["fingerprint"])
                or len({server, pin, sponsor["fingerprint"]}) != 3 or sponsor["install"] == row["install"]
                or code in codes or pin in rows or row["install"] in installs):
            raise ValueError
        rows[pin] = row
        codes.add(code)
        installs.add(row["install"])
    return rows


def _active(rows, devices):
    return {pin: row for pin, row in rows.items() if row["sponsor"] in devices}


def _read(parent, name, config):
    raw = _raw(parent, name)
    return raw, _active(_decode(raw, config.get("server")), config.get("devices", []))


def _conflict(rows, install, pin):
    return pin in rows or any(row["install"] == install for row in rows.values())


def reserved(parent, path, config, install, pin=None):
    """Check both kinds of existing issuer under the common directory lock."""
    _, rows = _read(parent, path.name, config)
    return _conflict(rows, install, pin)


def _write(parent, name, snapshot, original, server, rows, claim=None):
    body = dict(version=1, server=server, devices=list(rows.values()))
    data = (json.dumps(body, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    if len(data) > _LIMIT or _decode(data, server) != rows:
        raise ValueError
    pending = ".hosts-" + secrets.token_hex(16)
    enrollment.write_new(parent, pending, data)
    try:
        if setup._read(parent, name) != snapshot or _raw(parent, name) != original:
            raise PermissionError
        path = name + _SUFFIX
        if claim is None:
            os.replace(pending, path, src_dir_fd=parent, dst_dir_fd=parent)
        else:
            claim.publish(parent, pending, path)
    except BaseException:
        os.unlink(pending, dir_fd=parent)
        raise
    os.fsync(parent)


def retire(parent, name, snapshot, config):
    """Prune grants after primary replacement, including local SSH recovery.

    A malformed sidecar must never prevent primary revocation. Even if this
    cleanup fails, every read requires the original sponsor's complete record.
    """
    try:
        raw = _raw(parent, name)
        rows = _decode(raw, config["server"])
        live = _active(rows, config["devices"])
        if len(live) != len(rows):
            _write(parent, name, snapshot, raw, config["server"], live)
    except _ERRORS:
        pass


class _Invite(setup.PendingGrant):
    def __init__(self, owner, request, secret):
        super().__init__(owner, secrets.token_hex(16), time.monotonic() + _TTL)
        self.platform, self.name = request["platform"], request["displayName"]
        self.digest = hashlib.sha256(secret.encode()).digest()

    def public(self):
        return dict(id=self.tag, platform=self.platform, displayName=self.name,
                    ttl=max(1, math.ceil(self.deadline - time.monotonic())))


class _Stats:
    """A volatile, single-writer session, never a persistent device permission."""

    def __init__(self, now):
        self.id = secrets.token_hex(16)
        self.seq, self.sample, self.at, self.wall = 0, None, now, time.time()

    def remaining(self, now):
        elapsed = max(now - self.at, abs(time.time() - self.wall))
        return hosts.STATS_TTL_MS - math.ceil(1000 * elapsed)


class Registry:
    """Gate serializes memory. Only issue/revoke run outside it under the writer lock."""

    def __init__(self, path, server, disconnect):
        self.path, self.server, self.disconnect = path, server, disconnect
        self.rows, self.refs, self.tokens, self.seen = {}, {}, {}, {}
        self.invites = {}
        self._stats = {}
        self._cache = None

    def _replace(self, rows):
        if self.rows == rows:
            return
        for pin, row in self.rows.items():
            if rows.get(pin) != row:
                self.disconnect(pin)
                self.seen.pop(pin, None)
                self._stats.pop(pin, None)
                del self.tokens[pin]
                del self.refs[pin]
        for pin, row in rows.items():
            if pin not in self.tokens:
                self.tokens[pin] = secrets.token_urlsafe(32)
                self.refs[pin] = _ref(self.server, row)
        self.rows = rows

    def inventory_changed(self, peers):
        self._cache = None
        self._replace(_active(self.rows, peers.values()))
        for pin, invite in tuple(self.invites.items()):
            if peers.get(pin) != invite.sponsor:
                invite.cancel(invite.sponsor, invite.tag)
                del self.invites[pin]

    def refresh(self, snapshot, config):
        try:
            with enrollment.directory(self.path.parent) as parent:
                raw = _raw(parent, self.path.name)
                viewer = viewer_registry.active_device(parent, self.path, config) if raw else None
                if setup._read(parent, self.path.name) != snapshot:
                    raise InventoryChanged
            # Recheck ACLs and raw contents every time. An unchanged snapshot
            # can reuse the bindings even when many listeners poll together.
            if self._cache != (raw, viewer):
                rows = _active(_decode(raw, self.server), config["devices"])
                for other in config["devices"] + ([viewer] if viewer else []):
                    if _conflict(rows, other["install"], other["fingerprint"]):
                        raise ValueError
                self._replace(rows)
                self._cache = raw, viewer
            return True
        except _ERRORS:
            self.inventory_changed({})
            return False

    def identify(self, pin, *, seen):
        if pin in self.rows:
            if seen:
                self.seen[pin] = time.monotonic()
            return self.rows[pin]["deviceId"]

    def view(self, pin):
        row = self.rows[pin]
        return dict(v=1, token=self.tokens[pin], sponsor=row["sponsor"]["id"],
                    platform=row["platform"], displayName=row["displayName"], **self.refs[pin].fields())

    def _pending(self, owner):
        invite = self.invites.get(owner["fingerprint"])
        if invite and invite.sponsor == owner and invite.pending():
            return invite

    def expire_stats(self):
        now = time.monotonic()
        for pin, session in tuple(self._stats.items()):
            if session.remaining(now) <= 0:
                del self._stats[pin]

    def publish_stats(self, pin, request):
        # A late sample or stop from one window cannot affect a new grant.
        ref = hosts.DeviceRef.read(request)
        if self.refs[pin] != ref:
            return None
        action = request.get("action")
        now = time.monotonic()
        session = self._stats.get(pin)
        if session and session.remaining(now) <= 0:
            del self._stats[pin]
            session = None
        if action == "start":
            require(len(request) == 4 and request.get("confirm") is True)
            if session:
                return None
            self._stats[pin] = session = _Stats(now)
            return {"id": session.id}
        require(action in ("sample", "stop"))
        validate_request_id(request.get("id"))
        if not session or not secrets.compare_digest(session.id, request["id"]):
            return None
        if action == "stop":
            require(len(request) == 4)
            del self._stats[pin]
        else:
            seq = request.get("seq")
            require(len(request) == 6 and type(seq) is int and 1 <= seq < 1 << 31)
            sample = hosts.HostStats.read(request.get("sample"))
            if seq != session.seq + 1:
                return None
            session.seq, session.sample, session.at, session.wall = seq, sample, now, time.time()
        return {"ok": True}

    def directory(self, owner, statuses, *, stats=False):
        devices, samples = [], []
        now = time.monotonic()
        cutoff = now - 15
        for pin, row in self.rows.items():
            if row["sponsor"] != owner:
                continue
            state = "idle" if self.seen.get(pin, float("-inf")) > cutoff else "offline"
            status = statuses.get(row["deviceId"])
            if status and status[0] == pin and status[1] in ("listening", "pending", "connected"):
                state = status[1]
            devices.append(dict(state=state, platform=row["platform"], displayName=row["displayName"],
                                **self.refs[pin].fields()))
            if stats and (session := self._stats.get(pin)) and session.sample:
                remaining = session.remaining(now)
                if remaining > 0:
                    samples.append(dict(sample=session.sample.fields(), remaining=remaining,
                                        **self.refs[pin].fields()))
        invite = self._pending(owner)
        result = dict(directoryVersion=1, devices=devices, invitation=invite.public() if invite else None)
        if stats:
            result.update(statsVersion=1, stats=samples)
        return result

    def target(self, owner, ref):
        for pin, row in self.rows.items():
            if row["sponsor"] == owner and self.refs[pin] == ref:
                return pin

    def invite(self, owner, req):
        require(isinstance(req, dict))
        previous = self._pending(owner)
        pin = owner["fingerprint"]
        if req.get("action") == "cancel" and set(req) == {"action", "id"}:
            validate_request_id(req["id"])
            if previous and previous.cancel(owner, req["id"]):
                del self.invites[pin]
                return dict(cancelled=True)
            return None
        require(set(req) == {"action", "platform", "displayName", "confirm"} and req["action"] == "create"
                and req["confirm"] is True and req["platform"] in hosts.PLATFORMS
                and hosts.valid_name(req["displayName"]))
        if previous or len(self.rows) >= hosts.MAX_HOSTS:
            return None
        secret = secrets.token_urlsafe(32)
        self.invites[pin] = invite = _Invite(owner, req, secret)
        return dict(role="host", server=self.server, secret=secret, **invite.public())

    def consume(self, platform, digest):
        for invite in self.invites.values():
            if (invite.digest and secrets.compare_digest(digest, invite.digest)
                    and platform == invite.platform and self._pending(invite.sponsor) is invite):
                invite.digest = None
                return invite
        raise PermissionError

    def done(self, claim):
        pin = claim.sponsor["fingerprint"]
        if self.invites.get(pin) is claim:
            del self.invites[pin]

    def issue(self, snapshot, config, claim, install):
        with setup._writer(self.path) as parent:
            if (setup._read(parent, self.path.name) != snapshot or claim.sponsor not in config["devices"]
                    or config["server"] != self.server):
                raise PermissionError
            raw, rows = _read(parent, self.path.name, config)
            viewer = viewer_registry.active_device(parent, self.path, config, strict=True)
            others = config["devices"] + ([viewer] if viewer else [])
            if (len(rows) >= hosts.MAX_HOSTS or _conflict(rows, install, None)
                    or any(d["install"] == install for d in others)):
                raise PermissionError
            pin, bundle = enrollment.issue_host(parent, self.server, install)
            if pin in rows or any(d["fingerprint"] == pin for d in others):
                raise PermissionError
            codes = {_ref(self.server, row).code for row in rows.values()}
            for _ in range(8):
                row = dict(deviceId="host-" + secrets.token_hex(16), platform=claim.platform,
                           displayName=claim.name, install=install, fingerprint=pin,
                           sponsor=claim.sponsor, actions=["desktop.view"])
                if _ref(self.server, row).code not in codes:
                    break
            else:
                raise RuntimeError
            rows[pin] = row
            _write(parent, self.path.name, snapshot, raw, self.server, rows, claim)
        return dict(ok=True, port=config["port"], changed=True, credentials=bundle)

    def revoke(self, snapshot, config, row):
        with setup._writer(self.path) as parent:
            if setup._read(parent, self.path.name) != snapshot:
                return False
            raw, rows = _read(parent, self.path.name, config)
            if rows.pop(row["fingerprint"], None) != row:
                return False
            _write(parent, self.path.name, snapshot, raw, self.server, rows)
        return True

    def removed(self, row):
        pin = row["fingerprint"]
        if self.rows.get(pin) == row:
            self._cache = None
            self._replace({key: item for key, item in self.rows.items() if key != pin})
