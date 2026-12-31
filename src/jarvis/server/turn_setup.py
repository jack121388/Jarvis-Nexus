"""Provision the private Linux TURN relay for this Jarvis installation."""
from __future__ import annotations

import argparse
import fcntl
import grp
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys
import time

from .enrollment import directory, write_new


_SERVICE = "jarvis-turn.service"
_UNIT = Path("/etc/systemd/system") / _SERVICE
_ETC = Path("/etc/jarvis-turn")
_COTURN = Path("/etc/systemd/system/coturn.service")
_ACCOUNT = "jarvis-turn"
_REALM = "link.jarvis.invalid"
_PORT = 3478
_LOW, _HIGH = 49160, 49259
_PRIVATE = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
_BLOCKED = tuple(map(ipaddress.IPv4Network, (
    *_PRIVATE, "0.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "168.63.129.16/32",
    "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "198.18.0.0/15",
    "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
)))


def _addresses(public, local):
    public = ipaddress.IPv4Address(public)
    if not public.is_global or any(public in net for net in _BLOCKED):
        raise ValueError("Expected a public IPv4 address")
    if not local:
        # A policy-routing VPN can take over connect()/route-get. Prefer the
        # egress NIC on the host's main table, without sending any probe online.
        links = json.loads(_run("/usr/sbin/ip", "-j", "-4", "address", "show", "up").stdout)
        addresses = {
            link["ifname"]: [info["local"] for info in link["addr_info"]
                              if info["scope"] == "global" and not info.get("secondary")]
            for link in links if "BROADCAST" in link["flags"] and "POINTOPOINT" not in link["flags"]
        }
        if any(str(public) in values for values in addresses.values()):
            local = public
        else:
            routes = json.loads(_run("/usr/sbin/ip", "-j", "-4", "route", "show", "default").stdout)
            for route in sorted(routes, key=lambda row: row.get("metric", 0)):
                options = addresses.get(route.get("dev"), [])
                if route.get("prefsrc") in options:
                    local = route["prefsrc"]
                    break
                if len(options) == 1:
                    local = options[0]
                    break
        if not local:
            raise SetupError("Could not select the TURN interface. Specify --local-ip.")
    local = ipaddress.IPv4Address(local)
    if local != public and not any(local in ipaddress.IPv4Network(net) for net in _PRIVATE):
        raise ValueError("Expected a local interface address")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((str(local), 0))
    return str(public), str(local)


def _config(public, local, secret):
    if not re.fullmatch("[0-9a-f]{64}", secret):
        raise ValueError("Invalid TURN key")
    lines = [
        "log-file=stdout", "no-cli", "no-tls", "no-dtls", "no-tcp-relay",
        "no-software-attribute", "fingerprint", "no-multicast-peers",
        "no-auth-pings", "no-dynamic-ip-list", "no-dynamic-realms", "userdb=:memory:",
        f"realm={_REALM}", "use-auth-secret", f"static-auth-secret={secret}",
        "stale-nonce=600", "max-allocate-timeout=30", "max-allocate-lifetime=600",
        "relay-threads=2", "user-quota=8", "total-quota=48",
        "max-bps=3000000", "bps-capacity=48000000",
        f"listening-port={_PORT}", f"listening-ip={local}", f"relay-ip={local}",
        f"min-port={_LOW}", f"max-port={_HIGH}",
    ]
    if local != public:
        lines.append(f"external-ip={public}/{local}")
    # coturn translates the public XOR-PEER-ADDRESS back to the local IP
    # before checking its IP-only ACL. Only the unit's guarded UDP sockets
    # can receive such relay-to-relay traffic (see _filter).
    lines.append(f"allowed-peer-ip={local}")
    for net in _BLOCKED:
        lines.append(f"denied-peer-ip={net.network_address}-{net.broadcast_address}")
    return ("\n".join(lines) + "\n").encode("ascii")


def _filter(uid, local):
    # The loopback path checks the *receiving* socket too. A different process
    # may legitimately use an ephemeral UDP port in the relay range.
    ports = f"{_LOW}-{_HIGH}"
    blocked = ", ".join(map(str, _BLOCKED))
    return f"""create table inet jarvis_turn
add chain inet jarvis_turn outbound {{ type filter hook output priority filter; policy accept; }}
add chain inet jarvis_turn inbound {{ type filter hook input priority filter; policy accept; }}
add chain inet jarvis_turn peers
add chain inet jarvis_turn receiver
add rule inet jarvis_turn outbound meta skuid {uid} udp sport {ports} jump peers
add rule inet jarvis_turn peers ip daddr {local} udp dport {ports} meta priority set 0x4a560001 return
add rule inet jarvis_turn peers fib daddr type {{ local, broadcast, multicast }} drop
add rule inet jarvis_turn peers ip daddr {{ {blocked} }} drop
add rule inet jarvis_turn inbound iifname "lo" meta priority 0x4a560001 ip saddr {local} ip daddr {local} udp sport {ports} udp dport {ports} jump receiver
add rule inet jarvis_turn receiver socket cgroupv2 level 2 "system.slice/{_SERVICE}" return
add rule inet jarvis_turn receiver drop
""".encode("ascii")


