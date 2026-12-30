"""One short-lived CrossDesk peer per authenticated desktop session.

Jarvis owns device authorization and the visible sharing controls. The peer
owns its ICE socket, SRTP media, reliable actions and platform desktop. Only
descriptions and ICE candidates may cross the Jarvis signaling connection.
"""
from __future__ import annotations

from collections import deque
from contextlib import suppress
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import threading
from time import monotonic

from . import remote

_LENGTH = struct.Struct("!I")
_FRAME = struct.Struct("!IHH")
_MAX_FRAME = 1 + _FRAME.size + remote.MAX_WIDTH * remote.MAX_HEIGHT * 4
_END = frozenset(("ended", "locked", "denied", "permission", "screen", "unsupported",
                  "timeout", "protocol", "network", "failed", "unready", "unavailable"))
_LINUX_ENV = frozenset(("LANG", "DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR",
                        "JARVIS_XVFB_PID", "JARVIS_X11_OWNER_PID"))


def _program() -> Path:
    # No search path, ambient working directory or user project overrides.
    if sys.platform == "linux":
        arch = os.uname().machine
        if arch in ("x86_64", "aarch64"):
            return Path(__file__).resolve().parent / "crossdesk" / ("crossdesk-engine-" + arch)
    if getattr(sys, "frozen", False):
        if sys.platform == "darwin":
            return Path(sys.executable).resolve().parents[1] / "Helpers" / "crossdesk-engine"
        if sys.platform == "win32":
            return Path(sys._MEIPASS) / "crossdesk" / "crossdesk-engine.exe"
    raise FileNotFoundError


def available() -> bool:
    try:
        path = _program()
        if not path.is_absolute() or path.parent.is_symlink():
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


def _environment(path, extra):
    # In particular, do not export access tokens, proxy settings, plugin
    # paths, PyInstaller state or a login desktop into the media process.
    if sys.platform == "linux":
        if (not isinstance(extra, dict) or extra.keys() != _LINUX_ENV
                or extra["JARVIS_X11_OWNER_PID"] != str(os.getpid())):
            raise ValueError
        env = dict(extra, PATH="/usr/bin:/bin")
        modules = path.parent
    elif extra is not None:
        raise ValueError
    elif sys.platform == "win32":
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TEMP", "TMP",
                                           "LOCALAPPDATA", "USERPROFILE") if k in os.environ}
        env["PATH"] = str(Path(env["SystemRoot"]) / "System32")
        modules = path.parent
    else:
        env = {k: os.environ[k] for k in ("HOME", "TMPDIR", "USER", "LANG") if k in os.environ}
        env["PATH"] = "/usr/bin:/bin"
        modules = path.parents[1] / "Resources" / "crossdesk"
    env.update(GIO_MODULE_DIR=str(modules), GIO_USE_VFS="local", GSETTINGS_BACKEND="memory",
               OPENSSL_CONF=os.devnull)
    return env


def _read(stream, length):
    data = stream.read(length)
    if len(data) != length:
        raise EOFError
    return data


def _receive(stream, viewer):
    size, = _LENGTH.unpack(_read(stream, 4))
    kind = _read(stream, 1)
    if kind == b"F" and viewer and 9 < size <= _MAX_FRAME:
        header = _read(stream, _FRAME.size)
        seq, width, height = _FRAME.unpack(header)
        if (not seq or (width | height) & 1 or not 64 <= width <= remote.MAX_WIDTH
                or not 64 <= height <= remote.MAX_HEIGHT or size != 9 + width * height * 4):
            raise ValueError
        return kind + header + _read(stream, size - 9)
    if ((kind == b"S" and 1 < size <= remote.MAX_PACKET) or
            (kind == b"J" and 1 < size <= remote.MAX_JSON)):
        return kind + _read(stream, size - 1)
    raise ValueError


