"""Deploy the bundled server to one explicitly approved SSH destination."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time

from ..i18n import labels, tr
from .tailscale import APPROVAL_URL, Device, inspect_network, validate_login_url


_ARCHIVE_SHA256 = "3fcfc3916858918df8f0bd0485988982055b3d47587d185dc943812ad570665f"
_BOOTSTRAP_SHA256 = "5e35ea52fbfafaee0e7019d0a4ff226ac377946f54c9a684e126912753a3308f"
_STAGES = labels({
    "system": "正在检查 Ubuntu 和部署权限…",
    "network": "正在配置服务器的 Tailscale…",
    "login": "正在等待服务器加入 Tailscale…",
    "approval": "请由管理员在 Tailscale 控制台批准服务器加入网络。",
    "codex": "正在检查并安装 Codex…",
    "server": "正在安装 Jarvis 服务器…",
    "enroll": "正在核对本机身份并登记…",
    "service": "正在启动 Jarvis 服务…",
})
_ERRORS = labels({
    "invalid": "本机身份无效，请重新连接 Tailscale。",
    "offline": "服务器未接入 Tailscale，请检查网络和设备审批。",
    "account": "请使用与本机相同的 Tailscale 账号连接服务器。",
    "unverified": "服务器暂时无法验证这台电脑，请确认两台设备均在线。",
    "conflict": "已有设备登记或地址与本次不符，请先核对服务器配置。",
    "setup": "无法完成设备登记，请检查服务器配置和目录权限。",
    "system": "请使用支持 systemd 的 Ubuntu 22.04 或更新版本，并以普通用户登录。",
    "sudo": "请使用可以通过 sudo 免密安装依赖的服务器用户。",
    "package": "安装文件校验失败，请重新下载安装包。",
    "deps": "无法安装系统依赖，请检查服务器的软件源和网络。",
    "network": "无法安装 Tailscale，请检查服务器网络。",
    "login": "服务器未完成 Tailscale 登录，请重试并在浏览器中确认。",
    "codex": "无法安装 Codex，请检查服务器到官方安装站点的连接。",
    "existing": "服务器已有独立配置，未覆盖。请连接已有服务，或在服务器上登记本机。",
    "upgrade": "请先升级 Jarvis 服务器后重试。",
    "service": "无法启动 Jarvis，请检查服务器的 systemd 用户服务。",
    "busy": "服务器正在部署，请稍后重试。",
})
_MISMATCH = "服务器身份与已知或已确认的指纹不符，已停止。请在服务器控制台核对 SSH 主机密钥。"
_CONNECT = "无法连接 SSH，请检查服务器地址、端口和网络。"
_AUTH = "SSH 登录失败，请核对用户名和私钥，或在系统 SSH 代理中解锁密钥。"
_INTERRUPTED = "部署没有完成，请检查 SSH 连接及服务器状态后重试。"


@dataclass(frozen=True)
class Event:
    state: str
    message: str = ""
    url: str = field(default="", repr=False)
    fingerprint: str = ""
    base: str = ""


class _Failure(Exception):
    """Only fixed, user-facing messages are allowed here."""


def _bundle() -> tuple[bytes, bytes]:
    here = Path(__file__).resolve()
    archive = here.parents[1] / "assets" / "Jarvis-Server-Linux.tar.gz"
    if not archive.exists() and not getattr(sys, "frozen", False):
        archive = here.parents[4] / archive.name
    try:
        script = here.with_name("bootstrap.sh").read_bytes().replace(b"\r\n", b"\n")
    except OSError:
        raise _Failure(tr("无法读取内置的服务器部署脚本，请重新安装 Jarvis。")) from None
    if hashlib.sha256(script).hexdigest() != _BOOTSTRAP_SHA256:
        raise _Failure(tr("服务器部署脚本校验失败，请重新下载并安装 Jarvis。"))
    try:
        data = archive.read_bytes()
    except OSError:
        raise _Failure(tr("无法读取 Jarvis 服务器安装包，请检查安装文件是否齐全。")) from None
    if hashlib.sha256(data).hexdigest() != _ARCHIVE_SHA256:
        raise _Failure(_ERRORS["package"])
    return script, data


def _openssh(name: str) -> str:
    if sys.platform == "win32":
        path = Path(os.environ.get("SystemRoot", "")) / "System32/OpenSSH" / (name + ".exe")
    else:
        path = Path("/usr/bin") / name
    if not path.is_absolute() or not path.is_file():
        raise _Failure(tr("请先安装系统的 OpenSSH 客户端。"))
    return str(path)


def _ssh_args(port, key_file):
    args = [
        "-T", "-S", "none", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "UpdateHostKeys=no", "-o", "VerifyHostKeyDNS=no", "-o", "FingerprintHash=sha256",
        "-o", "PreferredAuthentications=publickey", "-o", "PermitLocalCommand=no",
        "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
        "-o", "ConnectTimeout=12", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
    ]
    if port:
        args += ["-p", port]
    if key_file:
        path = Path(key_file)
        if (not path.is_absolute() or path.as_posix().startswith("//") or not key_file.isprintable()
                or "%" in key_file or "${" in key_file or not path.is_file()):
            raise _Failure(tr("请选择本机已有的 SSH 私钥文件。"))
        args += ["-o", "IdentitiesOnly=yes", "-i", str(path)]
    return args


def _target(value):
    match = re.fullmatch(
        r"([A-Za-z_][A-Za-z0-9_.-]{0,63}@)?"
        r"([A-Za-z0-9_][A-Za-z0-9_.-]{0,252}|\[[0-9A-Fa-f:]{2,39}\])(?::([1-9][0-9]{0,4}))?",
        value.strip(),
    )
    if not match or (match[3] and int(match[3]) > 65535):
        raise _Failure(tr("请填写 SSH 别名或“用户名@服务器地址”，可在末尾加端口号。"))
    host = match[2]
    if host.startswith("["):
        try:
            host = str(ipaddress.IPv6Address(host[1:-1]))
        except ValueError:
            raise _Failure(tr("请检查服务器的 IPv6 地址。")) from None
    return (match[1] or "") + host, match[3]


def target_error(value: str) -> str:
    """Validate the destination locally before asking the user to grant access."""
    try:
        _target(value)
    except _Failure as exc:
        return str(exc)
    return ""


@contextmanager
def _process(command, cancel, seconds, *, upload=False, merge=False):
    # A blocked pipe read or write must also respond to a closed setup dialog.
    if cancel.is_set():
        raise _Failure(tr(_INTERRUPTED))
    with subprocess.Popen(
        command, stdin=subprocess.PIPE if upload else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT if merge else subprocess.DEVNULL,
        env=dict(os.environ, LC_ALL="C", SSH_ASKPASS_REQUIRE="never"),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as child:
        done = threading.Event()
        deadline = time.monotonic() + seconds

        def monitor():
            while not done.wait(.15):
                if cancel.is_set() or time.monotonic() >= deadline:
                    child.kill()
                    return

        watcher = threading.Thread(target=monitor, daemon=True)
        watcher.start()
        try:
            yield child
        finally:
            done.set()
            watcher.join()
            if child.poll() is None:
                child.kill()
            if time.monotonic() >= deadline:
                raise _Failure(tr("等待服务器响应超时，请检查状态后重试。"))


def _capture(command, cancel, *, merge=False):
    with _process(command, cancel, 25, merge=merge) as child:
        output = child.stdout.read(128 << 10)
        if len(output) == 128 << 10:
            raise _Failure(tr(_CONNECT))
        return child.wait(), output


def _verify(ssh, target, trusted, pin, cancel):
    """Honor OpenSSH's real configuration and reject all changed or revoked keys."""
    rc, config = _capture([*ssh, "-G", target], cancel)
    options = dict(line.split(b" ", 1) for line in config.splitlines() if b" " in line)
    host, port = options.get(b"hostname", b""), options.get(b"port", b"")
    if (rc or not re.fullmatch(rb"[A-Za-z0-9_:][A-Za-z0-9_.:-]{0,252}", host)
            or not re.fullmatch(rb"[1-9][0-9]{0,4}", port) or int(port) > 65535
            or options.get(b"proxycommand", b"none") != b"none"
            or options.get(b"proxyjump", b"none") != b"none"):
        raise _Failure(tr("请使用可直接连接的服务器地址或 SSH 别名。"))
    if options.get(b"user") in (b"root", b"0"):
        raise _Failure(_ERRORS["system"])

    rc, output = _capture([*ssh, "-v", target, "true"], cancel, merge=True)
    key = re.search(rb"(?m)^debug1: Server host key: ssh-ed25519 (SHA256:[A-Za-z0-9+/]{43})\r?$", output)
    if trusted and ((not key and not rc) or (key and trusted != key[1].decode("ascii"))):
        raise _Failure(tr(_MISMATCH))
    if rc == 0:
        return None
    if b"IDENTIFICATION HAS CHANGED" in output or b"REVOKED HOST KEY" in output:
        raise _Failure(tr(_MISMATCH))
    if b"Permission denied" in output:
        raise _Failure(tr(_AUTH))
    unknown = re.search(
        rb"(?m)^No ED25519 host key is known for ([a-zA-Z0-9_:.\[\]-]+) "
        rb"and you have requested strict checking\.\r?$", output)
    if not key or not unknown or b"Host key verification failed" not in output:
        if b"Host key verification failed" in output:
            raise _Failure(tr("SSH 未能验证主机，请先使用系统 OpenSSH 核对并信任服务器。"))
        raise _Failure(tr(_CONNECT))
    if not trusted:
        return Event("trust", tr("请在服务器控制台运行 ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub，"
                     "仅在 SHA256 指纹完全一致时确认。"), fingerprint=key[1].decode("ascii"))

    # Fetch just the approved key for this single endpoint. Never add a key to
    # the user's permanent trust store, or use an unverified response as trust.
    rc, raw = _capture([_openssh("ssh-keyscan"), "-T", "10", "-t", "ed25519",
                        "-p", port.decode(), host.decode()], cancel)
    fields = raw.split()
    if rc or len(fields) != 3 or fields[1] != b"ssh-ed25519":
        raise _Failure(tr(_CONNECT))
    digest = hashlib.sha256(base64.b64decode(fields[2], validate=True)).digest()
    if "SHA256:" + base64.b64encode(digest).decode().rstrip("=") != trusted:
        raise _Failure(tr(_MISMATCH))
    pin.write_bytes(unknown[1] + b" ssh-ed25519 " + fields[2] + b"\n")
    ssh += ["-o", 'UserKnownHostsFile="' + pin.as_posix() + '"', "-o", "HostKeyAlgorithms=ssh-ed25519"]
    # The unknown-host check stopped before OpenSSH could verify the user key.
    rc, output = _capture([*ssh, target, "true"], cancel, merge=True)
    if rc:
        if b"Host key verification failed" in output:
            raise _Failure(tr(_MISMATCH))
        raise _Failure(tr(_AUTH) if b"Permission denied" in output else tr(_CONNECT))
    return None


