"""Deploy the bundled server to one explicitly approved SSH destination."""
from __future__ import annotations

import base64
from contextlib import contextmanager, suppress
from dataclasses import dataclass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time

from ..i18n import labels, tr
from . import credentials, deploy_receipt


_ARCHIVE_SHA256 = "908886e471f20edf5e547a39981ab70f5c4bbaa8f0041e26851c071a727685db"
_BOOTSTRAP_SHA256 = "d8e67412f902e46b8f2fe7beef7e2bf34b4def2a718856d6d559fed3285005f0"
_STAGES = labels({
    "system": "正在检查 Ubuntu 和部署权限…",
    "network": "正在配置设备直连与中继…",
    "codex": "正在检查并安装 Codex…",
    "server": "正在安装 Jarvis 服务器…",
    "enroll": "正在核对本机身份并登记…",
    "service": "正在启动 Jarvis 服务…",
})
_ERRORS = labels({
    "invalid": "未能验证本机身份，请核对服务器和设备登记。",
    "conflict": "服务器已有不同的设备登记，请先核对原授权。",
    "credentials": "未能保存设备凭据，请检查本机配置目录和服务器登记。",
    "setup": "无法完成设备登记，请检查服务器配置和目录权限。",
    "system": "请使用支持 systemd 的 Ubuntu 22.04 或更新版本，并以普通用户登录。",
    "sudo": "请使用可以通过 sudo 免密安装依赖的服务器用户。",
    "package": "安装文件校验失败，请重新下载安装包。",
    "deps": "无法安装系统依赖，请检查服务器的软件源和网络。",
    "network": "无法配置设备直连与中继，请检查服务器网络和端口。",
    "codex": "无法安装 Codex，请检查服务器到官方安装站点的连接。",
    "existing": "服务器已有独立配置，未覆盖。请连接已有服务，或在服务器上登记本机。",
    "upgrade": "服务器需要单独迁移或升级。已保留原配置和服务。",
    "service": "无法启动 Jarvis，请检查服务器的 systemd 用户服务。",
    "busy": "服务器正在部署，请稍后重试。",
})
_MISMATCH = "服务器身份与已知或已确认的指纹不符，已停止。请在服务器控制台核对 SSH 主机密钥。"
_CONNECT = "无法连接 SSH，请检查服务器地址、端口和网络。"
_AUTH = "SSH 登录失败，请核对用户名和私钥，或在系统 SSH 代理中解锁密钥。"
_INTERRUPTED = "部署没有完成，请检查 SSH 连接及服务器状态后重试。"
_UNCONFIRMED = "未收到登记确认。请选「手动输入地址」检查连接，仍无法连接时再重新部署。"
_DESTINATION = "请使用可直接连接的服务器 IPv4 地址、域名或 SSH 别名。"
_PUBLIC_IP = "请使用固定的公网 IPv4 地址，或仅指向这个地址的域名。"


@dataclass(frozen=True)
class Event:
    state: str
    message: str = ""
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
        "-4", "-T", "-S", "none", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "UpdateHostKeys=no", "-o", "VerifyHostKeyDNS=no", "-o", "FingerprintHash=sha256",
        "-o", "HostKeyAlgorithms=ssh-ed25519",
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
        r"([A-Za-z0-9_][A-Za-z0-9_.-]{0,252})(?::([1-9][0-9]{0,4}))?",
        value.strip(),
    )
    if not match or (match[3] and int(match[3]) > 65535):
        raise _Failure(tr("请填写 SSH 别名或“用户名@服务器地址”，可在末尾加端口号。"))
    return (match[1] or "") + match[2], match[3]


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


def _public_ip(hostname):
    """Publish one reachable address to the relay, never an SSH alias or bind address."""
    try:
        addresses = {row[4][0] for row in
                     socket.getaddrinfo(hostname, None, socket.AF_INET, socket.SOCK_STREAM)}
        if len(addresses) == 1:
            address = ipaddress.IPv4Address(addresses.pop())
            if address.is_global and not address.is_multicast and not address.is_reserved:
                return str(address)
    except (ValueError, OSError):
        pass
    raise _Failure(tr(_PUBLIC_IP))


