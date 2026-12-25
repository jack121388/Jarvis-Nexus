"""Install or withdraw only the timer owned by this installer."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time


BASE = "jarvis-network-guard"
SERVICE = BASE + ".service"
TIMER = BASE + ".timer"
UNITS = {
    SERVICE: b"""[Unit]
Description=Jarvis local network check

[Service]
Type=oneshot
ExecStart=%h/.local/lib/jarvis-guardian/check
TimeoutStartSec=105s
UMask=0077
NoNewPrivileges=yes
LimitCORE=0
StandardInput=null
StandardOutput=null
StandardError=null
""",
    TIMER: b"""[Unit]
Description=Schedule Jarvis local network checks

[Timer]
OnBootSec=30s
OnUnitInactiveSec=30s
AccuracySec=2s
Unit=jarvis-network-guard.service

[Install]
WantedBy=timers.target
""",
}


class Refused(Exception):
    pass


def require(value, reason="conflict"):
    if not value:
        raise Refused(reason)


def exists(path):
    return os.path.lexists(path)


def inspect(path, kind, mode=None):
    info = path.lstat()
    require(info.st_uid == os.getuid() and kind(info.st_mode))
    if mode is not None:
        require(stat.S_IMODE(info.st_mode) == mode)
    if kind is stat.S_ISDIR:
        require(not info.st_mode & 0o022)
    else:
        require(info.st_nlink == 1)
    return [info.st_dev, info.st_ino]


def contents(path, mode=0o600):
    identity = inspect(path, stat.S_ISREG, mode)
    with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW)) as stream:
        info = os.fstat(stream.fileno())
        require([info.st_dev, info.st_ino] == identity and info.st_size <= 1024 * 1024)
        return stream.read(1024 * 1024 + 1)


def sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def publish(source, target):
    # Atomic name creation without replacing a file, link, or directory.
    os.link(source, target, follow_symlinks=False)
    source.unlink()
    sync(target.parent)


def invoke(binary, *args, allowed=(0,)):
    runtime = "/run/user/" + str(os.getuid())
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "XDG_RUNTIME_DIR": runtime,
           "DBUS_SESSION_BUS_ADDRESS": "unix:path=" + runtime + "/bus",
           "HOME": str(Path.home())}
    result = subprocess.run(["/usr/bin/" + binary, *args], env=env, cwd="/",
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=20, check=False)
    require(result.returncode in allowed, "manager_error")
    return result.stdout.decode("utf-8", errors="replace").strip()


def ctl(*args, **kwargs):
    return invoke("systemctl", "--user", "--no-pager", *args, **kwargs)


class Installer:
    def __init__(self, home):
        self.home = home
        self.directory = home / ".config/systemd/user"
        self.receipt = self.directory / ("." + BASE + ".json")
        self.wants = self.directory / "timers.target.wants"
        self.paths = [self.directory / SERVICE, self.directory / TIMER, self.wants / TIMER]

    def preflight(self, digest):
        for path in (self.home, self.home / ".config", self.directory.parent, self.directory):
            inspect(path, stat.S_ISDIR)
        if exists(self.wants):
            inspect(self.wants, stat.S_ISDIR)
        if digest is not None:
            lib = self.home / ".local/lib"
            inspect(lib.parent, stat.S_ISDIR)
            inspect(lib, stat.S_ISDIR)
            inspect(lib / "jarvis-guardian", stat.S_ISDIR, 0o700)
            actual = hashlib.sha256(contents(lib / "jarvis-guardian/check", 0o700)).hexdigest()
            require(actual == digest, "check_mismatch")
            require(invoke("loginctl", "show-user", str(os.getuid()), "-p", "Linger",
                           "--value") == "yes", "linger_missing")
            require(ctl("is-active", "timers.target") == "active", "target_inactive")

    def verify_files(self):
        if not exists(self.receipt):
            require(not any(map(exists, self.paths)), "unmanaged_files")
            return None
        record = json.loads(contents(self.receipt))
        require(set(record) == {"files", "wants"} and len(record["files"]) == 3)
        if record["wants"] is not None and exists(self.wants):
            require(inspect(self.wants, stat.S_ISDIR) == record["wants"])
        for index, path in enumerate(self.paths):
            if not exists(path):
                continue
            if index == 2:
                identity = inspect(path, stat.S_ISLNK)
                require(os.readlink(path) == str(self.paths[1]))
            else:
                identity = inspect(path, stat.S_ISREG, 0o600)
                require(contents(path) == UNITS[path.name])
            require(identity == record["files"][index], "ownership_changed")
        return record

    def manager_state(self, name, *, removing=False):
        fields = "LoadState,ActiveState,SubState,FragmentPath,DropInPaths,UnitFileState,Names"
        text = ctl("show", "--property=" + fields, name, allowed=(0, 4))
        state = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        if not removing:
            require(not state.get("DropInPaths") and state.get("Names", name) in ("", name))
        if state.get("LoadState") == "not-found":
            require(not state.get("FragmentPath") and state.get("ActiveState") == "inactive")
        else:
            require(state.get("LoadState") == "loaded" and exists(self.receipt))
            require(state.get("FragmentPath") == str(self.directory / name))
            if not removing:
                require(state.get("UnitFileState") in ("static", "disabled", "enabled"))
        return state

    def status(self):
        record = self.verify_files()
        service, timer = self.manager_state(SERVICE), self.manager_state(TIMER)
        if record is None:
            return "absent"
        if (all(map(exists, self.paths)) and service["LoadState"] == "loaded"
                and timer.get("ActiveState") == "active"
                and timer.get("SubState") in ("waiting", "running")
                and timer.get("UnitFileState") == "enabled"):
            return "enabled"
        return "incomplete"

    def install(self):
        with tempfile.TemporaryDirectory(dir=self.directory, prefix=".guard-") as sub:
            folder = Path(sub)
            sources = [folder / name for name in (SERVICE, TIMER, "link")]
            for path in sources[:2]:
                create(path, UNITS[path.name])
            os.symlink(self.paths[1], sources[2])
            record = {"files": [inspect(p, stat.S_ISREG, 0o600) for p in sources[:2]]
                      + [inspect(sources[2], stat.S_ISLNK)], "wants": None}
            if not exists(self.wants):
                self.wants.mkdir(mode=0o700)
                record["wants"] = inspect(self.wants, stat.S_ISDIR, 0o700)
            marker = folder / "receipt"
            create(marker, json.dumps(record).encode("ascii"))
            publish(marker, self.receipt)
            for path, target in zip(sources[:2], self.paths[:2]):
                publish(path, target)
            self.verify_files()
            ctl("daemon-reload")
            require(self.manager_state(SERVICE)["LoadState"] == "loaded")
            require(self.manager_state(TIMER).get("UnitFileState") == "disabled")
            publish(sources[2], self.paths[2])
        self.verify_files()
        ctl("daemon-reload")
        require(self.manager_state(SERVICE)["LoadState"] == "loaded")
        require(self.manager_state(TIMER).get("UnitFileState") == "enabled")
        ctl("start", TIMER)
        require(self.status() == "enabled", "verification_failed")

    def withdraw(self):
        record = self.verify_files()
        if not record:
            return
        timer = self.manager_state(TIMER, removing=True)
        self.manager_state(SERVICE, removing=True)
        if timer.get("ActiveState") not in ("inactive", "failed"):
            ctl("stop", TIMER)
        # Never interrupt a live switch. An unfinished check can be withdrawn later.
        limit = time.monotonic() + 140
        while self.manager_state(SERVICE, removing=True).get("ActiveState") not in ("inactive", "failed"):
            require(time.monotonic() < limit, "check_busy")
            time.sleep(1)
        require(self.manager_state(TIMER, removing=True).get("ActiveState") in ("inactive", "failed"))
        for name in UNITS:
            if self.manager_state(name, removing=True).get("ActiveState") == "failed":
                ctl("reset-failed", name)
        for path in reversed(self.paths):
            self.verify_files()
            if exists(path):
                path.unlink()
                sync(path.parent)
        if record["wants"] is not None and exists(self.wants):
            if not any(self.wants.iterdir()):
                self.wants.rmdir()
        ctl("daemon-reload")
        self.verify_files()
        for name in UNITS:
            require(self.manager_state(name)["LoadState"] == "not-found")
        self.receipt.unlink()
        sync(self.directory)

    def perform(self, mode, digest):
        import fcntl
        self.preflight(digest)
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if mode == "disable":
                self.withdraw()
                return self.status()
            state = self.status()
            if mode == "check":
                return state
            require(state != "incomplete", "withdraw_partial_first")
            if state == "absent":
                try:
                    self.install()
                except BaseException:
                    self.withdraw()
                    raise
            return self.status()
        finally:
            os.close(fd)


def main():
    parser = argparse.ArgumentParser()
    flags = parser.add_mutually_exclusive_group()
    for mode in ("check", "enable", "disable"):
        flags.add_argument("--" + mode, action="store_const", const=mode, dest="mode")
    parser.add_argument("--sha256")
    args = parser.parse_args()
    try:
        os.umask(0o077)
        require(os.getuid() != 0, "user_required")
        if args.mode != "disable":
            require(re.fullmatch("[0-9a-f]{64}", args.sha256 or ""), "digest_required")
        status = Installer(Path.home()).perform(args.mode or "check",
                                                None if args.mode == "disable" else args.sha256)
        print(json.dumps({"ok": status != "incomplete", "status": status}))
        return int(status == "incomplete")
    except (Exception, KeyboardInterrupt) as error:
        print(json.dumps({"ok": False, "error": str(error) if isinstance(error, Refused)
                          else "unit_error"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
