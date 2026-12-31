"""Isolated Python helper sent with the pinned server archive over one verified SSH session."""

SCRIPT = r'''"""Replace only a wizard-managed runtime. Run as the SSH user with python3 -IB."""
from contextlib import ExitStack, closing, contextmanager, nullcontext
from collections import namedtuple
import ctypes
import errno
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import select
import shutil
import signal
import socket
import sqlite3
import ssl
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time


HOME = Path.home()
BASE = HOME / ".local/lib/jarvis-server"
LIVE = BASE / "runtime"
JOURNAL = BASE / "upgrade.json"
UNIT = "jarvis-server.service"
FRAGMENT = HOME / ".config/systemd/user" / UNIT
UNIT_HASH = "92860fba34123baa37c47c758642d872322ac9e4d079d48921877547e2df9864"
CONFIG = HOME / ".config/jarvis"
LINK = CONFIG / "link"
REGISTRY = CONFIG / "server.json"
DATA = HOME / ".local/share/jarvis"
LEASE = DATA / ".server.lock"
MOBILE = ("dingtalk", "weixin")
ARCHIVE = Path.cwd() / "Jarvis-Server-Linux.tar.gz"
# For each supported prior release, pin the public installer tree, including
# its .release file. Recompressing the tar with another zlib is not portable.
PREVIOUS = {
    "2.4.0": "81fd8482ebaa9b8648cb50079c918aae72ee7d53d282d28a6e05b8d2f417b8fb",
    "2.5.0": "6148e559f082ca78871344f9105bfdb55c9d3071eac060176f6f63cd996aa131",
    "2.6.0": "d23b06f44a412bc64558330a5b3b5a57a8620ad26b1ad91c6e87d4803911e8d5",
    "2.7.0": "93166d1b6df291bb4576c7d1323b634529081d3fa0fab14725666e5c0430305e",
    "2.8.0": "d3fb369f7f6ea5a3023b12e9fcdee2a80d6cb5b5a61b0fa8731a6da9344214da",
    "2.9.0": "f4f664d8953e03590006defcad02b9ed7c3e104aa0d8daee374dac5b80b513aa",
    "2.10.0": "25f8c9e961d44372e7c18c4fce54be39463215f6005d7c599672a654af7bd208",
    "2.11.0": "a730e3351076a172e3145d77f72d2801a5a926580544fe1c7dcce497c973d902",
    "2.12.0": "63e01373aa11849c180a16c24b56e064219fb19888f81f391d83536aeca4c453",
    "2.13.0": "dcd57f01cd294665100a4879f75356864a0acfcb3779bc8c55bfba4d30ae21b9",
    "2.14.0": "e7900c7d915ef43d987c7d9a507984173958b7ad9aa3539b08df372a087bcebc",
    "2.15.0": "6c1c0cc382d404acc814d0e08f3e9285f3cc8e44f12d9358fe7e005ee9d31765",
    "2.16.0": "4b40b4d17286a470e3a64c4dced8103752b489a2879dd727263b0628926120c7",
    "2.17.0": "a91dc58875359e0598723b31e69318b60ae82537ac397f3f45e977dfbd09c2a1",
    "2.18.0": "45620aa10b3cd02b42a6b9386dff2be5e60dc2f5d5d1f502b0d0358c606bac0d",
    "2.19.0": "df7801b8a895d3ce897d610892a937adec588eb51f87355c5514ce732897f4a1",
    "2.20.0": "dd086ee838bbd09485f12657e58a18d32e64768f969a1a9446949c80e8de099b",
    "2.21.0": "994f31eba356c237eb56c683283fab4319c81e91fcf6a60d9ab4c63f204ffbae",
}
Release = namedtuple("Release", "version tree build")
HEX = re.compile("[a-f0-9]{64}")
NUMBER = re.compile(r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}")
MODULE = re.compile(r"jarvis/(?!desktop/)(?:[A-Za-z_]\w*/)*[A-Za-z_]\w*\.py", re.ASCII)
PEERS = {"jarvis/crossdesk/crossdesk-engine-x86_64": 62,
         "jarvis/crossdesk/crossdesk-engine-aarch64": 183}
EXTRAS = {"pyproject.toml", "LICENSE", "jarvis/crossdesk/NOTICE.txt"}
REQUIRED = PEERS.keys() | EXTRAS | {
    "jarvis/__init__.py", "jarvis/server/__main__.py", "jarvis/server/api.py",
    "jarvis/server/setup.py", "jarvis/server/enrollment.py", "jarvis/server/turn_setup.py",
    "jarvis/server/conversations/agents.py", "jarvis/server/resource_bridge.py",
    "jarvis/link/secure.py", "jarvis/link/session.py", "jarvis/link/channels.py",
}
MAX_BYTES = 56 << 20


class Refused(Exception):
    pass


def require(value, code="existing"):
    if not value:
        raise Refused(code)


def unique(items):
    data = dict(items)
    if len(items) != len(data):
        raise ValueError
    return data


def sha(data):
    return hashlib.sha256(data).hexdigest()


def info(path, *, folder=False, private=True):
    entry = path.lstat()
    kind = stat.S_ISDIR(entry.st_mode) if folder else (
        stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1)
    require(kind and entry.st_uid == os.geteuid() and path.resolve(strict=True) == path
            and not entry.st_mode & (0o077 if private else 0o022))
    return entry


def stamp(entry):
    return (entry.st_dev, entry.st_ino, entry.st_ctime_ns, entry.st_mtime_ns, entry.st_size)


def read(path, limit, *, private=True):
    entry = info(path, private=private)
    require(0 < entry.st_size <= limit)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        require(stamp(entry) == stamp(os.fstat(stream.fileno())))
        data = stream.read(entry.st_size + 1)
    require(len(data) == entry.st_size and stamp(entry) == stamp(info(path, private=private)))
    return data


def write(path, data, executable=False):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fchmod(stream.fileno(), 0o700 if executable else 0o600)
        os.fsync(stream.fileno())


def sync(folder):
    handle = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


@contextmanager
def exclusive(*paths):
    # Bootstrap, registration, TURN setup and the running server already
    # own these locks. Don't create or replace a missing lock.
    with ExitStack() as stack:
        for path in paths:
            directory = path != LEASE
            expected = info(path, folder=directory, private=path != CONFIG)
            flags = os.O_RDONLY | os.O_DIRECTORY if directory else os.O_RDWR
            fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            require(os.path.samestat(expected, os.fstat(fd))
                    and os.path.samestat(expected, info(path, folder=directory, private=path != CONFIG)))
        yield


def number(version):
    require(type(version) is str and NUMBER.fullmatch(version), "version")
    return tuple(map(int, version.split(".")))


def limit(name):
    return 24 << 20 if name in PEERS else 8_000_000


def allowed(name):
    return name in EXTRAS or name in PEERS or MODULE.fullmatch(name)


def identity(files, directories):
    require(REQUIRED <= files.keys() and HEX.fullmatch(files[".release"].decode("ascii")))
    require(directories == {p.as_posix() for k in files for p in Path(k).parents if p.parts})
    versions = re.findall(rb'(?m)^version = "([0-9.]+)"$', files["pyproject.toml"])
    require(len(versions) == 1 and b'\n[project]\nname = "jarvis-server"\n' in files["pyproject.toml"]
            and re.findall(rb'(?m)^__version__ = "([0-9.]+)"$', files["jarvis/__init__.py"]) == versions)
    version = versions[0].decode("ascii")
    number(version)
    tree = hashlib.sha256()
    modules = {}
    for name in sorted(directories | files.keys()):
        tree.update(name.encode("ascii") + b"\0")
        if name in directories:
            tree.update(b"D")
            continue
        digest = hashlib.sha256(files[name]).digest()
        tree.update(b"F" + digest)
        if name.endswith(".py") and name != "jarvis/__init__.py":
            relative = name.removeprefix("jarvis/server/") if name.startswith("jarvis/server/") else (
                "../" + name.removeprefix("jarvis/"))
            modules[relative] = digest
    # Same module set and framing as /api/state's X-Jarvis-Build.
    build = hashlib.sha256()
    for name, digest in sorted(modules.items()):
        build.update(name.encode("ascii") + b"\0" + digest)
    return Release(version, tree.hexdigest(), build.hexdigest()[:24])


def inspect_tree(root):
    pending = [root]
    directories, files = set(), {}
    total = 0
    while pending:
        folder = pending.pop()
        info(folder, folder=True)
        for path in folder.iterdir():
            name = path.relative_to(root).as_posix()
            require(len(name) < 256 and len(files) + len(directories) < 1024)
            if stat.S_ISDIR(path.lstat().st_mode):
                directories.add(name)
                pending.append(path)
                continue
            require(name == ".release" or allowed(name))
            mode = 0o700 if name in PEERS else 0o600
            require(stat.S_IMODE(info(path).st_mode) == mode)
            files[name] = read(path, limit(name))
            total += len(files[name])
            require(total <= MAX_BYTES + 64)
    return identity(files, directories)


def unpack(digest, version):
    try:
        raw = read(ARCHIVE, MAX_BYTES + (1 << 20))
        require(HEX.fullmatch(digest) and sha(raw) == digest)
        total = 0
        files = {}
        last = ""
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            for item in archive:
                name = item.name.removeprefix("Jarvis/")
                require(item.name == "Jarvis/" + name and last < name and len(files) < 768
                        and allowed(name) and item.type == tarfile.REGTYPE and not item.issparse()
                        and not (item.linkname or item.pax_headers or item.uid or item.gid
                                 or item.uname or item.gname or item.mtime)
                        and item.mode == (0o755 if name in PEERS else 0o644)
                        and 0 < item.size <= limit(name))
                last = name
                total += item.size
                require(total <= MAX_BYTES)
                with archive.extractfile(item) as stream:
                    body = stream.read(item.size + 1)
                require(len(body) == item.size)
                if name.endswith(".py"):
                    compile(body, name, "exec", dont_inherit=True)
                if name in PEERS:
                    require(body[:6] == b"\x7fELF\x02\x01"
                            and int.from_bytes(body[18:20], "little") == PEERS[name])
                files[name] = body
        files[".release"] = digest.encode("ascii")
        directories = {p.as_posix() for k in files for p in Path(k).parents if p.parts}
        release = identity(files, directories)
        require(release.version == version)
        return release, files, directories
    except Exception:
        raise Refused("package") from None


def stage(root, files, directories, expected):
    for name in sorted(directories):
        (root / name).mkdir(mode=0o700)
    for name, body in files.items():
        write(root / name, body, name in PEERS)
    for name in sorted(directories, reverse=True):
        sync(root / name)
    sync(root)
    sync(BASE)
    require(inspect_tree(root) == expected, "package")


def ctl(*args, system=False, timeout=6):
    env = dict(PATH="/usr/bin:/bin", LC_ALL="C", SYSTEMD_COLORS="0",
               XDG_RUNTIME_DIR="/run/user/" + str(os.getuid()))
    proc = subprocess.run(["/usr/bin/systemctl", "--no-pager", "--no-ask-password",
                           "--system" if system else "--user", *args], cwd="/", env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=timeout)
    require(proc.returncode == 0 and len(proc.stdout) < 16384, "service")
    return proc.stdout.decode("utf-8").strip()


def unit():
    require(sha(read(FRAGMENT, 4096, private=False)) == UNIT_HASH)
    fields = ("Id,LoadState,SubState,ActiveState,MainPID,FragmentPath,"
              "DropInPaths,WorkingDirectory,NeedDaemonReload")
    rows = ctl("show", "--all", "--property=" + fields, UNIT)
    data = unique([row.split("=", 1) for row in rows.splitlines()])
    require(data.keys() == set(fields.split(",")) and data["Id"] == UNIT
            and data["LoadState"] == "loaded" and not data["DropInPaths"]
            and data["NeedDaemonReload"] == "no" and data["WorkingDirectory"] == str(LIVE)
            and data["FragmentPath"] == str(FRAGMENT))
    return int(data["MainPID"]), data["ActiveState"], data["SubState"]


def layout():
    require(sys.platform == "linux" and os.getuid() == os.geteuid() != 0
            and HOME == Path(pwd.getpwuid(os.getuid()).pw_dir))
    release = Path("/etc/os-release").read_text(encoding="utf-8")
    ubuntu = re.search(r'(?m)^VERSION_ID="?([0-9]+)\.([0-9]+)"?$', release)
    require(re.search(r'(?m)^ID="?ubuntu"?$', release) and ubuntu
            and tuple(map(int, ubuntu.groups())) >= (22, 4))
    for directory in (HOME, HOME / ".config", FRAGMENT.parent.parent, FRAGMENT.parent,
                      HOME / ".local", BASE.parent, DATA.parent, CONFIG):
        info(directory, folder=True, private=False)
    for directory in (BASE, LIVE, DATA, LINK):
        info(directory, folder=True)
    require(BASE.stat().st_dev == LIVE.stat().st_dev and hasattr(ctypes.CDLL(None), "renameat2"))
    info(LEASE)
    info(REGISTRY)
    for system, name in ((True, UNIT), (True, "jarvis.service"), (False, "jarvis.service")):
        require(ctl("show", "-p", "LoadState", "--value", name, system=system) == "not-found")
    return unit()


def registry(request):
    try:
        raw = read(REGISTRY, 128 << 10)
        data = json.loads(raw, object_pairs_hook=unique)
        require(type(data) is dict and not data.keys() - {
            "version", "ip", "port", "server", "devices", "ice", "management"})
        require(type(data["version"]) is int and data["version"] == 2
                and data["ip"] in ("0.0.0.0", "127.0.0.1") and type(data["port"]) is int
                and 1 <= data["port"] <= 65535 and data["server"] == request["server"]
                and type(data["devices"]) is list and 1 <= len(data["devices"]) <= 2)
        found = {data["server"]}
        for device in data["devices"]:
            require(set(device) == {"id", "install", "fingerprint"}
                    and device["id"] in ("windows", "mac")
                    and re.fullmatch("[0-9a-f]{32}", device["install"])
                    and HEX.fullmatch(device["fingerprint"]) and not found.intersection(device.values()))
            found.update(device.values())
        require({k: request[k] for k in ("id", "install", "fingerprint")} in data["devices"])
        leaf = ssl.PEM_cert_to_DER_cert(read(LINK / "server.pem", 8192).decode("ascii"))
        require(sha(leaf) == request["server"])
        return data["ip"], data["port"], data["server"]
    except Exception:
        raise Refused("identity") from None


def seal():
    # Ownership and generation only. No private keys, provider records,
    # mobile credentials, chat contents or artifact payloads go in a receipt.
    required = [REGISTRY, FRAGMENT, *(LINK / n for n in (
        "ca.key", "ca.pem", "server.key", "server.pem", "turn.json", "turn.secret"))]
    optional = ("server.json.linux-viewer", "server.json.desktop-hosts", "linux-desktop.enabled",
                "mobile-downloads.json", "weixin.json", "dingtalk.json")
    required.extend(CONFIG / n for n in optional if os.path.lexists(CONFIG / n))
    return {p: stamp(info(p, private=p != FRAGMENT and p.name != "linux-desktop.enabled"))
            for p in required}


def tls(endpoint):
    _, port, expected = endpoint
    context = ssl.create_default_context(cafile=str(LINK / "ca.pem"))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.set_alpn_protocols(["http/1.1"])
    with socket.create_connection(("127.0.0.1", port), timeout=2) as raw:
        with context.wrap_socket(raw, server_hostname="link.jarvis.invalid") as sock:
            require(sock.selected_alpn_protocol() == "http/1.1"
                    and sha(sock.getpeercert(binary_form=True)) == expected, "identity")
    for key in ("mac", "windows"):
        entry = (LINK / (key + ".sock")).lstat()
        require(stat.S_ISSOCK(entry.st_mode) and entry.st_uid == os.getuid()
                and not entry.st_mode & 0o077, "service")


def mobile():
    online = {}
    for key in MOBILE:
        try:
            path = DATA / (key + "-status.json")
            written = info(path).st_mtime_ns
            body = json.loads(read(path, 8192))
            if (body["state"] == "connected" and type(body["updated"]) is int
                    and 0 <= time.time() - body["updated"] < 46):
                online[key] = body["paired"], written
        except (FileNotFoundError, KeyError, ValueError):
            pass
    return online


# Status stores are lazy on a clean installation. Only touch known databases.
MAIN = "jarvis.db"
PROVIDER = ".secrets/credentials.models.sqlite3"
STORES = (MAIN, "weixin.db", "dingtalk.db", "resources/files/transfers.sqlite3",
          "resources/recipes/recipes.sqlite3", "resources/index/search.sqlite3",
          "snapshots/history.sqlite3", PROVIDER)
BUSY = {
    MAIN: (
        "chats WHERE status='running'",
        "turns WHERE json_extract(content,'$.state')='running'",
        "subagents WHERE status IN ('pending','running','waiting')",
        "outbox", "chat_compactions WHERE state='running'",
        "task_center WHERE control!='' OR status IN ('queued','running','waiting_device','waiting_user')",
        "workflow_runs WHERE control!='' OR (ended IS NULL AND status!='paused')",
        "workflow_steps WHERE lease!='' OR status='running'",
        "workflows w LEFT JOIN workflow_runs r ON w.latest=r.id WHERE w.enabled=1 "
        "AND w.next<=strftime('%s','now')+60 AND (r.id IS NULL OR r.ended IS NOT NULL)",
        "maintenance_commands WHERE verified=0 AND issued>=strftime('%s','now')-120",
    ),
    "snapshots/history.sqlite3": ("records WHERE state IN ('active','applying')", "pending_restore"),
    "resources/files/transfers.sqlite3": (
        "receipts WHERE complete=0 AND touched>=strftime('%s','now')-300",),
}
MOBILE_STORES = {channel + ".db" for channel in MOBILE}
for channel_db in MOBILE_STORES:
    BUSY[channel_db] = ("pending",)


def earlier_receipts(db, path, entry, proc):
    # A legacy claim always commits to the channel DB before any network
    # call. An untouched rollback-journal DB from a prior process therefore
    # contains only historical receipts. Exclude sidecars and ambiguous times.
    if db.execute("PRAGMA journal_mode").fetchone() != ("delete",) or any(
            os.path.lexists(str(path) + s) for s in ("-journal", "-wal", "-shm")):
        return False
    try:
        ticks = int((proc / "stat").read_bytes().rsplit(b") ", 1)[1].split()[19])
        hz = os.sysconf("SC_CLK_TCK")
        elapsed = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
        if hz <= 0 or ticks <= 0 or ticks * 1_000_000_000 > elapsed * hz:
            return False
        now = time.time_ns()
        start = now - elapsed + ticks * 1_000_000_000 // hz
        # Both listeners precede all gateway workers. Disregard this evidence
        # if the wall clock and monotonic process start do not agree.
        endpoints = [(LINK / (key + ".sock")).lstat() for key in ("mac", "windows")]
        margin = 2_000_000_000
        if not all(stat.S_ISSOCK(s.st_mode) and s.st_uid == os.getuid()
                   and start - margin <= s.st_mtime_ns <= s.st_ctime_ns <= min(start + 60 * 10**9, now)
                   for s in endpoints):
            return False
        return max(entry.st_ctime_ns, entry.st_mtime_ns) + margin < min(
            start, *(s.st_mtime_ns for s in endpoints))
    except (OSError, IndexError, ValueError, AttributeError):
        return False


def notice_ledger(db, serving):
    # Only the running release can vouch for this table. A rollback can
    # leave an empty ledger on a system whose sender never writes to it.
    if serving is None or number(serving.version) < (2, 9, 0):
        return False
    kind = db.execute("SELECT type FROM sqlite_master WHERE name='notice_claims' COLLATE NOCASE").fetchone()
    if kind is None:  # A channel that has never started may still have the old schema.
        return False
    module = LIVE / "jarvis/server/channels/notices.py"
    require(kind == ("table",) and re.findall(
        rb"(?m)^CLAIM_LEDGER_VERSION = (.+)$", read(module, 8_000_000)) == [b"1"], "notice")
    require(db.execute("PRAGMA table_xinfo(notice_claims)").fetchall() == [
        (0, "id", "TEXT", 1, None, 1, 0), (1, "claimed", "INTEGER", 1, None, 0, 0)]
        and not db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' LIMIT 1").fetchone(), "notice")
    # The sender records a claim atomically and retires it only after the
    # provider call has returned. Elapsed time cannot prove completion.
    require(not db.execute("SELECT 1 FROM notice_claims LIMIT 1").fetchone(), "notice")
    return True


def notice_guard(db, path, serving=None):
    if notice_ledger(db, serving):
        return
    # A claim clears the body and sets uncertain before delivery. Enqueue
    # time says nothing about when that happened. The legacy gateway sends
    # serially, in rowid order within each priority. Only a later terminal
    # receipt for that same peer and priority proves its sender moved on.
    if not db.execute("SELECT 1 FROM notices WHERE status='uncertain' LIMIT 1").fetchone():
        return
    pending = db.execute("""
        SELECT 1 FROM notices WHERE status IN ('uncertain','accepted','failed')
        GROUP BY peer, id LIKE 'alert-%'
        HAVING max(CASE WHEN status='uncertain' THEN rowid END)=max(rowid)
        LIMIT 1
    """).fetchone()
    if not pending:
        return
    pid, state, _ = unit()
    if not pid:
        require(state in ("inactive", "failed"), "notice")
        return
    # Gateway joins its sender before closing the channel DB. A retired
    # gateway cannot still be delivering. The final scan runs with a DB
    # write lock held through stop, so a replacement cannot claim any work.
    require(state == "active", "notice")
    owner = info(path)
    proc = Path("/proc") / str(pid)
    for descriptor in (proc / "fd").iterdir():
        try:
            entry = descriptor.stat()
        except FileNotFoundError:
            continue
        if os.path.samestat(entry, owner):
            require(earlier_receipts(db, path, owner, proc), "notice")
            return


def store_stamps(path, entry):
    files = {"": stamp(entry)}
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        if os.path.lexists(sidecar):
            files[suffix] = stamp(info(sidecar))
    return files


def legacy_model_stamps(version):
    # Only an unchanged file generation from a pre-recovery server gets the
    # shorter wait. Carry this evidence through startup and any rollback.
    path = DATA / PROVIDER
    if number(version) >= (2, 13, 0) or not os.path.lexists(path):
        return {}
    info(path.parent, folder=True)
    return store_stamps(path, info(path))


def stores(*, work=False, legacy_models=None):
    ids = {LEASE.name: stamp(info(LEASE))[:2]}
    for name in STORES:
        path = DATA / name
        if name != MAIN and not os.path.lexists(path) and not any(
                os.path.lexists(str(path) + s) for s in ("-journal", "-wal", "-shm")):
            continue
        for parent in path.parents:
            if parent == DATA:
                break
            info(parent, folder=True)
        entry = info(path)
        ids[name] = stamp(entry)[:2]
        files = store_stamps(path, entry)
        if name == PROVIDER and work:
            # A reservation precedes up to 85 seconds of model work and a
            # 300-second answer recovery window. Never open the model store.
            wait = 120 if files == legacy_models else 420
            modified = max(item[3] for item in files.values())
            require(time.time_ns() - modified > wait * 1_000_000_000, "busy")
    return ids


def has(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


def compatible(db, version, *, loaded=False):
    # Before 2.19 a server cannot release a workflow outcome still awaiting
    # its saved phone pairing. Do not strand a live item on rollback.
    if not loaded and number(version) < (2, 19, 0) and has(db, "notification_startup"):
        require(not db.execute("""
            SELECT 1 FROM notification_startup s
            JOIN notification_routes r ON r.route=s.route AND r.owner=s.owner
            JOIN notification_settings o ON o.id=1 AND o.revision=s.revision
            WHERE s.route IN ('weixin','dingtalk') AND s.owner<>''
              AND s.kind IN ('workflow_completed','workflow_failed')
              AND s.at>=r.since AND s.at>=?
              AND (o.settings='' OR EXISTS(
                  SELECT 1 FROM json_each(o.settings,'$.events') WHERE value='workflow'))
              AND NOT EXISTS(SELECT 1 FROM notification_feed f WHERE f.key=s.key)
            LIMIT 1
        """, (time.time() - 86400,)).fetchone(), "version")
    # Even an inactive withdrawal marker must survive older observer echoes.
    modern = number(version) >= (2, 5, 0)
    if not has(db, "subagent_withdrawals"):
        require(not (modern and loaded), "service")
        return
    fields = [(r[1], r[2], r[3], r[5]) for r in db.execute("PRAGMA table_info(subagent_withdrawals)")]
    require(fields == [("chat", "TEXT", 1, 1), ("turn", "TEXT", 1, 2), ("agent", "TEXT", 1, 3),
                       ("marker", "TEXT", 1, 0), ("active", "INTEGER", 1, 0)], "service")
    if modern and loaded:
        index = db.execute("PRAGMA index_info(subagent_withdrawals_agent)")
        require([row[2] for row in index] == ["chat", "agent"], "service")
    if db.execute("SELECT 1 FROM subagent_withdrawals LIMIT 1").fetchone():
        require(modern, "version")
    require(not db.execute("""
        SELECT 1 FROM subagent_withdrawals w LEFT JOIN subagents a
        ON a.chat=w.chat AND a.turn=w.turn AND a.id=w.agent
        WHERE w.active NOT IN (0,1) OR typeof(w.marker)!='text'
        OR length(w.marker)!=32 OR w.marker GLOB '*[^0-9a-f]*'
        OR (w.active=1 AND a.id IS NOT NULL AND (a.result IS NOT '' OR a.events IS NOT '[]')) LIMIT 1
    """).fetchone(), "service")


def snapshot_rollback(opened):
    # Older servers cannot enforce pending withdrawals or the newer checks
    # on a deleted file. Compare paths inside SQLite, never fetch file data.
    db = opened.get("snapshots/history.sqlite3")
    if db is None:
        return
    main = opened[MAIN]
    if has(main, "snapshot_reviews"):
        for task, in main.execute("SELECT task FROM snapshot_reviews WHERE decision!='checked'"):
            require(not db.execute("SELECT 1 FROM records WHERE id=? AND state IN "
                                   "('interrupted','ready','uncertain')", (task,)).fetchone(), "version")
    with os.scandir(DATA / "snapshots") as names:
        for entry in names:
            marker = re.fullmatch(r"\.capture-denied-([0-9a-f]{32})", entry.name)
            if marker:
                require(not db.execute("SELECT 1 FROM records WHERE id=? AND state='interrupted'",
                                       (marker[1],)).fetchone(), "version")
    require(not db.execute("""
        SELECT 1 FROM entries e JOIN records r ON r.id=e.task
        WHERE e.restored=0 AND r.state='ready' AND e.stamp GLOB 'absent:*' LIMIT 1
    """).fetchone(), "version")
    if has(db, "capture_steps") and db.execute("SELECT 1 FROM capture_steps LIMIT 1").fetchone():
        # Only the newest interruption per Linux path matters. Keep entries
        # on the outside of the join so SQLite can index the grouped rows
        # instead of comparing every pair of snapshots in a project.
        require(not db.execute("""
            WITH interrupted AS (
                SELECT r.project,r.root_id,c.path,max(r.rowid) AS latest
                FROM capture_steps c JOIN records r ON r.id=c.task
                WHERE r.state='interrupted' GROUP BY r.project,r.root_id,c.path
            )
            SELECT 1 FROM entries e JOIN records t ON t.id=e.task CROSS JOIN interrupted i
            WHERE t.state='ready' AND e.restored=0 AND i.project=t.project
            AND i.root_id=t.root_id AND i.path=e.path AND t.rowid<i.latest LIMIT 1
        """).fetchone(), "version")


@contextmanager
def databases(version, *, locked=False, idle=True, loaded=False, serving=None, legacy_models=None,
              restoring=False):
    # A write lease spans the final inspection and stop. Never replay work,
    # restore a stale SQLite copy or roll a device revocation back.
    if idle and legacy_models is None:
        legacy_models = legacy_model_stamps(serving.version if serving else version)
    require(not restoring or (locked and idle and serving is None), "recovery")
    check_model_age = idle and not restoring
    before = stores(work=check_model_age, legacy_models=legacy_models)
    with ExitStack() as stack:
        opened = {}
        for name in STORES:
            if name not in before or name == PROVIDER:
                continue
            uri = (DATA / name).as_uri() + ("?mode=rw" if locked else "?mode=ro")
            db = stack.enter_context(closing(sqlite3.connect(
                uri, uri=True, isolation_level=None, timeout=.5)))
            opened[name] = db
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN IMMEDIATE" if locked else "BEGIN")
            db.execute("PRAGMA query_only=ON")
            if idle:
                for clause in BUSY.get(name, ()):
                    require(db.execute("SELECT 1 FROM " + clause + " LIMIT 1").fetchone() is None, "busy")
            if name == MAIN:
                compatible(db, version, loaded=loaded)
            elif (name == "resources/recipes/recipes.sqlite3" and not loaded
                  and number(version) < (2, 8, 0) and has(db, "recipe_sources")):
                # Older executors prune retained source artifacts as orphans.
                require(not db.execute("SELECT 1 FROM recipe_sources LIMIT 1").fetchone(), "version")
        if idle:
            if not loaded and number(version) < (2, 17, 0):
                snapshot_rollback(opened)
            for name in MOBILE_STORES.intersection(opened):
                notice_guard(opened[name], DATA / name, serving)
            # Before 2.9 DingTalk had no provider-time pairing boundary.
            # A real pairing also writes a normal receipt in the same transaction.
            # A lone migration marker must not prevent a safe startup rollback.
            legacy = number(version) < (2, 9, 0) or (
                serving is not None and number(serving.version) < (2, 9, 0))
            channel = opened.get("dingtalk.db")
            if legacy and channel is not None and has(channel, "seen"):
                # The callback window is five minutes plus one minute of clock skew.
                require(not channel.execute(
                    "SELECT 1 FROM seen WHERE received>=? AND rid NOT GLOB 'paired:*' LIMIT 1",
                    (int(time.time()) - 360,)).fetchone(), "busy")
        require(stores(work=check_model_age, legacy_models=legacy_models) == before, "busy")
        yield opened


def evidence(opened, previous=None):
    # The receipt covers immutable history and mobile bindings in memory.
    # Never copy a model store, file cache, vault, or database into the program tree.
    selections = {
        MAIN: ("id FROM projects", "id,project FROM chats", "id,chat,content FROM turns",
               "id,chat FROM task_center", "id,owner,pins,generation,definition FROM workflows",
               "id,workflow,owner,definition,generation,created FROM workflow_runs",
               "run,id,key,action FROM workflow_steps ORDER BY 1,2",
               "id,revision,names,profiles,identities FROM agent_names",
               "id,settings FROM notification_settings"),
        "resources/index/search.sqlite3": ("singleton,roots,content FROM state",),
        "snapshots/history.sqlite3": ("singleton,days,mib,revision FROM policy",),
        "resources/recipes/recipes.sqlite3": (
            "id,owner,server,root,recipe,digest,stamp,files,approved FROM grants",
            "id,scope,status,code,count FROM receipts"),
    }
    result = {}
    for name, db in opened.items():
        if name in (MAIN, "weixin.db", "dingtalk.db"):
            require(db.execute("PRAGMA quick_check(1)").fetchall() == [("ok",)]
                    and not db.execute("PRAGMA foreign_key_check").fetchone(), "service")
        clauses = selections.get(name, ())
        if name in ("weixin.db", "dingtalk.db"):
            clauses = ("generation,peer FROM binding",)
        if name == MAIN and has(db, "subagent_withdrawals"):
            clauses += ("chat,turn,agent,marker,active FROM subagent_withdrawals ORDER BY 1,2,3",)
        if name == "resources/recipes/recipes.sqlite3":
            if has(db, "artifact_sets"):
                clauses += ("receipt,ticket,grant_id FROM artifact_sets", "grant_id FROM artifact_opt_in")
            if has(db, "recipe_sources"):
                clauses += ("id,owner,server,recipe,origin,revision,digest,stamp,files,approved,"
                            "size,frame_sha FROM recipe_sources",)
        for clause in clauses:
            key = (name, clause)
            sql = "SELECT " + clause
            through, args = None, ()
            table = clause.split(" FROM ")[1].split()[0]
            if name == MAIN and table in ("projects", "chats", "turns", "task_center",
                                          "workflows", "workflow_runs", "workflow_steps"):
                # A reconnected client can append history while startup is
                # verified. Check every row present at stop, in bounded space.
                through = (db.execute("SELECT max(rowid) FROM " + table).fetchone()[0]
                           if previous is None else previous[key][0])
                sql = sql.split(" ORDER BY ")[0] + " WHERE rowid<=? ORDER BY rowid"
                args = (through,)
            elif " ORDER BY " not in clause:
                sql += " ORDER BY 1"
            digest = hashlib.sha256()
            for row in db.execute(sql, args):
                digest.update(hashlib.sha256(repr(row).encode("utf-8")).digest())
            result[key] = through, digest.digest()
    return result


def children(proc):
    result = set()
    for task in (proc / "task").iterdir():
        try:
            result.update((task / "children").read_text().split())
        except (FileNotFoundError, ProcessLookupError):
            pass
    return result


def peer_activity(proc):
    # A single connected desktop has a data-only peer. Codex, model,
    # remote-desktop, shell and file workers must all have exited.
    workers = children(proc)
    require(len(workers) <= 1, "busy")
    if not workers:
        return None
    peer = Path("/proc") / workers.pop()
    engine = LIVE / "jarvis/crossdesk" / ("crossdesk-engine-" + os.uname().machine)
    require(peer.stat().st_uid == os.getuid() and (peer / "exe").samefile(engine)
            and (peer / "cwd").samefile(engine.parent) and not children(peer), "busy")
    counts = dict(row.split(": ", 1) for row in (peer / "io").read_text().splitlines())
    return peer.name, int(counts["rchar"]), int(counts["wchar"])


def descriptors(proc, work):
    require(proc.stat().st_uid == os.getuid() and (proc / "exe").samefile("/usr/bin/python3")
            and (proc / "cwd").samefile(LIVE), "service")
    missing = {str(LEASE), str(DATA / MAIN)}
    known = {str(DATA / name) + suffix for name in STORES if name != PROVIDER
             for suffix in ("", "-wal", "-shm")} | {str(LEASE)}
    owned = set()
    for file in (proc / "fd").iterdir():
        if int(file.name) <= 2:
            continue
        try:
            name = os.readlink(file)
            if name.startswith("socket:["):
                owned.add(int(name[8:-1]))
            elif name in missing:
                require(os.path.samestat(file.stat(), info(Path(name))), "service")
                missing.remove(name)
            elif work and name.startswith("/") and name not in known:
                require(not stat.S_ISREG(file.stat().st_mode), "busy")
        except (FileNotFoundError, ProcessLookupError):
            pass
    require(not missing, "service")
    return owned


def tcp(proc, owned, endpoint, work):
    address, port, _ = endpoint
    expected = socket.inet_aton(address)[::-1].hex().upper() + ":%04X" % port
    seen, accepted = [], set()
    for table in ("tcp", "tcp6"):
        path = proc / "net" / table
        if table == "tcp6" and not path.exists():
            continue
        for row in path.read_text().splitlines()[1:]:
            fields = row.split()
            inode = int(fields[9])
            if fields[3] == "0A":
                if inode not in owned:
                    require(not fields[1].endswith(":%04X" % port), "service")
                    continue
                seen.append((table, fields[1]))
            elif inode in owned and fields[1].endswith(":%04X" % port):
                accepted.add(inode)
            else:
                continue
            if work:
                require(fields[3] in ("0A", "01")
                        and all(int(n, 16) == 0 for n in fields[4].split(":")), "busy")
    require(seen == [("tcp", expected)], "service")
    return accepted


_DIAG_UNAVAILABLE = {errno.EPROTONOSUPPORT, errno.EAFNOSUPPORT, errno.EOPNOTSUPP,
                     errno.ENOSYS, errno.EPERM, errno.EACCES}


def queue(sock, inode, listening, *, probe=False):
    # Linux SOCK_DIAG_BY_FAMILY, restricted to this process's socket.
    # Ask for peer and queue lengths only. No traffic is read or retained.
    request = struct.pack("=BBH5I", socket.AF_UNIX, 0, 0, 0xffffffff,
                          inode, 20, 0xffffffff, 0xffffffff)
    header = struct.pack("=IHHII", len(request) + 16, 20, 1, inode, 0)
    sock.sendto(header + request, (0, 0))
    data, source = sock.recvfrom(4096)
    size, kind, _, seq, _ = struct.unpack_from("=IHHII", data)
    require(source == (0, 0) and seq == inode and 32 <= size <= len(data), "busy")
    if probe and kind == 2 and size >= 36 and data[20:36] == header:  # NLMSG_ERROR
        # ENOENT on a service socket can simply mean a connection just closed.
        # Only the control socket below is known to be alive for the whole query.
        error, = struct.unpack_from("=i", data, 16)
        if error == -errno.ENOENT or -error in _DIAG_UNAVAILABLE:
            raise Refused("queue_check")
    require(kind == 20, "busy")
    family, style, state, _, actual, cookie = struct.unpack_from("=4BIQ", data, 16)
    require(family == socket.AF_UNIX and style == socket.SOCK_STREAM and actual == inode
            and state == (10 if listening else 1), "busy")
    other = counts = None
    position = 32
    while position < size:
        length, field = struct.unpack_from("=HH", data, position)
        require(4 <= length <= size - position, "busy")
        if field == 2 and length == 8:
            other, = struct.unpack_from("=I", data, position + 4)
        elif field == 4 and length == 12:
            counts = struct.unpack_from("=II", data, position + 4)
        position += (length + 3) & ~3
    require(counts and not counts[0] and (listening or not counts[1]), "busy")
    return other, cookie


def queue_support():
    """Check UNIX_DIAG on our own connected pair before staging an upgrade."""
    try:
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with left, right, socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, 4) as diag:
            diag.settimeout(.4)
            peer, _ = queue(diag, os.fstat(left.fileno()).st_ino, False, probe=True)
            require(peer == os.fstat(right.fileno()).st_ino, "busy")
    except (OSError, struct.error) as error:
        if isinstance(error, OSError) and error.errno in _DIAG_UNAVAILABLE:
            raise Refused("queue_check") from None
        raise Refused("busy") from None


def local_streams(proc, owned, connected=None):
    paths = {str(LINK / (name + ".sock")) for name in ("mac", "windows")}
    bridge = False
    pairs = {}
    with (nullcontext() if connected is None else socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, 4)) as diag:
        if diag is not None:
            diag.settimeout(.4)
        for line in (proc / "net/unix").read_text(errors="surrogateescape").splitlines()[1:]:
            row = line.split(maxsplit=7)
            inode = int(row[6])
            if inode not in owned:
                continue
            listening = row[3:6] == ["00010000", "0001", "01"]
            if connected is None and not listening:
                continue
            if len(row) == 7:
                require(diag is not None, "busy")
                pairs[inode] = queue(diag, inode, False)
                continue
            require(listening, "busy")
            if connected is not None:
                queue(diag, inode, True)
            if row[7] in paths:
                paths.remove(row[7])
            else:
                match = re.fullmatch(r"/proc/self/fd/[0-9]+/(bridge-[a-f0-9]{16}\.sock)", row[7])
                require(match and not bridge, "busy")
                entry = (DATA / "resources/worker" / match[1]).lstat()
                require(stat.S_ISSOCK(entry.st_mode) and entry.st_uid == os.getuid()
                        and stat.S_IMODE(entry.st_mode) == 0o600, "busy")
                bridge = True
    require(not paths and bridge, "service")
    if connected is None:
        return
    # One TLS pump plus watch, listen and resource roster streams at most.
    require(2 * connected <= len(pairs) <= 8 * connected
            and all(peer in pairs and pairs[peer][0] == i for i, (peer, _) in pairs.items()), "busy")
    return pairs


def sample(pid, endpoint):
    proc = Path("/proc") / str(pid)
    peer = peer_activity(proc)
    owned = descriptors(proc, True)
    accepted = tcp(proc, owned, endpoint, True)
    require(len(accepted) == int(peer is not None), "busy")
    streams = local_streams(proc, owned, len(accepted))
    require(descriptors(proc, True) == owned, "busy")
    return (accepted, streams, owned), peer


def quiet(first, now):
    (before, a), (after, b) = first, now
    return before == after and (a == b or (
        a and b and a[0] == b[0] and all(0 <= v - u <= 1536 for u, v in zip(a[1:], b[1:]))))


def wait_idle(pid, endpoint):
    end = time.monotonic() + 12
    while time.monotonic() < end:
        try:
            initial = sample(pid, endpoint)
            for _ in range(6):
                time.sleep(.25)
                require(quiet(initial, sample(pid, endpoint)), "busy")
            return initial
        except (OSError, ValueError, Refused, struct.error, KeyError, IndexError):
            time.sleep(.25)
    raise Refused("busy")


def exchange(standby):
    # Linux renameat2(RENAME_EXCHANGE). Never leave the service path empty.
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(LIVE), -100, os.fsencode(standby), 2):
        raise OSError(ctypes.get_errno(), "exchange")
    sync(BASE)


def health(pid, endpoint):
    require(pid > 0 and unit() == (pid, "active", "running"), "service")
    proc = Path("/proc") / str(pid)
    owned = descriptors(proc, False)
    tcp(proc, owned, endpoint, False)
    local_streams(proc, owned)
    tls(endpoint)


class Upgrade:
    def __init__(self, old, new, endpoint, pid):
        self.old, self.new = old, new
        self.endpoint = endpoint
        self.pid = pid
        self.protected = seal()
        self.legacy_models = legacy_model_stamps(old.version)
        self.inventory = stores(work=True, legacy_models=self.legacy_models)
        self.channels = mobile()
        self.intent = None
        self.history = {}
        self.standby = None

    def unchanged(self):
        require(self.protected == seal() and self.inventory.items() <= stores().items(), "identity")

    def position(self):
        self.unchanged()
        current = inspect_tree(LIVE)
        other = inspect_tree(self.standby)
        require({current, other} == {self.old, self.new}, "package")
        return current

    def stop(self, pid, destination):
        sample_before = wait_idle(pid, self.endpoint)
        serving = self.new if destination == self.old else self.old
        with databases(destination.version, locked=True, serving=serving,
                       legacy_models=self.legacy_models):
            require(self.position() == serving, "package")
            require(unit() == (pid, "active", "running"), "busy")
            require(quiet(sample_before, sample(pid, self.endpoint)), "busy")
            if self.intent is None:
                # Persist only release identities and a side-by-side directory
                # name. A power failure leaves both trees for operator recovery.
                data = json.dumps(dict(previous=self.old, target=self.new,
                                       standby=self.standby.name)).encode("ascii")
                pending = BASE / ("." + self.standby.name + ".json")
                try:
                    write(pending, data)
                    os.link(pending, JOURNAL, follow_symlinks=False)
                    self.intent = data
                finally:
                    pending.unlink(missing_ok=True)
                sync(BASE)
            ctl("--job-mode=fail", "stop", UNIT, timeout=40)
        self.stopped()

    @staticmethod
    def stopped():
        pid, state, _ = unit()
        require(pid == 0 and state in ("inactive", "failed"), "service")

    def check_intent(self):
        require(self.intent is not None and read(JOURNAL, 4096) == self.intent, "recovery")

    @contextmanager
    def offline(self, source, destination):
        restoring = destination == self.old
        locked = restoring or source != destination
        with exclusive(LEASE) if locked else nullcontext():
            self.stopped()
            require(self.position() == source, "service")
            # A late provider write must block forward activation. Once the
            # writer has exited, waiting cannot recover a volatile answer.
            # Only the verified original may restart despite the timestamp.
            if restoring:
                self.check_intent()
            with databases(destination.version, locked=locked, legacy_models=self.legacy_models,
                           restoring=restoring) as opened:
                if source == self.old and not self.history:
                    self.history = evidence(opened)
                self.unchanged()
                self.stopped()
                if restoring:
                    self.check_intent()
                yield

    def switch(self, source, destination):
        with self.offline(source, destination):
            exchange(self.standby)
            require(self.position() == destination, "package")

    def validate(self, release, *, since=0):
        until = time.monotonic() + 28
        last = 0
        while time.monotonic() < until:
            try:
                pid = unit()[0]
                health(pid, self.endpoint)
                now = mobile()
                require(all(k in now and (not paired or now[k][0]) and now[k][1] >= since
                            for k, (paired, _) in self.channels.items()), "service")
                if pid == last:
                    break
                last = pid
            except (Refused, OSError, subprocess.TimeoutExpired):
                last = 0
            time.sleep(1)
        else:
            raise Refused("service")
        with databases(release.version, idle=False, loaded=True) as opened:
            require(self.history.items() <= evidence(opened, self.history or None).items(), "service")
        require(self.position() == release and unit() == (pid, "active", "running"), "service")

    def start(self, release):
        with self.offline(release, release):
            started = time.time_ns()
        ctl("--job-mode=fail", "start", UNIT, timeout=24)
        if release == self.new:
            emit(stage="verify")
        self.validate(release, since=started)

    def restore(self):
        self.check_intent()
        current = self.position()
        pid, state, sub = unit()
        if current == self.old and pid:
            self.validate(self.old)
            return
        if pid:
            # Never undo a failed health check over a live task or a new
            # withdrawal. The journal remains when safe recovery is uncertain.
            self.stop(pid, self.old)
        elif state not in ("inactive", "failed"):
            require(sub in ("auto-restart", "auto-restart-queued"), "recovery")
            with databases(self.old.version, locked=True, legacy_models=self.legacy_models):
                require(not unit()[0], "recovery")
                ctl("--job-mode=fail", "stop", UNIT, timeout=30)
        if current == self.new:
            self.switch(self.new, self.old)
        self.start(self.old)

    def finish(self):
        self.check_intent()
        JOURNAL.unlink()
        sync(BASE)

    def commit(self):
        require(self.position() == self.old, "package")
        health(self.pid, self.endpoint)
        emit(stage="restart")
        try:
            self.stop(self.pid, self.new)
            self.switch(self.old, self.new)
            self.start(self.new)
        except BaseException:
            if self.intent is None:
                raise
            emit(stage="rollback")
            try:
                self.restore()
                self.finish()
            except BaseException:
                raise Refused("recovery") from None
            raise Refused("rollback") from None
        try:
            self.finish()
        except Exception:
            raise Refused("recovery") from None


def emit(**data):
    try:
        os.write(1, (json.dumps(data, separators=(",", ":")) + "\n").encode("ascii"))
    except OSError:
        # SSH may disappear after confirmation. Complete or roll back locally.
        pass


def line(limit):
    end = time.monotonic() + 30
    out = bytearray()
    for _ in range(limit + 1):
        require(select.select([0], [], [], max(0, end - time.monotonic()))[0], "interrupted")
        char = os.read(0, 1)
        require(char, "interrupted")
        if char == b"\n":
            return bytes(out)
        out.extend(char)
    raise Refused("interrupted")


def confirm():
    nonce = secrets.token_hex(16)
    emit(pending=nonce)
    require(line(32) == nonce.encode("ascii") and select.select([0], [], [], 2)[0]
            and os.read(0, 1) == b"", "interrupted")
    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, signal.SIG_IGN)


def request():
    raw = line(2048)
    try:
        data = json.loads(raw.decode("ascii"), object_pairs_hook=unique)
        require(type(data) is dict and set(data) == {
            "previous", "build", "server", "id", "install", "fingerprint"})
        require(data["id"] in ("mac", "windows") and re.fullmatch("[a-f0-9]{32}", data["install"])
                and HEX.fullmatch(data["fingerprint"]) and HEX.fullmatch(data["server"])
                and re.fullmatch("[a-f0-9]{24}", data["build"]) and NUMBER.fullmatch(data["previous"]))
        return data
    except Exception:
        raise Refused("invalid") from None


def run(digest, version, data):
    emit(stage="check")
    try:
        pid, state, sub = layout()
    except (OSError, KeyError, ValueError):
        raise Refused("existing") from None
    with exclusive(BASE):
        require(not os.path.lexists(JOURNAL), "recovery")
        require((state, sub) == ("active", "running") and pid > 0, "service")
        endpoint = registry(data)
        old = inspect_tree(LIVE)
        require(old.version == data["previous"] and old.build == data["build"], "identity")
        require(old.version != version, "current")
        require(old.version in PREVIOUS and (2, 4, 0) <= number(old.version) < number(version), "version")
        require(old.tree == PREVIOUS[old.version], "existing")
        health(pid, endpoint)
        with databases(old.version, loaded=True, serving=old):
            pass
        queue_support()
        emit(stage="stage")
        new, files, directories = unpack(digest, version)
        require(shutil.disk_usage(BASE).free >= (128 << 20) + sum(map(len, files.values()))
                and shutil.disk_usage(DATA).free >= 128 << 20, "space")
        operation = Upgrade(old, new, endpoint, pid)
        operation.standby = Path(tempfile.mkdtemp(prefix="upgrade-", dir=BASE))
        try:
            stage(operation.standby, files, directories, new)
            del files
            confirm()
            with exclusive(CONFIG, LINK):
                require(registry(data) == endpoint, "identity")
                operation.commit()
        finally:
            # Before commit only our new temporary tree exists. Once a stop
            # was attempted retain both releases, even on an interrupted swap.
            if operation.intent is None:
                shutil.rmtree(operation.standby)
        return dict(ok=True, version=new.version, previous=old.version, build=new.build)


def main():
    os.umask(0o077)
    try:
        require(len(sys.argv) == 3, "invalid")
        emit(**run(sys.argv[1], sys.argv[2], request()))
        return 0
    except Refused as error:
        code = str(error)
    except (BlockingIOError, sqlite3.OperationalError):
        code = "busy"
    except OSError as error:
        code = "space" if error.errno in (errno.ENOSPC, errno.EDQUOT) else "service"
    except Exception:
        code = "service"
    emit(ok=False, code=code)
    return 1


if __name__ == "__main__":
    sys.exit(main())
'''
