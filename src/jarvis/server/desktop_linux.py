"""Supervise one opted-in, disposable desktop for an authenticated viewer."""
from __future__ import annotations

from contextlib import suppress
from functools import lru_cache
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

from jarvis import remote
from jarvis.video import available


_PYTHON = "/usr/bin/python3"
# A missing file manager must not prevent access to a working terminal.
_TOOLS = (_PYTHON, "/usr/bin/Xvfb", "/usr/bin/openbox", "/usr/bin/xterm", "/usr/bin/dbus-daemon")
_RESULTS = ("ended", "failed", "unready", "network", "protocol", "timeout", "denied", "disabled")
_SLOT = threading.Lock()


def _grant():
    """Removal, replacement or a permissions change revokes a running grant."""
    if sys.platform != "linux" or not os.geteuid() or os.getuid() != os.geteuid():
        return None
    import pwd

    try:
        home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
        folder = home / ".config" / "jarvis"
        if not home.is_absolute() or home != Path.home() or folder.resolve() != folder:
            return None
        for directory in (home, folder.parent, folder):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                return None
        info = (folder / "linux-desktop.enabled").lstat()
        if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and info.st_uid == os.geteuid() and not info.st_mode & 0o022):
            return info.st_dev, info.st_ino, info.st_ctime_ns
    except (OSError, KeyError, RuntimeError):
        pass
    return None


@lru_cache(maxsize=1)
def _dependencies(_interval):
    if not all(os.access(path, os.X_OK) for path in _TOOLS):
        return False
    try:
        check = subprocess.run(
            [_PYTHON, "-IB", "-c", "import tkinter, Xlib.display, Xlib.ext.xtest; "
             "from PIL import Image, ImageChops, features; assert features.check_codec('jpg')"],
            env={"LANG": "C.UTF-8"}, cwd="/", timeout=3, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return check.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def status() -> str:
    if _grant() is None:
        return "disabled"
    return "ready" if _dependencies(int(time.monotonic() // 10)) else "missing"


def video_available() -> bool:
    return available()


def _run(sock, control, stop, grant, folder, video):
    import pwd

    user = pwd.getpwuid(os.geteuid())
    # Whitelist the environment. Never share the server's agent, display,
    # session bus, Python path, credentials or proxy variables with GUI apps.
    env = dict(HOME=user.pw_dir, USER=user.pw_name, LOGNAME=user.pw_name,
               SHELL="/bin/bash", LANG="C.UTF-8", PATH="/usr/local/bin:/usr/bin:/bin",
               XDG_RUNTIME_DIR=folder, XDG_CONFIG_HOME=folder + "/config",
               XDG_CACHE_HOME=folder + "/cache", XDG_STATE_HOME=folder + "/state",
               # Keep the user's data and Trash outside the session's lifetime.
               XDG_DATA_HOME=user.pw_dir + "/.local/share", TMPDIR=folder,
               XAUTHORITY=folder + "/Xauthority", GDK_BACKEND="x11", QT_QPA_PLATFORM="xcb",
               DBUS_SESSION_BUS_ADDRESS="unix:path=" + folder + "/bus")
    fd = sock.fileno()
    process = subprocess.Popen(
        [_PYTHON, "-BEs", "-m", "jarvis.server.desktop_x11", str(fd),
         "1" if control else "0", "1" if video else "0"],
        cwd=Path(__file__).resolve().parents[2], env=env, pass_fds=(fd,), start_new_session=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, umask=0o077)
    try:
        # stdin is a parent-liveness pipe. stdout carries only watchdog ticks.
        # Keep the leader unreaped until its private process group is gone.
        pipe = process.stdout.fileno()
        os.set_blocking(pipe, False)
        last = time.monotonic()
        while True:
            if stop.is_set():
                return "ended"
            if _grant() != grant:
                return "disabled"
            try:
                if not os.read(pipe, 256):
                    break
                last = time.monotonic()
            except BlockingIOError:
                if time.monotonic() - last > 15:
                    return "timeout"
            stop.wait(0.1)
    finally:
        process.stdin.close()
        # Let the worker release held input and reap its direct children.
        # Do not reap the leader yet, even on a forced cancellation.
        deadline = time.monotonic() + 0.55
        while time.monotonic() < deadline:
            if os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                break
            time.sleep(0.02)
        process.stdout.close()
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
            time.sleep(0.15)
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    code = process.returncode
    return _RESULTS[code] if 0 <= code < len(_RESULTS) else "failed"


def serve(sock: socket.socket, control: bool, stop: threading.Event, video: bool = False) -> None:
    """Called only after viewer authentication, consent and the ready packet."""
    code = "busy"
    if _SLOT.acquire(blocking=False):
        try:
            grant = _grant()
            code = "disabled" if grant is None else status()
            if code == "ready" and not stop.is_set() and grant == _grant():
                with tempfile.TemporaryDirectory(prefix="jarvis-desktop-", dir="/tmp") as folder:
                    code = _run(sock, control is True, stop, grant, folder, video is True)
            elif code == "ready":
                code = "ended"
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            code = "failed"
        finally:
            _SLOT.release()
    # The broker owns the reason for revocations and server shutdown.
    if not stop.is_set():
        with suppress(OSError):
            sock.settimeout(1)
            remote.send(sock, remote.message("end", code=code))
