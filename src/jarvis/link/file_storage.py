"""One local selection in either direction. Never interpret a peer's name as a path."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack, suppress
import hashlib
import os
from pathlib import Path
import secrets
import sys
from time import monotonic

from ..resources import files_native as native, files_paths as fs
from ..resources.protocol import ResourceError
from .file_offer import CHUNK, MAX_SIZE, Offer, valid_name


@contextmanager
def _local():
    """Path-bearing operating system errors must stay on this machine."""
    try:
        yield
    except FileExistsError:
        raise ResourceError("exists") from None
    except FileNotFoundError:
        raise ResourceError("changed") from None
    except PermissionError:
        raise ResourceError("denied") from None
    except OSError:
        raise ResourceError("io") from None
    except (ValueError, OverflowError):
        raise ResourceError("invalid") from None


def _check(cancelled):
    fs.require(cancelled() is False, "cancelled")


def _selection(value):
    fs.require(type(value) is str and not value.endswith(("/", "\\")))
    path = fs.Access(Path.home() / ".jarvis").path(value)
    fs.require(valid_name(path.name))
    return path


def _blocks(folder, name, fd, stamp, size, cancelled):
    """Verify the open handle before yielding each block and the path at EOF."""
    position = 0
    while position < size:
        _check(cancelled)
        count = min(CHUNK, size - position)
        data = os.read(fd, count)
        fs.require(len(data) == count, "changed")
        fs.verify(native.snapshot(fd), stamp)
        _check(cancelled)
        position += count
        yield data
    _check(cancelled)
    fs.require(not os.read(fd, 1), "changed")
    fs.verify(native.snapshot(fd), stamp)
    fs.verify(folder.stat(name), stamp)
    folder.check()
    _check(cancelled)


class Source:
    """Hash the selection for review. Reopen exactly that file only for the send."""

    def __init__(self, path, cancelled, progress):
        with _local():
            _check(cancelled)
            self._path = selected = _selection(path)
            with fs.directory(selected.parent) as folder:
                self._parent = folder.id
                info = folder.stat(selected.name)
                fs.regular(info)
                fs.require(not (getattr(info, "st_file_attributes", 0) & 6
                                or getattr(info, "st_flags", 0) & 0x8000), "denied")
                fs.require(info.st_size <= MAX_SIZE, "too_large")
                self._stamp = fs.version(info)
                digest = hashlib.sha256()
                checks = bytearray()
                next_report = 0.
                processed = 0
                progress(0, info.st_size)
                with folder.file(selected.name) as fd:
                    fs.verify(native.snapshot(fd), self._stamp)
                    for data in _blocks(folder, selected.name, fd, self._stamp, info.st_size, cancelled):
                        digest.update(data)
                        checks.extend(hashlib.sha256(data).digest())
                        processed += len(data)
                        if processed == info.st_size or monotonic() >= next_report:
                            next_report = monotonic() + .1
                            progress(processed, info.st_size)
                self._checks = bytes(checks)
                self._offer = Offer(selected.name, processed, digest.hexdigest())

    @property
    def offer(self):
        return self._offer

    def chunks(self, cancelled):
        """The sender must exhaust this iterator before authorizing publication."""
        digest = hashlib.sha256()
        with _local():
            _check(cancelled)
            with fs.directory(self._path.parent) as folder:
                folder.check(self._parent)
                fs.verify(folder.stat(self.offer.name), self._stamp)
                with folder.file(self.offer.name) as fd:
                    fs.verify(native.snapshot(fd), self._stamp)
                    blocks = _blocks(folder, self.offer.name, fd, self._stamp, self.offer.size, cancelled)
                    for index, data in enumerate(blocks):
                        # Coarse timestamps may miss a same-length edit. Never
                        # transmit a changed block and only catch it at EOF.
                        start = index * digest.digest_size
                        expected = self._checks[start:start + digest.digest_size]
                        fs.require(hashlib.sha256(data).digest() == expected, "changed")
                        digest.update(data)
                        _check(cancelled)
                        yield data
            fs.require(digest.hexdigest() == self.offer.sha256, "checksum")
            _check(cancelled)


def _quarantine(fd, path, marker=None):
    """Set or verify the OS download mark without exposing the server address."""
    if os.name == "nt":
        zone = native.win_path(path) + ":Zone.Identifier"
        if marker is None:
            marker = b"[ZoneTransfer]\r\nZoneId=3\r\n"
            with open(zone, "xb") as stream:
                stream.write(marker)
                stream.flush()
                os.fsync(stream.fileno())
        else:
            with open(zone, "rb") as stream:
                fs.require(stream.read(len(marker) + 1) == marker, "changed")
    elif sys.platform == "darwin":
        import ctypes
        import time
        setting = marker is None
        if setting:
            marker = f"0083;{int(time.time()):x};Jarvis;".encode("ascii")
        operation = getattr(ctypes.CDLL(None), "fsetxattr" if setting else "fgetxattr", None)
        fs.require(operation is not None, "unsupported")
        operation.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t,
                              ctypes.c_uint32, ctypes.c_int)
        operation.restype = ctypes.c_int if setting else ctypes.c_ssize_t
        buffer = ctypes.create_string_buffer(marker if setting else len(marker))
        result = operation(fd, b"com.apple.quarantine", buffer, len(marker), 0, 0)
        if setting:
            fs.require(result == 0, "io")
        else:
            fs.require(result == len(marker) and buffer.raw == marker, "changed")
    return marker


class Destination:
    """A single worker owns the temporary file, its verification and final rename."""

    def __init__(self, path, offer):
        with _local():
            fs.require(type(offer) is Offer)
            self._offer = offer
            self._path = selected = _selection(path)
            fs.require(selected.suffix.lower() == Path(offer.name).suffix.lower())
            with fs.directory(selected.parent) as folder:
                fs.require(folder.maybe(selected.name) is None, "exists")
                self._parent = folder.id
        self._stack = ExitStack()
        self._closed = False
        self._folder = self._identity = self._verified = None
        self._offset = 0
        self._digest = hashlib.sha256()

    @property
    def offer(self):
        return self._offer

    def _target(self):
        self._folder.check(self._parent)
        fs.require(self._folder.maybe(self._path.name) is None, "exists")

    def begin(self):
        fs.require(not self._closed and self._folder is None, "changed")
        try:
            with _local():
                self._folder = self._stack.enter_context(fs.directory(self._path.parent))
                self._target()
                self._partial = ".jarvis-xfer-" + secrets.token_hex(16) + ".part"
                self._file = ExitStack()
                self._fd = self._file.enter_context(self._folder.file(self._partial, "create"))
                self._stack.callback(self._discard)
                self._stack.callback(self._file.close)
                self._identity = fs.identity(native.snapshot(self._fd))
                self._marker = _quarantine(self._fd, self._path.parent / self._partial)
        except BaseException:
            self.close()
            raise

    def _discard(self):
        # A moved POSIX folder remains pinned by its descriptor. Never remove
        # a replacement file or a user-selected output after a lost receipt.
        if self._identity:
            with suppress(ResourceError, OSError):
                current = self._folder.stat(self._partial)
                if fs.identity(current) == self._identity:
                    if os.name == "nt":
                        self._folder.discard(self._partial, fs.version(current))
                    else:
                        os.unlink(self._partial, dir_fd=self._folder.fd)

    def append(self, offset, data):
        fs.require(not self._closed and self._folder and self._verified is None, "changed")
        expected = min(CHUNK, self.offer.size - self._offset)
        fs.require(type(offset) is int and offset == self._offset and type(data) is bytes
                   and expected > 0 and len(data) == expected)
        with _local():
            view = memoryview(data)
            while view:
                n = os.write(self._fd, view)
                fs.require(n > 0, "io")
                view = view[n:]
            self._digest.update(data)
            self._offset += expected
            current = os.fstat(self._fd)
            fs.require(current.st_size == self._offset and current.st_nlink == 1, "changed")

    def verify(self, cancelled):
        """Flush, then verify the bytes on disk before asking for the final receipt."""
        fs.require(not self._closed and self._folder and self._verified is None, "changed")
        try:
            with _local():
                _check(cancelled)
                fs.require(self._offset == self.offer.size and self._digest.hexdigest() == self.offer.sha256,
                           "checksum")
                os.fsync(self._fd)
                self._file.close()
                # NTFS can update its change stamp on closing the last writer.
                # Pin the verified read handle until the exclusive rename.
                self._fd = self._file.enter_context(self._folder.file(self._partial))
                info = native.snapshot(self._fd)
                fs.require(fs.identity(info) == self._identity and info.st_size == self.offer.size, "changed")
                stamp = fs.version(info)
                digest = hashlib.sha256()
                for block in _blocks(self._folder, self._partial, self._fd, stamp, self.offer.size, cancelled):
                    digest.update(block)
                fs.require(digest.hexdigest() == self.offer.sha256, "checksum")
                _quarantine(self._fd, self._path.parent / self._partial, self._marker)
                self._target()
                _check(cancelled)
                self._verified = stamp
        except BaseException:
            self.close()
            raise

    def commit(self, cancelled):
        fs.require(not self._closed and self._folder, "changed")
        try:
            if self._verified is None:
                self.verify(cancelled)
            with _local(), fs.MUTATION:
                _check(cancelled)
                fs.verify(native.snapshot(self._fd), self._verified)
                _quarantine(self._fd, self._path.parent / self._partial, self._marker)
                self._file.close()
                self._target()
                fs.verify(self._folder.stat(self._partial), self._verified)
                _check(cancelled)
                self._folder.move(self._partial, self._folder, self._path.name, self._verified)
                self._identity = None
        finally:
            self.close()

    def close(self):
        if not self._closed:
            self._closed = True
            with _local():
                self._stack.close()
