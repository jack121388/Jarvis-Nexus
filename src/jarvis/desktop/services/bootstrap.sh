#!/bin/bash
# Runs in the private upload directory of a single, verified SSH session.
# The wizard uploads the request, then confirms durable local staging over the same SSH pipe.
set -euo pipefail
umask 077
exec 3>&1 >/dev/null 2>&1
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export LC_ALL=C
error=system
result=
pending=
finish() {
    local status=$?
    if [[ -n $pending ]]; then rm -f -- "$pending"; fi
    if [[ -n $result ]]; then
        printf '%s\n' "$result" >&3
    else
        printf '{"ok":false,"code":"%s"}\n' "$error" >&3
    fi
    exit "$status"
}
trap finish EXIT
trap 'exit 1' HUP INT TERM
stage() { printf '{"stage":"%s"}\n' "$1" >&3; }
fail() { error=$1; exit 1; }
fetch() {
    curl -qfsSL --proto '=https' --proto-redir '=https' --retry 2 \
        --connect-timeout 10 --max-time 60 "$1" -o "$2"
}
packages() {
    sudo -n env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l \
        apt-get -o DPkg::Lock::Timeout=60 -o Acquire::Retries=2 "$@"
}

# Check the listener belongs to this service, not another process on the port.
verify_listener() {
    /usr/bin/python3 -IB -c '
import json, pathlib, socket, sys, time
server = json.load(sys.stdin)
if server.get("version") != 2:
    raise ValueError
address = socket.inet_aton(server["ip"])[::-1].hex().upper() + ":%04X" % server["port"]
proc = pathlib.Path("/proc", sys.argv[1])
for _ in range(60):
    sockets = set()
    for fd in (proc / "fd").iterdir():
        try:
            sockets.add(fd.readlink().name)
        except FileNotFoundError:
            pass
    for line in (proc / "net/tcp").read_text().splitlines()[1:]:
        cols = line.split()
        if cols[1] == address and cols[3] == "0A" and "socket:[" + cols[9] + "]" in sockets:
            sys.exit(0)
    time.sleep(.2)
sys.exit(1)' "$1"
}

