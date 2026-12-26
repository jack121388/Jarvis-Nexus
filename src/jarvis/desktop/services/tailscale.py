"""Inspect the local Tailscale client and handle explicit setup actions off the UI thread."""
from __future__ import annotations

from dataclasses import dataclass, field
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

APPROVAL_URL = "https://login.tailscale.com/admin/machines"
KEYS_URL = "https://login.tailscale.com/admin/settings/keys"
_MAC_APP = "/Applications/Tailscale.app"
_MAC_CLI = _MAC_APP + "/Contents/MacOS/Tailscale"
_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass(frozen=True)
class Device:
    ip: str
    node: str
    user: str
    name: str
    os: str


@dataclass(frozen=True)
class Network:
    state: str
    message: str  # Translate on display, including after a live language change.
    local: Device | None = None
    peers: tuple[Device, ...] = ()
    auth_url: str = field(default="", repr=False)


def validate_login_url(url: str) -> bool:
    return isinstance(url, str) and bool(re.fullmatch(
        r"https://login\.tailscale\.com/a/[A-Za-z0-9_-]{8,128}", url))


def download_page() -> str:
    suffix = {"darwin": "/mac", "win32": "/windows"}.get(sys.platform, "")
    return "https://tailscale.com/download" + suffix


def install_url() -> str:
    if sys.platform == "darwin":
        return "https://pkgs.tailscale.com/stable/Tailscale-latest-macos.pkg"
    return download_page()


