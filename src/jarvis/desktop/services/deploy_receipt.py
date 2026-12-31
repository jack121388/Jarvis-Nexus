"""Durable desktop half of the SSH enrollment handoff.

The active file stays untouched until the server confirms publication. If the
last SSH reply is lost, only an authenticated, read-only connection check may
promote the candidate. Ordinary requests never try a second identity.
"""
from __future__ import annotations

import hashlib
import os
import ssl

from . import credentials as storage


def _location(base):
    current = storage._file(storage._directory(None), base)
    try:
        original = storage._read(current, 2 * storage._LIMIT)
    except FileNotFoundError:
        original = b""
    # A pairing or another deployment changes the expected predecessor. Its
    # newer record must never be replaced by a delayed completion.
    predecessor = hashlib.sha256(base.encode("ascii") + b"\0" + original).hexdigest()
    pending = current.with_name(".enroll-" + predecessor)
    return current, pending


class _Pending:
    def __init__(self, base, path, raw):
        self.base = base
        self.path = path
        self.digest = hashlib.sha256(raw).digest()

    def _check(self):
        current, pending = _location(self.base)
        storage._check(self.path == pending)
        raw = storage._read(pending, 2 * storage._LIMIT)
        storage._check(hashlib.sha256(raw).digest() == self.digest)
        local = storage._read(pending.parent / "installation", 32).decode("ascii")
        storage._check(storage._ID.fullmatch(local))
        return current, storage._record(raw, self.base, local)

    def connect(self, timeout):
        with storage._LOCK:
            _, bundle = self._check()
            ctx = storage._client(bundle, self.path.parent)
        return storage._connect_pinned(self.base, bundle["server"], ctx, timeout)

    def publish(self):
        with storage._LOCK, storage._record_writer(storage._directory(None)):
            self._publish_locked()

    def _publish_locked(self):
        current, _ = self._check()
        os.replace(self.path, current)
        storage._cached = None
        if os.name != "nt":
            folder = os.open(current.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)

    def discard(self):
        with storage._LOCK, storage._record_writer(storage._directory(None)):
            self._check()
            self.path.unlink()


def pending(base):
    with storage._LOCK:
        base = storage._secure(base)
        _, path = _location(base)
        try:
            raw = storage._read(path, 2 * storage._LIMIT)
        except FileNotFoundError:
            return None
        return _Pending(base, path, raw)


def stage(base, credentials, previous):
    """Persist and re-read protected bytes before allowing the SSH commit."""
    base = storage._secure(base)
    with storage._LOCK, storage._record_writer(storage._directory(None)):
        current, path = _location(base)
        raw, _ = storage._protected_record(current.parent, base, credentials)
        earlier = pending(base)
        if earlier is not None:
            # A previous confirmation may have been lost. The fresh verified
            # SSH session attests which one is currently enrolled on this host.
            _, saved = earlier._check()
            storage._check(saved["server"] == credentials["server"])
            fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(saved["cert"])).hexdigest()
            if previous and previous == fingerprint:
                storage._client(saved, path.parent)
                earlier._publish_locked()
                _, path = _location(base)
            else:
                earlier.path.unlink()
        storage._save(path, raw, create=True)
        staged = _Pending(base, path, raw)
        _, saved = staged._check()
        storage._check(saved == credentials)
        return staged