_SYSTEMD = b"""[Unit]
Description=Jarvis device relay
Wants=network-online.target
After=network-online.target nftables.service
StartLimitIntervalSec=60
StartLimitBurst=4

[Service]
Type=exec
User=jarvis-turn
Group=jarvis-turn
Slice=system.slice
LoadCredential=turnserver.conf:/etc/jarvis-turn/turnserver.conf
ExecStartPre=+/usr/bin/test -s /etc/jarvis-turn/turnserver.conf
ExecStartPre=+/usr/sbin/nft -f /etc/jarvis-turn/peers.nft
ExecStartPre=+/usr/bin/touch /run/jarvis-turn-${INVOCATION_ID}.filter
ExecStart=/usr/bin/turnserver -c ${CREDENTIALS_DIRECTORY}/turnserver.conf --use-auth-secret --userdb=:memory: --no-cli --no-tcp-relay --no-tls --no-dtls --log-file=stdout --pidfile=
ExecStopPost=+/bin/sh -ec 'if test -e /run/jarvis-turn-${INVOCATION_ID}.filter; then /usr/sbin/nft delete table inet jarvis_turn || true; /usr/bin/rm /run/jarvis-turn-${INVOCATION_ID}.filter; fi'
Restart=on-failure
RestartSec=5
TimeoutStartSec=20
TimeoutStopSec=10
StandardOutput=null
StandardError=null
UMask=0077
NoNewPrivileges=yes
CapabilityBoundingSet=
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_NETLINK
RestrictNamespaces=yes
RestrictSUIDSGID=yes
LockPersonality=yes
SystemCallArchitectures=native
LimitCORE=0
LimitNOFILE=4096
MemoryMax=384M
TasksMax=128

[Install]
WantedBy=multi-user.target
"""


# systemd 249 only exposes LoadCredential to ExecStart. Validate the
# root-owned source in the preflight and keep the daemon unprivileged.
# Only a byte-for-byte earlier Jarvis unit can be replaced on retry.
_PREVIOUS_UNIT = _SYSTEMD.replace(
    b"ExecStartPre=+/usr/bin/test -s /etc/jarvis-turn/turnserver.conf",
    b"ExecStartPre=/usr/bin/test -s ${CREDENTIALS_DIRECTORY}/turnserver.conf",
)


class SetupError(Exception):
    """Only fixed, non-sensitive diagnostics are exposed to the caller."""


def _run(*args, root=False, data=b"", check=True, timeout=40):
    command = ["/usr/bin/sudo", "-n", "--", *args] if root else list(args)
    result = subprocess.run(
        command, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        cwd="/", timeout=timeout,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
    )
    if check and result.returncode:
        raise SetupError(f"TURN setup failed during {Path(args[0]).name}.")
    return result


def _status(unit):
    fields = "LoadState,UnitFileState,ActiveState,FragmentPath,DropInPaths,NeedDaemonReload"
    result = _run("/usr/bin/systemctl", "show", "--property=" + fields, unit)
    return dict(line.split("=", 1) for line in result.stdout.decode().splitlines())


def _package(name):
    result = _run("/usr/bin/dpkg-query", "-W", "-f=${db:Status-Status}", name, check=False)
    return result.returncode == 0 and result.stdout == b"installed"


