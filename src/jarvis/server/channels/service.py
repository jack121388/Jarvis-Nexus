"""Independent, opt-in chat connections for the server's existing store."""

import argparse
from contextlib import contextmanager
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import threading
import time
import warnings


_CONFIG = "dingtalk.json"
_STATUS = "dingtalk-status.json"
WEIXIN_CONFIG = "weixin.json"
WEIXIN_STATUS = "weixin-status.json"
_LIMIT = 8192
_STATES = {"disabled", "invalid_config", "starting", "connected", "offline", "stopping",
           "auth_error", "missing_dependency", "storage_error", "worker_error"}
_COUNTERS = {"received": "received", "sent": "sent", "send_failed": "sendFailed",
             "acknowledged": "acknowledged", "ack_failed": "ackFailed"}


@contextmanager
def _directory(path):
    if path.resolve() != path.absolute():
        raise PermissionError
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise PermissionError
        yield fd
    finally:
        os.close(fd)


def _check(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or info.st_size > _LIMIT):
        raise PermissionError


def _read(path):
    with _directory(path.parent) as parent:
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        _check(info)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as f:
            current = os.fstat(fd)
            _check(current)
            if not os.path.samestat(info, current):
                raise PermissionError
            return f.read(_LIMIT + 1)


def _write(path, data, *, create=False):
    durable = path.name in (_CONFIG, WEIXIN_CONFIG)
    with _directory(path.parent) as parent:
        name = "." + path.stem + "-" + secrets.token_hex(12)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, separators=(",", ":"))
                f.flush()
                if durable:
                    os.fsync(fd)
            if create:
                # Publish the complete file only if the destination is still absent.
                os.link(name, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            else:
                try:
                    _check(os.stat(path.name, dir_fd=parent, follow_symlinks=False))
                except FileNotFoundError:
                    pass
                os.replace(name, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass
        if durable:
            os.fsync(parent)


def _unique(items):
    data = dict(items)
    if len(data) != len(items):
        raise ValueError
    return data


def _decode(raw):
    if len(raw) > _LIMIT:
        raise ValueError
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise ValueError
    return data


def _parse(raw):
    data = _decode(raw)
    data.setdefault("corpId", "")
    if set(data) != {"clientId", "clientSecret", "corpId", "pairHash", "pairExpires"}:
        raise ValueError
    for key, size in (("clientId", 256), ("clientSecret", 1024), ("corpId", 256), ("pairHash", 64)):
        value = data[key]
        if not isinstance(value, str) or len(value) > size or not re.fullmatch(r"[!-~]*", value):
            raise ValueError
        if key != "corpId" and not value:
            raise ValueError
    if (not re.fullmatch("[0-9a-f]{64}", data["pairHash"])
            or type(data["pairExpires"]) is not int or data["pairExpires"] <= 0):
        raise ValueError
    # A pairing deadline only limits first use. Existing bindings survive restart.
    return data


def parse_weixin(raw):
    data = _decode(raw)
    if set(data) != {"bot_token", "ilink_bot_id", "ilink_user_id", "baseurl", "paired_at"}:
        raise ValueError
    for key, size in (("bot_token", 4096), ("ilink_bot_id", 512), ("ilink_user_id", 512)):
        value = data[key]
        if not isinstance(value, str) or len(value) > size or not re.fullmatch(r"[!-~]+", value):
            raise ValueError
    from .ilink import valid_base_url
    if (data["ilink_bot_id"] == data["ilink_user_id"] or type(data["paired_at"]) is not int
            or data["paired_at"] <= 0 or not valid_base_url(data["baseurl"])):
        raise ValueError
    return data


def write_weixin(config):
    """Install one owner-confirmed binding without replacing a live account."""
    data = parse_weixin(json.dumps(config, separators=(",", ":")).encode())
    path = Path.home() / ".config/jarvis" / WEIXIN_CONFIG
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write(path, data, create=True)


def _load(path):
    try:
        parse = parse_weixin if path.name == WEIXIN_CONFIG else _parse
        return parse(_read(path)), "starting"
    except FileNotFoundError:
        return None, "disabled"
    except ImportError:
        return None, "missing_dependency"
    except (OSError, ValueError, RecursionError, RuntimeError):
        return None, "invalid_config"


class _Status:
    """Only fixed event names, flags, counters and a heartbeat cross this boundary."""

    def __init__(self, state, *, weixin=False):
        self.lock = threading.Lock()
        self.weixin = weixin
        self.transport = state
        self.data = dict.fromkeys(_COUNTERS.values(), 0)
        self.data.update(state=state, connected=False, paired=False)
        self.last = None
        self.next_write = 0

    def __call__(self, event):
        with self.lock:
            # An in-flight poll can finish after the reply worker reported
            # an expired token. Count completed deliveries, but only the next
            # attempt can clear that state.
            if (self.weixin and self.transport == "auth_error"
                    and event != "starting" and event not in _COUNTERS):
                return
            if event in _COUNTERS:
                self.data[_COUNTERS[event]] += 1
            elif event == "paired":
                self.data["paired"] = True
            elif event in _STATES:
                if event != "storage_error":
                    self.transport = event
                self.data.update(state=event, connected=event == "connected")
                return
            else:
                return
            # A local queue failure need not disconnect Stream. Once the queue
            # works again, resume the last known connection state.
            if self.data["state"] == "storage_error":
                self.data.update(state=self.transport, connected=self.transport == "connected")

    def flush(self, path):
        with self.lock:
            data = self.data.copy()
        if data == self.last and time.monotonic() < self.next_write:
            return
        try:
            _write(path, dict(data, updated=int(time.time())))
        except (OSError, RuntimeError):
            return
        self.last = data
        self.next_write = time.monotonic() + 15


def _run(store, config, root, status, stop, channel):
    try:
        if channel == "weixin":
            from .weixin import run
        else:
            from .dingtalk import run
        run(store, config, root, status, stop)
    except ImportError:
        status("missing_dependency")
    except Exception:
        # Transport exceptions can include signed URLs and message content.
        status("worker_error")
    finally:
        with status.lock:
            if status.data["connected"] or status.data["state"] == "starting":
                status.data.update(state="offline", connected=False)


def _watch(store, directory, root, shutdown, channel):
    from .session import set_peer

    if channel == "weixin":
        source, target = directory / WEIXIN_CONFIG, root / WEIXIN_STATUS
    else:
        source, target = directory / _CONFIG, root / _STATUS
    current = worker = None
    status = _Status("disabled")
    stop = threading.Event()
    retiring = False
    retry = 0
    try:
        while not shutdown.is_set():
            config, state = _load(source)
            if current != (config, state):
                stop.set()
                set_peer(store, channel, None)
                retiring = worker is not None
                current = config, state
                status = _Status(state, weixin=channel == "weixin")
                retry = 0
            if worker is not None:
                if not worker.is_alive():
                    worker = None
                    if not retiring:
                        # iLink pauses an expired session for one hour. A new
                        # confirmed binding bypasses that delay on the next tick.
                        expired = channel == "weixin" and status.transport == "auth_error"
                        retry = time.monotonic() + (3600 if expired else 10)
                elif retiring and config:
                    status("stopping")
            # Never overlap generations of a channel or reuse a retired callback.
            if config and worker is None and time.monotonic() >= retry:
                stop = threading.Event()
                retiring = False
                status("starting")
                worker = threading.Thread(target=_run, args=(store, config, root, status, stop, channel),
                                          name=channel, daemon=True)
                try:
                    worker.start()
                except RuntimeError:
                    status("worker_error")
                    worker = None
                    retry = time.monotonic() + 10
            if state != "disabled" or (status.last is None and os.path.lexists(target)):
                status.flush(target)
            shutdown.wait(1)
    finally:
        stop.set()
        if worker is not None:
            worker.join(timeout=2)
            status("offline")
            status.flush(target)


def start(store, directory, root):
    """Start alongside the HTTP listener. The server owns the database lease."""
    from . import download_http

    close_downloads = download_http.start(store, directory)
    shutdown = threading.Event()
    watchers = []
    for channel in ("dingtalk", "weixin"):
        watcher = threading.Thread(target=_watch, args=(store, directory, root, shutdown, channel),
                                   name="Jarvis channels " + channel, daemon=True)
        try:
            watcher.start()
        except RuntimeError:
            continue
        watchers.append(watcher)

    def close():
        shutdown.set()
        close_downloads()
        for watcher in watchers:
            watcher.join(timeout=3)

    return close


def _status(path):
    try:
        data = json.loads(_read(path))
        state, updated = data["state"], data["updated"]
        # A recent heartbeat from the previous server has no receipt counters.
        data.setdefault("acknowledged", 0)
        data.setdefault("ackFailed", 0)
        if (state not in _STATES or type(updated) is not int or type(data["paired"]) is not bool
                or any(type(data[k]) is not int or data[k] < 0 for k in _COUNTERS.values())):
            raise ValueError
        stale = not 0 <= int(time.time()) - updated <= 45
        return dict(state=state, updated=updated, stale=stale, paired=data["paired"],
                    connected=not stale and state == "connected", **{k: data[k] for k in _COUNTERS.values()})
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return dict(_Status("disabled").data, updated=0, stale=True)


def weixin_status():
    """Ignore the previous owner's heartbeat during a new QR enrollment."""
    home = Path.home()
    status = home / ".local/share/jarvis" / WEIXIN_STATUS
    config = home / ".config/jarvis" / WEIXIN_CONFIG
    try:
        info = config.lstat()
        _check(info)
        if status.lstat().st_mtime_ns >= info.st_mtime_ns:
            return _status(status)
    except OSError:
        pass
    return dict(_Status("disabled").data, updated=0, stale=True)


def _prompt():
    if not all(f.isatty() for f in (sys.stdin, sys.stdout, sys.stderr)):
        raise ValueError
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        client = input("Client ID (AppKey) > ").strip()
        secret = getpass.getpass("Client Secret (AppSecret) > ")
        corp = input("Corp ID（可留空）> ").strip()
    code = secrets.token_urlsafe(12)
    data = dict(clientId=client, clientSecret=secret, corpId=corp,
                pairHash=hashlib.sha256(code.encode()).hexdigest(), pairExpires=int(time.time())+600)
    return json.dumps(data).encode(), code


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument("--configure", action="store_true", help="从标准输入读取机器人配置")
    commands.add_argument("--status", action="store_true", help="显示连接与配对状态")
    parser.add_argument("--replace", action="store_true", help="重新配置机器人并更换绑定口令")
    if any(arg not in ("--configure", "--replace", "--status", "-h", "--help") for arg in sys.argv[1:]):
        parser.error("请勿将凭证用作命令行参数。")
    args = parser.parse_args()
    if sys.platform != "linux" or (args.replace and args.status):
        parser.error("请在 Jarvis Linux 服务器上按 --help 提示操作。")
    os.umask(0o077)
    if args.status:
        print(json.dumps(_status(Path.home()/".local/share/jarvis"/_STATUS)))
        return 0
    path = Path.home()/".config/jarvis"/_CONFIG
    try:
        if args.configure:
            if sys.stdin.isatty():
                raise ValueError
            raw, code = sys.stdin.buffer.read(_LIMIT + 1), None
        else:
            raw, code = _prompt()
        data = _parse(raw)
        now = int(time.time())
        if not now < data["pairExpires"] <= now + 86400:
            raise ValueError
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write(path, data, create=not args.replace)
    except FileExistsError:
        error = "exists"
    except (ValueError, RecursionError, EOFError, getpass.GetPassWarning):
        error = "invalid"
    except (OSError, RuntimeError):
        error = "storage"
    else:
        if code:
            print(f"请在 10 分钟内私聊你的钉钉机器人并发送「绑定 {code}」。请勿分享此口令。")
        else:
            print('{"ok":true}')
        return 0
    if args.configure:
        print(json.dumps({"ok": False, "error": error}, separators=(",", ":")))
    else:
        print({"exists": "已配置钉钉。重新绑定请使用 --replace。",
               "invalid": "输入无效，请在本人终端重新配置。",
               "storage": "无法保存配置，请检查配置目录和文件权限。"}[error], file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
