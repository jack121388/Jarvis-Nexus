"""Device-only storage for deliberately saved, validated lessons."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

from ..remote.access import scope_of
from ..services.connection import settings_directory


_LIMIT = 512 * 1024
MAX_ITEMS = 64


def identity(window):
    """Do not mix a newly connected device with an editor for the old grant."""
    s = window.s
    if (not s.online or s.authorization_lost or not s.api.token or getattr(s, "_closed", False)
            or getattr(s.api, "_closed", False) or getattr(window, "_closed", False)
            or getattr(window, "_locked", False)):
        return None
    values = s.api.base, s.data.get("device"), scope_of(s.data), s.data.get("initialProject")
    if (all(isinstance(x, str) and x for x in values) and values[1] in ("windows", "mac")
            and (not hasattr(s, "_identity") or s._identity(s.data) == getattr(s, "_binding", None))):
        return values


def _private(path, directory=False):
    info = path.lstat()
    if (not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not directory and info.st_nlink != 1
            or hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
        raise ValueError
    return info


def _unique(pairs):
    item = dict(pairs)
    if len(item) != len(pairs):
        raise ValueError
    return item


class Library:
    """Separate each adapter and enrollment. Never store a token or server address."""

    def __init__(self, kind, identity, check):
        if (kind not in ("apps", "files") or not isinstance(identity, tuple) or len(identity) != 4
                or not all(isinstance(x, str) and x for x in identity)
                or not re.fullmatch("[0-9a-f]{64}", identity[2])):
            raise ValueError
        self.check = check
        self.scope = sha256(json.dumps([kind, *identity], ensure_ascii=False).encode()).hexdigest()

    def _path(self, create=False):
        folder = settings_directory() / "lessons"
        if sys.platform == "darwin" and folder.parts[:2] in (("/", "var"), ("/", "tmp")):
            folder = Path("/private") / folder.relative_to("/")
        if not folder.is_absolute() or folder.resolve() != folder:
            raise ValueError
        if create:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        if folder.exists():
            _private(folder, directory=True)
        return folder / (self.scope + ".json")

    def _checked(self, items):
        if type(items) is not list or len(items) > MAX_ITEMS or any(type(x) is not dict for x in items):
            raise ValueError
        try:
            result = [self.check(item) for item in items]
        except (LookupError, TypeError, ArithmeticError, AttributeError, RuntimeError):
            raise ValueError from None
        if any(type(row) is not dict or row != item for row, item in zip(result, items)):
            raise ValueError
        return result

    def read(self):
        try:
            path = self._path()
            try:
                info = _private(path)
            except FileNotFoundError:
                return []
            with path.open("rb") as stream:
                if not os.path.samestat(info, os.fstat(stream.fileno())):
                    raise ValueError
                raw = stream.read(_LIMIT + 1)
            if len(raw) > _LIMIT:
                raise ValueError
            body = json.loads(raw.decode(), object_pairs_hook=_unique)
            if (type(body) is not list or len(body) != 3 or body[:2] != ["lessons/1", self.scope]):
                raise ValueError
            return self._checked(body[2])
        except RuntimeError:
            raise ValueError from None

    def write(self, previous, current):
        """Check stale editors under a stable lock before replacing this library."""
        try:
            payload = json.dumps(["lessons/1", self.scope, self._checked(current)],
                                 ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
            if len(payload) > _LIMIT:
                raise ValueError
            path = self._path(create=True)
            lock = path.with_suffix(".lock")
            flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            try:
                _private(lock)
            except FileNotFoundError:
                flags |= os.O_CREAT | os.O_EXCL
            with os.fdopen(os.open(lock, flags, 0o600), "r+b") as guard:
                if not os.path.samestat(_private(lock), os.fstat(guard.fileno())):
                    raise ValueError
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if previous != self.read():
                    raise ValueError
                pending = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
                try:
                    with pending:
                        pending.write(payload)
                        pending.flush()
                        os.fsync(pending.fileno())
                    os.replace(pending.name, path)
                finally:
                    Path(pending.name).unlink(missing_ok=True)
        except (RuntimeError, TypeError):
            raise ValueError from None