def _packages():
    vendor = _status("coturn.service")
    if (vendor.get("ActiveState") != "inactive" or
            vendor.get("UnitFileState") not in ("", "disabled", "masked", "masked-runtime")):
        raise SetupError("An existing coturn service conflicts with Jarvis. It was left unchanged.")
    missing = [name for name in ("coturn", "nftables") if not _package(name)]
    guarded = _COTURN.is_symlink() and os.readlink(_COTURN) == "/dev/null"
    if "coturn" in missing:
        # A previous failed download can leave the correct guard in place.
        # The Debian helper may remove one of its own masks during postinst.
        if (vendor.get("LoadState") != ("masked" if guarded else "not-found")
                or any(os.path.lexists(p) for p in (
                    "/run/systemd/system/coturn.service", "/etc/init.d/coturn",
                    "/etc/turnserver.conf", "/usr/bin/turnserver",
                    "/var/lib/systemd/deb-systemd-helper-masked/coturn.service",
                ))):
            raise SetupError("An existing TURN installation was left unchanged.")
    if missing:
        apt = ("/usr/bin/env", "DEBIAN_FRONTEND=noninteractive", "NEEDRESTART_MODE=l",
               "/usr/bin/apt-get", "-o", "DPkg::Lock::Timeout=60", "-o", "Acquire::Retries=2")
        _run(*apt, "update", root=True, timeout=300)
        if "coturn" in missing and not guarded:
            # Debian's package postinst enables AND starts the default instance.
            # Atomically mask this new unit before unpacking, including on future
            # package upgrades. Never replace an administrator's existing file.
            _run("/usr/bin/ln", "-sT", "/dev/null", _COTURN, root=True)
            _run("/usr/bin/systemctl", "daemon-reload", root=True)
            if _status("coturn.service").get("LoadState") != "masked":
                raise SetupError("Unable to guard the default coturn service.")
        _run(*apt, "install", "-y", "--no-remove", "--no-install-recommends",
             *missing, root=True, timeout=420)
    vendor = _status("coturn.service")
    if (vendor.get("ActiveState") != "inactive" or
            ("coturn" in missing and vendor.get("LoadState") != "masked")):
        raise SetupError("A conflicting coturn service is running.")
    for path in (Path("/usr/bin/turnserver"), Path("/usr/sbin/nft")):
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
            raise SetupError("Untrusted TURN installation.")


def _root_file(path, data, mode):
    # No privileged command loads an executable, path or service definition
    # from the installation user's home. Secrets only travel over stdin.
    if os.path.lexists(path):
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid or st.st_nlink != 1:
            raise SetupError("Unsafe system file in the Jarvis relay configuration.")
        if stat.S_IMODE(st.st_mode) == mode:
            result = _run("/usr/bin/cmp", "-s", "-", path, data=data, root=True, check=False)
            if not result.returncode:
                return False
            if result.returncode != 1:
                raise SetupError("Unable to verify the existing relay configuration.")
    tmp = path.with_name("." + path.name + "-" + secrets.token_hex(12))
    try:
        _run("/usr/bin/install", "-m", f"{mode:o}", "/dev/stdin", tmp, root=True, data=data)
        _run("/usr/bin/mv", "-Tf", tmp, path, root=True)
    except BaseException:
        _run("/usr/bin/rm", "-f", tmp, root=True, check=False)
        raise
    return True


def _owner():
    marker = _ETC / "owner"
    expected = f"jarvis-turn uid={os.geteuid()}\n".encode("ascii")
    if os.path.lexists(_ETC):
        st = _ETC.lstat()
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid or st.st_mode & 0o022 or
                marker.is_symlink() or not marker.is_file() or marker.read_bytes() != expected):
            raise SetupError("A different installation owns the TURN configuration.")
        return True
    return False


def _account(owned):
    if not owned:
        for lookup in (pwd.getpwnam, grp.getgrnam):
            try:
                lookup(_ACCOUNT)
            except KeyError:
                continue
            raise SetupError("An existing jarvis-turn account was left unchanged.")
        _run("/usr/bin/mkdir", "-m", "0755", _ETC, root=True)
        _root_file(_ETC / "owner", f"jarvis-turn uid={os.geteuid()}\n".encode("ascii"), 0o644)
    try:
        account = pwd.getpwnam(_ACCOUNT)
    except KeyError:
        _run("/usr/bin/systemd-sysusers", "-", root=True,
             data=b'u jarvis-turn - "Jarvis TURN" /nonexistent /usr/sbin/nologin\n')
        account = pwd.getpwnam(_ACCOUNT)
    group = grp.getgrnam(_ACCOUNT)
    if (not account.pw_uid or not group.gr_gid or account.pw_gid != group.gr_gid or
            account.pw_dir != "/nonexistent" or account.pw_shell != "/usr/sbin/nologin" or
            group.gr_mem or os.getgrouplist(_ACCOUNT, group.gr_gid) != [group.gr_gid]):
        raise SetupError("Unsafe or conflicting TURN service identity.")
    return account.pw_uid


def _key(parent):
    try:
        fd = os.open("turn.secret", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        key = secrets.token_hex(32)
        write_new(parent, "turn.secret", key.encode("ascii"))
        os.fsync(parent)
        return key
    with os.fdopen(fd, "rb") as source:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid()
                or stat.S_IMODE(st.st_mode) != 0o600 or st.st_size != 64):
            raise SetupError("Invalid TURN key file or permissions.")
        key = source.read(65)
    if not re.fullmatch(b"[a-f0-9]{64}", key):
        raise SetupError("Invalid TURN key.")
    return key.decode("ascii")