stage system
source /etc/os-release
[[ $EUID != 0 && $ID == ubuntu && $VERSION_CODENAME =~ ^[a-z]+$ && -d /run/systemd/system ]]
dpkg --compare-versions "$VERSION_ID" ge 22.04
[[ $HOME == /* && $HOME == "$(realpath "$HOME")" && -O $HOME ]]
IFS= read -r -n 4097 request || fail invalid
[[ $request == '{'*'}' && ${#request} -le 4096 ]] || fail invalid
# Keep the remaining bytes exclusively for the confirmation after service checks.
exec 4<&0 </dev/null
archive=Jarvis-Server-Linux.tar.gz
[[ ${1:-} =~ ^[a-f0-9]{64}$ && -f $archive && ! -L $archive ]] || fail package
printf '%s  %s\n' "$1" "$archive" | sha256sum -c - || fail package

# Only this wizard's user unit can be extended. Never take over an existing
# service, change a custom unit, or start a second worker on its database.
base=$HOME/.local/lib/jarvis-server
runtime=$base/runtime
unit=jarvis-server.service
target=$HOME/.config/systemd/user/$unit
config=$HOME/.config/jarvis/server.json
data=$HOME/.local/share/jarvis
export XDG_RUNTIME_DIR=/run/user/$UID
for path in "$runtime" "$target" "$config" "$data"; do
    [[ $(realpath -m "$path") == "$path" ]] || fail existing
done
cat >"$unit" <<'UNIT'
[Unit]
Description=Jarvis server

[Service]
Type=exec
WorkingDirectory=%h/.local/lib/jarvis-server/runtime
Environment="PATH=%h/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
ExecStart=/usr/bin/python3 -BEs -m jarvis.server --config %h/.config/jarvis/server.json --watch-enrollment
UMask=0077
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
UNIT
mkdir -p "$base"
exec 8<"$base"
flock -n 8 || fail busy
# Do not re-enroll a device that was revoked while packages or Codex were
# being installed. The issuer takes over generation checks before TURN.
registry_generation() {
    if [[ ! -e $config && ! -L $config ]]; then printf 'absent'; return; fi
    [[ -f $config && ! -L $config && -O $config ]] || return 1
    stat -c '%d:%i:%s:%z' -- "$config"
}
initial_registry=$(registry_generation) || fail existing
error=service
for name in "$unit" jarvis.service; do
    loaded=$(systemctl show -p LoadState --value "$name")
    [[ $loaded == not-found ]] || fail existing
done
loaded=$(systemctl --user show -p LoadState --value jarvis.service)
[[ $loaded == not-found ]] || fail existing
fragment=$(systemctl --user show -p FragmentPath --value "$unit")
extras=$(systemctl --user show -p DropInPaths --value "$unit")
[[ -z $extras && ( -z $fragment || $fragment == "$target" ) ]] || fail existing
if [[ -e $target ]]; then
    [[ -f $target && -O $target && -f $runtime/.release ]] || fail existing
    cmp -s "$target" "$unit" || fail existing
elif [[ -e $config || -e $data || -n $fragment ]]; then
    fail existing
fi
# Only this exact release may reissue its local certificates. A previous
# server must migrate its registry and binaries together, off this path.
if [[ -e $runtime ]]; then
    [[ -d $runtime && -O $runtime && -f $runtime/.release && ! -L $runtime/.release ]] || fail existing
    [[ $(<"$runtime/.release") == "$1" ]] || fail upgrade
    if systemctl --user is-active --quiet "$unit"; then
        [[ $fragment == "$target" && -f $target && -f $config && -O $config ]] || fail existing
        [[ $(systemctl --user show -p NeedDaemonReload --value "$unit") == no ]] || fail existing
        pid=$(systemctl --user show -p MainPID --value "$unit")
        [[ $pid =~ ^[1-9][0-9]*$ && /proc/$pid/cwd -ef $runtime ]] || fail existing
        verify_listener "$pid" < "$config" || fail service
    fi
fi
linger=$(loginctl show-user "$UID" -p Linger --value)
if [[ $linger != yes ]]; then sudo -n true || fail sudo; fi

error=deps
missing=()
for tool in git curl openssl; do
    command -v "$tool" || missing+=("$tool")
done
[[ -s /etc/ssl/certs/ca-certificates.crt ]] || missing+=(ca-certificates)
# Even a data-only peer needs the native loader's GLib and X11 libraries.
# Probe before asking for sudo so a complete installation needs no mirror.
libraries() {
    /usr/bin/python3 -IB -c 'import ctypes, sys
for name in sys.argv[1:]:
    ctypes.CDLL(name)' "$@"
}
glib=(libgio-2.0.so.0 libgobject-2.0.so.0 libglib-2.0.so.0)
x11=(libX11.so.6 libXtst.so.6 libXext.so.6)
glib_package=libglib2.0-0
ssl_package=libssl3
if dpkg --compare-versions "$VERSION_ID" ge 24.04; then
    glib_package=libglib2.0-0t64
    ssl_package=libssl3t64
fi
libraries || missing+=(python3)
libraries "${glib[@]}" || missing+=("$glib_package")
libraries "${x11[@]}" || missing+=(libxtst6)
libraries libssl.so.3 libcrypto.so.3 || missing+=("$ssl_package")
libraries libstdc++.so.6 libgcc_s.so.1 || missing+=(libstdc++6)
if (( ${#missing[@]} )); then
    sudo -n true || fail sudo
    packages update
    packages install -y --no-remove --no-install-recommends "${missing[@]}"
    libraries "${glib[@]}" "${x11[@]}" libssl.so.3 libcrypto.so.3 libstdc++.so.6 libgcc_s.so.1
fi

# DingTalk is optional. Offline package mirrors must not block other channels.
if ! /usr/bin/python3 -IB -c 'from websocket import ABNF, WebSocketTimeoutException, create_connection' && sudo -n true; then
    limits=(-o DPkg::Lock::Timeout=10 -o Acquire::Retries=0 -o Acquire::http::Timeout=10 -o Acquire::https::Timeout=10)
    if ! apt-cache show python3-websocket && (( ! ${#missing[@]} )); then
        packages "${limits[@]}" update || true
    fi
    packages "${limits[@]}" install -y --no-remove --no-install-recommends python3-websocket || true
fi

# Only the fixed envelope is accepted here. Do not forward extra fields
# (in particular a device replacement flag) to the SSH-only issuer.
parsed=$(printf '%s' "$request" | /usr/bin/python3 -IB -c '
import ipaddress, json, re, sys
def unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data
envelope = json.load(sys.stdin, object_pairs_hook=unique)
address = ipaddress.IPv4Address(envelope["public_ip"])
device = envelope["device"]
if (set(envelope) != {"public_ip", "device"} or str(address) != envelope["public_ip"]
        or not address.is_global or address.is_multicast or address.is_reserved
        or set(device) != {"id", "install"} or device["id"] not in ("mac", "windows")
        or not re.fullmatch("[0-9a-f]{32}", device["install"])):
    raise ValueError
print(address)
print(json.dumps(device, separators=(",", ":")))') || fail invalid
public_ip=${parsed%%$'\n'*}
request=${parsed#*$'\n'}

stage codex
error=codex
export PATH="$HOME/.local/bin:$PATH"
if ! command -v codex; then
    fetch https://chatgpt.com/codex/install.sh codex-install.sh
    CODEX_NON_INTERACTIVE=1 CODEX_INSTALL_DIR="$HOME/.local/bin" timeout 300 sh codex-install.sh
fi
[[ $(timeout 10 codex --version) == 'codex-cli '* ]]

stage server
error=package
# Stage the verified runtime and both native desktop peers on the target filesystem.
if [[ -e $runtime ]]; then error=existing; fi
/usr/bin/python3 -IB - "$archive" "$runtime" "$1" <<'PY'
from pathlib import Path
import hashlib, os, re, stat, sys, tarfile, tempfile
archive, target, digest = sys.argv[1:]
target = Path(target)
with tempfile.TemporaryDirectory(dir=Path(target).parent) as tmp, tarfile.open(archive, 'r:gz') as src:
    peers = {"Jarvis/jarvis/crossdesk/crossdesk-engine-" + arch
             for arch in ("x86_64", "aarch64")}
    required = peers | {"Jarvis/jarvis/crossdesk/NOTICE.txt", "Jarvis/jarvis/server/setup.py",
                        "Jarvis/jarvis/server/enrollment.py", "Jarvis/jarvis/server/turn_setup.py"}
    total = 0
    for item in src:
        total += item.size
        limit = 24 << 20 if item.name in peers else 8_000_000
        if (not item.isfile() or not 0 < item.size <= limit or total > 56 << 20
                or item.name not in required and not re.fullmatch(
                    r"Jarvis/(LICENSE|pyproject\.toml|jarvis/(?:\w+/)*\w+\.py)", item.name)):
            raise ValueError
        out = Path(tmp, item.name)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("xb") as stream, src.extractfile(item) as payload:
            stream.write(payload.read())
        if item.name in peers:
            out.chmod(0o700)
        required.discard(item.name)
    if required:
        raise ValueError
    tree = Path(tmp, "Jarvis")
    (tree / ".release").write_text(digest)
    if target.exists():
        # Verify the entire runtime before executing any code from it.
        def files(root):
            contents = {}
            for path in [root, *root.rglob("*")]:
                info = path.lstat()
                if info.st_uid != os.getuid() or info.st_mode & 0o022:
                    raise ValueError
                relative = path.relative_to(root)
                if stat.S_ISDIR(info.st_mode):
                    contents[relative] = None
                    continue
                limit = 24 << 20 if "Jarvis/" + relative.as_posix() in peers else 8_000_000
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                    raise ValueError
                contents[relative] = hashlib.sha256(path.read_bytes()).digest(), info.st_mode & 0o111
            return contents
        if files(target) != files(tree):
            raise ValueError
    else:
        tree.rename(target)
PY
error=service
if [[ ! -e $target ]]; then
    mkdir -p "$(dirname "$target")"
    pending=$(mktemp "$target.XXXXXXXX")
    cat "$unit" >"$pending"
    ln -T "$pending" "$target"
fi
cmp -s "$target" "$unit" || fail existing
cd "$runtime"
# The relay needs the server identity. A first run creates an empty registry.
# A repair only snapshots the current one, leaving all active identities intact.
error=setup
[[ $(registry_generation) == "$initial_registry" ]] || fail conflict
if ! ticket=$(printf '%s\n' "$request" | /usr/bin/python3 -BEs -m jarvis.server.setup --prepare-bootstrap); then
    result=$ticket
    exit 1
fi
if [[ $initial_registry != absent ]]; then
    [[ $(registry_generation) == "$initial_registry" ]] || fail conflict
fi
stage network
error=network
/usr/bin/python3 -BEs -m jarvis.server.turn_setup --public-ip "$public_ip"

stage service
error=service
if [[ $linger != yes ]]; then
    sudo -n loginctl enable-linger "$UID" || fail sudo
fi
systemctl --user daemon-reload
[[ $(systemctl --user show -p FragmentPath --value "$unit") == "$target" ]] || fail existing
systemctl --user enable --now "$unit"
pid=$(systemctl --user show -p MainPID --value "$unit")
[[ $pid =~ ^[1-9][0-9]*$ && /proc/$pid/cwd -ef $runtime ]]
verify_listener "$pid" < "$config"

# Only the issuer writes a proposal to fd 3 and consumes its receipt on fd 4.
# stdout carries the final status only. Never roll back a later revoke or pairing.
stage enroll
error=setup
if ! result=$(printf '%s\n%s\n' "$request" "$ticket" |
    /usr/bin/python3 -BEs -m jarvis.server.setup --confirm-bootstrap); then
    exit 1
fi
