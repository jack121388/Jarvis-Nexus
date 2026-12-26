"""Device enrollment on the Linux host running Jarvis."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

from .identity import Gate, _Device, _address, _query


SYSTEMS = {"windows": "Windows", "mac": "Mac"}
PLATFORMS = {"windows": "windows", "macos": "mac", "darwin": "mac", "mac": "mac"}


def check_tools():
    for name, program, signature in (
        ("Git", "git", b"git version "),
        ("OpenAI Codex CLI", os.environ.get("JARVIS_CODEX") or "codex", b"codex-cli "),
    ):
        try:
            result = subprocess.run([program, "--version"], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8)
            if not result.returncode and result.stdout.strip().startswith(signature):
                continue
        except (OSError, subprocess.TimeoutExpired):
            pass
        raise RuntimeError(f"请先为当前服务器用户安装 {name}，并确认终端能直接运行它。")


def ipv4(addresses):
    for value in addresses if isinstance(addresses, list) else ():
        if isinstance(value, str) and ":" not in value:
            try:
                return _address(value)
            except ValueError:
                continue
    return None


def _discover():
    status = _query("status", "--json")
    own = status.get("Self")
    if (status.get("BackendState") != "Running" or not isinstance(own, dict)
            or own.get("Online") is False or own.get("Expired")):
        raise RuntimeError("请先安装 Tailscale 并登录私网，确认服务器在线后重试。")
    host = ipv4(own.get("TailscaleIPs")) or ipv4(status.get("TailscaleIPs"))
    if not host:
        raise RuntimeError("找不到服务器的 Tailscale IPv4 地址。")
    peers = status.get("Peer") or {}
    candidates = {}
    for peer in peers.values() if isinstance(peers, dict) else ():
        if not isinstance(peer, dict):
            continue
        role = PLATFORMS.get(str(peer.get("OS")).lower())
        ip = ipv4(peer.get("TailscaleIPs"))
        node, user = peer.get("ID"), str(peer.get("UserID"))
        if (not role or not ip or ip == host or not isinstance(node, str) or not node
                or not node.isprintable() or not user.isascii() or not user.isdigit() or int(user) == 0):
            continue
        device = _Device(role, ip, node, user)
        if device.online(peer):
            name = "".join(c for c in str(peer.get("HostName") or "") if c.isprintable())
            candidates[device] = name[:60] or SYSTEMS[role]
    return host, own, candidates


def discover():
    host, _, candidates = _discover()
    return host, candidates


def checked(data):
    if (not isinstance(data, dict) or type(data.get("port")) is not int
            or not isinstance(data.get("ip"), str) or not isinstance(data.get("devices"), list)):
        raise ValueError
    Gate(f"{data['ip']}:{data['port']}", data["devices"])
    return data


def read_config(path):
    if path.parent.resolve() != path.parent.absolute():
        raise RuntimeError("配置目录含有链接，请核实实际位置。")
    try:
        details = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(details.st_mode):
        raise RuntimeError("配置文件不是普通文件。")
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with open(path, "rb", opener=lambda p, mode: os.open(p, mode | flags)) as f:
        current = os.fstat(f.fileno())
        if (not os.path.samestat(details, current) or current.st_nlink != 1
                or (hasattr(os, "getuid") and (current.st_uid != os.getuid() or current.st_mode & 0o022))):
            raise RuntimeError("请确认配置文件独立、归当前用户所有，且仅本人有权写入。")
        return f.read()


def save(path, original, config, *, quiet=False):
    """Serialize commits from concurrent setup terminals; keep the old bytes intact."""
    import fcntl

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if read_config(path) != original:
            raise RuntimeError("配置已被其他操作修改，请重新运行。")
        if config is None:
            # A server with no approved devices cannot start. Keep the original
            # configuration intact under a private backup name for recovery.
            if original is None:
                raise RuntimeError("未找到要撤销的配置。")
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix="server-", suffix=".bak",
                                             delete=False) as backup:
                pass
            os.chmod(path, 0o600)
            os.replace(path, backup.name)
            os.fsync(fd)
            if not quiet:
                print("原配置已备份到", backup.name)
            return
        if original is not None:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix="server-", suffix=".bak",
                                             delete=False) as backup:
                backup.write(original)
                backup.flush()
                os.fsync(backup.fileno())
            os.fsync(fd)
            if not quiet:
                print("原配置已备份到", backup.name)
        output = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
        try:
            with output:
                json.dump(config, output, ensure_ascii=False, indent=2)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(output.name, path)
        finally:
            Path(output.name).unlink(missing_ok=True)
        os.fsync(fd)
    finally:
        os.close(fd)


class _EnrollmentError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _verified_peer(device):
    try:
        host, own, peers = _discover()
    except RuntimeError as error:
        raise _EnrollmentError("offline", "请确认服务器已连接 Tailscale。") from error
    node = own.get("ID")
    if not isinstance(node, str) or not node or not node.isascii() or not node.isprintable():
        raise _EnrollmentError("offline", "无法确认服务器的 Tailscale 身份。")
    if str(own.get("UserID")) != device.user:
        raise _EnrollmentError("account", "请在服务器和本机登录同一 Tailscale 账号。")
    if node == device.node or device not in peers or not device.verify():
        raise _EnrollmentError("unverified", "无法核实本机身份，请确认设备在线后重试。")
    return host, node


def confirm_enrollment(host: str, device: _Device) -> str:
    current, node = _verified_peer(device)
    if current != host:
        raise _EnrollmentError("conflict", "服务器私网地址已改变，请重新连接。")
    return node


def enroll(path, data):
    """Append only the requesting desktop. Never replace a previous authorization."""
    if (not isinstance(data, dict) or set(data) != {"id", "ip", "node", "user"}
            or any(not isinstance(v, str) or not v or not v.isascii() or not v.isprintable()
                   or len(v) > 256 for v in data.values())
            or data["id"] not in SYSTEMS or not data["user"].isdigit()
            or data["user"].startswith("0") or ipv4([data["ip"]]) != data["ip"]):
        raise _EnrollmentError("invalid", "设备登记信息无效。")
    device = _Device(**data)
    original = read_config(path)
    previous = checked(json.loads(original, object_pairs_hook=_unique)) if original is not None else {}
    check_tools()
    host, node = _verified_peer(device)
    if previous.get("ip", host) != host:
        raise _EnrollmentError("conflict", "服务器已有其他监听地址，请检查原配置。")
    devices = previous.get("devices", [])
    changed = True
    for item in devices:
        old = _Device(item["id"], item["ip"], item["node"], str(item["user"]))
        if old == device:
            changed = False
        elif old.id == device.id or old.node == device.node or old.ip == device.ip:
            raise _EnrollmentError("conflict", "服务器已有不同的设备登记，请先核对原授权。")
    port = previous.get("port", 8787)
    if changed:
        config = checked(dict(previous, ip=host, port=port, devices=[*devices, data]))
        if confirm_enrollment(host, device) != node:
            raise _EnrollmentError("conflict", "服务器身份已改变，请重新连接。")
        save(path, original, config, quiet=True)
    elif read_config(path) != original:
        raise _EnrollmentError("conflict", "配置已被其他操作修改，请重试。")
    return dict(ok=True, ip=host, port=port, node=node, changed=changed)


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _enroll_stdin(path):
    try:
        try:
            request = sys.stdin.read(4097)
            if len(request) > 4096:
                raise ValueError
            data = json.loads(request, object_pairs_hook=_unique)
        except (ValueError, RecursionError) as error:
            raise _EnrollmentError("invalid", "设备登记信息无效。") from error
        result = enroll(path, data)
    except _EnrollmentError as error:
        result = dict(ok=False, code=error.code, error=str(error))
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        result = dict(ok=False, code="setup", error="无法登记设备，请检查服务器依赖、原配置和目录权限。")
    print(json.dumps(result, separators=(",", ":")))
    return 0 if result["ok"] else 1


def choose(role, peers, current):
    label = SYSTEMS[role]
    if current:
        print(f"\n{label} 已登记 {current['ip']}。按回车保留。")
    else:
        print(f"\n{label} 尚未登记。按回车跳过。")
    options = [device for device in peers if device.id == role]
    if not options:
        print("没有可登记的在线设备。")
        return current
    for i, device in enumerate(options, 1):
        print(f"  {i}. {peers[device]}   {device.ip}   节点尾号 {device.node[-6:]}")
    while True:
        answer = input("输入要授权的设备编号 > ").strip()
        if not answer:
            return current
        if answer.isascii() and answer.isdigit() and 1 <= int(answer) <= len(options):
            device = options[int(answer) - 1]
            if not device.verify():
                raise RuntimeError(f"{label} 的设备或用户身份无法确认，请重新检查 Tailscale。")
            return dict(id=role, ip=device.ip, node=device.node, user=device.user)
        print("请输入列表中的编号。")


def setup(path, revoke=None):
    original = read_config(path)
    previous = checked(json.loads(original)) if original is not None else {}
    devices = {d["id"]: d for d in previous.get("devices", [])}
    if revoke:
        device = devices.pop(revoke, None)
        if not device:
            print("没有登记这台设备，无需撤销。")
            return
        print(f"将撤销 {SYSTEMS[revoke]} 设备 {device['ip']} 的授权。")
        if not devices:
            print("这是最后一台设备。请先停止 Jarvis 服务，撤销后会备份并移除当前配置。")
            if input("已停服并确认撤销，请输入“撤销” > ").strip() != "撤销":
                return
            save(path, original, None)
            print("已移除当前配置。重新登记后才可启动。")
            return
        config = checked(dict(previous, devices=list(devices.values())))
        if input("重启服务后撤销才会生效。确认请输入“撤销” > ").strip() != "撤销":
            return
    else:
        check_tools()
        host, peers = discover()
        print("服务器私网地址", host)
        port = previous.get("port", 8787)
        value = input(f"监听端口（回车使用 {port}）> ").strip()
        if value:
            if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= 65535:
                raise RuntimeError("端口应为 1 到 65535 的整数。")
            port = int(value)
        print("仅登记你信任的设备。获准设备能查看共享对话、修改文件，"
              "并通过 Codex 使用服务器运行账号的全部权限执行命令。")
        print("Windows 与 Mac 互连前，请确认两台电脑都已在本机授予本组设备完整管理权限。"
              "被控端在“设备与权限”中允许远程控制后，连接时无需逐次确认。")
        print("系统权限需在被控端另行授予。Mac 需允许 Jarvis 录屏并开启辅助功能，"
              "Windows 请以普通用户权限运行 Jarvis。")
        print("远程桌面无需 SSH。如需让 Codex 单独管理电脑文件，请在目标电脑配置 SSH 并授权服务器访问。")
        print("如需撤销，请运行 jarvis-setup --revoke windows 或 --revoke mac。")
        changes = []
        for role in SYSTEMS:
            old = devices.get(role)
            selected = choose(role, peers, old)
            if selected and selected != old:
                devices[role] = selected
                changes.append(_Device(**selected))
        if not devices:
            print("未选择任何设备，未保存配置。")
            return
        config = checked(dict(previous, ip=host, port=port, devices=list(devices.values())))
        if config != previous:
            print(f"\n服务器 {host}:{port}")
            for item in config["devices"]:
                print(SYSTEMS[item["id"]], item["ip"])
            if input("确认登记以上设备并授予完整权限，请输入“授权” > ").strip() != "授权":
                return
            latest_host, latest_peers = discover()
            if latest_host != host or any(d not in latest_peers or not d.verify() for d in changes):
                raise RuntimeError("设备状态或身份已改变，未保存。请重新登记。")
    if config != previous:
        save(path, original, config)
        print("已保存到", path)
    else:
        print("配置没有变化。")
    print("如已运行，请在任务完成后重启 Jarvis 服务。只有重启后新配置才会生效。")
    print('首次启动请运行 jarvis-server --config "$HOME/.config/jarvis/server.json"')
    print(f"桌面客户端填写 {config['ip']}:{config['port']}，按提示完成 ChatGPT 设备授权。")


def main():
    parser = argparse.ArgumentParser(description="Jarvis 服务器设备登记", allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--revoke", choices=SYSTEMS, help="撤销指定设备的授权")
    mode.add_argument("--enroll-stdin", action="store_true", help="从标准输入读取已确认的本机设备信息")
    args = parser.parse_args()
    if not sys.platform.startswith("linux") or (not args.enroll_stdin and not sys.stdin.isatty()):
        parser.error("请在 Linux 服务器的交互终端中运行。")
    os.umask(0o077)
    path = Path.home() / ".config/jarvis/server.json"
    if args.enroll_stdin:
        return _enroll_stdin(path)
    try:
        setup(path, args.revoke)
    except (KeyboardInterrupt, EOFError):
        print("\n已取消。")
        return 1
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 1
    except (ValueError, TypeError, KeyError, RecursionError):
        print("配置内容无效，请检查 server.json 或恢复备份。", file=sys.stderr)
        return 1
    except OSError:
        print("无法完成配置操作，请检查目录权限、可用空间及当前配置。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
