"""Private Linux state and the local-only proxy selector."""
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import struct


@contextmanager
def _directory(path, create=False):
    # Walk using directory handles so no component can redirect into a symlink.
    path = Path(path).absolute()
    if ".." in path.parts or not path.name:
        raise RuntimeError("directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, flags)
    try:
        for name in path.parts[1:]:
            try:
                child = os.open(name, flags, dir_fd=parent)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(name, 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
                child = os.open(name, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        info = os.fstat(parent)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise RuntimeError("directory")
        yield parent
    finally:
        os.close(parent)


def private_dir(path: Path) -> None:
    try:
        with _directory(path, create=True):
            pass
    except OSError:
        raise RuntimeError("directory") from None


def _file(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
        raise RuntimeError("file")


def _target(parent, name):
    if name in ("", ".", ".."):
        raise RuntimeError("file")
    try:
        _file(os.stat(name, dir_fd=parent, follow_symlinks=False))
    except FileNotFoundError:
        pass


def read_bytes(path: Path, limit: int = 4194304) -> bytes:
    if type(limit) is not int or limit < 0:
        raise RuntimeError("size")
    try:
        with _directory(path.parent) as parent:
            _target(parent, path.name)
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path.name, flags, dir_fd=parent), "rb") as src:
                info = os.fstat(src.fileno())
                _file(info)
                if info.st_size > limit:
                    raise RuntimeError("size")
                data = src.read(limit + 1)
                if len(data) > limit:
                    raise RuntimeError("size")
                return data
    except FileNotFoundError:
        raise FileNotFoundError("missing") from None
    except OSError:
        raise RuntimeError("file") from None


def atomic_write(path: Path, data: bytes) -> None:
    if not isinstance(data, bytes):
        raise RuntimeError("file")
    try:
        with _directory(path.parent) as parent:
            _target(parent, path.name)
            tmp = ".write-" + secrets.token_hex(16)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(tmp, flags, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as dest:
                    _file(os.fstat(fd))
                    dest.write(data)
                    dest.flush()
                    os.fsync(fd)
                    _target(parent, path.name)
                    check = os.stat(tmp, dir_fd=parent, follow_symlinks=False)
                    _file(check)
                    if not os.path.samestat(check, os.fstat(fd)):
                        raise RuntimeError("file")
                    os.replace(tmp, path.name, src_dir_fd=parent, dst_dir_fd=parent)
                    tmp = None
                    os.fsync(parent)
            finally:
                if tmp:
                    os.unlink(tmp, dir_fd=parent)
    except OSError:
        raise RuntimeError("write") from None


@contextmanager
def locked(path: Path):
    """Use a dedicated persistent lock file, separate from replaceable state."""
    import fcntl

    fd = None
    try:
        try:
            with _directory(path.parent) as parent:
                _target(parent, path.name)
                flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
                fd = os.open(path.name, flags, 0o600, dir_fd=parent)
                _file(os.fstat(fd))
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("busy") from None
        except OSError:
            raise RuntimeError("lock") from None
        yield
    finally:
        if fd is not None:
            os.close(fd)


_GROUPS = ("JarvisLive", "JarvisTest")
_MAX_RESPONSE = 65536


def _node(name):
    return type(name) is str and name != "N000" and re.fullmatch("N[0-9]{3}", name)


class Control:
    """Contact only the same user's local Unix controller. Never follow redirects."""

    def __init__(self, socket_path: Path):
        self.path = socket_path

    def _request(self, method, group, node=""):
        with _directory(self.path.parent) as parent, socket.socket(socket.AF_UNIX) as sock:
            info = os.stat(self.path.name, dir_fd=parent, follow_symlinks=False)
            # Mihomo sets 0666 even under umask 077. The private directory
            # and SO_PEERCRED restrict access and authenticate the peer.
            mode = stat.S_IMODE(info.st_mode)
            if (not stat.S_ISSOCK(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or (mode != 0o666 and mode & 0o7022)):
                raise RuntimeError("control")
            sock.settimeout(2)
            sock.connect(f"/proc/self/fd/{parent}/{self.path.name}")
            peer = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
            if struct.unpack("iII", peer)[1] != os.geteuid():
                raise RuntimeError("control")
            http_conn = http.client.HTTPConnection("localhost")
            http_conn.auto_open = False
            http_conn.sock = sock
            try:
                body = json.dumps({"name": node}).encode() if method == "PUT" else None
                headers = {"Connection": "close", "Content-Type": "application/json"}
                http_conn.request(method, "/proxies/" + group, body, headers)
                with http_conn.getresponse() as reply:
                    if method == "PUT" and reply.status == 204:
                        return {}
                    if method != "GET" or reply.status != 200:
                        raise RuntimeError("control")
                    if reply.length is not None and reply.length > _MAX_RESPONSE:
                        raise RuntimeError("control")
                    raw = reply.read(_MAX_RESPONSE + 1)
                    if len(raw) > _MAX_RESPONSE or reply.length:
                        raise RuntimeError("control")
                    return json.loads(raw.decode("utf-8"))
            finally:
                http_conn.close()

    def read(self, group: str):
        try:
            if type(group) is not str or group not in _GROUPS:
                raise ValueError
            reply = self._request("GET", group)
            current, nodes = reply["now"], reply["all"]
            if (reply["type"] != "Selector" or not isinstance(nodes, list)
                    or not 1 <= len(nodes) <= 999 or not all(map(_node, nodes))
                    or len(set(nodes)) != len(nodes) or current not in nodes):
                raise ValueError
            return current, nodes
        except Exception:
            raise RuntimeError("control") from None

    def select(self, group: str, node: str) -> None:
        try:
            if type(group) is not str or group not in _GROUPS or not _node(node):
                raise ValueError
            self._request("PUT", group, node)
            if self.read(group)[0] != node:
                raise ValueError
        except Exception:
            raise RuntimeError("control") from None
