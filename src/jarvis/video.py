"""A session-local video filter using raw BGRA and AV1 in the IVF container.

Only the negotiated stream passes through the child process. The filter
doesn't receive the capture device, network socket, credentials or input.
"""
from __future__ import annotations

from contextlib import suppress
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import threading
from time import monotonic

from .remote import MAX_HEIGHT, MAX_PACKET, MAX_WIDTH


_IVF = struct.Struct("<4sHH4sHHIIII")
_UNIT = struct.Struct("<IQ")
_LIMIT = MAX_PACKET - 9
_FPS = 24
_TIMEOUT = 4.0


class VideoError(Exception):
    """The optional codec is unavailable. Resume with a complete JPEG."""


def _program():
    # Resolve only an installed, platform-specific sibling, never PATH or
    # the current project. A build without this filter remains interoperable.
    if sys.platform == "linux":
        arch = os.uname().machine
        if arch in ("x86_64", "aarch64"):
            return Path(__file__).resolve().parent / "crossdesk" / ("crossdesk-video-" + arch)
    if getattr(sys, "frozen", False):
        if sys.platform == "darwin":
            return Path(sys.executable).resolve().parents[1] / "Helpers" / "crossdesk-video"
        if sys.platform == "win32":
            return Path(sys._MEIPASS) / "crossdesk" / "crossdesk-video.exe"
    return None


def available() -> bool:
    try:
        path = _program()
        if path is None or not path.is_absolute() or path.parent.is_symlink():
            return False
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not os.access(path, os.X_OK):
            return False
        if os.name != "nt":
            for entry in (info, path.parent.stat()):
                if entry.st_uid not in (0, os.geteuid()) or entry.st_mode & 0o022:
                    return False
        return True
    except (AttributeError, IndexError, OSError, RuntimeError):
        return False


def _header(width, height):
    if (type(width) is not int or type(height) is not int or (width | height) & 1
            or not 64 <= width <= MAX_WIDTH or not 64 <= height <= MAX_HEIGHT):
        raise VideoError
    return _IVF.pack(b"DKIF", 0, _IVF.size, b"AV01", width, height, _FPS, 1, 0, 0)


def _read(stream, size):
    data = stream.read(size)
    if not data or len(data) != size:
        raise VideoError
    return data


def _kill(process):
    if process is not None:
        with suppress(OSError):
            process.kill()


class _Filter:
    """One serial worker performs I/O. A separate watchdog can unblock either pipe."""

    def __init__(self):
        self._cv = threading.Condition()
        self._closed = False
        self._watching = False
        self._process = self._key = self._deadline = None
        self._index = 0

    def close(self):
        # May be called on the GUI thread in the middle of a blocked write.
        # The worker owns the Python buffers and the watchdog reaps the child.
        with self._cv:
            self._closed = True
            self._cv.notify()

    def _watch(self):
        while True:
            with self._cv:
                if self._deadline is not None and monotonic() >= self._deadline:
                    self._closed = True
                if self._closed:
                    process, self._process = self._process, None
                    break
                self._cv.wait(None if self._deadline is None else max(0, self._deadline - monotonic()))
        if process is not None:
            _kill(process)
            process.wait()

    def _open(self, key, arguments):
        with self._cv:
            if self._closed or self._deadline is not None:
                raise VideoError
            if not self._watching:
                threading.Thread(target=self._watch, daemon=True, name="Video deadline").start()
                self._watching = True
            self._deadline = monotonic() + _TIMEOUT
            self._cv.notify()
            if self._process is not None and self._key == key:
                return self._process
            previous, self._process = self._process, None
        if previous is not None:
            _kill(previous)
            previous.wait(timeout=1)
        if not available():
            raise VideoError
        path = _program()
        env = {"LANG": "C"}
        if os.name == "nt":
            env["SystemRoot"] = os.environ["SystemRoot"]
        child = subprocess.Popen(
            [str(path), *arguments], cwd=path.parent, env=env, close_fds=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        with self._cv:
            if not self._closed:
                self._process, self._key, self._index = child, key, 0
                return child
        _kill(child)
        child.wait(timeout=1)
        raise VideoError

    def _exchange(self, key, args, transfer):
        try:
            child = self._open(key, args)
            data = transfer(child.stdin, child.stdout, self._index)
            with self._cv:
                if self._closed or monotonic() >= self._deadline:
                    raise VideoError
                self._index += 1
                self._deadline = None
                self._cv.notify()
            return data
        except (VideoError, OSError, KeyError, MemoryError, RuntimeError,
                ValueError, subprocess.SubprocessError, struct.error):
            self.close()
            raise VideoError from None


class Encoder(_Filter):
    def encode(self, width, height, bgra, bitrate):
        header = _header(width, height)
        if (type(bitrate) is not int or not 100_000 <= bitrate <= 20_000_000
                or len(bgra) != width * height * 4):
            raise VideoError

        def transfer(writer, reader, index):
            writer.write(bgra)
            writer.flush()
            if not index and _read(reader, _IVF.size) != header:
                raise VideoError
            count, pts = _UNIT.unpack(_read(reader, _UNIT.size))
            if not 0 < count <= _LIMIT or pts != index:
                raise VideoError
            return _read(reader, count)

        return self._exchange((width, height, bitrate),
                              ("encode", str(width), str(height), str(bitrate), str(_FPS)), transfer)


class Decoder(_Filter):
    def decode(self, width, height, data):
        header = _header(width, height)
        if not 0 < len(data) <= _LIMIT:
            raise VideoError

        def transfer(writer, reader, index):
            if not index:
                writer.write(header)
            writer.write(_UNIT.pack(len(data), index))
            writer.write(data)
            writer.flush()
            return _read(reader, width * height * 4)

        return self._exchange((width, height), ("decode",), transfer)
