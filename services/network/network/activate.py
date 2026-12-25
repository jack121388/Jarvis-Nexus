"""Adopt a dedicated, idle proxy only after testing it in isolation."""

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
from typing import NoReturn, Optional
from urllib.parse import urlsplit

from .local import Control, atomic_write, locked, private_dir, read_bytes
from .pool import _host, render, sanitize
from .probe import probe


MIHOMO = "/usr/local/bin/mihomo"
_UNIT = "jarvis-network.service"
_POLICY = "proxy-server-nameserver-policy"


class _Failure(RuntimeError):
    pass


def fail(code: str) -> NoReturn:
    raise _Failure(code)


def _encode(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _optional(path):
    try:
        return read_bytes(path)
    except FileNotFoundError:
        return None


def _replace(path, expected, data):
    if _optional(path) != expected:
        fail("changed")
    if data != expected:
        atomic_write(path, data)


def _remove(path, expected):
    if read_bytes(path) != expected:
        fail("changed")
    path.unlink()
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def free_port(exclude):
    for _ in range(16):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            if port not in exclude:
                return port
    fail("no_port")


def _sandbox_owns(pid: int, ports: set[int], socket_path: Optional[Path]) -> bool:
    """Match listeners to this process, not just its network namespace."""
    if type(pid) is not int or pid <= 0 or len(ports) != (1 if socket_path is None else 2):
        return False
    proc = Path("/proc") / str(pid)
    try:
        sockets = set()
        for fd in (proc / "fd").iterdir():
            try:
                link = os.readlink(fd)
            except FileNotFoundError:
                continue
            if link.startswith("socket:["):
                sockets.add(link[8:-1].encode())
        bound = set()
        with (proc / "net/tcp").open("rb") as tcp:
            for line in tcp:
                row = line.split()
                if len(row) < 10 or row[3] != b"0A":
                    continue
                host, port = row[1].split(b":")
                number = int(port, 16)
                if number in ports and host in (b"0100007F", b"00000000"):
                    if row[9] not in sockets or host != b"0100007F":
                        return False
                    bound.add(number)
        if bound != ports:
            return False
        if socket_path is None:
            return True
        with (proc / "net/unix").open("rb") as unix:
            for line in unix:
                row = line.rstrip(b"\n").split(None, 7)
                if len(row) == 8 and row[7] == os.fsencode(socket_path) and row[3] == b"00010000":
                    return row[6] in sockets
    except (OSError, ValueError):
        pass
    return False


def checked(config: dict, state: Path, expected: str = "N001") -> None:
    """Exercise a disposable copy. Neither the validator nor the proxy sees live paths."""
    with tempfile.TemporaryDirectory(prefix="try-", dir=state) as name:
        folder = Path(name)
        ctl = folder / "c.sock"
        if len(os.fsencode(ctl)) > 107:
            fail("sandbox_unavailable")
        trial = copy.deepcopy(config)
        avoid = {config["port"], config["listeners"][0]["port"]}
        port = trial["port"] = free_port(avoid)
        test = trial["listeners"][0]["port"] = free_port(avoid | {port})
        trial["external-controller-unix"] = str(ctl)
        path = folder / "config.yaml"
        atomic_write(path, _encode(trial))
        args = ["-d", name, "-f", str(path)]
        opts = dict(cwd=name, env={"HOME": name, "PATH": "/usr/bin:/bin"},
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            result = subprocess.run([MIHOMO, "-t", *args], timeout=15, **opts)
        except (OSError, subprocess.TimeoutExpired):
            fail("sandbox_unavailable")
        if result.returncode:
            fail("invalid_config")
        try:
            process = subprocess.Popen(
                ["/usr/bin/setpriv", "--pdeathsig", "KILL", "--", MIHOMO, *args], **opts)
        except OSError:
            fail("sandbox_unavailable")
        try:
            end = time.monotonic() + 8
            while not _sandbox_owns(process.pid, {port, test}, ctl):
                if process.poll() is not None or time.monotonic() >= end:
                    fail("sandbox_unavailable")
                time.sleep(0.1)
            control = Control(ctl)
            nodes = [node["name"] for node in trial["proxies"]]
            if any(control.read(group) != ("N001", nodes) for group in ("JarvisLive", "JarvisTest")):
                fail("sandbox_selection")
            if expected != "N001":
                control.select("JarvisLive", expected)
            if control.read("JarvisLive") != (expected, nodes):
                fail("sandbox_selection")
            if probe(port) != "ok":
                fail("sandbox_probe")
            if (process.poll() is not None or not _sandbox_owns(process.pid, {port, test}, ctl)
                    or control.read("JarvisLive") != (expected, nodes)):
                fail("sandbox_changed")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)


def _system(*args):
    result = subprocess.run(
        ["/usr/bin/systemctl", "--user", *args, _UNIT], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25,
    )
    if result.returncode:
        fail("service")
    return result.stdout.strip()


def _restart():
    _system("restart")


def _owner(ports, allow_stopped=False):
    # Use the same unit identity and process checks as the periodic repair job.
    from .service import _owned, _ports, _sockets, _unit

    home = Path.home()
    state, pid = _unit(home)
    if allow_stopped and state in ("inactive", "failed") and pid == 0:
        listeners = sorted(ports - {0})
        if len(listeners) != 2 or any(_ports(*listeners)):
            fail("busy")
        return ""
    if allow_stopped and state == "auto-restart" and pid == 0:
        return None  # systemd already owns the next launch
    if state != "active":
        fail("busy")
    owner = _owned(home, pid)
    for address, status in _sockets(pid, ("tcp", "tcp6")):
        if status in ("01", "02", "03") and int(address.rpartition(":")[2], 16) in ports:
            fail("busy")
    return owner


def _cache_clear(folder):
    # Never mutate or copy the service's database. A previous selection under
    # this name would make the first activation's default ambiguous.
    try:
        return b"JarvisLive" not in read_bytes(folder / "cache.db", 16 * 1024 * 1024)
    except FileNotFoundError:
        return True


def _live(folder: Path, port: int, test: int, expected: str, count: int) -> str:
    control = folder / "guard.sock" if test else None
    ports = {port, test} if test else {port}
    deadline = time.monotonic() + 8
    while True:
        pid = int(_system("show", "--property=MainPID", "--value"))
        proc = Path("/proc") / str(pid)
        if pid > 0 and proc.stat().st_uid == os.geteuid() and (proc / "exe").samefile(MIHOMO):
            if _sandbox_owns(pid, ports, control):
                break
        if time.monotonic() >= deadline:
            fail("service")
        time.sleep(0.2)
    if not test:
        return "N001"
    current, nodes = Control(control).read("JarvisLive")
    if (nodes != [f"N{i:03d}" for i in range(1, count + 1)]
            or Control(control).read("JarvisTest")[1] != nodes or expected and current != expected):
        fail("selection")
    return current


def _paths():
    return (Path.home() / ".config/jarvis/network",
            Path.home() / ".local/state/jarvis-network")


def _meta(digest, port, test):
    if not test:
        return None
    return _encode(dict(sha256=digest, port=port, test_port=test))


def _before(state, digest):
    return state / ("before-" + digest + ".yaml")


def _old_ready(folder, port, old, new, count):
    try:
        if not old:
            pid = int(_system("show", "--property=MainPID", "--value"))
            if _sandbox_owns(pid, {port, new}, folder / "guard.sock"):
                return False
        # A lost selection can be repaired without another restart.
        _live(folder, port, old, "", count)
        return True
    except Exception:
        return False


def _verify_backup(data, backup, folder):
    from .service import _managed

    ports = data["port"], data["old"]
    if (not data["old"] or not _managed(backup, data["before"], ports, folder / "guard.sock")
            or [node["name"] for node in json.loads(backup)["proxies"]] !=
            [f"N{i:03d}" for i in range(1, data["count"] + 1)]):
        fail("changed")


def recover() -> bool:
    """Under guard.lock, undo an interrupted installation without touching unknown edits."""
    folder, state = _paths()
    journal = state / "activation.json"
    record = _optional(journal)
    if record is None:
        return False
    data = json.loads(record)
    before, after = data["before"], data["after"]
    port, old, new = data["port"], data["old"], data["new"]
    expected, count = data["expected"], data["count"]
    if (not all(re.fullmatch("[0-9a-f]{64}", value) for value in (before, after))
            or before == after or any(type(p) is not int or not 0 < p <= 65535
                                      for p in (port, old or port, new))
            or type(old) is not int or type(count) is not int or not 1 <= count <= 256
            or not re.fullmatch("N[0-9]{3}", expected) or not 1 <= int(expected[1:]) <= count):
        fail("invalid_journal")

    config = folder / "config.yaml"
    archive = _before(state, before)
    backup = read_bytes(archive)
    raw = _optional(config)
    good = state / "last-good.json"
    meta = state / "meta.json"
    old_meta, new_meta = _meta(before, port, old), _meta(after, port, new)
    saved, info = _optional(good), _optional(meta)
    if (_digest(backup) != before or info not in (old_meta, new_meta)
            or (saved != (backup if old else None)
                and (saved is None or _digest(saved) != after))):
        fail("changed")
    ports = {port, new, old}
    owner = _owner(ports, allow_stopped=True)

    def check_files():
        if (read_bytes(archive) != backup or read_bytes(journal) != record
                or _optional(good) != saved or _optional(meta) != info):
            fail("changed")

    def cooldown(key):
        now = int(time.time())
        if key in data and now - data[key] < 300:
            # Rebase a future deadline once after a backward clock adjustment.
            if now < data[key]:
                _replace(journal, record, _encode({**data, key: now}))
            fail("cooldown")
        return now

    if raw is None or _digest(raw) not in (before, after):
        # A pending journal takes precedence over normal timer repairs. Apply
        # the same damage checks here, but only to a stopped, managed service.
        from .service import _validate

        if owner != "" or not old or (raw and (not backup.startswith(raw) or _validate(config))):
            fail("changed")
        cooldown("repair")
        _verify_backup(data, backup, folder)
        if not _validate(archive) or _owner(ports, allow_stopped=True) != "":
            fail("changed")
        check_files()
    _replace(config, raw, backup)
    # A resolver-only update keeps the same ports and selectors. They cannot
    # distinguish the original process from one running the rejected config.
    # After an interrupted repair, a new process has read the restored file.
    if owner is None:
        fail("busy")  # Wait for systemd's auto-restart to settle.
    reloaded = raw == backup and "repair_owner" in data and owner != data["repair_owner"]
    uncertain = old and owner != data.get("owner") and not reloaded
    restart = not owner or uncertain or not _old_ready(folder, port, old, new, count)
    if restart:
        data.update(repair=cooldown("repair"), repair_owner=owner)
        updated = _encode(data)
        _replace(journal, record, updated)
        record = updated
        if _owner(ports, allow_stopped=True) != owner or read_bytes(config) != backup:
            fail("changed")
        _restart()
    current = _live(folder, port, old, "", count)
    if old:
        active = _owner(ports)
        if (restart and active == owner) or (not restart and active != owner):
            fail("changed")
        if current != expected:
            # A restarted proxy may have lost its selection cache. Never
            # overwrite a selection made on the original running instance.
            if not (restart or reloaded):
                fail("changed")
            _verify_backup(data, backup, folder)
            updated = _encode(dict(data, selection_attempt=cooldown("selection_attempt")))
            _replace(journal, record, updated)
            record = updated
            _live(folder, port, old, current, count)
            check_files()
            if _owner(ports) != active or read_bytes(config) != backup:
                fail("changed")
            Control(folder / "guard.sock").select("JarvisLive", expected)
            _live(folder, port, old, expected, count)
            if _owner(ports) != active:
                fail("changed")
    check_files()
    if read_bytes(config) != backup:
        fail("changed")
    for path, actual, previous in ((good, saved, backup if old else None), (meta, info, old_meta)):
        if previous is None and actual is not None:
            # Only a file created by this unfinished first adoption can reach this branch.
            _remove(path, actual)
        else:
            _replace(path, actual, previous)
    if read_bytes(config) != backup:
        fail("changed")
    _remove(journal, record)
    return True


def _first(config, folder):
    keys = {"allow-lan", "bind-address", "dns", "ipv6", "log-level", "mode",
            "port", "proxies", "rules", "tun"}
    allowed = {"ip-version", "name", "obfs", "obfs-password", "password", "port", "server",
               "skip-cert-verify", "sni", "type"}
    if (set(config) - keys or config.get("allow-lan", False) is not False
            or config.get("bind-address", "127.0.0.1") != "127.0.0.1"
            or config.get("ipv6", False) is not False or config.get("mode") != "rule"
            or config.get("tun", {}) not in ({}, {"enable": False})
            or os.path.lexists(folder / "guard.sock") or len(config["proxies"]) != 1):
        fail("unsupported_config")
    node = config["proxies"][0]
    original = sanitize([node])
    if (not original or set(node) - allowed or node["type"] != "hysteria2"
            or not isinstance(node.get("name"), str) or not node["name"]
            or config.get("rules") != ["MATCH," + node["name"]]):
        fail("unsupported_config")
    return original


def _dns(config, *, managed=False):
    # Preserve only the dedicated service's local resolver settings.
    dns = config.get("dns", {})
    keys = {"enable", "ipv6", "default-nameserver", "nameserver",
            "proxy-server-nameserver", "enhanced-mode"}
    if managed:
        keys.add(_POLICY)
    if not isinstance(dns, dict) or set(dns) - keys:
        fail("unsupported_dns")
    if (dns.get("enhanced-mode", "redir-host") != "redir-host"
            or any(type(dns[k]) is not bool for k in ("enable", "ipv6") if k in dns)):
        fail("unsupported_dns")
    for key in ("default-nameserver", "nameserver", "proxy-server-nameserver"):
        entries = dns.get(key, [])
        if (not isinstance(entries, list) or len(entries) > 16
                or any(not isinstance(item, str) or not re.fullmatch(
                    r"(?:[0-9.]+|https://[a-zA-Z0-9.-]+(?::[0-9]+)?(?:/[a-zA-Z0-9._/-]*)?)",
                    item) for item in entries)):
            fail("unsupported_dns")
    return dns


def _resolver_map(pairs):
    rules = dict(pairs)
    if (not 1 <= len(rules) <= 32 or len(rules) != len(pairs)
            or any(type(v) is not str for v in rules.values())):
        fail("invalid_resolvers")
    return rules


def _resolver_policy(dns, nodes, raw):
    # Only an administrator's separate private file may add exact node rules.
    if raw is None and _POLICY not in dns:
        return dns
    servers = {node["server"] for node in nodes}
    existing = dns.get(_POLICY, {})
    defaults = dns.get("proxy-server-nameserver")
    if not defaults or type(existing) is not dict:
        fail("invalid_resolvers")
    rules = existing.copy()
    try:
        for item in defaults:
            if item.startswith("https://"):
                url = urlsplit(item)
                if url.port == 0:
                    fail("invalid_resolvers")
                host = _host(url.hostname)
            else:
                host = _host(item)
            if host in servers:
                fail("invalid_resolvers")
        if raw is not None:
            if len(raw) > 32768:
                fail("invalid_resolvers")
            more = json.loads(raw.decode("utf-8"), object_pairs_hook=_resolver_map)
            if type(more) is not dict:
                fail("invalid_resolvers")
            for name, address in more.items():
                if rules.setdefault(name, [address]) != [address]:
                    fail("resolver_conflict")
        if not 1 <= len(rules) <= 32:
            fail("invalid_resolvers")
        for name, values in rules.items():
            if (name not in servers or ":" in name or re.fullmatch(r"[0-9.]+", name)
                    or _host(name) != name
                    or type(values) is not list or len(values) != 1 or type(values[0]) is not str):
                fail("invalid_resolvers")
            host, _, port = values[0].partition(":")
            if (not re.fullmatch(r"[1-9][0-9]{0,4}", port) or int(port) > 65535
                    or _host(host) != host or host in servers):
                fail("invalid_resolvers")
    except (ValueError, RecursionError):
        fail("invalid_resolvers")
    return {**dns, _POLICY: rules}


def _merge(nodes, extra, dns):
    # The original single-node setup pinned the first route to IPv4. Match
    # its unpinned source record again on reimport without changing its slot.
    first = nodes[0]
    if (dns.get("ipv6") is False and first["type"] == "hysteria2"
            and first.get("ip-version") == "ipv4"):
        source = first.copy()
        del source["ip-version"]
        extra = [item for item in extra if type(item) is not dict
                 or dict(item, name=first["name"]) != source]
    return sanitize(nodes + extra)


def _activate(apply):
    folder, state = _paths()
    config = folder / "config.yaml"
    journal = state / "activation.json"
    if _optional(journal) is not None:
        fail("recovery_required")
    raw = read_bytes(config)
    before = _digest(raw)
    meta, good = state / "meta.json", state / "last-good.json"
    info = _optional(meta)
    if info is None:
        import yaml
        previous = yaml.safe_load(raw)
        nodes, old = _first(previous, folder), 0
    else:
        previous = json.loads(raw)
        nodes = previous["proxies"]
        old = json.loads(info)["test_port"]
        if (type(old) is not int or not 1 <= old <= 65535
                or info != _meta(before, previous["port"], old) or sanitize(nodes) != nodes):
            fail("unmanaged")
    if _optional(good) != (raw if old else None):
        fail("unmanaged")
    port = previous["port"]
    if type(port) is not int or not 1 <= port <= 65535:
        fail("unsupported_config")
    count = len(nodes)
    owner = _owner({port, old}) if apply else None
    current = _live(folder, port, old, "", count)
    if old:
        health = json.loads(read_bytes(state / "health.json"))
        check = health["state"]
        now = int(time.time())
        if (health["sha256"] != before or "pending" in check or check.get("verdict") != "ok"
                or (apply and health.get("owner") != owner)
                or health.get("status") not in ("healthy", "switched")
                or check.get("status") != health["status"]
                or any(type(t) is not int or not 0 <= now - t <= 300
                       for t in (health.get("updated"), check.get("checked")))
                or check.get("current") != current or check.get("count") != count):
            fail("unconfirmed")
    elif not _cache_clear(folder):
        fail("ambiguous_cache")

    # Append only. Reusing an existing name for a different endpoint could
    # redirect the last selected route when Mihomo reopens its selection cache.
    incoming = state / "incoming.json"
    staged = _optional(incoming)
    extra = json.loads(staged)["proxies"] if staged is not None else []
    dns = _dns(previous, managed=bool(old))
    merged = _merge(nodes, extra, dns)
    if merged[:count] != nodes or len(merged) < count or (extra and not sanitize(extra)):
        fail("invalid_pool")
    resolver_path = state / "node-resolvers.json"
    resolvers = _optional(resolver_path)
    dns = _resolver_policy(dns, merged, resolvers)
    test = old or free_port({port})
    candidate = render(merged, port, test, str(folder / "guard.sock"))
    if "dns" in previous:
        candidate["dns"] = dns
    payload = _encode(candidate)
    if len(payload) > 4194304:
        fail("too_large")
    checked(candidate, state, current)
    after = _digest(payload)
    if (_optional(incoming) != staged or _optional(resolver_path) != resolvers
            or read_bytes(config) != raw or _optional(meta) != info
            or _optional(good) != (raw if old else None)
            or _live(folder, port, old, current, count) != current):
        fail("changed")
    if not apply or after == before:
        return {"ok": True, "status": "unchanged" if apply else "checked", "count": len(merged)}

    backup = _before(state, before)
    if _optional(backup) != raw:
        _replace(backup, None, raw)
    record = _encode(dict(before=before, after=after, port=port, old=old,
                          new=test, expected=current, count=count, owner=owner))
    ports = {port, old, test}
    if (_owner(ports) != owner or (not old and not _cache_clear(folder))
            or _optional(resolver_path) != resolvers):
        fail("changed")
    _replace(journal, None, record)
    try:
        _replace(config, raw, payload)
        if (_owner(ports) != owner or read_bytes(config) != payload
                or _optional(resolver_path) != resolvers):
            fail("changed")
        _restart()
        _live(folder, port, test, current, len(merged))
        if probe(port) != "ok":
            fail("live_probe")
        _live(folder, port, test, current, len(merged))
        if read_bytes(config) != payload or _optional(resolver_path) != resolvers:
            fail("changed")
        _replace(good, raw if old else None, payload)
        _replace(meta, info, _meta(after, port, test))
        if (read_bytes(config) != payload or read_bytes(good) != payload
                or read_bytes(meta) != _meta(after, port, test)
                or _optional(resolver_path) != resolvers):
            fail("changed")
        _remove(journal, record)
    except (Exception, KeyboardInterrupt):
        try:
            restored = recover()
        except Exception:
            fail("recovery_required")
        fail("rolled_back" if restored else "commit_uncertain")
    return {"ok": True, "status": "activated", "count": len(merged)}


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    try:
        if args not in ([], ["--apply"], ["--recover"]):
            fail("arguments")
        _, state = _paths()
        private_dir(state)
        with locked(state / "guard.lock"):
            if args == ["--recover"]:
                result = {"ok": True, "status": "recovered" if recover() else "idle"}
            else:
                result = _activate(bool(args))
    except _Failure as error:
        result = {"ok": False, "error": str(error)}
    except Exception as error:
        code = "busy" if isinstance(error, RuntimeError) and error.args == ("busy",) else "unavailable"
        result = {"ok": False, "error": code}
    print(_encode(result).decode())
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
