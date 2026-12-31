"""Stream restricted deliveries into a private, non-executable sibling of the target."""
from __future__ import annotations

from contextlib import ExitStack, suppress
import hashlib
import os
from pathlib import Path
import secrets
import sys
from threading import Lock

from ...resources import files_native as native, files_paths as fs
from ...resources.protocol import ResourceError
from . import _delivery_data as data


ERRORS = (OSError, ResourceError, ValueError, RuntimeError)
_INTERNET = b"[ZoneTransfer]\r\nZoneId=3\r\n"


def _mark(fd, path):
    """Mark the temporary file before publication, without a URL or server identity."""
    if os.name == "nt":
        zone = native.win_path(path) + ":Zone.Identifier"
        with open(zone, "xb") as stream:
            stream.write(_INTERNET)
    elif sys.platform == "darwin":
        # macOS exposes fsetxattr through libc, not Python's Linux-only os.setxattr.
        import ctypes
        import time
        mark = getattr(ctypes.CDLL(None, use_errno=True), "fsetxattr", None)
        if mark is None:
            raise OSError
        mark.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t,
                         ctypes.c_uint32, ctypes.c_int)
        mark.restype = ctypes.c_int
        value = f"0083;{int(time.time()):x};Jarvis;".encode("ascii")
        if mark(fd, b"com.apple.quarantine", value, len(value), 0, 0):
            raise OSError(ctypes.get_errno(), "quarantine")


class Transfer:
    """One outstanding chunk. Only the GUI can publish, after its final session check."""

    def __init__(self, item, path, expected, stop):
        if not item.downloadOnly or not item.valid(item.turn):
            raise ValueError
        self.path = fs.absolute(path)
        if (self.path.suffix.lower() != Path(item.name).suffix.lower()
                or fs.is_private_name(self.path.name) or data.destination(path) != expected):
            raise ValueError
        self.item, self.expected, self.stop = item, expected, stop
        self.offset = 0
        self.digest = hashlib.sha256()
        self.lock = Lock()
        self.stack = ExitStack()
        self.partial = ".jarvis-xfer-" + secrets.token_hex(16) + ".part"
        self.identity = None
        try:
            self.folder = self.stack.enter_context(fs.directory(self.path.parent))
            if data.destination(path) != expected:
                raise ValueError
            self.file = ExitStack()
            self.fd = self.file.enter_context(self.folder.file(self.partial, "create"))
            self.stack.callback(self._discard)
            self.stack.callback(self.file.close)
            self.identity = fs.identity(os.fstat(self.fd))
            _mark(self.fd, self.path.parent / self.partial)
            self.version = fs.version(os.fstat(self.fd))
        except Exception:
            self.stack.close()
            raise

    def _discard(self):
        # Never remove a replacement. A renamed POSIX directory can still be
        # cleaned through its original handle, without traversing the new path.
        with suppress(*ERRORS):
            if self.identity:
                current = self.folder.stat(self.partial)
                if fs.identity(current) == self.identity:
                    if os.name == "nt":
                        self.folder.discard(self.partial, fs.version(current))
                    else:
                        os.unlink(self.partial, dir_fd=self.folder.fd)

    def cancel(self):
        self.stop.set()
        if self.lock.acquire(False):
            try:
                self.stack.close()
            finally:
                self.lock.release()

    def append(self, offset, payload):
        """Run writes, fsync and hashing off the UI thread. Keep no chunk backlog."""
        try:
            with self.lock:
                expected = min(data.CHUNK, self.item.size - self.offset)
                if (self.stop.is_set() or offset != self.offset or expected <= 0
                        or not isinstance(payload, bytes) or len(payload) != expected):
                    return False
                fs.verify(os.fstat(self.fd), self.version)
                fs.write_all(self.fd, payload)
                self.digest.update(payload)
                self.offset += expected
                info = os.fstat(self.fd)
                if info.st_size != self.offset or info.st_nlink != 1:
                    raise OSError
                self.version = fs.version(info)
                return self.offset < self.item.size or self.digest.hexdigest() == self.item.sha256
        finally:
            # Closing while a disk write is in flight never blocks the GUI.
            if self.stop.is_set():
                self.cancel()

    def commit(self):
        if (self.stop.is_set() or self.offset != self.item.size
                or self.digest.hexdigest() != self.item.sha256):
            raise ValueError
        with fs.MUTATION:
            fs.verify(os.fstat(self.fd), self.version)
            if os.name == "nt":
                zone = native.win_path(self.path.parent / self.partial) + ":Zone.Identifier"
                with open(zone, "rb") as stream:
                    if stream.read(len(_INTERNET) + 1) != _INTERNET:
                        raise OSError
            self.file.close()
            self.folder.check()
            current = self.folder.stat(self.partial)
            fs.regular(current)
            if (fs.identity(current) != self.identity or current.st_size != self.item.size
                    or data.destination(self.path) != self.expected):
                raise ValueError
            if self.expected[1] is None:
                self.folder.move(self.partial, self.folder, self.path.name, fs.version(current))
            elif os.name == "nt":
                os.replace(native.win_path(self.path.parent / self.partial), native.win_path(self.path))
            else:
                fd = self.folder.fd
                os.replace(self.partial, self.path.name, src_dir_fd=fd, dst_dir_fd=fd)
            self.identity = None
        self.stack.close()
