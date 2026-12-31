"""Private API for Jarvis desktop clients."""
import argparse
from contextlib import ExitStack, contextmanager
import gzip
import hashlib
import json
import logging
import os
import re
import signal
import socket
import ssl
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from . import setup, updates
from .ice import Ice
from .links import DeviceLinks
from ..link import hosts
from ..resources.host import Host, supported
from .channels.enrollment import Enrollment
from .desktop_relay import DesktopHub
from .host_file import HostFiles, FILE_ROUTE
from .codex.engine import Engine, EngineError
from .identity import Gate, PairingInProgress
from .codex.login import DeviceLogin
from .conversations.store import ChangeConflict, CompactConflict, Store
from .tasks import Tasks
from .tasks.timeline import Timeline
from .tasks.notifications import Notifications
from .tasks.snapshots import Snapshots
from .tasks import deliveries
from .conversations import employees
from .workflows import Workflows
from .workflows import exchange
from . import providers
from .resource_bridge import ResourceBridge
from .conversations.history_search import prepare_search, search_history, search_messages
from .projects.workspace import review, suggest, read_artifact
from .projects.catalog import inventory, search_files
from .projects.editing import EditConflict, save_text
from .git import gitops
from .projects import project_archive
from .git.gitlog import history
from .values import clean, require, validate_request_id


def _build_id():
    """Identify the loaded service release, including changes outside the HTTP handler."""
    root = Path(__file__).resolve().parent
    files = [(path.relative_to(root).as_posix(), path) for path in root.rglob("*.py")]
    for shared in ("agent_names.py", "remote.py", "crossdesk.py"):
        files.append(("../" + shared, root.parent / shared))
    for package in ("link", "resources"):
        files.extend(("../" + p.relative_to(root.parent).as_posix(), p)
                     for p in (root.parent / package).rglob("*.py"))
    digest = hashlib.sha256()
    for name, path in sorted(files):
        digest.update(name.encode("utf-8") + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:24]


API_VERSION = 1
BUILD = _build_id()
LIMIT = 24 * 1024 * 1024
_HOST_ACTIONS = ("/api/desktop/v2", "/api/desktop/v2/stream", "/api/desktop-host/revoke", "/api/desktop-host/stats",
                 FILE_ROUTE)
_SPONSOR_ACTIONS = ("/api/devices/invite", "/api/devices/revoke", "/api/desktop/v2/stream", FILE_ROUTE)


class _AccountUnavailable(RuntimeError):
    """No authoritative account state is available for this profile."""


def _profile_category(error):
    # Never send exception text, raw RPC fields or provider identifiers to logs.
    if isinstance(error, EngineError):
        if error.kind in ("auth", "rate_limit", "startup", "protocol", "busy", "transport", "timeout"):
            return error.kind
        return "rpc"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, ConnectionError):
        return "transport"
    if isinstance(error, OSError):
        return "io"
    if isinstance(error, (ValueError, TypeError, KeyError, AttributeError)):
        return "protocol"
    return "unexpected"


def _profile_log(stage, attempt, elapsed, category, action):
    level = logging.ERROR if action == "unavailable" or category == "unexpected" else logging.WARNING
    logging.log(level, "Codex profile stage=%s attempt=%d elapsed_ms=%d category=%s action=%s",
                stage, attempt, int(elapsed * 1000), category, action)


def _read_account(engine):
    # Only this read-only operation is retried. In particular, never replay
    # login, message submission, or a generic RPC after a lost response.
    for attempt in (1, 2):
        started = time.monotonic()
        try:
            account = engine.account()
            if not isinstance(account, dict) or type(account.get("loggedIn")) is not bool:
                raise ValueError
        except Exception as error:
            elapsed = time.monotonic() - started
            category = _profile_category(error)
            retry = attempt == 1 and elapsed < 5 and category in ("transport", "timeout", "busy")
            _profile_log("account/read", attempt, elapsed, category, "retry" if retry else "unavailable")
            if not retry:
                raise _AccountUnavailable from None
            time.sleep(0.2)
        else:
            if attempt == 2:
                _profile_log("account/read", attempt, time.monotonic() - started, "ok", "recovered")
            return account


def _json_bytes(body):
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


def _unique_fields(items):
    fields = dict(items)
    require(len(fields) == len(items), "请求字段不能重复")
    return fields


def _scan_encoding(accept):
    """Choose a content coding for token-free conversation scans."""
    values = {}
    for token in accept.lower().split(","):
        name, *parameters = token.strip().split(";")
        q = 1.
        for param in parameters:
            attribute, _, value = param.strip().partition("=")
            if attribute.strip() == "q":
                value = value.strip()
                q = float(value) if re.fullmatch(r"(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)", value) else 0.
        values[name.strip()] = q
    compressed = values.get("gzip", values.get("*", 0))
    plain = values.get("identity", 0 if values.get("*") == 0 else 1)
    if compressed and (compressed >= plain or "identity" not in values):
        return "gzip"
    return "identity" if plain else None


