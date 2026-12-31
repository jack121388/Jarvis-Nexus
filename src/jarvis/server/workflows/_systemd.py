"""Read fixed unit state. Only the verified running wizard unit can be restarted."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import time


WIZARD = "jarvis-server.service"
_READ_USER = ("jarvis.service", "jarvis-network.service", "jarvis-network-guard.service",
              "jarvis-network-guard.timer")
_READ_SYSTEM = ("jarvis-turn.service",)
UNITS = (WIZARD, *_READ_USER, *_READ_SYSTEM)

# Exact bytes installed by desktop/services/bootstrap.sh. Never accept custom units.
_UNIT_DIGEST = "92860fba34123baa37c47c758642d872322ac9e4d079d48921877547e2df9864"
_BASE = ("/usr/bin/systemctl", "--no-pager", "--no-ask-password")
_FIELDS = "Id,LoadState,ActiveState,SubState"
_DETAILS = _FIELDS + ",MainPID,InvocationID,FragmentPath,DropInPaths,NeedDaemonReload"
_WIZARD = (*_BASE, "--user", "--all", "--property=" + _DETAILS, "show", WIZARD)
_USER = (*_BASE, "--user", "--all", "--property=" + _FIELDS, "show", *_READ_USER)
_SYSTEM = (*_BASE, "--system", "--all", "--property=" + _FIELDS, "show", *_READ_SYSTEM)
_RESTART = (*_BASE, "--user", "--no-block", "--job-mode=fail", "try-restart", WIZARD)


class _Revoked(PermissionError):
    pass


def _supported():
    return (sys.platform == "linux" and os.getuid() == os.geteuid() != 0
            and Path(_BASE[0]).is_file())


def _run(command, live):
    """Bound stdout, time and command selection. No inherited bus or pager options."""
    if command not in (_WIZARD, _USER, _SYSTEM, _RESTART) or not _supported():
        raise OSError
    env = {"LC_ALL": "C", "PATH": "/usr/bin:/bin", "SYSTEMD_COLORS": "0",
           "XDG_RUNTIME_DIR": "/run/user/" + str(os.getuid())}
    until = time.monotonic() + 1.6
    if not live():
        raise _Revoked
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=env, cwd="/", shell=False) as child:
        output = bytearray()
        try:
            with selectors.DefaultSelector() as reader:
                reader.register(child.stdout, selectors.EVENT_READ)
                while True:
                    left = until - time.monotonic()
                    if left <= 0:
                        raise TimeoutError
                    if not live():
                        raise _Revoked
                    if not reader.select(min(.15, left)):
                        continue
                    chunk = os.read(child.stdout.fileno(), 4096)
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > 16384:
                        raise OSError
            try:
                status = child.wait(timeout=max(0., until - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise TimeoutError from None
            if status and (command == _RESTART or not output or (
                    command == _WIZARD and b"LoadState=not-found" not in output.splitlines())):
                raise OSError
            return output.decode("utf-8", errors="strict")
        finally:
            if child.poll() is None:
                child.kill()


def _units(command, keys, live):
    result = {}
    try:
        listing = _run(command, live).strip()
    except _Revoked:
        raise
    except TimeoutError:
        return {key: {"error": "timeout"} for key in keys}
    except (UnicodeError, OSError, subprocess.SubprocessError):
        return {}
    for block in listing.split("\n\n"):
        fields = {}
        for line in block.splitlines():
            name, sep, value = line.partition("=")
            if not sep or name in fields or name not in _DETAILS.split(","):
                return {}
            fields[name] = value
        key = fields.get("Id")
        if key not in keys or key in result:
            return {}
        result[key] = fields
    return result


def _state(fields):
    if not fields:
        return "unavailable"
    if fields.get("error") == "timeout":
        return "timeout"
    load = fields.get("LoadState")
    if load == "not-found":
        return "missing"
    if load == "masked":
        return "masked"
    if load != "loaded":
        return "unavailable"
    value = fields.get("ActiveState")
    if value in ("active", "inactive", "failed", "activating", "deactivating", "reloading"):
        return value
    return "unavailable"


def _wizard_file(path, uid):
    """No links, shared writers, custom commands or alternate service fragments."""
    if path.resolve(strict=True) != path:
        return False
    for folder in list(path.parents)[:4]:
        info = folder.stat()
        if info.st_uid != uid or info.st_mode & 0o022:
            return False
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != uid
                or before.st_nlink != 1 or before.st_mode & 0o022 or before.st_size != 387):
            return False
        raw = os.read(fd, 388)
        return (hashlib.sha256(raw).hexdigest() == _UNIT_DIGEST
                and os.path.samestat(before, path.lstat()))
    finally:
        os.close(fd)


def _owned(fields):
    if (fields.get("MainPID") != str(os.getpid()) or fields.get("SubState") != "running"
            or fields.get("DropInPaths") != "" or fields.get("NeedDaemonReload") != "no"):
        return False
    invocation = fields.get("InvocationID", "")
    if not re.fullmatch("[a-f0-9]{32}", invocation) or invocation != os.environ.get("INVOCATION_ID"):
        return False
    import pwd
    uid = os.getuid()
    home = Path(pwd.getpwuid(uid).pw_dir)
    path = home / ".config/systemd/user" / WIZARD
    return (home.is_absolute() and fields.get("FragmentPath") == str(path)
            and Path.cwd() == home / ".local/lib/jarvis-server/runtime" and _wizard_file(path, uid))


def wizard(live):
    """Return a public state and an internal invocation ID solely for a verified instance."""
    if not _supported():
        return "unsupported", ""
    fields = _units(_WIZARD, (WIZARD,), live).get(WIZARD)
    state = _state(fields)
    if state != "active":
        return state, ""
    try:
        if _owned(fields):
            return "verified", fields["InvocationID"]
    except (OSError, KeyError, RuntimeError, ValueError):
        pass
    return "unverified", ""


def inspect(live):
    if not _supported():
        return {key: "unsupported" for key in UNITS}
    result = {WIZARD: wizard(live)[0]}
    for command, keys in ((_USER, _READ_USER), (_SYSTEM, _READ_SYSTEM)):
        if not live():
            raise PermissionError
        fields = _units(command, keys, live)
        result.update({key: _state(fields.get(key)) for key in keys})
    return result


def restart(live):
    """Submission alone never establishes success. The next instance must verify."""
    _run(_RESTART, live)
