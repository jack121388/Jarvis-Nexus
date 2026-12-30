#!/bin/bash
# Runs in the private upload directory of a single, verified SSH session.
# stdin is one device registration. Only protocol events go back to the app.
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

enroll() {
    cd "$runtime"
    stage enroll
    error=setup
    for attempt in 1 2 3 4; do
        if reply=$(printf '%s\n' "$request" | /usr/bin/python3 -BEs -m jarvis.server.setup --enroll-stdin); then
            break
        fi
        if [[ $attempt == 4 || $reply != *unverified* ]]; then
            result=$reply
            exit 1
        fi
        sleep 2
    done
}
# Check the listener belongs to this service, not another process on the port.
verify_listener() {
    /usr/bin/python3 -IB -c '
import json, pathlib, socket, sys, time
server = json.load(sys.stdin)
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
exec </dev/null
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
legacy_tree() {
    /usr/bin/python3 -IB - "$runtime" "$legacy_digest" <<'PY'
from pathlib import Path
import hashlib, os, stat, sys

# Hash the complete extracted tree, including .release, in relative path order.
root = Path(sys.argv[1])
manifest = hashlib.sha256()
for path in [root, *sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix())]:
    info = path.lstat()
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError
    if path == root:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError
        continue
    manifest.update(path.relative_to(root).as_posix().encode("ascii") + b"\0")
    if stat.S_ISDIR(info.st_mode):
        manifest.update(b"D")
    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 24 << 20:
        manifest.update(b"F" + hashlib.sha256(path.read_bytes()).digest())
    else:
        raise ValueError
if manifest.hexdigest() != sys.argv[2]:
    raise ValueError
PY
}

# An interrupted first install may have written its unit and first enrollment,
# but must not have started using a workspace. Never resume a stopped deployment.
unfinished() {
    [[ ! -e $data && ! -L $data ]] || fail upgrade
    [[ $(systemctl --user show -p MainPID --value "$unit") == 0 ]] || fail upgrade
    case "$(systemctl --user show -p ActiveState --value "$unit")" in
        inactive|failed) ;;
        *) fail upgrade ;;
    esac
    if [[ -e $target || -L $target ]]; then
        [[ -f $target && ! -L $target && -O $target ]] && cmp -s "$target" "$unit" || fail existing
    fi
    if [[ -e $config || -L $config ]]; then
        [[ -f $target && -f $config && -O $config && ! -L $config ]] || fail existing
        # Only the exact first registration written by this wizard is resumable.
        printf '%s' "$request" | /usr/bin/python3 -IB -c '
import json, pathlib, sys
path = pathlib.Path(sys.argv[1])
info = path.stat()
if info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 8192:
    raise ValueError
