"""Local bootstrap, device inventory and revocation for a Jarvis server."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import threading
import time

from . import enrollment


SYSTEMS = {"windows": "Windows", "mac": "Mac"}
_INSTALL = re.compile(r"[0-9a-f]{32}")
_PIN = re.compile(r"[0-9a-f]{64}")
_MAX_CONFIG = 128 << 10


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


def _matches(pattern, text):
    return isinstance(text, str) and pattern.fullmatch(text) is not None


def _device(item):
    return (isinstance(item, dict) and isinstance(item.get("id"), str)
            and item["id"] in SYSTEMS and _matches(_INSTALL, item.get("install")))


def checked(data):
    """Only a v2 registry may authorize devices. Empty means all grants revoked."""
    if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 2
            or data.keys() - {"version", "ip", "port", "server", "devices", "ice", "management"}
            or type(data.get("port")) is not int or not 1 <= data["port"] <= 65535
            or not isinstance(data.get("ip"), str) or str(ipaddress.IPv4Address(data["ip"])) != data["ip"]
            or not _matches(_PIN, data.get("server"))
            or not isinstance(data.get("devices"), list) or len(data["devices"]) > len(SYSTEMS)):
        raise ValueError
    seen = {data["server"]}
    for device in data["devices"]:
        if (not _device(device) or set(device) != {"id", "install", "fingerprint"}
                or not _matches(_PIN, device["fingerprint"]) or seen.intersection(device.values())):
            raise ValueError
        # Different field formats have disjoint lengths.
        seen.update(device.values())
    return data


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _read(parent, name, *, limit=_MAX_CONFIG, private=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    # Writers publish by rename. A reader straddling that rename must retry
    # the current inode, not revoke every unrelated live credential.
    for _ in range(8):
        try:
            details = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(details.st_mode) or details.st_size > limit:
            raise RuntimeError("配置文件类型或大小不正确。")
        try:
            with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as f:
                current = os.fstat(f.fileno())
                if not os.path.samestat(details, current) or not current.st_nlink:
                    continue
                if current.st_nlink != 1 or current.st_uid != os.geteuid() or current.st_mode & 0o022:
                    raise RuntimeError("请确认配置文件独立、归当前用户所有，且仅本人有权写入。")
                if private and (stat.S_IMODE(current.st_mode) != 0o600 or not current.st_size):
                    raise ValueError
                data = f.read(limit + 1)
                after = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not os.path.samestat(current, after) or current.st_ctime_ns != after.st_ctime_ns:
                    continue
                if len(data) > limit or len(data) != current.st_size:
                    raise ValueError
                return data
        except FileNotFoundError:
            continue
    raise RuntimeError("配置已被其他操作修改，请重新运行。")


def read_config(path):
    try:
        with enrollment.directory(path.parent) as parent:
            return _read(parent, path.name)
    except FileNotFoundError:
        return None


@contextmanager
def _writer(path):
    import fcntl

    with enrollment.directory(path.parent, create=True) as parent:
        fcntl.flock(parent, fcntl.LOCK_EX)
        yield parent


class PendingGrant:
    """Cancellation and publication of a sponsored identity are mutually exclusive."""

    def __init__(self, sponsor, tag, deadline):
        self.sponsor, self.tag, self.deadline = sponsor, tag, deadline
        self._lock = threading.Lock()
        self._cancelled = self._published = False

    def cancel(self, owner, tag):
        with self._lock:
            if self._published or self.sponsor != owner or self.tag != tag:
                return False
            self._cancelled = True
            return True

    def pending(self):
        with self._lock:
            return not self._cancelled and not self._published and time.monotonic() < self.deadline

    def publish(self, parent, pending, name):
        with self._lock:
            if self._cancelled or self._published or time.monotonic() >= self.deadline:
                raise PermissionError
            os.replace(pending, name, src_dir_fd=parent, dst_dir_fd=parent)
            self._published = True


def _save(parent, name, original, config, *, quiet):
    body = (json.dumps(checked(config), ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    if len(body) > _MAX_CONFIG:
        raise ValueError
    if _read(parent, name) != original:
        raise RuntimeError("配置已被其他操作修改，请重新运行。")
    if original is not None:
        backup = "server-" + secrets.token_hex(16) + ".bak"
        enrollment.write_new(parent, backup, original)
        os.fsync(parent)
        if not quiet:
            print("原配置已备份到", backup)
    pending = ".server-" + secrets.token_hex(16)
    enrollment.write_new(parent, pending, body)
    try:
        os.replace(pending, name, src_dir_fd=parent, dst_dir_fd=parent)
    except BaseException:
        os.unlink(pending, dir_fd=parent)
        raise
    os.fsync(parent)
    if original is not None:
        from . import host_registry

        host_registry.retire(parent, name, body, config)


def save(path, original, config, *, quiet=False):
    """Compare and replace a registry without dropping a concurrent update."""
    with _writer(path) as parent:
        _save(parent, path.name, original, config, quiet=quiet)


class _EnrollmentError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _available(parent, path, config, install, pin=None):
    """Never publish a primary enrollment over a sponsored identity."""
    from . import host_registry, viewer_registry

    viewer = viewer_registry.active_device(parent, path, config) if config else None
    if ((viewer and (viewer["install"] == install or viewer["fingerprint"] == pin))
            or host_registry.reserved(parent, path, config, install, pin)):
        raise _EnrollmentError("conflict", "设备身份与现有登记重复。")


def _claim(parent, path, data, *, bootstrap=False, approver=None):
    """Check the live inventory under its writer lock before issuing or publishing."""
    if (not _device(data) or data.keys() - {"id", "install", "replace"}
            or ("replace" in data and (not bootstrap or data["replace"] is not True))):
        raise _EnrollmentError("invalid", "设备登记信息无效。")
    role, install = data["id"], data["install"]
    original = _read(parent, path.name)
    previous = {}
    if original is not None:
        raw = json.loads(original, object_pairs_hook=_unique)
        if not isinstance(raw, dict) or raw.get("version") != 2:
            raise _EnrollmentError("upgrade", "请先迁移已有的设备登记。")
        previous = checked(raw)
    devices = previous.get("devices", [])
    if approver is not None and (not _matches(_PIN, approver)
                                 or not any(d["fingerprint"] == approver for d in devices)):
        raise _EnrollmentError("denied", "设备配对邀请已失效。")
    for d in devices:
        # Only trusted local SSH setup may recover a lost issuance reply.
        # A network pairing must never displace even the same install ID.
        if d["id"] == role:
            if not bootstrap or (d["install"] != install and not data.get("replace")):
                raise _EnrollmentError("conflict", "已有设备登记，请先核实原授权。")
        elif d["install"] == install:
            raise _EnrollmentError("conflict", "设备身份与现有登记重复。")
    _available(parent, path, previous, install)
    return original, previous


def _registered(config, role, install, fingerprint):
    devices = [d for d in config.get("devices", []) if d["id"] != role]
    devices.append(dict(id=role, install=install, fingerprint=fingerprint))
    return dict(config, devices=devices)


def _register(path, data, *, bootstrap=False, approver=None, before_commit=None):
    with _writer(path) as parent:
        original, previous = _claim(parent, path, data, bootstrap=bootstrap, approver=approver)
        role, install = data["id"], data["install"]
        if bootstrap or original is None:
            check_tools()
        fingerprint, credentials = enrollment.issue(parent, previous.get("server"), role, install)
        _available(parent, path, previous, install, fingerprint)
        config = previous or dict(version=2, ip="0.0.0.0", port=8787, server=credentials["server"])
        config = _registered(config, role, install, fingerprint)
        if before_commit is not None:
            before_commit()
        _save(parent, path.name, original, config, quiet=True)
    return dict(ok=True, port=config["port"], changed=True, credentials=credentials)


def enroll(path, data, *, approver=None, before_commit=None):
    """Issue a device for an inviting peer. The optional local cancellation
    check runs under the writer lock and must not wait for network activity.
    """
    return _register(path, data, approver=approver, before_commit=before_commit)


def _revision(parent, path, original, data):
    # Include the file generation. An intervening revoke followed by a restore
    # of identical JSON still invalidates a wizard that started before either.
    if original is None:
        raise _EnrollmentError("conflict", "服务器登记已变化，请重新部署。")
    info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    stamp = [info.st_dev, info.st_ino, info.st_ctime_ns, data["id"], data["install"]]
    return hashlib.sha256(json.dumps(stamp).encode("ascii") + b"\0" + original).hexdigest()


def _prepare_bootstrap(path, data):
    """Give a fresh service an identity but no device access, even on first use."""
    if not _device(data) or set(data) != {"id", "install"}:
        raise _EnrollmentError("invalid", "设备登记信息无效。")
    with _writer(path) as parent:
        original, _ = _claim(parent, path, data, bootstrap=True)
        check_tools()
        if original is None:
            with enrollment._identity(parent, None) as (_, pin, *_):
                config = dict(version=2, ip="0.0.0.0", port=8787, server=pin, devices=[])
            _save(parent, path.name, None, config, quiet=True)
            original = _read(parent, path.name)
        return dict(ok=True, revision=_revision(parent, path, original, data))


def _confirm_ssh(proposal, output=3, ack=4):
    """Use only the two inherited SSH pipes. No key or receipt is a shell argument."""
    import select

    payload = (json.dumps(proposal, separators=(",", ":")) + "\n").encode("ascii")
    if len(payload) > 16384:
        raise ValueError
    while payload:
        written = os.write(output, payload)
        if not written:
            raise OSError
        payload = payload[written:]
    expected = (proposal["pending"] + "\n").encode("ascii")
    answer = bytearray()
    deadline = time.monotonic() + 45
    # A complete nonce and EOF are required. Cancellation, truncation,
    # extra fields and an abandoned interactive channel do not commit.
    while len(answer) <= len(expected):
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([ack], [], [], left)[0]:
            return False
        chunk = os.read(ack, len(expected) + 1 - len(answer))
        if not chunk:
            return secrets.compare_digest(answer, expected)
        answer.extend(chunk)
    return False


def _confirm_bootstrap(path, data, ticket, confirm=_confirm_ssh):
    """Publish one new identity only after a durable desktop receipt."""
    if (not _device(data) or set(data) != {"id", "install"}
            or not isinstance(ticket, dict) or set(ticket) != {"ok", "revision"}
            or ticket["ok"] is not True or not _matches(_PIN, ticket["revision"])):
        raise _EnrollmentError("invalid", "设备登记信息无效。")

    def current(parent):
        original, config = _claim(parent, path, data, bootstrap=True)
        if _revision(parent, path, original, data) != ticket["revision"]:
            raise _EnrollmentError("conflict", "服务器登记已变化，请重新部署。")
        return original, config

    role, install = data["id"], data["install"]
    with _writer(path) as parent:
        _, config = current(parent)
        previous = next((d["fingerprint"] for d in config["devices"] if d["id"] == role), "")
        fingerprint, bundle = enrollment.issue(parent, config["server"], role, install)
        if fingerprint == previous:
            raise ValueError
        _available(parent, path, config, install, fingerprint)
        updated = checked(_registered(config, role, install, fingerprint))

    # Pairing, revocation and viewer issuance remain available while SSH waits.
    nonce = secrets.token_hex(16)
    proposal = dict(pending=nonce, port=config["port"], credentials=bundle, previous=previous)
    if confirm(proposal) is not True:
        raise _EnrollmentError("interrupted", "部署确认中断，未更改设备登记。")
    with _writer(path) as parent:
        original, config = current(parent)
        _available(parent, path, config, install, fingerprint)
        _save(parent, path.name, original, updated, quiet=True)
    return dict(ok=True, receipt=nonce)


def _enroll_stdin(path, *, prepare=False, confirm=False):
    try:
        try:
            request = sys.stdin.readline(4097) if confirm else sys.stdin.read(4097)
            if len(request) > 4096 or sys.stdout.isatty():
                raise ValueError
            data = json.loads(request, object_pairs_hook=_unique)
            if confirm:
                rest = sys.stdin.read(257)
                if len(rest) > 256:
                    raise ValueError
                ticket = json.loads(rest, object_pairs_hook=_unique)
        except (ValueError, RecursionError) as error:
            raise _EnrollmentError("invalid", "设备登记信息无效。") from error
        if prepare:
            result = _prepare_bootstrap(path, data)
        elif confirm:
            result = _confirm_bootstrap(path, data, ticket)
        else:
            result = _register(path, data, bootstrap=True)
    except _EnrollmentError as error:
        result = dict(ok=False, code=error.code, error=str(error))
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        result = dict(ok=False, code="setup", error="无法登记设备，请检查服务器依赖、原配置和目录权限。")
    print(json.dumps(result, separators=(",", ":")))
    return 0 if result["ok"] else 1


def setup(path, revoke=None):
    original = read_config(path)
    previous = checked(json.loads(original, object_pairs_hook=_unique)) if original is not None else {}
    devices = {d["id"]: d for d in previous.get("devices", [])}
    if revoke:
        if devices.pop(revoke, None) is None:
            print("没有登记这台设备，无需撤销。")
            return
        # Preserve an empty registry. Active servers must see the last removal.
        config = dict(previous, devices=list(devices.values()))
        save(path, original, config)
        print(f"已撤销 {SYSTEMS[revoke]} 设备的授权。")
        return
    print("已登记的设备", "、".join(SYSTEMS[d] for d in devices) or "无")
    print("请在 Jarvis 的连接向导中部署服务器或配对新设备。")
    print("如需撤销，请运行 jarvis-setup --revoke windows 或 jarvis-setup --revoke mac。")


def main():
    parser = argparse.ArgumentParser(description="Jarvis 服务器设备登记", allow_abbrev=False)
    parser.add_argument("--config", type=Path, default=Path.home() / ".config/jarvis/server.json")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--revoke", choices=SYSTEMS, help="撤销指定设备的授权")
    mode.add_argument("--enroll-stdin", action="store_true", help="从已验证的部署连接登记设备")
    mode.add_argument("--prepare-bootstrap", action="store_true", help=argparse.SUPPRESS)
    mode.add_argument("--confirm-bootstrap", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        parser.error("请在 Linux 服务器上运行。")
    os.umask(0o077)
    if args.enroll_stdin or args.prepare_bootstrap or args.confirm_bootstrap:
        return _enroll_stdin(args.config, prepare=args.prepare_bootstrap, confirm=args.confirm_bootstrap)
    try:
        setup(args.config, args.revoke)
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
