"""Local, revocable desktop sharing consent for an enrolled management group."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile

from ..services.connection import settings_directory
from ..services.transport import normalize_base


def scope_of(data) -> str:
    scope = data.get("desktopScope") if isinstance(data, dict) else None
    return scope if isinstance(scope, str) and re.fullmatch("[a-f0-9]{64}", scope) else ""


def _file(base):
    # The current server remains active until restart. Preparing a different
    # one (or cancelling that change) must not overwrite the current grant.
    name = sha256(normalize_base(base).encode("utf-8")).hexdigest()
    return settings_directory() / "desktop-sharing" / (name + ".json")


def enabled(base, scope) -> bool:
    # Enrollment and the transport token are still checked independently.
    if not scope:
        return False
    try:
        with _file(base).open("rb") as saved:
            raw = saved.read(2049)
        if len(raw) > 2048:
            return False
        item = json.loads(raw)
        return (isinstance(item, dict) and item.get("server") == normalize_base(base)
                and item.get("scope") == scope and item.get("allow") is True)
    except (OSError, ValueError, RecursionError):
        return False


def save(base, scope, allow):
    if not scope_of({"desktopScope": scope}) or type(allow) is not bool:
        raise ValueError
    value = {"server": normalize_base(base), "scope": scope, "allow": allow}
    path = _file(base)
    if not allow:
        # Revocation does not need a new file, even when the disk is full.
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    pending = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with pending:
            json.dump(value, pending)
            pending.flush()
            os.fsync(pending.fileno())
        os.replace(pending.name, path)
    finally:
        Path(pending.name).unlink(missing_ok=True)
