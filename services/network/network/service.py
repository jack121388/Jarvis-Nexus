"""One bounded invocation of the per-user network timer on Linux."""
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import time

from .activate import recover
from .local import Control, atomic_write, locked, private_dir, read_bytes
from .probe import probe
from .switch import tick

_UNIT = "jarvis-network.service"
_CLI = ["/usr/bin/systemctl", "--user"]
_BINARY = "/usr/local/bin/mihomo"
_STORE = ".local/state/jarvis-network"
_NETWORK = ".config/jarvis/network"
_STATUSES = {"healthy", "degraded", "testing", "rejected", "pending", "switched",
             "rolled_back", "changed", "config_changed", "local_failure",
             "cooldown", "starting", "restarting", "occupied", "waiting",
             "restored", "check_failed", "unknown"}
_VERDICTS = {"ok", "down", "region", "tls", "unknown", "rate_limit", "service",
             "auth", "denied", "restricted"}


def _unit(home):
    """Read one systemd snapshot. Never operate on a different unit or binary."""
    fields = "Id,LoadState,ActiveState,SubState,MainPID,FragmentPath,DropInPaths,NeedDaemonReload,ExecStart"
    result = subprocess.run(_CLI + ["show", "--all", "--property=" + fields, _UNIT],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=5, check=True)
    props = dict(line.split("=", 1) for line in result.stdout.decode().splitlines())
    unit = home / ".config/systemd/user" / _UNIT
    info = unit.lstat()
    command = f"{_BINARY} -d {home / _NETWORK}"
    argv = re.findall(r"argv\[\]=([^;]+);", props["ExecStart"])
    if (props["Id"] != _UNIT or props["LoadState"] != "loaded"
            or props["DropInPaths"] or props["NeedDaemonReload"] != "no"
            or props["FragmentPath"] != str(unit) or unit.resolve() != unit
            or [entry.strip() for entry in argv] != [command]
            or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or info.st_mode & 0o022):
        raise RuntimeError("unit")
    state = props["ActiveState"]
    if state == "activating" and props.get("SubState") == "auto-restart":
        state = "auto-restart"
    return state, int(props["MainPID"])


def _owned(home, pid):
    proc = Path("/proc") / str(pid)
    if (pid <= 1 or proc.stat().st_uid != os.geteuid()
            or os.readlink(proc / "exe") != _BINARY
            or (proc / "cmdline").read_bytes().split(b"\0") !=
            [os.fsencode(_BINARY), b"-d", os.fsencode(home / _NETWORK), b""]):
        raise RuntimeError("process")
    started = (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]
    return f"{pid}-{int(started)}"


def _system(operation):
    if operation not in ("start", "try-restart"):
        raise ValueError("operation")
    subprocess.run(_CLI + [operation, _UNIT], check=True, timeout=15,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _ports(port, test_port):
    def listening(number):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1)
            code = sock.connect_ex(("127.0.0.1", number))
            if code not in (0, errno.ECONNREFUSED):
                raise RuntimeError("listener")
            return code == 0

    return listening(port), listening(test_port)


def _sockets(pid, protocols):
    """Match socket inodes to this process, not to the entire network namespace."""
    proc = Path("/proc") / str(pid)
    owned = set()
    for fd in (proc / "fd").iterdir():
        try:
            link = os.readlink(fd)
        except FileNotFoundError:
            continue  # An unrelated fd was closed in the meantime.
        if link.startswith("socket:["):
            owned.add(link[8:-1])
    for kind in protocols:
        try:
            table = (proc / "net" / kind).open(encoding="ascii")
        except FileNotFoundError:
            if not kind.endswith("6"):
                raise
            continue
        with table:
            next(table)
            for line in table:
                fields = line.split()
                if fields[9] in owned:
                    yield fields[1], fields[3]


def _listening(pid, port, test_port):
    addresses = {addr for addr, state in _sockets(pid, ("tcp",)) if state == "0A"}
    return {f"0100007F:{number:04X}" for number in (port, test_port)} <= addresses