@contextmanager
def _power_guard():
    """Exclude the wizard's upgrade helper during power plans or model work."""
    import fcntl

    # The SSH helper takes an exclusive lock on this same directory before
    # staging, and holds it across service stop, replacement and rollback.
    base = Path(__file__).resolve().parents[3]
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _claim(root, lease):
    """One Linux service per data directory, independent of the configured port."""
    import fcntl

    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as dirs:
        parent = os.open(root.anchor, flags)
        dirs.callback(os.close, parent)
        for part in root.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=parent)
            except FileNotFoundError:
                try:
                    os.mkdir(part, 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=parent)
            parent = child
            dirs.callback(os.close, parent)

        # Never unlink this file. All contenders must lock the same inode.
        name = ".server.lock"
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=parent)
        lease.callback(os.close, fd)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
            raise RuntimeError("请核对 Jarvis 服务锁文件的归属和权限。")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("此数据目录已有 Jarvis 服务运行，请勿重复启动。") from None
        if (not os.path.samestat(os.fstat(parent), root.lstat())
                or not os.path.samestat(info, os.stat(name, dir_fd=parent, follow_symlinks=False))):
            raise RuntimeError("Jarvis 数据目录已变化，请核实后重试。")
        for item in ("jarvis.db", "jarvis.db-wal", "jarvis.db-shm", "jarvis.db-journal"):
            try:
                entry = os.stat(item, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
                raise RuntimeError("Jarvis 数据库文件不能重定向。")


class Server(ThreadingHTTPServer):
    request_queue_size = 64

    def service_actions(self):
        # Expire even when the publisher and viewer disappear together.
        super().service_actions()
        self.gate.expire_host_stats()
        providers.expire(self.store)

    def __init__(self, config, root, *, dev=False, engine=None, watch_enrollment=None):
        addr = config["ip"], config["port"]
        self.gate = Gate(config, watch_enrollment, dev=dev)
        self.ice = Ice(watch_enrollment)
        self._requests = threading.BoundedSemaphore(80)
        self._handshakes = threading.BoundedSemaphore(20)
        self.model_lock = threading.Lock()
        self.limits_lock = threading.Lock()
        self.limits_cache = None
        self.workspace_slots = threading.BoundedSemaphore(4)
        self.export_slot = threading.BoundedSemaphore(1)
        self.profile_cache = None
        self.engine = engine or Engine()
        self._lease = ExitStack()
        self._cleanup = ExitStack()
        self._cleanup.callback(self._lease.close)
        # A failed bind or listen must not run Store's interruption recovery.
        super().__init__(addr, Handler)
        try:
            if sys.platform == "linux":
                root = Path(root).absolute()
                _claim(root, self._lease)
            self.store = Store(root, self.engine)
            self.channels = Enrollment(None, self.store.root)
            self.links = DeviceLinks(self, watch_enrollment, server_pin=config.get("server"))
            self._cleanup.callback(self.links.close)
            self.store.online = self.gate.online
            self.store.employee_identity = self.gate.resource_identity
            self.store.link_status = self.links.status
            self.store.resources = Host(self.store.root / "resources", "server", self.links.resources)
            self._cleanup.callback(self.store.resources.close)
            if (sys.platform == "linux" and Path(__file__).resolve().parents[2]
                    == Path.home() / ".local/lib/jarvis-server/runtime"):
                self.store.resources.services["power"].set_upgrade_guard(_power_guard)
                self.store._provider_upgrade_guard = _power_guard
            if self.links.resources.binding("server"):
                self.links.resources.set_host(self.store.resources)
                self._cleanup.callback(self.links.resources.set_host, None)
                self.store.resources.set_enabled(True)
            self.desktops = DesktopHub(self.gate)
            self._cleanup.callback(self.desktops.close)
            self.host_files = HostFiles(self.gate)
            self._cleanup.callback(self.host_files.close)
            prepare_search(self.store)
            self.login = DeviceLogin(self.invalidate_profile, enabled=engine is None and not dev)
            self._cleanup.callback(self.login.close)
            store = self.store
            self._cleanup.callback(providers.close, store)
            store.tasks = Tasks(store)
            store.timeline = Timeline(store)
            store.snapshots = Snapshots(store)
            self._cleanup.callback(store.snapshots.close)
            store.notifications = Notifications(store)
            self._cleanup.callback(store.notifications.close)
            store.workflows = Workflows(store)
            store.resource_bridge = ResourceBridge(store)
            self._cleanup.callback(store.resource_bridge.close)
            self._cleanup.callback(store.tasks.close)
            self._cleanup.callback(store.workflows.close)
            store.snapshots.start()
            store.notifications.start()
            store.resource_bridge.start()
            store.tasks.start()
            store.workflows.start()
        except BaseException:
            # Let every registered worker leave SQLite before closing it.
            # Retain the writer lease across both operations.
            lease = self._lease.pop_all()
            with lease:
                try:
                    self.server_close()
                finally:
                    if hasattr(self, "store"):
                        self.store.db.close()
            raise

    def server_close(self):
        with self._cleanup:
            super().server_close()

    def process_request(self, request, client_address):
        # Budget TLS handshakes separately so a stalled preface cannot exhaust
        # threads used by already-authenticated data channels.
        if not self._handshakes.acquire(False):
            self.close_request(request)
            return
        if not self._requests.acquire(False):
            self._handshakes.release()
            self.close_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._handshakes.release()
            self._requests.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            try:
                if self.gate.context:
                    request.settimeout(5)
                    request = self.gate.context.wrap_socket(request, server_side=True)
                peer = self.gate.authenticate(request, client_address)
            finally:
                self._handshakes.release()
            if peer is not None:
                self.finish_request(request, peer)
        except (OSError, ValueError, EOFError):
            pass
        finally:
            self.shutdown_request(request)
            self._requests.release()

    def channel_request(self, stream, peer):
        # Only the authenticated device link supplies this private address.
        # A promoted API socket cannot upgrade into another signaling path.
        if not self._requests.acquire(False):
            raise OSError("Server busy")

        def serve():
            try:
                self.finish_request(stream, (*peer, "link"))
            except OSError:
                pass
            finally:
                self.shutdown_request(stream)
                self._requests.release()

        try:
            threading.Thread(target=serve, name="Device request", daemon=True).start()
        except RuntimeError:
            self._requests.release()
            raise OSError("Server busy") from None

    def invalidate_profile(self):
        with self.model_lock:
            self.profile_cache = None
        with self.limits_lock:
            self.limits_cache = None

    def profile(self):
        with self.model_lock:
            if self.profile_cache and self.profile_cache[0] > time.monotonic():
                if self.profile_cache[1] is None:
                    raise _AccountUnavailable
                return self.profile_cache[1]
            try:
                account = _read_account(self.engine)
            except _AccountUnavailable:
                # Coalesce simultaneous failures without caching a false logout.
                self.profile_cache = (time.monotonic() + 2, None)
                raise
            out = dict(account=account, models=[])
            if account["loggedIn"]:
                started = time.monotonic()
                try:
                    models = self.engine.models()
                    if not isinstance(models, list):
                        raise ValueError
                    out["models"] = models
                except Exception as error:
                    _profile_log("model/list", 1, time.monotonic() - started, _profile_category(error), "degraded")
                    out["modelsUnavailable"] = True
            self.profile_cache = (time.monotonic() + (180 if out["models"] else 6), out)
            return out

    def limits(self):
        # Keep the optional account lookup independent of chat and model selection.
        with self.limits_lock:
            if self.limits_cache and self.limits_cache[0] > time.monotonic():
                return self.limits_cache[1]
            try:
                out = self.engine.rate_limits()
            except (OSError, RuntimeError, TimeoutError, ValueError):
                out = {"windows": []}
            self.limits_cache = (time.monotonic() + (60 if out["windows"] else 8), out)
            return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Jarvis"
    sys_version = ""
    timeout = 30

    def handle(self):
        try:
            with self.server.gate.connection(self.client_address, self.connection):
                super().handle()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError, ssl.SSLError):
            self.close_connection = True

    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        # Keep malformed requests and unsupported verbs on the JSON protocol.
        self.close_connection = True
        self.respond({"error": "不支持的请求方法" if code == 501 else "请求格式错误"}, code=code)

    def respond(self, body, content_type="application/json; charset=utf-8", code=200, file=None, version=None,
                *, codec=None, build=False):
        if not isinstance(body, bytes):
            body = _json_bytes(body)
        self._responding = True
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        if code != 304:
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Jarvis-API", str(API_VERSION))
        if codec:
            self.send_header("Vary", "Accept-Encoding")
            if codec == "gzip":
                self.send_header("Content-Encoding", "gzip")
        if build:
            self.send_header("X-Jarvis-Build", BUILD)
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if file:
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''"+quote(file))
        if version:
            self.send_header("ETag", '"'+version+'"')
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        self.route(False)

    def scan_turns(self, cid, first, last):
        # Only this token-free conversation page opts into dynamic compression.
        # In particular /api/state also contains the device's write token.
        codec = _scan_encoding(",".join(self.headers.get_all("Accept-Encoding", [])))
        if not codec:
            return self.respond({"error":"客户端不支持当前内容编码"}, code=406, codec="identity")
        with self.server.workspace_slots:
            body = _json_bytes(self.server.store.read_turns(cid, first, last, scan=True))
            if codec == "gzip":
                body = gzip.compress(body, compresslevel=1, mtime=0)
        return self.respond(body, codec=codec)

    def do_POST(self):
        self.route(True)

    @contextmanager
    def _project_write(self, pid):
        # Resolve and reserve atomically with project deletion. Never hold
        # the store lock while waiting for a slot, saving a file or running Git.
        store = self.server.store
        with store.lock:
            cwd = store.project_path(pid)
            store.snapshots.writing(pid)
            store.writing[pid] = store.writing.get(pid, 0) + 1
        try:
            with self.server.workspace_slots:
                yield cwd
            store.files_changed(pid)
        finally:
            with store.lock:
                store.writing[pid] -= 1
                if not store.writing[pid]:
                    del store.writing[pid]

    def _finish_rejected_post(self):
        # Headers and body may arrive separately. Closing with unread data can
        # reset the connection on Windows and discard the error we just sent.
        lengths = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,5}", lengths[0])):
            return
        remaining = int(lengths[0])
        if not 0 < remaining <= 65536:
            return
        try:
            self.wfile.flush()
            if not isinstance(self.connection, ssl.SSLSocket):
                self.connection.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + 0.2
            while remaining:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    break
                self.connection.settimeout(timeout)
                chunk = self.rfile.read1(remaining)
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def _post_length(self, limit):
        lengths = self.headers.get_all("Content-Length", [])
        require(len(lengths) == 1 and lengths[0].isdecimal() and
                0 < int(lengths[0]) <= limit, "请求体过大或长度错误")
        require(self.headers.get_content_type() == "application/json")
        return int(lengths[0])

    def _host_action(self, device, request):
        gate, hub, peer = self.server.gate, self.server.desktops, self.client_address
        require(isinstance(request, dict))
        if self.path == FILE_ROUTE:
            return self.server.host_files.stream(self, device, request)
        if self.path == "/api/desktop/v2/stream":
            require(request.get("role") == ("host" if hosts.is_host(device) else "viewer"))
            return hub.host_stream(self, device, request)
        if self.path == "/api/desktop/v2":
            result = hub.host_request(device, request, peer)
            if not gate.valid(peer, device):
                return self.respond({"error": "设备未授权或连接已更新，请重新连接"}, code=403)
        elif self.path == "/api/devices/invite":
            result = gate.host_invite(peer, request)
        elif self.path == "/api/desktop-host/stats":
            result = gate.host_stats(peer, self.headers, request)
        else:
            require(self.path in ("/api/devices/revoke", "/api/desktop-host/revoke"))
            removed = gate.host_revoke(peer, request, self_socket=self.connection if hosts.is_host(device) else None)
            if removed:
                hub.disconnect(*removed)
            result = {"ok": True} if removed else None
        if result is None:
            return self.respond({"error": "设备登记已变化，请刷新后重试"}, code=409)
        return self.respond(result)

    def route(self, write):
        unread = write
        self._responding = False
        device = None
        try:
            gate = self.server.gate
            self.close_connection = True
            # The directory read also proves the current sponsor session. A
            # changed client certificate must not switch an open device picker.
            device = gate.authorize(self.client_address, self.headers, write=write or self.path == "/api/devices")
            if device == "linux":
                # A viewer has no workspace or device link. Dispatch its complete
                # allowlist here, before parsing any general API route or query.
                # Check the wire target too: http.server folds leading slashes.
                allowed = ("/api/desktop/stream", FILE_ROUTE) if write else ("/api/linux-viewer",)
                if (len(self.client_address) != 3 or not isinstance(self.connection, ssl.SSLSocket)
                        or self.path not in allowed
                        or self.requestline.split() != [self.command, self.path, "HTTP/1.1"]):
                    return self.respond({"error": "设备未授权或连接已更新，请重新连接"}, code=403)
                require("Transfer-Encoding" not in self.headers)
                if not write:
                    require(self.headers.get_all("Content-Length", []) in ([], ["0"]))
                    if self.headers.get_all("X-Jarvis-Viewer-File", []) == ["1"]:
                        return self.respond(gate.linux_view(self.client_address, files=True))
                    return self.respond(gate.linux_view(self.client_address))
                length = self._post_length(2048 if self.path == FILE_ROUTE else 1024)
                body = self.rfile.read(length)
                unread = False
                require(len(body) == length, "请求体不完整，请重试")
                if not gate.valid(self.client_address, device):
                    return self.respond({"error": "设备未授权或连接已更新，请重新连接"}, code=403)
                req = json.loads(body.decode(), object_pairs_hook=_unique_fields)
                if self.path == FILE_ROUTE:
                    require(isinstance(req, dict) and req.get("deviceId") == "linux")
                    return self.server.host_files.stream(self, device, req)
                return self.server.desktops.stream(self, device, req)

            if (device not in (*hosts.PLATFORMS, "dev") or self.path == "/api/desktop-host/stats"
                    or self.path in (*_SPONSOR_ACTIONS, "/api/devices")):
                # A sponsored certificate cannot reach a workspace route, a
                # device link or a management API, even over a promoted stream.
                host = hosts.is_host(device)
                allowed = _HOST_ACTIONS if host else _SPONSOR_ACTIONS
                if not write:
                    allowed = ("/api/desktop-host" if host else "/api/devices",)
                if ((not host and device not in hosts.PLATFORMS) or self.path not in allowed
                        or len(self.client_address) != 3 or not isinstance(self.connection, ssl.SSLSocket)
                        or self.requestline.split() != [self.command, self.path, "HTTP/1.1"]):
                    return self.respond({"error": "设备未授权或连接已更新，请重新连接"}, code=403)
                require("Transfer-Encoding" not in self.headers)
                if not write:
                    require(self.headers.get_all("Content-Length", []) in ([], ["0"]))
                    stats = self.headers.get_all("X-Jarvis-Host-Stats", []) == ["1"]
                    if host:
                        view = gate.host_view(self.client_address)
                        if stats:
                            view["statsVersion"] = 1
                    else:
                        statuses = self.server.desktops.host_status()
                        view = gate.host_directory(self.client_address, statuses,
                                                   stats_headers=self.headers if stats else None)
                    if self.headers.get_all("X-Jarvis-Host-File", []) == ["1"]:
                        view["fileVersion"] = 1
                    return self.respond(view)
                length = self._post_length(2048 if self.path == FILE_ROUTE else 1024)
                body = self.rfile.read(length)
                unread = False
                require(len(body) == length, "请求体不完整，请重试")
                if not gate.valid(self.client_address, device):
                    return self.respond({"error": "设备未授权或连接已更新，请重新连接"}, code=403)
                return self._host_action(device, json.loads(body.decode(), object_pairs_hook=_unique_fields))

            store = self.server.store
            dest = urlsplit(self.path)
            require(not dest.netloc and not dest.scheme and not self.headers.get("Transfer-Encoding"))
            path = dest.path
            q = parse_qs(dest.query, max_num_fields=5,
                         keep_blank_values=path in ("/api/search", "/api/state", "/api/turns", "/api/outline",
                                                    "/api/prompts", "/api/agents"))
            if write:
                length = self._post_length(LIMIT)
                feature = path in ("/api/tasks", "/api/timeline", "/api/snapshots", "/api/notifications",
                                   "/api/workflows", "/api/employees", "/api/deliveries",
                                   "/api/exchange", "/api/models")
                if feature:
                    limit = {"/api/workflows": 262144, "/api/employees": 8 << 20,
                             "/api/exchange": 81920, "/api/models": 5 << 20}.get(path, 65536)
                    require(self.path == path and length <= limit and device in ("windows", "mac"))
                if path in ("/api/channels", "/api/desktop", "/api/desktop/stream",
                            "/api/link/invite", "/api/link/revoke", "/api/link/stream", "/api/linux-viewer"):
                    require(self.path == path and length <= 1024)
                if path == "/api/linux-viewer":
                    require(device in ("windows", "mac") and "Transfer-Encoding" not in self.headers
                            and self.requestline.split() == ["POST", path, "HTTP/1.1"])
                body = self.rfile.read(length)
                unread = False
                require(len(body) == length, "请求体不完整，请重试")
                if not gate.valid(self.client_address, device):
                    return self.respond({"error": "设备未授权或连接已更新，请重新连接"}, code=403)
                if path in ("/api/link/stream", "/api/desktop/stream"):
                    require(len(self.client_address) == 3 and isinstance(self.connection, ssl.SSLSocket))
                if path == "/api/link/stream":
                    req = json.loads(body.decode(), object_pairs_hook=_unique_fields)
                    return self.server.links.stream(self, device, req)
                if path == "/api/linux-viewer":
                    req = json.loads(body.decode(), object_pairs_hook=_unique_fields)
                    require(isinstance(req, dict))
                    if (req == {"action": "status"}
                            and self.headers.get_all("X-Jarvis-Viewer-File", []) == ["1"]):
                        result = gate.linux_manage(self.client_address, req, files=True)
                    else:
                        result = gate.linux_manage(self.client_address, req)
                    if result is None:
                        return self.respond({"error": "设备登记已变化，请刷新后重试"}, code=409)
                    if req.get("action") == "revoke":
                        self.server.desktops.revalidate_linux()
                    return self.respond(result)
                if path == "/api/link/revoke":
                    req = json.loads(body.decode(), object_pairs_hook=_unique_fields)
                    pin = gate.revoke(self.client_address, req)
                    if pin is None:
                        return self.respond({"error": "设备登记已变化，请刷新后重试"}, code=409)
                    providers.revoke(store, req["id"])
                    self.server.links.disconnect(req["id"], pin)
                    self.server.desktops.disconnect(req["id"], pin)
                    return self.respond({"ok": True})
                if path == "/api/link/invite":
                    req = json.loads(body.decode(), object_pairs_hook=_unique_fields)
                    try:
                        result = gate.invite(self.client_address, req)
                    except PairingInProgress:
                        return self.respond({"error": "正在登记设备，请刷新后核对配对状态。"}, code=409)
                    if result is None:
                        return self.respond({"error": "设备已登记。要撤销授权，请解除配对。"}, code=409)
                    if req.get("action") == "cancel":
                        # Older servers could acknowledge a consumed code while
                        # its registration was still being written.
                        result = dict(result, cancelled=True)
                    return self.respond(result)
                if path in ("/api/desktop", "/api/desktop/stream"):
                    require(device in ("windows", "mac"))
                    req = json.loads(body.decode(), object_pairs_hook=_unique_fields)
                    if path == "/api/desktop/stream":
                        return self.server.desktops.stream(self, device, req)
                    return self.respond(self.server.desktops.request(device, req, self.client_address))
                if path == "/api/channels":
                    req = json.loads(body.decode(), object_pairs_hook=_unique_fields)
                    return self.respond(self.server.channels.request(device, req))
                if feature:
                    req = json.loads(body.decode(), object_pairs_hook=_unique_fields)
                    require(isinstance(req, dict))

                    def authorize():
                        if path == "/api/models":
                            # Recheck the original write grant even if the same
                            # certificate was revoked and then enrolled again.
                            if gate.authorize(self.client_address, self.headers, write=True) != device:
                                raise PermissionError
                            return
                        if not gate.valid(self.client_address, device):
                            raise PermissionError

                    authorize()
                    if path == "/api/timeline":
                        result = store.timeline.handle(device, req, authorize=authorize)
                    elif path == "/api/employees":
                        result = employees.handle(store, device, req, authorize=authorize)
                    elif path == "/api/exchange":
                        result = exchange.handle(store, device, req, authorize=authorize)
                    elif path == "/api/models":
                        epoch = hashlib.sha256(self.headers["X-Jarvis-Token"].encode("ascii")).digest()
                        result = providers.handle(store, device, req, authorize=authorize, epoch=epoch)
                    elif path == "/api/deliveries":
                        with self.server.workspace_slots:
                            result = deliveries.handle(store, device, req, authorize=authorize)
                        if isinstance(result, bytes):
                            authorize()
                            return self.respond(result, "application/octet-stream")
                    else:
                        service = {"/api/tasks": store.tasks, "/api/snapshots": store.snapshots,
                                   "/api/notifications": store.notifications,
                                   "/api/workflows": store.workflows}[path]
                        result = service.handle(device, req, authorize=authorize)
                    authorize()
                    return self.respond(result)
                if path == "/api/project/delete":
                    require(self.path == path)
                    req = json.loads(body.decode(), object_pairs_hook=_unique_fields)
                    require(isinstance(req, dict))
                    return self.respond(store.delete_project(req, device))
                req = json.loads(body.decode())
                del body
                require(isinstance(req, dict))
                if path == "/api/login":
                    require(not dest.query and not dest.fragment)
                    return self.respond(self.server.login.request(device, req))
                if path == "/api/personalization":
                    require(self.path == path)
                    return self.respond(store.save_personalization(req))
                if path == "/api/agents/limit":
                    require(self.path == path)
                    return self.respond(store.save_agent_limit(req))
                if path == "/api/agents/names":
                    require(self.path == path)
                    return self.respond(store.save_agent_names(req))
                if path == "/api/export":
                    pid = req.get("project")
                    validate_request_id(pid)
                    cwd = store.project_path(pid)
                    with self.server.export_slot, self.server.workspace_slots:
                        if req.get("action") == "preview":
                            return self.respond(project_archive.preview(cwd))
                        require(req.get("action") == "download", "未知导出操作")
                        archive = project_archive.download(cwd, req.get("version"))
                        return self.respond(archive, "application/zip", file=Path(cwd).name+".zip")
                if path == "/api/projects":
                    return self.respond({"id":store.project(req.get("name"))})
                if path == "/api/project/pin":
                    require(not dest.query and not dest.fragment)
                    return self.respond({"ok":store.pin_project(req)})
                if path == "/api/change":
                    require(self.path == path)
                    return self.respond(store.change(req, device))
                if path == "/api/send":
                    return self.respond({"id":store.send(req, device)})
                if path == "/api/compact":
                    require(not dest.query and not dest.fragment)
                    return self.respond(store.compact(req, device))
                if path == "/api/fork":
                    return self.respond({"id":store.fork(req, device)})
                if path == "/api/read":
                    return self.respond({"ok":store.mark_activity(req)})
                if path == "/api/git":
                    pid = clean(req.get("project"), 32)
                    require(pid and pid == req.get("project"))
                    with self._project_write(pid) as cwd:
                        result = gitops.apply(cwd, req)
                    return self.respond(result)
                if path == "/api/save":
                    pid = clean(req.get("project"), 32)
                    relative = req.get("path")
                    require(isinstance(relative, str) and 0 < len(relative) <= 2048)
                    require(isinstance(req.get("text"), str) and isinstance(req.get("version"), str))
                    with self._project_write(pid) as cwd:
                        saved = save_text(cwd,relative,req["version"],req["text"])
                    return self.respond(saved)
                if path == "/api/stop":
                    store.stop(clean(req.get("id"), 32),clean(req.get("expectedTurn"),32) or None)
                elif path == "/api/queue":
                    updated = store.queued(req, device)
                    if updated:
                        return self.respond({"ok":True, "version":updated})
                elif path == "/api/answer":
                    store.answer(req, device)
                elif path == "/api/chat":
                    store.update(req)
                else:
                    return self.respond({"error":"未知操作"}, code=404)
                return self.respond({"ok":True})
            require(not self.headers.get('Content-Length') or self.headers['Content-Length']=="0")
            if path.startswith("/api/update/"):
                return updates.serve(self, path, q)
            if path == "/api/connect":
                # Device enrollment can be checked before opening the user's workspace.
                require(self.path == path)
                return self.respond({"device": device, "api": API_VERSION,
                                     "desktopScope": gate.desktop_scope(device, self.client_address),
                                     "link": self.server.links.status(device)})
            if path == "/api/personalization":
                require(self.path == path)
                return self.respond(store.personalization())
            if path == "/api/state":
                options = {}
                if device in ("mac", "windows"):
                    options["task_state"] = True
                changes = self.headers.get_all("X-Jarvis-Changes", [])
                if changes:
                    require(changes == ["1"])
                    options["changes"] = True
                if "recent" in q or "focus" in q:
                    require({"chat", "recent"} <= set(q) <= {"chat", "recent", "focus", "after"})
                    require(all(len(v) == 1 for v in q.values()))
                    require(re.fullmatch(r"[1-9][0-9]?", q["recent"][0]))
                    options["recent"] = int(q["recent"][0])
                    options["focus"] = q.get("focus", [None])[0]
                data = store.snapshot(q.get("chat", [None])[0], after=q.get("after", [None])[0], **options)
                if device in ("mac", "windows"):
                    data = dict(data, linuxViewer=1, desktopTargetBinding=1, desktopHosts=1,
                                powerBusy=store.resources.services["power"].busy())
                workflow_reader = int(device in ("mac", "windows") and bool(store.resources.binding(device)))
                return self.respond(dict(**data, token=gate.token(device, self.client_address), device=device,
                                         **gate.presence(self.client_address),
                                         serverVersion=updates.VERSION, api=API_VERSION,
                                         minDesktopVersion=updates.MIN_DESKTOP,
                                         remoteDesktop=1 if device in ("mac", "windows") else 0,
                                         taskCenter=1 if device in ("mac", "windows") else 0,
                                         workflows=1 if device in ("mac", "windows") else 0,
                                         workflowTasks=workflow_reader, workflowTimeline=workflow_reader,
                                         workflowTimelineRoles=workflow_reader,
                                         workflowGithubFetch=1 if device in ("mac", "windows") else 0,
                                         workflowSourceCancel=1 if device in ("mac", "windows") else 0,
                                         workflowGithubReview=1 if device in ("mac", "windows") else 0,
                                         workflowGithubLarge=1 if device in ("mac", "windows") else 0,
                                         workflowArtifacts=int(device in ("mac", "windows")
                                                               and self.server.store.resources.enabled),
                                         extensions=1 if device in ("mac", "windows") else 0,
                                         employees=1 if device in ("mac", "windows") else 0,
                                         resources={role: supported(role) for role in ("server", "windows", "mac")}
                                         if self.server.store.resources.enabled else {},
                                         desktopScope=gate.desktop_scope(device, self.client_address),
                                         channels=self.server.channels.status()), build=True)
            if path == "/api/change-receipt":
                receipt = re.fullmatch(r"/api/change-receipt\?id=([0-9a-f]{32})", self.path)
                require(receipt is not None)
                return self.respond(store.change_receipt(device, receipt[1]))
            if path == "/api/prompts":
                require(set(q) == {"chat", "last"} and all(len(v) == 1 for v in q.values()))
                with self.server.workspace_slots:
                    page = store.read_prompts(q["chat"][0], q["last"][0])
                return self.respond(page)
            if path in ("/api/turns", "/api/outline"):
                scan = "scan" in q
                if scan:
                    require(path == "/api/turns" and q["scan"] == ["1"])
                require(set(q) - {"scan"} == {"chat", "first", "last"} and all(len(v) == 1 for v in q.values()))
                args = q["chat"][0], q["first"][0], q["last"][0]
                if scan:
                    return self.scan_turns(*args)
                return self.respond(store.read_turns(*args, outline=path == "/api/outline"))
            if path == "/api/watch":
                rev = store.wait(int(q.get("rev", ["-1"])[0]))
                return self.respond(dict(rev=rev, **gate.presence(self.client_address),
                                         channels=self.server.channels.status()), build=True)
            if path == "/api/agents":
                require(not dest.fragment)
                if "officeChat" in q:
                    require("officeTurn" in q and all(len(v) == 1 for v in q.values()))
                    scope = q.pop("officeChat")[0], q.pop("officeTurn")[0], q.pop("previousTurn", [None])[0]
                    require(not q or set(q) == {"chat", "id"})
                    detail = (q["chat"][0], q["id"][0]) if q else ()
                    return self.respond(store.read_agents(*detail, office=scope))
                if q:
                    require(set(q) == {"chat", "id"} and all(len(v) == 1 for v in q.values()))
                    return self.respond(store.read_agents(q["chat"][0], q["id"][0]))
                return self.respond(store.read_agents())
            if path == "/api/receipt":
                return self.respond({"id":store.receipt(device, q.get("id", [""])[0])})
            if path == "/api/login":
                require(not dest.query and not dest.fragment)
                return self.respond(self.server.login.status(device))
            if path == "/api/profile":
                return self.respond(self.server.profile())
            if path == "/api/limits":
                return self.respond(self.server.limits())
            if path == "/api/search":
                with self.server.workspace_slots:
                    if "view" in q or "cursor" in q or "project" in q:
                        result = search_messages(store, q)
                    else:
                        result = {"matches": search_history(store, q.get("q", [""])[0],
                                                            q.get("archived", ["0"])[0] == "1")}
                return self.respond(result)
            if path in ("/api/review", "/api/suggest", "/api/artifact", "/api/inventory", "/api/find",
                        "/api/git", "/api/history"):
                cwd = store.project_path(clean(q.get("project",[""])[0],32))
                with self.server.workspace_slots:
                    if path == "/api/git":
                        return self.respond(gitops.describe(cwd))
                    if path == "/api/history":
                        return self.respond(history(cwd, q.get("commit", [""])[0]))
                    if path == "/api/inventory":
                        return self.respond(inventory(cwd))
                    if path == "/api/find":
                        return self.respond(search_files(cwd,q.get("q",[""])[0],q.get("case",["0"])[0]=="1"))
                    if path == "/api/review":
                        return self.respond(review(cwd))
                    if path == "/api/suggest":
                        return self.respond({"files":suggest(cwd,clean(q.get("q",[""])[0],180))})
                    relative = q.get("path", [""])[0]
                    require(0 < len(relative) <= 2048)
                    content = read_artifact(cwd,relative)
                version = hashlib.sha256(content).hexdigest()
                if self.headers.get("If-None-Match") == '"'+version+'"':
                    return self.respond(b"",code=304,version=version)
                return self.respond(content,"application/octet-stream",file=Path(relative).name,version=version)
            found = re.fullmatch(r"/api/(files|queued-files)/([a-f0-9]{32})/([0-7])", path)
            if found:
                chat = None
                if found[1] == "queued-files":
                    require(re.fullmatch(r"chat=[a-f0-9]{32}", dest.query))
                    chat = q["chat"][0]
                with self.server.workspace_slots:
                    p, content, version = store.read_attachment(found[2], int(found[3]), queued_chat=chat)
                if self.headers.get("If-None-Match") == '"'+version+'"':
                    return self.respond(b"", code=304, version=version)
                return self.respond(content, "application/octet-stream", file=p.name, version=version)
            self.respond({"error":"找不到内容"},code=404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, ssl.SSLError):
            self.close_connection = True
        except TimeoutError:
            self.close_connection = True
            # A timed-out operation still owes the caller a response. Never
            # start a second response after a timeout on the socket itself.
            if not unread and not self._responding:
                self.respond({"error":"服务暂不可用，请稍后重试"}, code=503)
        except _AccountUnavailable:
            self.close_connection = True
            self.respond({"error":"暂时无法确认 Codex 登录状态，请稍后重新检查。"}, code=503)
        except PermissionError:
            self.close_connection = True
            # Only the enrollment gate can revoke the desktop's session.
            # A local file or service may be unavailable after that check.
            if device is None:
                self.respond({"error":"设备未授权或连接已更新，请重新连接"}, code=403)
            elif not gate.valid(self.client_address, device):
                return
            else:
                logging.error("Request failed: local permission denied")
                self.respond({"error":"服务暂不可用，请稍后重试"}, code=503)
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            self.close_connection = True
            self.respond({"error":"无法解析请求"},code=400)
        except (gitops.GitConflict, ChangeConflict, CompactConflict, project_archive.ArchiveConflict) as exc:
            self.close_connection = True
            self.respond({"error":str(exc)},code=409)
        except EditConflict:
            self.close_connection = True
            self.respond({"error":"文件已由其他设备或任务修改，请对比最新版本后再保存"},code=409)
        except ValueError as exc:
            self.close_connection = True
            self.respond({"error":str(exc)[:140]},code=400)
        except Exception as exc:
            self.close_connection = True
            logging.error("Request failed: %s", type(exc).__name__)
            self.respond({"error":"服务暂不可用，请稍后重试"},code=503)
        finally:
            if unread and self.close_connection:
                self._finish_rejected_post()