def _verify(ssh, target, trusted, pin, cancel):
    """Honor OpenSSH's real configuration and reject all changed or revoked keys."""
    rc, config = _capture([*ssh, "-G", target], cancel)
    options = dict(line.split(b" ", 1) for line in config.splitlines() if b" " in line)
    host, port = options.get(b"hostname", b""), options.get(b"port", b"")
    if (rc or not re.fullmatch(rb"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host)
            or not re.fullmatch(rb"[1-9][0-9]{0,4}", port) or int(port) > 65535
            or options.get(b"proxycommand", b"none") != b"none"
            or options.get(b"proxyjump", b"none") != b"none"):
        raise _Failure(tr(_DESTINATION))
    if options.get(b"user") in (b"root", b"0"):
        raise _Failure(_ERRORS["system"])

    # The SSH alias is local to OpenSSH. HTTPS must use its effective host,
    # never a bind address or a redirect supplied by the enrollment response.
    hostname = host.decode("ascii")
    try:
        credentials.normalize_base(f"https://{hostname}:8787")
    except ValueError:
        raise _Failure(tr(_DESTINATION)) from None
    public_ip = _public_ip(hostname)
    ssh += ["-o", "Port=" + port.decode("ascii")]
    rc, output = _capture([*ssh, "-o", "HostName=" + hostname, "-v", target, "true"], cancel, merge=True)
    key = re.search(rb"(?m)^debug1: Server host key: ssh-ed25519 (SHA256:[A-Za-z0-9+/]{43})\r?$", output)
    if trusted and key and trusted != key[1].decode("ascii"):
        raise _Failure(tr(_MISMATCH))
    if b"IDENTIFICATION HAS CHANGED" in output or b"REVOKED HOST KEY" in output:
        raise _Failure(tr(_MISMATCH))
    if rc:
        if b"Permission denied" in output:
            raise _Failure(tr(_AUTH))
        unknown = re.search(
            rb"(?m)^No ED25519 host key is known for [a-zA-Z0-9_:.\[\]-]+ "
            rb"and you have requested strict checking\.\r?$", output)
        if not key or not unknown or b"Host key verification failed" not in output:
            if b"Host key verification failed" in output:
                raise _Failure(tr("SSH 未能验证主机，请先使用系统 OpenSSH 核对并信任服务器。"))
            raise _Failure(tr(_CONNECT))
        if not trusted:
            return Event("trust", tr("请在服务器控制台运行 ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub，"
                         "仅在 SHA256 指纹完全一致时确认。"), fingerprint=key[1].decode("ascii"))
    if not key:
        raise _Failure(tr(_MISMATCH))

    # Pin the exact key checked by OpenSSH or approved on the trust screen
    # for the entire install. The key scan provides bytes, never trust.
    rc, raw = _capture([_openssh("ssh-keyscan"), "-4", "-T", "10", "-t", "ed25519",
                        "-p", port.decode("ascii"), public_ip], cancel)
    fields = raw.split()
    if rc or len(fields) != 3 or fields[1] != b"ssh-ed25519":
        raise _Failure(tr(_CONNECT))
    digest = hashlib.sha256(base64.b64decode(fields[2], validate=True)).digest()
    if b"SHA256:" + base64.b64encode(digest).rstrip(b"=") != key[1]:
        raise _Failure(tr(_MISMATCH))
    pin.write_bytes(b"jarvis-install ssh-ed25519 " + fields[2] + b"\n")
    ssh += ["-o", "HostName=" + public_ip, "-o", 'UserKnownHostsFile="' + pin.as_posix() + '"',
            "-o", "GlobalKnownHostsFile=none", "-o", "HostKeyAlias=jarvis-install"]
    if b"knownhostscommand" in options:
        ssh += ["-o", "KnownHostsCommand=none"]
    # The unknown-host check stopped before OpenSSH could verify the user key.
    rc, output = _capture([*ssh, target, "true"], cancel, merge=True)
    if rc:
        if b"Host key verification failed" in output:
            raise _Failure(tr(_MISMATCH))
        raise _Failure(tr(_AUTH) if b"Permission denied" in output else tr(_CONNECT))
    return hostname, public_ip


def _transfer(local, install, public_ip):
    script, archive = _bundle()
    digest = hashlib.sha256(script).hexdigest()
    # Only lengths and hex digests enter the command. All device fields go over
    # stdin as JSON, separate from the fixed, integrity-checked bootstrap files.
    command = f"""set -eu
umask 077
d=$(mktemp -d /tmp/jarvis-install.XXXXXXXXXX)
cleanup() {{
    rm -f -- "$d/bootstrap.sh" "$d/Jarvis-Server-Linux.tar.gz" "$d/jarvis-server.service"
    rm -f -- "$d/codex-install.sh"
    rmdir -- "$d"
}}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
cd "$d"
/usr/bin/head -c {len(script)} > bootstrap.sh
/usr/bin/head -c {len(archive)} > Jarvis-Server-Linux.tar.gz
printf '%s  %s\\n' {digest} bootstrap.sh {_ARCHIVE_SHA256} Jarvis-Server-Linux.tar.gz | sha256sum -c --status -
/bin/bash bootstrap.sh {_ARCHIVE_SHA256}"""
    request = dict(public_ip=public_ip, device=dict(id=local, install=install))
    return command, script + archive + json.dumps(request).encode() + b"\n"


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise _Failure(tr(_INTERRUPTED))
    return data


def _stage_peer(data, hostname, local, install):
    if set(data) != {"pending", "port", "credentials", "previous"}:
        raise _Failure(tr(_INTERRUPTED))
    nonce, port, bundle, previous = (data[k] for k in ("pending", "port", "credentials", "previous"))
    if (not isinstance(nonce, str) or not re.fullmatch("[0-9a-f]{32}", nonce)
            or type(port) is not int or not 0 < port <= 65535
            or not isinstance(previous, str) or (previous and not re.fullmatch("[0-9a-f]{64}", previous))
            or not isinstance(bundle, dict) or bundle.get("id") != local or bundle.get("install") != install):
        raise _Failure(tr(_INTERRUPTED))
    try:
        base = credentials.normalize_base(f"https://{hostname}:{port}")
        return nonce, deploy_receipt.stage(base, bundle, previous)
    except (ValueError, OSError):
        raise _Failure(_ERRORS["credentials"]) from None


def _deploy(ssh, target, local, install, hostname, public_ip, emit, cancel):
    command, payload = _transfer(local, install, public_ip)
    result = staged = None
    sent = False
    stage = ""
    try:
        with _process([*ssh, target, command], cancel, 21 * 60, upload=True) as child:
            child.stdin.write(payload)
            child.stdin.flush()  # Keep the SSH write half open for one confirmation.
            for _ in range(256):
                line = child.stdout.readline(16385)
                if not line:
                    break
                if len(line) > 16384 or result is not None or not line.endswith(b"\n"):
                    raise _Failure(tr(_INTERRUPTED))
                data = json.loads(line, object_pairs_hook=_unique)
                if not isinstance(data, dict):
                    raise _Failure(tr(_INTERRUPTED))
                if "ok" in data:
                    result = data
                elif staged is None and set(data) == {"stage"} and data["stage"] in _STAGES:
                    if stage != data["stage"]:
                        stage = data["stage"]
                        emit(Event("progress", _STAGES[stage]))
                elif staged is None and stage == "enroll" and "pending" in data and not cancel.is_set():
                    nonce, staged = _stage_peer(data, hostname, local, install)
                    if cancel.is_set():
                        raise _Failure(tr(_INTERRUPTED))
                    sent = True  # A pipe error from now on has an uncertain outcome.
                    child.stdin.write((nonce + "\n").encode("ascii"))
                    child.stdin.close()
                else:
                    raise _Failure(tr(_INTERRUPTED))
            else:
                raise _Failure(tr(_INTERRUPTED))
            rc = child.wait()
        if result and result["ok"] is False:
            if result.get("code") in ("conflict", "interrupted"):
                sent = False  # Explicit rejection before publishing the registry.
            raise _Failure(_ERRORS.get(result.get("code"), tr(_INTERRUPTED)))
        if (rc or not staged or not result or result.get("ok") is not True
                or result != {"ok": True, "receipt": nonce}):
            raise _Failure(tr(_INTERRUPTED))
        staged.publish()
        return Event("ready", tr("已确认服务器身份。"), base=staged.base)
    except (_Failure, OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        if staged is not None:
            if sent:
                # The server may have committed. Keep the protected candidate
                # separate until a wizard check establishes which record is live.
                from .connection import remember_enrollment
                with suppress(OSError, ValueError):
                    remember_enrollment(staged.base)
                raise _Failure(tr(_UNCONFIRMED)) from None
            with suppress(OSError, ValueError):
                staged.discard()
        raise


def provision(target: str, local: str, emit, cancel: threading.Event, *, trusted="", key_file="") -> Event:
    """Run off the GUI thread after the user has authorized enrollment of this device."""
    try:
        if local not in ("windows", "mac") or credentials.role() != local:
            raise _Failure(_ERRORS["invalid"])
        destination, port = _target(target)
        ssh = [_openssh("ssh"), *_ssh_args(port, key_file)]
        emit(Event("progress", tr("正在验证 SSH 服务器身份…")))
        with tempfile.TemporaryDirectory(prefix="jarvis-ssh-") as folder:
            verified = _verify(ssh, destination, trusted, Path(folder) / "known_hosts", cancel)
            if isinstance(verified, Event):
                return verified
            hostname, public_ip = verified
            install = credentials.installation()
            if not isinstance(install, str) or not re.fullmatch("[0-9a-f]{32}", install):
                raise _Failure(_ERRORS["invalid"])
            emit(Event("progress", tr("正在传输并校验安装文件…")))
            event = _deploy(ssh, destination, local, install, hostname, public_ip, emit, cancel)
    except _Failure as exc:
        event = Event("error", str(exc))
    except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        event = Event("error", tr(_INTERRUPTED))
    return Event("cancelled", tr("已停止等待，请确认服务器状态。")) if cancel.is_set() else event