def _idle(pid):
    return not any(_sockets(pid, ("tcp", "tcp6", "udp", "udp6")))


def _validate(path):
    result = subprocess.run([_BINARY, "-t", "-d", str(path.parent), "-f", str(path)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=10)
    if result.returncode not in (0, 1):
        raise RuntimeError("validate")
    return result.returncode == 0


def _read(path):
    try:
        return read_bytes(path)
    except FileNotFoundError:
        return None


def _meta(directory):
    meta = json.loads(read_bytes(directory / "meta.json", 8192))
    ports = (meta["port"], meta["test_port"])
    if (not re.fullmatch("[a-f0-9]{64}", meta["sha256"])
            or not all(type(p) is int and 0 < p <= 65535 for p in ports)
            or ports[0] == ports[1]):
        raise RuntimeError("metadata")
    return meta["sha256"], ports


def _managed(data, digest, ports, controller):
    if data is None or hashlib.sha256(data).hexdigest() != digest:
        return False
    config = json.loads(data)
    listener, = config["listeners"]
    return (config["allow-lan"] is False and config["bind-address"] == "127.0.0.1"
            and config["external-controller-unix"] == str(controller)
            and (config["port"], listener["port"]) == ports
            and listener["listen"] == "127.0.0.1" and listener["type"] == "http"
            and listener["name"] == "jarvis-check" and listener["proxy"] == "JarvisTest"
            and config["rules"] == ["IN-NAME,jarvis-check,JarvisTest", "MATCH,JarvisLive"])


def _load(directory, digest, now):
    clean = {"sha256": digest, "state": {}}
    for name in ("health.json", "health-shadow.json"):
        raw = _read(directory / name)
        if raw is None:
            continue
        try:
            item = json.loads(raw)
            if item["sha256"] != digest:
                return clean
            if (isinstance(item["state"], dict) and item["status"] in _STATUSES
                    and type(item["updated"]) is int and item["updated"] >= 0
                    and type(item.get("attempt", 0)) is int and item.get("attempt", 0) >= 0
                    and (item["status"] != "local_failure" or "misses" in item)
                    and type(item.get("misses", 0)) is int
                    and 0 <= item.get("misses", 0) <= 2):
                if name == "health.json" or 0 <= now - item["updated"] <= 300:
                    return item
        except (ValueError, TypeError, KeyError, RecursionError):
            pass
        # Both copies invalid: observe the live selectors, never replay old
        # intentions, and observe a full cooldown before any local restart.
        clean["attempt"] = now
    return clean


def _run(home, now):
    directory, network = home / _STORE, home / _NETWORK
    config, controller = network / "config.yaml", network / "guard.sock"
    digest, ports = _meta(directory)
    health = _load(directory, digest, now)

    def record(status, **updates):
        if status not in _STATUSES:
            status = "unknown"
        value = dict(health, **updates, status=status, updated=now)
        data = json.dumps(value, allow_nan=False).encode()
        # Invalidate the previous shadow *before* replacing the primary so
        # that a crash cannot leave an older confirmed switch as a fallback.
        shadow = directory / "health-shadow.json"
        atomic_write(shadow, b"{}")
        atomic_write(directory / "health.json", data)
        health.update(value)
        atomic_write(shadow, data)
        return status

    def repair(operation, before):
        # Persist the cooldown before touching systemd, even on a failed start.
        attempt = health.get("attempt", 0)
        if attempt and now - attempt < 300:
            return record("cooldown", attempt=min(attempt, now), misses=0)
        def unchanged():
            return (_unit(home) == (unit, pid) and _meta(directory) == (digest, ports)
                    and not any(_ports(*ports)) and _read(config) == before
                    and (operation != "try-restart" or (_owned(home, pid) == owner and _idle(pid))))

        if not unchanged():
            return record("changed", misses=0)
        action = {"start": "starting", "try-restart": "restarting", "restore": "restored"}[operation]
        record(action, attempt=now, misses=0)
        if not unchanged():
            return record("changed")
        if before != good:
            atomic_write(config, good)
        if read_bytes(config) != good or _unit(home) != (unit, pid):
            return record("changed")
        if operation != "restore":
            _system(operation)
        return action

    unit, pid = _unit(home)
    current = _read(config)
    if unit in ("inactive", "failed", "auto-restart") and pid == 0:
        if any(_ports(*ports)):
            return record("occupied", misses=0)
        if _managed(current, digest, ports, controller):
            if unit == "auto-restart":
                return record("waiting", misses=0)
            good = current
            if not _validate(config):
                return record("config_changed", misses=0)
            return repair("start", current)
        good = read_bytes(directory / "last-good.json")
        if not _managed(good, digest, ports, controller):
            return record("config_changed", misses=0)
        # A different configuration may belong to an administrator. Only a
        # missing/empty file or a rejected, exact truncation is recoverable.
        if current and (not good.startswith(current) or _validate(config)):
            return record("config_changed", misses=0)
        if not _validate(directory / "last-good.json"):
            return record("config_changed", misses=0)
        # During auto-restart systemd owns the next launch.
        return repair("restore" if unit == "auto-restart" else "start", current)

    if unit != "active" or pid <= 1:
        return record("waiting", misses=0)
    if not _managed(current, digest, ports, controller):
        return record("config_changed", misses=0)
    good = current
    owner = _owned(home, pid)
    listeners = _ports(*ports)
    control = Control(controller)
    try:
        control.read("JarvisLive")
    except RuntimeError:
        # Three consecutive local failures on one process. An unreachable
        # upstream, or even a broken selector alone, never causes a restart.
        misses = 0
        if not any(listeners):
            misses = 1
            if (health.get("status") == "local_failure" and health.get("owner") == owner
                    and 25 <= now - health["updated"] <= 180):
                misses += health["misses"]
            if misses >= 3:
                return repair("try-restart", current)
        return record("local_failure", owner=owner, misses=misses)
    if not all(listeners) or not _listening(pid, *ports):
        return record("local_failure", misses=0)

    def save(state):
        record(state["status"], state=state, owner=owner, misses=0)

    try:
        result = tick(health["state"], now, control, lambda test: probe(ports[int(test)]), save,
                      screen=lambda slot: probe(ports[1], slot=slot))
    except Exception:
        # Keep a possibly pending selection journal intact for the next tick.
        return record("check_failed", misses=0)
    # A fresh probe calls save() inside tick. A cached success belongs only
    # to the process it checked, even when a replacement has the same selectors.
    if result["status"] in ("healthy", "switched") and (
            health.get("owner") != owner or health.get("status") != result["status"]):
        return record("waiting", misses=0)
    if result != health["state"] or health.get("status") != result["status"]:
        save(result)
    return health["status"]


def status():
    """Read only the last recorded observation. No credentials or raw errors."""
    try:
        directory = Path.home() / _STORE
        health = _load(directory, _meta(directory)[0], int(time.time()))
        state = health["state"]
        out = {"status": health["status"] if health["status"] in _STATUSES else "unknown"}
        if type(health["updated"]) is int:
            out["updated"] = health["updated"]
        if out["status"] == state.get("status"):
            if state.get("verdict") in _VERDICTS:
                out["verdict"] = state["verdict"]
            if re.fullmatch("N[0-9]{3}", state.get("current", "")):
                out["current"] = state["current"]
            if type(state.get("count")) is int and 1 <= state["count"] <= 999:
                out["count"] = state["count"]
        return out
    except Exception:
        return {"status": "unknown"}


def main():
    """Perform one check. The timer, not a long-lived process, schedules retries."""
    try:
        home = Path.home()
        directory = home / _STORE
        private_dir(directory)
        with locked(directory / "guard.lock"):
            result = "recovered" if recover() else _run(home, int(time.time()))
    except Exception as error:
        if isinstance(error, RuntimeError) and error.args == ("busy",):
            print("busy")
            return 0
        print("unavailable")
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["status"]:
        print(json.dumps(status()))
    elif len(sys.argv) == 1:
        sys.exit(main())
    else:
        sys.exit(2)