class Engine:
    """Poll from the grant owner. No pipe I/O or process waits on its UI thread."""

    def __init__(self, direct: dict, *, viewer: bool, control: bool, env=None):
        remote.validate_direct(direct)
        if type(viewer) is not bool or type(control) is not bool:
            raise ValueError
        if not available():
            raise FileNotFoundError
        path = _program()
        environment = _environment(path, env)
        self._viewer = viewer
        self._cv = threading.Condition()
        self._in, self._out = deque(), deque()
        self._in_size = self._out_size = 0
        self._reason = self._end = ""
        self._frame_count = 0
        self._capture = self._ping = None
        self._owner = monotonic()
        self._stats = {}
        self.send(remote.message("start", direct=direct, viewer=viewer, control=control))
        threading.Thread(target=self._run, args=(path, environment),
                         name="Jarvis CrossDesk", daemon=True).start()

    @property
    def stats(self):
        with self._cv:
            return dict(self._stats)

    def _stop(self, reason):
        with self._cv:
            if not self._reason:
                self._reason = self._end = reason if reason in _END else "failed"
                self._in.clear()
                self._out.clear()
                self._capture = None
                self._cv.notify_all()

    def close(self):
        self._stop("ended")

    def send(self, packet: bytes):
        if not isinstance(packet, bytes) or not (
                (packet.startswith(b"J") and 1 < len(packet) <= remote.MAX_JSON) or
                (packet.startswith(b"S") and 1 < len(packet) <= remote.MAX_PACKET)):
            raise ValueError
        with self._cv:
            if not self._reason:
                if len(self._out) >= 256 or self._out_size + len(packet) > 1024 * 1024:
                    self._stop("network")
                    return
                # The first startup may wait for the OS loader. Only actions
                # and frame acknowledgements require an interactive deadline.
                startup = packet.startswith((b"S", b'J{"type":"start",'))
                self._out.append((packet, monotonic() + (10 if startup else 2)))
                self._out_size += len(packet)
                self._cv.notify_all()

    def capture(self):
        if self._viewer:
            raise ValueError
        with self._cv:
            if not self._reason:
                self._capture = monotonic()
                self._cv.notify_all()

    def receive(self) -> bytes | None:
        with self._cv:
            self._owner = monotonic()
            if self._in:
                packet, deadline = self._in.popleft()
                if self._owner >= deadline:
                    self._stop("timeout")
                else:
                    if packet.startswith(b"F"):
                        self._frame_count -= 1
                    else:
                        self._in_size -= len(packet)
                    return packet
            if self._end:
                code, self._end = self._end, ""
                return remote.message("end", code=code)
            return None

    def _reader(self, stream):
        try:
            with stream:
                while not self._reason:
                    packet = _receive(stream, self._viewer)
                    with self._cv:
                        if self._reason:
                            return
                        if packet.startswith(b"J"):
                            event = remote.parse(packet)
                            if event["type"] == "end":
                                self._stop(event.get("code"))
                                return
                            if event == {"type": "pong"}:
                                self._ping = None
                                continue
                            if event["type"] == "stats":
                                self._stats = event
                                continue
                        if packet.startswith(b"F"):
                            self._frame_count += 1
                        else:
                            self._in_size += len(packet)
                        if self._frame_count > 2 or len(self._in) >= 256 or self._in_size > 1024 * 1024:
                            self._stop("network")
                            return
                        self._in.append((packet, monotonic() + 2))
        except (ValueError, TypeError, KeyError, OverflowError):
            self._stop("protocol")
        except (OSError, EOFError, MemoryError):
            pass
        finally:
            self._stop("failed")

    def _next(self):
        with self._cv:
            while not self._reason:
                now = monotonic()
                if self._out:
                    packet, deadline = self._out.popleft()
                    if now >= deadline:
                        self._stop("timeout")
                        break
                    self._out_size -= len(packet)
                    return packet
                if self._ping is None and now >= self._next_ping:
                    self._ping = now
                    self._next_ping = now + 1
                    return remote.message("ping")
                if self._capture is not None:
                    age = now - self._capture
                    self._capture = None
                    if age < .15:
                        return remote.message("capture")
                self._cv.wait(.25)
            return None

    def _writer(self, stream):
        try:
            with stream:
                while (packet := self._next()) is not None:
                    stream.write(_LENGTH.pack(len(packet)) + packet)
                    stream.flush()
        except (OSError, ValueError):
            self._stop("failed")

    def _run(self, path: Path, env: dict):
        proc = None
        try:
            if self._reason:
                return
            # Keep Linux in the lease owner's process group. EOF revokes
            # the native peer even when its application exits unexpectedly.
            proc = subprocess.Popen([str(path)], cwd=path.parent, env=env, close_fds=True,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self._next_ping = monotonic() + 1
            threading.Thread(target=self._reader, args=(proc.stdout,),
                             name="CrossDesk read", daemon=True).start()
            threading.Thread(target=self._writer, args=(proc.stdin,),
                             name="CrossDesk write", daemon=True).start()
            with self._cv:
                while not self._reason:
                    now = monotonic()
                    if now - self._owner > 6 or (self._ping is not None and now - self._ping > 6):
                        self._stop("timeout")
                        break
                    self._cv.wait(.25)
        except (OSError, RuntimeError, ValueError, MemoryError):
            self._stop("unavailable")
        finally:
            self._stop("failed")
            if proc is not None:
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    with suppress(OSError):
                        proc.kill()
                    proc.wait()
