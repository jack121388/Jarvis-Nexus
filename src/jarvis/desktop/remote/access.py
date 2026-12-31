"""Local, revocable desktop sharing consent for an enrolled management group."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading

from ..services.connection import settings_directory
from ..services.transport import normalize_base


class _Consent:
    def __init__(self, path, writer, scope):
        self.path, self.writer = path, writer
        # A denial belongs to one enrollment, not everyone using this server.
        name = sha256((path.name + "/" + scope).encode("ascii")).hexdigest()
        self.marker = path.with_name(name + ".disabled")
        self.recorded = False
        self.publishing = False
        # A session holds this particular event. Never clear it on reapproval.
        self.revoked = threading.Event()


_stores = {}
_lock = threading.Lock()


def scope_of(data) -> str:
    scope = data.get("desktopScope") if isinstance(data, dict) else None
    return scope if isinstance(scope, str) and re.fullmatch("[a-f0-9]{64}", scope) else ""


def _file(base):
    # The current server remains active until restart. Preparing a different
    # one (or cancelling that change) must not overwrite the current grant.
    name = sha256(normalize_base(base).encode("utf-8")).hexdigest()
    return settings_directory() / "desktop-sharing" / (name + ".json")


def consent(base, scope):
    """Share a revocation across windows and workers in the same settings store."""
    if not scope_of({"desktopScope": scope}):
        raise ValueError
    path = Path(os.path.abspath(_file(base)))
    with _lock:
        # The enrollment may change, but the server has a single grant file.
        if path not in _stores:
            _stores[path] = threading.Lock(), {}
        writer, scopes = _stores[path]
        if scope not in scopes:
            scopes[scope] = _Consent(path, writer, scope)
        return scopes[scope]


def _sync(folder):
    if os.name != "nt":
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _stamp(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise PermissionError
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _denied(state, revoked):
    if revoked.is_set():
        return True
    try:
        if _stamp(state.marker) is None:
            return revoked.is_set()
        state.recorded = True
    except OSError:
        # An inaccessible or invalid marker is never evidence of consent.
        state.recorded = False
    revoked.set()
    return True


def _deny(state):
    """Keep the in-process stop even if no durable change is possible."""
    state.revoked.set()
    state.recorded = False
    try:
        if _stamp(state.marker) is None:
            with state.marker.open("xb") as marker:
                marker.write(b"off\n")
                marker.flush()
                os.fsync(marker.fileno())
        _sync(state.path.parent)
        state.recorded = _stamp(state.marker) is not None
    except OSError:
        pass


def _unique(pairs):
    item = dict(pairs)
    if len(item) != len(pairs):
        raise ValueError
    return item


def _read(path):
    original = _stamp(path)
    if original is None:
        raise FileNotFoundError
    with path.open("rb") as saved:
        raw = saved.read(2049)
    if _stamp(path) != original:
        raise PermissionError
    if len(raw) > 2048:
        raise ValueError
    return json.loads(raw, object_pairs_hook=_unique)


def _grant(base, scope):
    # Previous versions check allow is True and ignore unknown fields. A new
    # approval must remain inert there even if this file is locked at withdrawal.
    return {"schema": 2, "server": normalize_base(base), "scope": scope, "enabled": True}


def _matches(item, grant):
    return item == grant and type(item["schema"]) is int and item["enabled"] is True


def _migrate(state, revoked, item, grant):
    # Only the exact, previously approved legacy setting can be upgraded.
    with state.writer:
        if _denied(state, revoked):
            return False
        original = _stamp(state.path)
        if original is None:
            return False
        current = _read(state.path)
        if current != item or current.get("allow") is not True:
            return _matches(current, grant)
        try:
            _allow(state, grant, original=original)
        except OSError:
            if _stamp(state.path) == original:
                _deny(state)
            return False
        return True


def enabled(base, scope, *, expected=None) -> bool:
    # Enrollment and the transport token are still checked independently.
    try:
        state = consent(base, scope)
        revoked = state.revoked
        if state.publishing or (expected is not None and state is not expected) or _denied(state, revoked):
            return False
        item = _read(state.path)
        grant = _grant(base, scope)
        if (isinstance(item, dict) and item.get("allow") is True
                and item == {"server": grant["server"], "scope": scope, "allow": True}):
            allowed = _migrate(state, revoked, item, grant)
        else:
            allowed = _matches(item, grant)
        return allowed and not state.publishing and not _denied(state, revoked)
    except (OSError, ValueError, RecursionError):
        return False


def _remove(path, scope):
    # A late retry must leave a newer enrollment's preference intact.
    original = _stamp(path)
    try:
        item = _read(path)
    except (FileNotFoundError, ValueError, RecursionError):
        item = None
    stored = item.get("scope") if isinstance(item, dict) else None
    if scope_of({"desktopScope": stored}) and stored != scope:
        return
    if _stamp(path) != original:
        raise PermissionError
    # Revocation does not need a new file, even when the disk is full.
    _unlink(path)


def _unlink(path):
    path.unlink(missing_ok=True)
    if _stamp(path) is not None:
        raise PermissionError
    try:
        _sync(path.parent)
    except FileNotFoundError:
        pass


@contextmanager
def _staged(path, value):
    pending = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with pending:
            json.dump(value, pending)
            pending.flush()
            os.fsync(pending.fileno())
        yield pending.name
    except BaseException:
        Path(pending.name).unlink(missing_ok=True)
        raise


def _retire_legacy(state, base, scope):
    # Some filesystems refuse removal but allow atomic replacement. A legacy
    # client ignores our marker, so retire only the matching old grant if possible.
    path = state.path
    try:
        original = _stamp(path)
        item = _read(path)
        if (not isinstance(item, dict) or item.get("allow") is not True or item.get("scope") != scope
                or item.get("server") != normalize_base(base)):
            return
        with _staged(path, dict(_grant(base, scope), enabled=False)) as pending:
            if not original or _stamp(path) != original:
                raise PermissionError
            os.replace(pending, path)
            _sync(path.parent)
    except (OSError, ValueError, RecursionError):
        pass


def _allow(state, value, *, original=None):
    path = state.path
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _staged(path, value) as pending:
        if (_denied(state, state.revoked)
                or (original is not None and _stamp(path) != original)):
            raise PermissionError
        # Do not authorize a newly visible file before verifying the write.
        state.publishing = True
        try:
            os.replace(pending, path)
            _sync(path.parent)
            if not _matches(_read(path), value) or _denied(state, state.revoked):
                raise PermissionError
        except (OSError, ValueError, RecursionError):
            # A missing staging file means replacement may have taken effect.
            try:
                os.lstat(pending)
            except OSError:
                _deny(state)
            raise PermissionError from None
        finally:
            state.publishing = False


def save(base, scope, allow, *, expected=None):
    if type(allow) is not bool:
        raise ValueError
    state = consent(base, scope)
    if expected is not None and state is not expected:
        raise PermissionError
    revoked = state.revoked
    if not allow:
        # Do not wait for another writer or storage before denying readers.
        revoked.set()
    with state.writer:
        if not allow:
            state.revoked.set()
            try:
                _remove(state.path, scope)
                # The persistent veto cannot disappear before the old permission.
                if _stamp(state.marker) is not None:
                    _unlink(state.marker)
            except OSError:
                _deny(state)
                _retire_legacy(state, base, scope)
                raise
            # Only a confirmed removal lets a later explicit opt-in succeed.
            state.recorded = False
            state.revoked = threading.Event()
            return
        if _denied(state, revoked):
            raise PermissionError
        _allow(state, _grant(base, scope))
        if revoked.is_set():
            raise PermissionError
