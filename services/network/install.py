"""Install the per-user Jarvis network tools without starting a service."""
import argparse
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile

APP = "jarvis-guardian"
MODULES = ("__init__", "local", "pool", "stage", "policy", "probe", "service", "switch", "activate")
COMMANDS = {"import-pool": "stage", "activate": "activate", "check": "service", "status": "service"}
ENTRY = """#!/usr/bin/python3 -IB
import json
import os
from pathlib import Path
import sys

os.umask(0o077)
try:
    if not sys.flags.isolated or not sys.dont_write_bytecode or os.getuid() == 0:
        raise RuntimeError
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from network.{module} import {call}
    {action}
except Exception:
    print('{{"ok":false,"error":"unavailable"}}')
    raise SystemExit(1)
"""


def require(value):
    if not value:
        raise ValueError("validation")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def tree_id(files):
    return digest(b"".join(k.encode() + b"\0" + digest(v).encode() + b"\n"
                           for k, v in sorted(files.items())))


def mode(key):
    return 0o600 if key.startswith("network/") else 0o700


def payload():
    source = Path(__file__).resolve().parent / "network"
    require(stat.S_ISDIR(source.lstat().st_mode))
    items = {}
    for name in MODULES:
        path = source / (name + ".py")
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_size <= 262144)
        items["network/" + path.name] = path.read_bytes()
    for key, module in COMMANDS.items():
        status = key == "status"
        items[key] = ENTRY.format(module=module, call="status" if status else "main",
                                  action='print(json.dumps(status(), separators=(",", ":")))' if status
                                  else "raise SystemExit(main())").encode()
    return items


def directory(p, private):
    st = p.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid())
    if private:
        require(stat.S_IMODE(st.st_mode) == 0o700)
    else:
        require(st.st_mode & 0o7022 == 0)
    require(p.is_absolute() and p.resolve(strict=True) == p)


def verify(root, expected):
    require(re.fullmatch("[0-9a-f]{64}", expected))
    directory(root, True)
    directory(root / "network", True)
    files = {}
    for sub in ("", "network"):
        for p in (root / sub).iterdir():
            if not sub and p.name == "network":
                continue
            st = p.lstat()
            key = p.relative_to(root).as_posix()
            require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.getuid())
            require(stat.S_IMODE(st.st_mode) == mode(key) and st.st_size <= 262144)
            require(len(files) < 32 and re.fullmatch(r"(?:network/[a-z_]+\.py|[a-z-]+)", key))
            with os.fdopen(os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
                require(os.path.samestat(os.fstat(f.fileno()), st))
                data = f.read(262145)
                require(len(data) == st.st_size)
            files[key] = data
    require(tree_id(files) == expected)


def existing(root, old):
    if old == "none":
        require(not os.path.lexists(root))
    else:
        verify(root, old)


def flush_dir(p):
    fd = os.open(p, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def exchange(a, b, swap):
    move = ctypes.CDLL(None, use_errno=True).renameat2
    move.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    move.restype = ctypes.c_int
    require(move(-100, os.fsencode(a), -100, os.fsencode(b), 2 if swap else 1) == 0)


def publish(base, old, apply, retry_test=False):
    require(tree_id(PAYLOAD) == TREE)
    for key, data in PAYLOAD.items():
        compile(data, key, "exec")
    root = base / APP
    directory(base, False)
    lock = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    owned = None
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        existing(root, old)
        if not apply:
            return {"action": "checked", "prior": old}
        if old == TREE and not retry_test:
            return {"action": "unchanged"}
        owned = Path(tempfile.mkdtemp(prefix=".jarvis-guardian-", dir=base))
        (owned / "network").mkdir(mode=0o700)
        for key, data in PAYLOAD.items():
            fd = os.open(owned / key, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode(key))
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(fd)
        flush_dir(owned / "network")
        flush_dir(owned)
        verify(owned, TREE)
        existing(root, old)
        stage = owned
        exchange(stage, root, old != "none")
        owned = None
        try:
            os.fsync(lock)
            verify(root, TREE)
            if old != "none":
                verify(stage, old)
        except BaseException:
            exchange(root, stage, old != "none")
            os.fsync(lock)
            raise
        return {"action": "installed", "prior": old, "backup": stage.name if old != "none" else None}
    finally:
        if owned is not None:
            shutil.rmtree(owned)
        os.close(lock)


def trial():
    runtime = Path("/run/user") / str(os.getuid())
    directory(runtime, True)
    with tempfile.TemporaryDirectory(prefix="guard-trial-", dir=runtime) as d:
        base = Path(d)
        publish(base, "none", True)
        publish(base, TREE, False)
        require(publish(base, TREE, True)["action"] == "unchanged")
        swapped = publish(base, TREE, True, retry_test=True)
        verify(base / swapped["backup"], TREE)
    return {"action": "trial"}


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    opts = parser.add_mutually_exclusive_group(required=True)
    opts.add_argument("--describe", action="store_true", help="Show the source and timer command checksums.")
    opts.add_argument("--trial", action="store_true", help="Validate a private temporary installation.")
    opts.add_argument("--check", action="store_true", help="Read-only check of the current installation.")
    opts.add_argument("--apply", action="store_true", help="Install or replace the verified release.")
    parser.add_argument("--from", dest="old", help="Existing tree checksum, or none for a new install.")
    parser.add_argument("--expect", help="Require this tree checksum for the new installation.")
    args = parser.parse_args()
    require(os.getuid() == os.geteuid() != 0 and sys.flags.isolated and sys.dont_write_bytecode)
    os.umask(0o077)
    if args.expect:
        require(args.expect == TREE)
    if args.describe:
        return {"action": "describe", "check": digest(PAYLOAD["check"])}
    if args.trial:
        require(not args.old)
        return trial()
    require(args.old and (args.old == "none" or re.fullmatch("[0-9a-f]{64}", args.old)))
    import pwd
    base = Path(pwd.getpwuid(os.getuid()).pw_dir)
    require(base == Path.home())
    directory(base, False)
    for name in (".local", "lib"):
        base /= name
        if args.apply:
            base.mkdir(mode=0o700, exist_ok=True)
        if not os.path.lexists(base) and args.old == "none":
            return {"action": "checked", "prior": "none"}
        directory(base, False)
    return publish(base, args.old, args.apply)


if __name__ == "__main__":
    try:
        PAYLOAD = payload()
        TREE = tree_id(PAYLOAD)
        print(json.dumps(dict(main(), ok=True, tree=TREE), separators=(",", ":")))
    except Exception:
        print('{"ok":false,"error":"refused"}')
        raise SystemExit(1)