def _client() -> str:
    # Only look in installation locations. The working directory can be a project.
    if sys.platform == "win32":
        paths = (Path(os.environ.get(key, "")) / "Tailscale/tailscale.exe"
                 for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"))
    elif sys.platform == "darwin":
        paths = map(Path, (_MAC_CLI, "/usr/local/bin/tailscale", "/opt/homebrew/bin/tailscale"))
    else:
        return ""
    return next((str(p) for p in paths if p.is_absolute() and p.is_file()), "")


def _device(item, fallback_ips=None) -> Device | None:
    if (not isinstance(item, dict) or item.get("Online") is not True or item.get("Expired")
            or item.get("MachineAuthorized", True) is not True or item.get("InNetworkMap", True) is not True):
        return None
    node, user = item.get("ID"), str(item.get("UserID"))
    system = item.get("OS")
    if (not isinstance(node, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", node)
            or not re.fullmatch(r"[1-9][0-9]{0,19}", user) or not isinstance(system, str)):
        return None
    system = system.lower()
    if system in ("macos", "darwin"):
        system = "mac"
    name = item.get("HostName")
    ips = item.get("TailscaleIPs") or fallback_ips
    for value in ips if isinstance(ips, list) else ():
        if not isinstance(value, str):
            continue
        try:
            ip = ipaddress.IPv4Address(value)
        except ValueError:
            continue
        if ip in _NETWORK and str(ip) == value:
            label = name if isinstance(name, str) and name.isprintable() else ""
            return Device(value, node, user, label.strip()[:60] or value, system)
    return None


def _network(data: dict) -> Network:
    state = data.get("BackendState")
    if state == "NeedsMachineAuth":
        return Network("approval", "请由管理员在 Tailscale 控制台批准这台设备。", auth_url=APPROVAL_URL)
    if state == "Stopped":
        return Network("stopped", "Tailscale 已断开。连接后将继续使用原有设置。")
    if state in ("NeedsLogin", "Starting", "NoState"):
        url = data.get("AuthURL")
        if validate_login_url(url):
            return Network("login", "请在 Chrome 中完成 Tailscale 登录。", auth_url=url)
        if state == "NeedsLogin":
            return Network("login", "请登录服务器所在的 Tailscale 网络。")
        return Network("starting", "正在等待 Tailscale 连接。")
    if state != "Running":
        return Network("unavailable", "请打开 Tailscale，确认客户端已启动后重试。")
    local = _device(data.get("Self"), data.get("TailscaleIPs"))
    if not local:
        return Network("unavailable", "暂时无法确认本机身份。请检查 Tailscale 登录和网络。")
    peers = data.get("Peer")
    devices = []
    nodes, addresses = {local.node}, {local.ip}
    for peer in peers.values() if isinstance(peers, dict) else ():
        device = _device(peer)
        if device and device.ip not in addresses and device.node not in nodes:
            nodes.add(device.node)
            addresses.add(device.ip)
            devices.append(device)
    devices.sort(key=lambda d: (d.os, d.name.casefold(), d.ip))
    return Network("ready", "Tailscale 已连接。", local, tuple(devices))


def _env():
    if sys.platform == "darwin":
        return dict(os.environ, TAILSCALE_BE_CLI="1")
    return None


def _inspect(client: str) -> Network:
    if not client:
        return Network("missing", "请先在这台电脑上安装 Tailscale。")
    try:
        result = subprocess.run([client, "status", "--json"], timeout=5, env=_env(),
                                creationflags=_HIDDEN, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        data = json.loads(result.stdout) if result.returncode == 0 else None
        if isinstance(data, dict):
            return _network(data)
    except (ValueError, OSError, subprocess.SubprocessError, RecursionError):
        pass
    message = ("请打开 Tailscale，在系统设置中允许扩展和 VPN 配置后重试。"
               if sys.platform == "darwin" else "请打开 Tailscale，确认服务已启动后重试。")
    return Network("unavailable", message)


def inspect_network() -> Network:
    """Read the client map without connecting, opening a browser or probing peers."""
    return _inspect(_client())


def _windows_key(client: str, key: bytes) -> int:
    """Supply the CLI's file: argument via a local pipe bound to the spawned process."""
    import _winapi as win
    import ctypes

    name = r"\\.\pipe\jarvis-" + secrets.token_hex(16)
    flags = win.PIPE_ACCESS_DUPLEX | win.FILE_FLAG_OVERLAPPED | win.FILE_FLAG_FIRST_PIPE_INSTANCE
    pipe = win.CreateNamedPipe(name, flags, 8, 1, 1024, 1024, 0, 0)  # PIPE_REJECT_REMOTE_CLIENTS
    process = None
    try:
        try:
            process = subprocess.Popen([client, "up", "--auth-key=file:" + name],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, creationflags=_HIDDEN)
            handshake = win.ConnectNamedPipe(pipe, overlapped=True)
            if win.WaitForSingleObject(handshake.event, 5000) != win.WAIT_OBJECT_0:
                handshake.cancel()
            if handshake.GetOverlappedResult(True)[1]:
                raise OSError
            pid = ctypes.c_ulong()
            identified = ctypes.windll.kernel32.GetNamedPipeClientProcessId(
                ctypes.c_void_p(pipe), ctypes.byref(pid))
            if not identified or pid.value != process.pid:
                raise OSError
            write, _ = win.WriteFile(pipe, key, overlapped=True)
            if write.GetOverlappedResult(True) != (len(key), 0):
                raise OSError
        finally:
            win.CloseHandle(pipe)
        return process.wait(timeout=6)
    finally:
        if process and process.poll() is None:
            process.kill()
            process.wait()


def _up(client: str, key: bytes) -> int:
    if key and sys.platform == "win32":
        return _windows_key(client, key)
    # Bare up preserves an existing profile, including non-default routing preferences.
    args = [client, "up"]
    if key:
        args.append("--auth-key=file:/dev/fd/0")
    return subprocess.run(args, input=key, timeout=5, env=_env(), creationflags=_HIDDEN,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode


def connect_network(auth_key: str = "", *, cancel=None) -> Network:
    """On user request, resume a stopped profile or initiate one sign-in."""
    client = _client()
    before = _inspect(client)
    # The user may have left the wizard during the status check.
    if cancel is not None and cancel.is_set():
        return before
    if before.state == "unavailable" and client == _MAC_CLI:
        try:
            subprocess.run(["/usr/bin/open", _MAC_APP], timeout=5, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass
    if before.state not in ("login", "stopped") or (before.auth_url and not auth_key):
        return before
    if auth_key:
        if before.state != "login":
            return before
        if not isinstance(auth_key, str) or not re.fullmatch(r"tskey-auth-[A-Za-z0-9_-]{16,240}", auth_key):
            return Network("login", "请使用 Tailscale 设备授权密钥，或改用网页登录。")
    if cancel is not None and cancel.is_set():
        return before
    try:
        _up(client, auth_key.encode("ascii") if auth_key else b"")
    except (OSError, subprocess.SubprocessError):
        # The daemon keeps the authorization URL after the CLI stops waiting.
        pass
    if cancel is not None and cancel.is_set():
        return before
    after = _inspect(client)
    if after.state == "login" and auth_key:
        return Network("login", "密钥登录尚未完成。请检查密钥是否有效，或改用网页登录。")
    if after.state == "login" and not after.auth_url:
        return Network("login", "暂未取得登录链接，请稍后重试或打开 Tailscale 登录。")
    return after


def install_network(cancel=None) -> Network:
    """Launch the interactive Windows installer only on explicit request."""
    existing = inspect_network()
    if existing.state != "missing" or sys.platform != "win32":
        return existing
    winget = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WindowsApps/winget.exe"
    # Windows app execution aliases can be launchable even if stat fails.
    if winget.is_absolute():
        if cancel is not None and cancel.is_set():
            return existing
        try:
            process = subprocess.Popen([str(winget), "install", "--id", "Tailscale.Tailscale",
                                        "--exact", "--source", "winget", "--interactive", "--no-upgrade"],
                                       creationflags=_HIDDEN, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 300
            while process.poll() is None:
                if (cancel is not None and cancel.is_set()) or time.monotonic() >= deadline:
                    # Release the CLI helper. The interactive installer has its own cancel button.
                    process.terminate()
                    process.wait(timeout=1)
                    return Network("missing", "已停止等待安装。安装完成后，请重新检查。")
                try:
                    process.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
        except (OSError, subprocess.SubprocessError):
            pass
    after = inspect_network()
    if after.state == "missing":
        return Network("missing", "未完成安装。请从 Tailscale 官网下载安装后重试。")
    return after