raw = path.read_bytes()
state = json.loads(raw)
expected = dict(ip=state["ip"], port=8787, devices=[json.load(sys.stdin)])
if raw != (json.dumps(expected, ensure_ascii=False, indent=2) + "\n").encode():
    raise ValueError' "$config" || fail existing
    fi
}
resume=0
if [[ -e $runtime ]]; then
    [[ -O $runtime && -f $runtime/.release && ! -L $runtime/.release ]] || fail existing
    installed=$(<"$runtime/.release")
    if [[ $installed != "$1" ]]; then
        # Pair each supported wizard release with its exact unpacked tree.
        case "$installed" in
            b51922fe35cc3d50dd567e82a2c587ea0a20f1989190c483ba65fbf9fa3bbbe6)
                legacy_digest=415e114300124d018b8e897987dbae30a906f8c316530204972fd66c258c5efd ;;
            53030741e8d7aec5dc0ba50ccc770ac2408ff07cb863aedab3abf69219f4aac8)
                legacy_digest=f01112a9b7cb251e4e18435c40befdf288ebd2eba01d5aa40c93044b8466b0be ;;
            7fa422c2854b9d41dbbe621c2bb349e1bfa2d6c2b327e85d70751d4ebee92f79)
                legacy_digest=810ac78cdd70c5ebc3fb007db487551eca21e8df7563adeaf158d7d343dc2bc5 ;;
            d1a6cd1064d0017b0d1c09d44b96eca98a6459772d9b295a67a4f5ce0a1d15b8)
                legacy_digest=567184a36331d67698cf511bf68cf07fec9b3e8da8e79065715919f5ab2244e4 ;;
            630752f750af352a95a815cfdfe2474fdf93b49f10639ed35098fa0db8a7af8d)
                legacy_digest=8b3d047f27bbcf01dbd2b4a868eb094ddf28ebae562a16f7504903211e7776a9 ;;
            dee8db1ebd232216f0ab3def5321ff3931cd56aec1d1e960fa0ce769a34d8950)
                legacy_digest=6fbfc3dcd821235c80f39f6e948fdff087fe837cbe57cbbb609692810e3d573c ;;
            5a5f45a55a49d5611e9b0b27c826596ddb30afff75e587b153fa4503bc83e335)
                legacy_digest=979e18b9503e624a570c521ab130bb8b1c01f349a501f5af17dcc0b6cced1675 ;;
            83b38b78c2262f87197f2bafa265d3569ab8b8543b9556aa5614c3396e72e315)
                legacy_digest=9bb098e3e8939dbf623096398276d682eee1d87c15e3e8782dbd38aa435fe6c1 ;;
            179d3daaabcd9f5bb288e720b881d52915c1534fc08c2c5026fe99d1c8788f62)
                legacy_digest=30562f268838b1f37f14d43a8f4a29873bf4f1bac549633b5a2dbcfc5f7343f9 ;;
            81693e460c12d86211538b1ed45a98f2a4154ffb9d366277864dd419ca84ad94)
                legacy_digest=72f10ef70e4ea6ea7aed11d40fafacf2ae684fbf563302e875542e47b03fc890 ;;
            b4cfd7c145d28e198c414ff8b5af02f19f4e7e40e5dafc7980c6ff10b71e5972)
                legacy_digest=e0aa9d3e1ddcd90956b5165e6be10015b1f75dc78894cd0f0a11579e6674507c ;;
            1ed80281d290c2a6018dd9bf8aa117ae0cd5c9684b724f61fa0a3b0e4b73409b)
                legacy_digest=716555fbfc4c8f7f6908711df34a6704ba4251337eb888b7a7d6728f6191218a ;;
            bc385f41d85b5b2d897f714eef2cb94fb024521e4b692f1003935ab240fa7967)
                legacy_digest=13783568f173ef648b58a72c3561b048e50410c8127cf2476fa3e98c1d0b36f9 ;;
            3fcfc3916858918df8f0bd0485988982055b3d47587d185dc943812ad570665f)
                legacy_digest=a09cfb32b9c0033ffeacd5b632cad88972c66e813b7933a66d2570c6e8f6b62e ;;
            f632c49184914926103cc6dee763e1aabd4131f54ca574ee889fa060725f1bb6)
                legacy_digest=320957f42de351ea66033448d6f4d9caaf4042df3748b4f7b9de89c75d176242 ;;
            24462644b46ee6530574dd51de21c489a5de3360958c39e18015a6e11acfc24e)
                legacy_digest=17dc655a8908774044ed48d66be8d29394bd06207f74929dd4e7840bf59663af ;;
            cb4dd7f10d50560bd1b867bcf45f74ce10fadecb73b5ed0b4bc3c0a1b2801072)
                legacy_digest=8b9cf7946908afeae07e4355df6c1908cf0bafc61d24504ecde34ca97840da44 ;;
            4db5219cde9b01144d3962a6a129273342a5a003154ee55ada5696ad7a952829)
                legacy_digest=b07e4d5a97da24b64e9669868246f1af317bcd34bf4cce1bdeab9cf11b4f3c3d ;;
            469c4883582b1d8a4a2b479873c2ea38f4af3c49507d58b1d781c860c2d19aee)
                legacy_digest=699fae71ecc753eda8304d8fccada7f61284f7b6203d1d31120b5be49a8c966c ;;
            41356dd09fbe940d67debde7b39a7cb73e41bf070f32868faad487bb6543d9d1)
                legacy_digest=5fd46700732a4d0fc9e871d2e851d3635e8bf7bf3943f86afb3913c23aae2bb3 ;;
            fe3c7f51cfbedaf107c7e89b1d4998073b3d7a650c56e955eca13ee9e16e4e8a)
                legacy_digest=d85b5dd27235034ef64276020eb15a56ef6b9f5db967db5dc7e4cbf442ac1f19 ;;
            *) fail existing ;;
        esac
        error=existing
        legacy_tree
        if systemctl --user is-active --quiet "$unit"; then
            [[ $fragment == "$target" && -f $target && -f $config && -O $config ]] || fail existing
            error=upgrade
            [[ $(systemctl --user show -p NeedDaemonReload --value "$unit") == no ]]
            pid=$(systemctl --user show -p MainPID --value "$unit")
            [[ $pid =~ ^[1-9][0-9]*$ && /proc/$pid/cwd -ef $runtime ]]
            verify_listener "$pid" < "$config"
            export PATH="$HOME/.local/bin:$PATH"
            enroll
            [[ $(systemctl --user show -p MainPID --value "$unit") == "$pid" ]] || fail service
            result=$reply
            exit 0
        fi
        unfinished
        resume=1
    fi
