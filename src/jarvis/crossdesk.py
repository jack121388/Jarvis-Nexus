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
                                           "LOCALAPPDATA", "USERPROFILE", "ProgramData",
                                           "ALLUSERSPROFILE") if k in os.environ}
        # Windows expands known-folder cache paths in the peer. Without
        # SystemDrive the shell can create a literal directory beside its DLLs.
        env["SystemDrive"] = Path(env["SystemRoot"]).drive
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
        self._lease = None
        self._owner = monotonic()
        self._stats = {}
        start = dict(direct=dict(direct), viewer=viewer, control=control)
        threading.Thread(target=self._run, args=(path, environment, start),
                         name="Jarvis CrossDesk", daemon=True).start()

    @property
    def stats(self):
        with self._cv:
            return dict(self._stats)

    def _stop(self, reason):
        with self._cv:
            if not self._reason:
                self._reason = self._end = reason if reason in _END else "failed"
                # Revocation must bypass commands already in the stdin pipe.
                # This descriptor is never written, so there is no flush.
                lease, self._lease = self._lease, None
                if lease is not None:
                    with suppress(OSError):
                        os.close(lease)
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
        self._enqueue(packet)

    def _enqueue(self, packet, *, first=False):
        with self._cv:
            if not self._reason:
                if len(self._out) >= 256 or self._out_size + len(packet) > 1024 * 1024:
                    self._stop("network")
                    return
                # The first startup may wait for the OS loader. Only actions
                # and frame acknowledgements require an interactive deadline.
                startup = first or packet.startswith(b"S")
                append = self._out.appendleft if first else self._out.append
                append((packet, monotonic() + (10 if startup else 2)))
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
                packet, deadline, _ = self._in.popleft()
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

    def _discard_pictures(self):
        # A visibility change starts a new paint window. Keep all control and
        # signaling messages in order, including earlier visibility events.
        self._in = deque(item for item in self._in if not item[2])
        self._frame_count = 0
        self._in_size = sum(len(packet) for packet, _, _ in self._in)

    def _reader(self, stream):
        try:
            with stream:
                while not self._reason:
                    packet = _receive(stream, self._viewer)
                    with self._cv:
                        if self._reason:
                            return
                        picture = packet.startswith(b"F")
                        discardable = picture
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
                            if event["type"] == "visible":
                                if (not self._viewer or len(event) != 3 or type(event.get("value")) is not bool
                                        or type(event.get("seq")) is not int or not 0 <= event["seq"] <= 0xffffffff):
                                    raise ValueError
                                self._discard_pictures()
                            discardable = event["type"] == "cursor"
                        if picture:
                            self._frame_count += 1
                        else:
                            self._in_size += len(packet)
                        if self._frame_count > 2 or len(self._in) >= 256 or self._in_size > 1024 * 1024:
                            self._stop("network")
                            return
                        self._in.append((packet, monotonic() + 2, discardable))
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

    def _spawn(self, path, env, start):
        # Both ends start non-inheritable. Only this peer receives a read
        # end. The application retains the sole writer until _stop().
        reader, writer = os.pipe()
        try:
            with self._cv:
                if self._reason:
                    os.close(writer)
                    return None
                self._lease = writer
            if sys.platform == "win32":
                import msvcrt

                lease = msvcrt.get_osfhandle(reader)
                info = subprocess.STARTUPINFO()
                info.lpAttributeList = {"handle_list": [lease]}
                options = dict(startupinfo=info, creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                if reader <= 2:
                    # A windowed launcher can have closed standard handles.
                    import fcntl

                    old = reader
                    reader = fcntl.fcntl(old, fcntl.F_DUPFD_CLOEXEC, 3)
                    os.close(old)
                lease = reader
                options = dict(pass_fds=(reader,))
            # Incoming signaling may have queued while the worker started.
            self._enqueue(remote.message("start", lease=lease, **start), first=True)
            if self._reason:
                return None
            if sys.platform == "win32":
                os.set_handle_inheritable(lease, True)
            return subprocess.Popen([str(path)], cwd=path.parent, env=env, close_fds=True,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, **options)
        finally:
            with suppress(OSError):
                os.close(reader)

    def _run(self, path: Path, env: dict, start: dict):
        proc = None
        try:
            if self._reason:
                return
            proc = self._spawn(path, env, start)
            if proc is None:
                return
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
