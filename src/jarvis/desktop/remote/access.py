"""Local, revocable desktop sharing consent for an enrolled management group."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile
import threading

from ..services.connection import settings_directory
from ..services.transport import normalize_base


class _Consent:
    def __init__(self, path, writer):
        self.path, self.writer = path, writer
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
            scopes[scope] = _Consent(path, writer)
        return scopes[scope]


def _read(path):
    with path.open("rb") as saved:
        raw = saved.read(2049)
    if len(raw) > 2048:
        raise ValueError
    return json.loads(raw)


def enabled(base, scope, *, expected=None) -> bool:
    # Enrollment and the transport token are still checked independently.
    try:
        state = consent(base, scope)
        revoked = state.revoked
        if state.publishing or revoked.is_set() or (expected is not None and state is not expected):
            return False
        item = _read(state.path)
        return (isinstance(item, dict) and item.get("server") == normalize_base(base)
                and item.get("scope") == scope and item.get("allow") is True
                and not state.publishing and not revoked.is_set())
    except (OSError, ValueError, RecursionError):
        return False


def _remove(path, scope):
    # A late retry must leave a newer enrollment's preference intact.
    try:
        item = _read(path)
    except (FileNotFoundError, ValueError, RecursionError):
        item = None
    stored = item.get("scope") if isinstance(item, dict) else None
    if scope_of({"desktopScope": stored}) and stored != scope:
        return
    # Revocation does not need a new file, even when the disk is full.
    path.unlink(missing_ok=True)
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise PermissionError


def _allow(state, value):
    path = state.path
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    pending = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with pending:
            json.dump(value, pending)
            pending.flush()
            os.fsync(pending.fileno())
        if state.revoked.is_set():
            raise PermissionError
        # Do not authorize a newly visible file before verifying the write.
        state.publishing = True
        try:
            os.replace(pending.name, path)
            if _read(path) != value:
                raise PermissionError
        except (OSError, ValueError, RecursionError):
            # A missing staging file means replacement may have taken effect.
            try:
                os.lstat(pending.name)
            except OSError:
                state.revoked.set()
            raise PermissionError from None
        finally:
            state.publishing = False
    except BaseException:
        Path(pending.name).unlink(missing_ok=True)
        raise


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
            _remove(state.path, scope)
            # Only a confirmed removal lets a later explicit opt-in succeed.
            state.revoked = threading.Event()
            return
        if revoked.is_set():
            raise PermissionError
        value = {"server": normalize_base(base), "scope": scope, "allow": True}
        _allow(state, value)
        if revoked.is_set():
            raise PermissionError