def _transfer(local):
    script, archive = _bundle()
    digest = hashlib.sha256(script).hexdigest()
    # Only lengths and hex digests enter the command. All device fields go over
    # stdin as JSON, separate from the fixed, integrity-checked bootstrap files.
    command = f"""set -eu
umask 077
d=$(mktemp -d /tmp/jarvis-install.XXXXXXXXXX)
cleanup() {{
    rm -f -- "$d/bootstrap.sh" "$d/Jarvis-Server-Linux.tar.gz" "$d/jarvis-server.service"
    rm -f -- "$d/key.gpg" "$d/tailscale.list" "$d/codex-install.sh"
    rmdir -- "$d"
}}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
cd "$d"
/usr/bin/head -c {len(script)} > bootstrap.sh
/usr/bin/head -c {len(archive)} > Jarvis-Server-Linux.tar.gz
printf '%s  %s\\n' {digest} bootstrap.sh {_ARCHIVE_SHA256} Jarvis-Server-Linux.tar.gz | sha256sum -c --status -
/bin/bash bootstrap.sh {_ARCHIVE_SHA256}"""
    identity = dict(id=local.os, ip=local.ip, node=local.node, user=local.user)
    return command, script + archive + json.dumps(identity).encode() + b"\n"


def _deploy(ssh, target, local, emit, cancel):
    command, payload = _transfer(local)
    result = None
    login = stage = ""
    with _process([*ssh, target, command], cancel, 21 * 60, upload=True) as child:
        child.stdin.write(payload)
        child.stdin.close()
        for _ in range(256):
            line = child.stdout.readline(4097)
            if not line:
                break
            if len(line) > 4096 or result is not None:
                raise _Failure(tr(_INTERRUPTED))
            data = json.loads(line)
            if not isinstance(data, dict):
                raise _Failure(tr(_INTERRUPTED))
            if "ok" in data:
                result = data
            elif "auth_url" in data:
                url = data["auth_url"]
                if not validate_login_url(url) or (login and login != url):
                    raise _Failure(_ERRORS["login"])
                if not login:
                    emit(Event("login", tr("请在 Chrome 中用同一账号为服务器授权。"), url=url))
                    login = url
            elif data.get("stage") in _STAGES:
                if stage != data["stage"]:
                    stage = data["stage"]
                    if stage == "approval":
                        emit(Event("approval", _STAGES[stage], url=APPROVAL_URL))
                    else:
                        emit(Event("progress", _STAGES[stage]))
            else:
                raise _Failure(tr(_INTERRUPTED))
        else:
            raise _Failure(tr(_INTERRUPTED))
        rc = child.wait()
    if result and result["ok"] is False:
        raise _Failure(_ERRORS.get(result.get("code"), tr(_INTERRUPTED)))
    if rc or not result or result["ok"] is not True:
        raise _Failure(tr(_INTERRUPTED))
    return result