def _stop_service(_signal, _frame):
    # Leave serve_forever via the normal server context. A direct shutdown()
    # call would wait for this same thread and never reach server_close().
    raise SystemExit(0)


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True, help="服务器设备登记文件")
    parser.add_argument("--root", type=Path, default=Path.home()/".local/share/jarvis")
    parser.add_argument("--watch-enrollment", action="store_true", help="允许新登记的设备连接时自动生效")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        raw = setup.read_config(args.config)
    except (OSError, RuntimeError, ValueError):
        print("无法读取服务器设备登记文件，请检查文件路径、类型、大小及文件和目录权限。", file=sys.stderr)
        return 1
    if raw is None:
        print("未找到服务器设备登记文件，请检查 --config 指定的路径，或在 Jarvis 的连接向导中部署服务器。", file=sys.stderr)
        return 1
    try:
        config = setup.checked(json.loads(raw, object_pairs_hook=_unique_fields))
    except (ValueError, TypeError, KeyError, RecursionError):
        print("设备登记文件内容无效，请检查配置或恢复备份。", file=sys.stderr)
        return 1
    with Server(config, args.root, watch_enrollment=args.config.absolute()) as httpd:
        # Daemon workers may still write after server_close. Leave the CLI's
        # non-inheritable lock descriptor open until this process exits.
        httpd._lease.pop_all()
        if sys.platform == "linux":
            from .channels.service import start
            httpd.channels = httpd.store.channel_enrollment = Enrollment(args.config.parent.absolute(), httpd.store.root)
            httpd._cleanup.callback(start(httpd.store, args.config.parent, args.root))
            httpd._cleanup.callback(httpd.channels.close)
            signal.signal(signal.SIGTERM, _stop_service)
        httpd.serve_forever()