def _publish(parent, public, local):
    data = json.dumps({"public": public, "local": local}, separators=(",", ":"))
    tmp = ".turn-" + secrets.token_hex(12)
    write_new(parent, tmp, data.encode("ascii"))
    try:
        os.replace(tmp, "turn.json", src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    finally:
        try:
            os.unlink(tmp, dir_fd=parent)
        except FileNotFoundError:
            pass


def _challenge(local, transport):
    """An unauthenticated UDP allocation must be challenged on both listeners."""
    transaction = secrets.token_bytes(12)
    request = struct.pack("!HHI12sHHI", 3, 8, 0x2112A442, transaction, 0x19, 4, 17 << 24)
    with socket.socket(socket.AF_INET, transport) as sock:
        sock.settimeout(0.6)
        sock.connect((local, _PORT))
        sock.sendall(request)
        if transport == socket.SOCK_DGRAM:
            reply = sock.recv(4096)
        else:
            with sock.makefile("rb") as stream:
                header = stream.read(20)
                if len(header) != 20:
                    return False
                reply = header + stream.read(min(4076, int.from_bytes(header[2:4], "big")))
    return (reply[:2] == b"\x01\x13" and reply[4:20] == request[4:20]
            and b"\x00\x00\x04\x01" in reply[20:] and _REALM.encode() in reply[20:])


def _ready(local):
    for _ in range(15):
        try:
            if _challenge(local, socket.SOCK_DGRAM) and _challenge(local, socket.SOCK_STREAM):
                return True
        except OSError:
            pass
        time.sleep(0.2)
    return False


def _install(parent, public, local):
    owned = _owner()
    unit = _status(_SERVICE)
    installed = os.path.lexists(_UNIT)
    if installed:
        st = _UNIT.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_uid or st.st_nlink != 1 or
                stat.S_IMODE(st.st_mode) != 0o644):
            raise SetupError("An existing jarvis-turn service was left unchanged.")
    if (unit.get("DropInPaths") or unit.get("FragmentPath") not in ("", str(_UNIT))
            or (installed and (not owned or _UNIT.is_symlink() or not _UNIT.is_file()
                               or _UNIT.read_bytes() not in (_SYSTEMD, _PREVIOUS_UNIT)))
            or (not installed and unit.get("LoadState") != "not-found")):
        raise SetupError("An existing jarvis-turn service was left unchanged.")
    if unit.get("ActiveState") != "active":
        try:
            for transport in (socket.SOCK_DGRAM, socket.SOCK_STREAM):
                with socket.socket(socket.AF_INET, transport) as sock:
                    sock.bind((local, _PORT))
        except OSError:
            raise SetupError("TURN requires free UDP and TCP listeners on port 3478.") from None
    _run("/usr/bin/true", root=True)
    _packages()
    uid = _account(owned)
    changed = _root_file(_ETC / "peers.nft", _filter(uid, local), 0o644)
    changed |= _root_file(_ETC / "turnserver.conf", _config(public, local, _key(parent)), 0o600)
    changed |= _root_file(_UNIT, _SYSTEMD, 0o644)
    if changed or unit.get("NeedDaemonReload") == "yes":
        _run("/usr/bin/systemctl", "daemon-reload", root=True)
    current = _status(_SERVICE)
    if current.get("FragmentPath") != str(_UNIT) or current.get("DropInPaths"):
        raise SetupError("Unexpected TURN unit path or systemd overrides.")
    action = "restart" if changed else "start"
    try:
        _run("/usr/bin/systemctl", action, _SERVICE, root=True)
        _run("/usr/sbin/nft", "list", "table", "inet", "jarvis_turn", root=True)
        if not _ready(local) or _status(_SERVICE).get("ActiveState") != "active":
            raise SetupError("TURN listeners failed their authentication check.")
    except SetupError:
        _run("/usr/bin/systemctl", "stop", _SERVICE, root=True, check=False)
        raise SetupError("Jarvis TURN failed to start. Check nft_socket, cgroup v2 and port 3478.") from None
    if current.get("UnitFileState") != "enabled":
        _run("/usr/bin/systemctl", "enable", _SERVICE, root=True)
    _publish(parent, public, local)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-ip", required=True)
    parser.add_argument("--local-ip")
    args = parser.parse_args()
    try:
        if os.geteuid() == 0 or not Path("/sys/fs/cgroup/cgroup.controllers").is_file():
            raise SetupError("Run as the normal Jarvis server user on a cgroup v2 system.")
        public, local = _addresses(args.public_ip, args.local_ip)
        with directory(Path.home() / ".config/jarvis/link", create=True) as parent:
            if os.fstat(parent).st_mode & 0o077:
                raise SetupError("The Jarvis link directory must be private.")
            fcntl.flock(parent, fcntl.LOCK_EX)
            _install(parent, public, local)
    except SetupError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError):
        print("Cannot configure TURN. Check interface addresses, file permissions and sudo.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