def _confirm_peer(result, local, cancel):
    ip, port, node = result.get("ip"), result.get("port"), result.get("node")
    if (type(port) is not int or not 0 < port <= 65535 or not isinstance(ip, str)
            or ipaddress.IPv4Address(ip) not in ipaddress.ip_network("100.64.0.0/10")
            or ip == local.ip or not isinstance(node, str) or not node or node == local.node):
        raise _Failure(tr(_INTERRUPTED))
    deadline = time.monotonic() + 20
    while not cancel.is_set():
        network = inspect_network()
        if network.state == "ready" and network.local != local:
            raise _Failure(_ERRORS["invalid"])
        if network.state == "ready":
            for peer in network.peers:
                if peer.ip == ip or peer.node == node:
                    if (peer.ip, peer.node, peer.user, peer.os) != (ip, node, local.user, "linux"):
                        raise _Failure(_ERRORS["unverified"])
                    return Event("ready", tr("已确认服务器身份。"), base=f"http://{ip}:{port}")
        if time.monotonic() >= deadline:
            break
        cancel.wait(.75)
    raise _Failure(tr("尚未在本机私网中确认服务器，请检查 Tailscale 后重新连接。"))


def provision(target: str, local: Device, emit, cancel: threading.Event, *, trusted="", key_file="") -> Event:
    """Run off the GUI thread after the user has authorized enrollment of this device."""
    try:
        destination, port = _target(target)
        ssh = [_openssh("ssh"), *_ssh_args(port, key_file)]
        emit(Event("progress", tr("正在验证 SSH 服务器身份…")))
        with tempfile.TemporaryDirectory(prefix="jarvis-ssh-") as folder:
            prompt = _verify(ssh, destination, trusted, Path(folder) / "known_hosts", cancel)
            if prompt:
                return prompt
            network = inspect_network()
            if (network.state != "ready" or not local or network.local != local
                    or local.os not in ("windows", "mac")):
                raise _Failure(_ERRORS["invalid"])
            emit(Event("progress", tr("正在传输并校验安装文件…")))
            result = _deploy(ssh, destination, local, emit, cancel)
        emit(Event("progress", tr("正在核对私网中的服务器…")))
        event = _confirm_peer(result, local, cancel)
    except _Failure as exc:
        event = Event("error", str(exc))
    except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        event = Event("error", tr(_INTERRUPTED))
    return Event("cancelled", tr("已停止等待，请确认服务器状态。")) if cancel.is_set() else event