fi
linger=$(loginctl show-user "$UID" -p Linger --value)
if [[ $linger != yes ]]; then sudo -n true || fail sudo; fi

error=deps
missing=()
for tool in python3 git curl; do
    command -v "$tool" || missing+=("$tool")
done
[[ -s /etc/ssl/certs/ca-certificates.crt ]] || missing+=(ca-certificates)
if (( ${#missing[@]} )); then
    sudo -n true || fail sudo
    packages update
    packages install -y --no-remove --no-install-recommends "${missing[@]}"
fi

# DingTalk is optional. Offline package mirrors must not block other channels.
if ! /usr/bin/python3 -IB -c 'from websocket import ABNF, WebSocketTimeoutException, create_connection' && sudo -n true; then
    limits=(-o DPkg::Lock::Timeout=10 -o Acquire::Retries=0 -o Acquire::http::Timeout=10 -o Acquire::https::Timeout=10)
    if ! apt-cache show python3-websocket && (( ! ${#missing[@]} )); then
        packages "${limits[@]}" update || true
    fi
    packages "${limits[@]}" install -y --no-remove --no-install-recommends python3-websocket || true
fi

stage network
error=network
if ! command -v tailscale; then
    sudo -n true || fail sudo
    list=/etc/apt/sources.list.d/tailscale.list
    if [[ ! -e $list && ! -e /etc/apt/sources.list.d/tailscale.sources ]]; then
        # The key is scoped to this repository, never added to global APT trust.
        repo=https://pkgs.tailscale.com/stable/ubuntu
        key=/usr/share/keyrings/tailscale-archive-keyring.gpg
        digest=3e03dacf222698c60b8e2f990b809ca1b3e104de127767864284e6c228f1fb39
        if [[ ! -e $key ]]; then
            fetch "$repo/$VERSION_CODENAME.noarmor.gpg" key.gpg
            printf '%s  key.gpg\n' "$digest" | sha256sum -c -
            sudo -n install -m 0644 -T key.gpg "$key"
        fi
        printf '%s  %s\n' "$digest" "$key" | sha256sum -c -
        printf 'deb [signed-by=%s] %s %s main\n' "$key" "$repo" "$VERSION_CODENAME" >tailscale.list
        sudo -n install -m 0644 -T tailscale.list "$list"
    fi
    packages update
    packages install -y --no-remove --no-install-recommends tailscale
    sudo -n systemctl enable --now tailscaled.service
elif ! systemctl is-active --quiet tailscaled.service; then
    sudo -n systemctl start tailscaled.service
fi

network_state() {
    timeout 6 tailscale status --json | python3 -I -c 'import json,sys; print(json.load(sys.stdin)["BackendState"])'
}
error=offline
for attempt in 1 2 3 4; do
    if state=$(network_state) && [[ $state != NoState && $state != Starting ]]; then break; fi
    sleep 1
done
if [[ $state != Running ]]; then
    [[ $state == NeedsLogin || $state == Stopped || $state == Starting || $state == NeedsMachineAuth ]]
    waiting=login
    if [[ $state == NeedsMachineAuth ]]; then waiting=approval; fi
    stage "$waiting"
    error=login
    sudo -n true || fail sudo
    # No logout, reset, route changes or credentials. Keep only a validated
    # browser URL from the CLI stream, dropping the QR image and diagnostics.
    auth='"AuthURL"[[:space:]]*:[[:space:]]*"(https://login\.tailscale\.com/a/[A-Za-z0-9_-]{8,128})"'
    approval='"BackendState"[[:space:]]*:[[:space:]]*"NeedsMachineAuth"'
    sudo -n tailscale up --json --timeout=4m | while true; do
        if IFS= read -r -t 5 line; then
            if [[ $line =~ $approval && $waiting != approval ]]; then
                waiting=approval
                stage "$waiting"
            fi
            if [[ $line =~ $auth ]]; then
                printf '{"auth_url":"%s"}\n' "${BASH_REMATCH[1]}" >&3
            fi
        elif (( $? > 128 )); then
            stage "$waiting"
        else
            break
        fi
    done
    [[ $(network_state) == Running ]] || fail offline
fi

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
if (( resume )); then
    legacy_tree
    unfinished
fi
python3 -I - "$archive" "$runtime" "$1" "$resume" <<'PY'
from pathlib import Path
import re, sys, tarfile, tempfile
archive, target, digest, *options = sys.argv[1:]
target = Path(target)
with tempfile.TemporaryDirectory(dir=Path(target).parent) as tmp, tarfile.open(archive, 'r:gz') as src:
    peers = {"Jarvis/jarvis/crossdesk/crossdesk-engine-" + arch
             for arch in ("x86_64", "aarch64")}
    required = peers | {"Jarvis/jarvis/crossdesk/NOTICE.txt"}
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
    if not (tree / "jarvis/server/setup.py").is_file():
        raise ValueError
    (tree / ".release").write_text(digest)
    if options == ["1"]:
        # Publish without a gap. Preserve the previous runtime separately.
        import ctypes, os
        staging = Path(tempfile.mkdtemp(prefix=".prior-", dir=target.parent))
        ready = staging / "runtime"
        tree.rename(ready)
        swap = ctypes.CDLL(None, use_errno=True).renameat2
        swap.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        if swap(-100, os.fsencode(ready), -100, os.fsencode(target), 2):
            ready.rename(tree)
            staging.rmdir()
            raise OSError("Cannot replace incomplete runtime")
    elif target.exists():
        # Bytecode is disabled, so every runtime file must match this release.
        def files(root):
            contents = {}
            for path in root.rglob("*"):
                if path.is_symlink() or path.stat().st_mode & 0o022:
                    raise ValueError
                if not path.is_dir():
                    limit = 24 << 20 if "Jarvis/" + path.relative_to(root).as_posix() in peers else 8_000_000
                    if not path.is_file() or path.stat().st_size > limit:
                        raise ValueError
                    contents[path.relative_to(root)] = path.read_bytes(), path.stat().st_mode & 0o111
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
enroll

stage service
error=service
if [[ $linger != yes ]]; then
    sudo -n loginctl enable-linger "$UID" || fail sudo
fi
systemctl --user daemon-reload
[[ $(systemctl --user show -p FragmentPath --value "$unit") == "$target" ]] || fail existing
systemctl --user enable --now "$unit"
pid=$(systemctl --user show -p MainPID --value "$unit")
[[ $pid =~ ^[1-9][0-9]*$ ]]
printf '%s' "$reply" | verify_listener "$pid"
result=$reply
