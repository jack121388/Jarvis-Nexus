"""Validated user paths and operations rooted in pinned directory handles."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack, suppress
import errno
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
import threading

from . import files_native as native, protocol
from .protocol import ResourceError


# Serialize publication, rename and trash across local host instances. Never
# hold this lock during large copies or hashing.
MUTATION = threading.RLock()
CHUNK = 1 << 20
_PRIVATE = re.compile(
    r"(?:\.env(?:[.-].*)?|\.?(?:netrc|npmrc|pypirc|git-credentials|htpasswd)|"
    r"(?:id|ssh_host)_(?:rsa|dsa|ecdsa|ed25519)(?:_key)?(?:\..*)?|"
    r"(?:credentials?|secrets?|auth|tokens?|api[-_]?key|private[-_]?key|service[-_]?account)"
    r"(?:[.-](?!py$|go$|rs$|js$|ts$|tsx$|java$).*)?|"
    r".*\.(?:pem|key|p12|pfx|jks|keystore|kdbx|der|ppk|gpg)|"
    r"\.jarvis-xfer-[0-9a-f]{32}\.(?:part|bak))", re.I)
_SECRET_DIRS = frozenset((".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker",
                          ".codex", ".secrets", ".password-store", ".trash", ".trashes",
                          "$recycle.bin", "system volume information"))
_DEVICES = re.compile(r"(?:CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])", re.I)
_TRANSACTION_FILE = re.compile(
    r"\.jarvis-(?:snapshot-[0-9a-f]{32}\.(?:tmp|bak)|xfer-[0-9a-f]{32}\.(?:part|bak))")


def require(condition, code="invalid"):
    if not condition:
        raise ResourceError(code)


def authorize():
    require(protocol.authorized(), "denied")


def number(value, low=0, high=(1 << 63) - 1):
    require(type(value) is int and low <= value <= high)
    return value


def token(value):
    require(isinstance(value, str) and 0 < len(value) <= 128)
    return value


def component(name):
    require(isinstance(name, str) and name not in ("", ".", "..")
            and "\x00" not in name and "/" not in name)
    if os.name == "nt":
        require(not re.search(r'[\x00-\x1f\\:*?"<>|]', name)
                and not name.endswith((" ", "."))
                and not _DEVICES.fullmatch(name.split(".", 1)[0].rstrip(" "))
                and len(name.encode("utf-16-le")) <= 510)
    else:
        require(len(name.encode()) <= 255)
    return name


def absolute(value):
    require(isinstance(value, str) and 0 < len(value) <= 32760 and "\x00" not in value)
    value.encode()  # No unpaired surrogates on the wire.
    if os.name == "nt":
        value = value.replace("/", "\\")
        require(re.match(r"^[a-zA-Z]:\\", value))
    else:
        require(value.startswith("/") and not value.startswith("//"))
    path = Path(value)
    require(path.is_absolute() and len(path.parts) <= 512)
    for part in path.parts[1:]:
        component(part)
    return path


def _key(path):
    if os.name == "nt" or sys.platform == "darwin":
        return tuple(part.casefold() for part in path.parts)
    return path.parts


def contains(base, path):
    prefix = _key(base)
    return _key(path)[:len(prefix)] == prefix


def is_private_name(name):
    return name.casefold() in _SECRET_DIRS or _PRIVATE.fullmatch(name) is not None


class Access:
    def __init__(self, root):
        self.home = Path.home()
        home = self.home
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local")
        config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
        self.protected = {
            root.absolute(), config / "jarvis", config / "Jarvis",
            home / ".config/jarvis", home / ".local/share/jarvis",
            local / "Jarvis", home / "Library/Application Support/Jarvis", home / "Library/Keychains",
            home / ".config/gcloud", home / ".local/share/keyrings",
            home / "AppData/Roaming/Microsoft/Credentials", local / "Microsoft/Credentials",
        }
        if sys.platform == "linux":
            data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
            self.protected.update((Path("/proc"), Path("/dev"), Path("/sys"), data / "Trash"))
        self.prefixes = tuple(map(_key, self.protected))

    def protect(self, path):
        if path not in self.protected:
            self.protected.add(path)
            self.prefixes = tuple(map(_key, self.protected))

    def check(self, path):
        parts = _key(path)
        require(not any(parts[:len(p)] == p for p in self.prefixes)
                and not any(map(is_private_name, path.parts[1:])), "denied")
        return path

    def path(self, value):
        return self.check(absolute(value))

    def child(self, parent, name):
        return self.check(parent / component(name))

    def movable(self, path):
        require(path.name and not contains(path, self.home)
                and not any(contains(path, root) for root in self.protected), "denied")
        if os.name == "nt":
            system = os.environ.get("SystemRoot")
            require(not system or not contains(path, Path(system)), "denied")
        else:
            require(not os.path.ismount(path), "denied")


def kind(info):
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        return "link"
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    if stat.S_ISREG(info.st_mode):
        return "file"
    return "other"


def regular(info):
    require(kind(info) == "file" and info.st_nlink == 1, "denied")


def _fingerprint(values):
    return hashlib.sha256(repr(values).encode("utf-8")).hexdigest()


def identity(info):
    return _fingerprint((info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns",
                         getattr(info, "st_birthtime", None))))


def version(info):
    return _fingerprint((identity(info), info.st_mode, info.st_nlink, info.st_size,
                         info.st_mtime_ns, info.st_ctime_ns, getattr(info, "st_file_attributes", 0),
                         getattr(info, "change_stamp", None)))


def verify(info, expected):
    require(version(info) == token(expected), "changed")
    return info


def _check_publication(fd, before, folder, target, *, publish):
    # NTFS may tunnel the previous occupant's creation time to a new name.
    # Receipts and rollback journals already contain the original identity.
    # Repair only the verified object while the same handle excludes writers
    # and renames. Never write attributes through a reopened destination.
    held = native.snapshot(fd)
    require(before.st_ino and os.path.samestat(before, held)
            and before.st_mode == held.st_mode and before.st_nlink == held.st_nlink
            and before.st_size == held.st_size and before.st_mtime_ns == held.st_mtime_ns
            and before.st_file_attributes == held.st_file_attributes, "uncertain")
    verify(folder.stat(target), version(held))
    # On Python < 3.12 Windows exposes creation time as st_ctime_ns.
    birth = getattr(before, "st_birthtime_ns", before.st_ctime_ns)
    if getattr(held, "st_birthtime_ns", held.st_ctime_ns) != birth:
        require(publish, "uncertain")
        native.win_restore_creation(fd, birth)
    # A normal close can advance the USN. Complete that record now, so a
    # same-size edit between close and stat cannot pass as our own rename.
    stamp = native.win_close_record(fd) if held.change_stamp is not None else None
    held = native.snapshot(fd)
    require(held.change_stamp == stamp
            and getattr(held, "st_birthtime_ns", held.st_ctime_ns) == birth, "uncertain")
    expected = version(held)
    verify(folder.stat(target), expected)
    return expected


def entry(path, info):
    category = kind(info)
    result = dict(path=str(path), name=path.name or path.anchor, kind=category,
                  size=info.st_size if category == "file" else 0, mtime=info.st_mtime,
                  version=version(info), created=getattr(info, "st_birthtime",
                  info.st_ctime if os.name == "nt" else None))
    if category == "dir":
        result["identity"] = identity(info)
    return result


class Directory:
    def __init__(self, path, fd):
        self.path, self.fd = path, fd
        self.info = native.snapshot(fd)
        self.id = identity(self.info)
        require(kind(self.info) == "dir", "denied")

    def check(self, expected=None):
        if expected is not None:
            require(self.id == token(expected), "changed")
        if os.name == "nt":
            require(kind(os.fstat(self.fd)) == "dir", "changed")
        else:
            # The fd is safe even after a rename, but a moved parent is no
            # longer the location the user selected. Re-walk without links.
            with directory(self.path) as current:
                require(self.id == current.id, "changed")

    def stat(self, name):
        if os.name == "nt":
            with native.win_fd(self.path / name, "stat") as fd:
                info = native.snapshot(fd)
                if kind(info) == "dir":
                    with suppress(PermissionError):
                        with native.win_fd(self.path / name, "pin") as pinned:
                            current = native.snapshot(pinned)
                            require(identity(info) == identity(current), "changed")
                            return current
                return info
        return native.snapshot(self.fd, name)

    def maybe(self, name):
        try:
            return self.stat(name)
        except FileNotFoundError:
            return None

    def scan(self):
        return os.scandir(native.win_path(self.path) if os.name == "nt" else self.fd)

    def mkdir(self, name):
        if os.name == "nt":
            os.mkdir(native.win_path(self.path / name), 0o700)
        else:
            os.mkdir(name, 0o700, dir_fd=self.fd)

    def sync(self):
        if os.name != "nt":
            try:
                os.fsync(self.fd)
            except OSError as exc:
                # Some removable volumes do not support flushing a directory.
                if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                    raise

    @contextmanager
    def file(self, name, mode="read"):
        if os.name == "nt":
            with native.win_fd(self.path / name, mode) as fd:
                regular(os.fstat(fd))
                yield fd
            return
        flags = {"create": os.O_CREAT | os.O_EXCL | os.O_RDWR,
                 "append": os.O_RDWR | os.O_APPEND, "read": os.O_RDONLY}[mode]
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=self.fd)
        try:
            regular(os.fstat(fd))
            yield fd
        finally:
            os.close(fd)

    def move(self, name, dest, target, expected):
        """Move exactly one verified object. Never replace an existing name."""
        self.check()
        if dest is not self:
            dest.check()
        pinned = None
        if os.name == "nt":
            # Only private stages and backups are published through the
            # same Directory. Ordinary rename requests open a separate dest.
            publish = dest is self and _TRANSACTION_FILE.fullmatch(name) is not None
            internal = publish or (dest is self and _TRANSACTION_FILE.fullmatch(target) is not None)
            if publish:
                mode = "publish"
            else:
                mode = "move_dir" if kind(self.stat(name)) == "dir" else "move"
            with native.win_fd(self.path / name, mode) as fd:
                before = verify(native.snapshot(fd), expected)
                if internal:
                    regular(before)
                native.win_move(fd, dest.path / target)
                if internal:
                    try:
                        pinned = _check_publication(fd, before, dest, target, publish=publish)
                    except (OSError, ResourceError):
                        raise ResourceError("uncertain") from None
        else:
            before = verify(self.stat(name), expected)
            native.exclusive_move(self.fd, name, dest.fd, target)
        try:
            after = dest.stat(target)
            if pinned is not None:
                verify(after, pinned)
        except (OSError, ResourceError):
            raise ResourceError("uncertain") from None
        if (identity(before) != identity(after) or before.st_mode != after.st_mode
                or before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns
                or before.st_nlink != after.st_nlink):
            # The Windows handle pins the source. A different object at
            # the destination after closing it belongs to somebody else.
            if os.name == "nt":
                raise ResourceError("uncertain")
            # On Unix the source could have changed just before renameat.
            # Only undo while the observed destination is still there.
            try:
                verify(dest.stat(target), version(after))
                native.exclusive_move(dest.fd, target, self.fd, name)
            except (OSError, ResourceError):
                raise ResourceError("uncertain") from None
            raise ResourceError("changed")
        try:
            self.sync()
            if dest is not self:
                dest.sync()
                dest.check()
            self.check()
            return verify(dest.stat(target), version(after))
        except (OSError, ResourceError):
            # The rename already happened. A failed directory flush cannot
            # be treated like a known pre-rename failure on a retry.
            raise ResourceError("uncertain") from None

    def discard(self, name, expected):
        """Only service-owned temporary files, never user-selected entries."""
        self.check()
        if os.name == "nt":
            with native.win_fd(self.path / name, "move") as fd:
                regular(verify(native.snapshot(fd), expected))
                native.win_erase(fd)
        else:
            regular(verify(self.stat(name), expected))
            os.unlink(name, dir_fd=self.fd)
        self.sync()


@contextmanager
def directory(path, *, create=False):
    """Walk a local absolute path without following any parent link."""
    require(path.is_absolute())
    if os.name == "nt":
        with ExitStack() as stack:
            for part in (*reversed(path.parents), path):
                try:
                    fd = stack.enter_context(native.win_fd(part, "pin"))
                except FileNotFoundError:
                    if not create:
                        raise
                    with suppress(FileExistsError):
                        os.mkdir(native.win_path(part), 0o700)
                    fd = stack.enter_context(native.win_fd(part, "pin"))
                require(kind(os.fstat(fd)) == "dir", "denied")
            yield Directory(path, fd)
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield Directory(path, fd)
    finally:
        os.close(fd)


def metadata(path):
    if not path.name:
        with directory(path) as folder:
            return folder.info
    with directory(path.parent) as folder:
        return folder.stat(path.name)


def digest(fd):
    sha = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        authorize()
        data = os.read(fd, CHUNK)
        if not data:
            return sha.hexdigest()
        sha.update(data)


def write_all(fd, data):
    view = memoryview(data)
    while view:
        count = os.write(fd, view)
        require(count > 0, "io")
        view = view[count:]
    os.fsync(fd)
