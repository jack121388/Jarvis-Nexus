"""Isolated desktop requests over the active link or pinned mutual TLS."""
from __future__ import annotations

import copy
import http.client
import json
import re
import socket
import ssl
import threading
from urllib.parse import urlencode, urlsplit

from PySide6.QtCore import QObject, Qt, Signal, Slot

from . import credentials
from ..i18n import tr

_RESOURCE = re.compile(r"[\w-]+(?:/[\w-]+)*", re.ASCII)
_TOKEN = re.compile(r"[a-zA-Z0-9_-]{1,256}")
_TIMEOUTS = {"watch": 30, "fork": 300, "profile": 120, "limits": 90, "export": 180,
             "change-receipt": 4, "models": 100, "devices": 8}
_DIRECTORY = ("devices", "devices/invite", "devices/revoke")
_DEVICE_ALERTS = {
    "SSLV3_ALERT_BAD_CERTIFICATE", "SSLV3_ALERT_CERTIFICATE_EXPIRED",
    "SSLV3_ALERT_CERTIFICATE_REVOKED", "SSLV3_ALERT_CERTIFICATE_UNKNOWN",
    "SSLV3_ALERT_UNSUPPORTED_CERTIFICATE", "TLSV1_ALERT_UNKNOWN_CA",
    "TLSV1_ALERT_ACCESS_DENIED", "TLSV13_ALERT_CERTIFICATE_REQUIRED",
}


class RequestError(str):
    """A UI message with enough information to check uncertain delivery."""

    def __new__(cls, message, status, sent, *, transient=False):
        value = super().__new__(cls, message)
        value.status = status
        value.sent = sent
        value.transient = transient or status in (408, 429, 500, 502, 503, 504)
        return value


def normalize_base(value: str) -> str:
    try:
        return credentials.normalize_base(value)
    except ValueError:
        raise ValueError(tr("请填写 Jarvis 服务器的 IPv4 地址或域名，可在末尾加端口号")) from None


def _read(response, raw, *, directory=False):
    status = response.status
    if status == 403:
        return status, tr("设备未获授权或连接已更新，请重新连接")
    if 300 <= status < 400:
        return status, tr("服务器返回重定向，请核对连接地址")
    # The API always frames responses by size. Never return a partial download.
    size = response.getheader("Content-Length", "")
    if (not re.fullmatch(r"[0-9]{1,9}", size) or int(size) > (256 << 10 if directory else 160 << 20)
            or response.getheader("Transfer-Encoding")
            or response.getheader("Content-Encoding", "identity") != "identity"):
        return 0, tr("服务器响应过大或格式异常")
    # bool is an int subclass. Only explicit byte budgets limit raw downloads.
    if type(raw) is int and int(size) > raw:
        return (413 if status == 200 else status), tr("文件超过本次读取上限")
    data = response.read()
    if len(data) != int(size):
        return 0, tr("收到的数据不完整，请检查连接")
    if status == 200 and raw:
        return status, data
    if response.headers.get_content_type() != "application/json":
        return 0, tr("无法识别服务器响应，请核对连接地址")
    result = credentials._decode(data) if directory else json.loads(data.decode("utf-8"))
    if status != 200:
        message = result.get("error") if isinstance(result, dict) else None
        return status, tr(message[:300]) if isinstance(message, str) else tr("服务器请求失败（{}）", status)
    return status, result


class _Request:
    """One isolated socket per operation, including the long poll. Never replay a POST."""

    def __init__(self):
        self.cancelled = threading.Event()
        self.sock = None
        self.sent = False
        self.transient = False

    def cancel(self):
        self.cancelled.set()
        sock = self.sock
        if sock is not None:
            try:
                # SSLSocket.shutdown() clears the SSL object before the TCP
                # shutdown. Keep the TLS layer intact for a concurrent writer.
                if isinstance(sock, ssl.SSLSocket):
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)
                else:
                    sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def exchange(self, base, path, write, token, params, raw, link=None):
        if self.cancelled.is_set():
            return 0, ""
        base = normalize_base(base)
        if base.startswith("https://") and path == "connect" and not (write or params or raw or token):
            # An SSH commit may have succeeded without delivering its final
            # receipt. Only this token-free, read-only wizard check can recover it.
            from . import deploy_receipt
            try:
                staged = deploy_receipt.pending(base)
                if staged is not None:
                    status, reply = self._exchange(base, path, False, "", {}, False, None, staged)
                    if (status == 200 and isinstance(reply, dict) and reply.get("device") == credentials.role()
                            and type(reply.get("api")) is int and reply["api"] == 1
                            and not self.cancelled.is_set()):
                        staged.publish()
                        return status, reply
            except (OSError, ValueError, RecursionError, http.client.HTTPException):
                pass  # Leave the confirmed identity in place on any uncertainty.
        return self._exchange(base, path, write, token, params, raw, link)

    def _exchange(self, base, path, write, token, params, raw, link, staged=None):
        if self.cancelled.is_set():
            return 0, ""
        endpoint = urlsplit(base)
        host = endpoint.netloc
        target = "/api/" + path
        headers = {"Host": host, "Accept-Encoding": "identity", "Connection": "close"}
        directory = path in _DIRECTORY
        if directory:
            if endpoint.scheme != "https" or not _TOKEN.fullmatch(token) or write != (path != "devices"):
                return 0, tr("正在等待连接，请稍后再试")
            headers.update({"Origin": base, "X-Jarvis-Token": token})
            if not write:
                headers["X-Jarvis-Host-Stats"] = "1"
                headers["X-Jarvis-Host-File"] = "1"
        if not write and path == "state":
            headers["X-Jarvis-Changes"] = "1"
        if write and path == "linux-viewer" and params == {"action": "status"}:
            headers["X-Jarvis-Viewer-File"] = "1"
        body = None
        if write:
            body = json.dumps(params, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
            if len(body) > 24 << 20:
                return 0, tr("请求超过 24 MiB，请缩小附件或内容")
            headers.update({"Origin": base, "Content-Type": "application/json", "X-Jarvis-Token": token})
        elif params:
            query = urlencode({key: value for key, value in params.items() if value is not None})
            if query:
                target += "?" + query
        timeout = _TIMEOUTS.get(path, 45)
        conn = http.client.HTTPConnection(host, timeout=min(10, timeout))
        # Never let HTTPConnection implicitly open a cleartext replacement.
        conn.auto_open = False
        try:
            if endpoint.scheme == "https":
                if link is not None and path != "connect" and not directory:
                    conn.sock = link.open_api()
                if conn.sock is None:
                    if self.cancelled.is_set():
                        return 0, ""
                    try:
                        conn.sock = (staged.connect(conn.timeout) if staged is not None
                                     else credentials.connect(base, timeout=conn.timeout))
                    except (FileNotFoundError, credentials.CredentialError):
                        return 403, tr("设备凭据缺失或无效，请重新配对")
            else:
                conn.connect()  # Explicit loopback development endpoint only.
            self.sock = conn.sock
            if self.cancelled.is_set():
                return 0, ""
            self.sock.settimeout(timeout)
            if self.cancelled.is_set():
                return 0, ""
            self.sent = True  # A later error may occur after the server accepts the body.
            conn.request("POST" if write else "GET", target, body, headers)
            with conn.getresponse() as response:
                # Viewer status also carries an optional, registration-bound
                # file reference. Reject duplicate fields at every depth.
                return _read(response, raw, directory=directory or path == "linux-viewer")
        except ssl.SSLCertVerificationError:
            return 0, tr("服务器身份已改变，请核对服务器后重新配对")
        except ssl.SSLError as exc:
            # TLS 1.3 can report a rejected client certificate on first read.
            if getattr(exc, "reason", None) in _DEVICE_ALERTS:
                return 403, tr("设备凭据缺失或无效，请重新配对")
            raise
        finally:
            self.sock = None
            conn.close()


class Api(QObject):
    error = Signal(str)
    unauthorized = Signal()
    _finished = Signal(object, int, object)

    def __init__(self, base, parent=None):
        super().__init__(parent)
        try:
            self.base = normalize_base(base)
        except ValueError:
            self.base = ""
        self.token = ""
        self.link = None
        self._closed = False
        self._sequence = self._credential_version = 0
        self._pending = {}
        self._state_workers = set()
        self._waiting_state = {}
        self._finished.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    def get(self, path, params, done, fail=None, raw=False):
        """Session reads and byte-capped downloads may be cancelled by their owner."""
        return self._start(path, params, False, done, fail, raw)

    def post(self, path, body, done, fail=None, raw=False):
        self._start(path, body, True, done, fail, bool(raw))

    def invalidate_credentials(self):
        self.token = ""
        if self.link:
            self.link.stop()
        self.unauthorized.emit()

    def close(self):
        self._closed = True
        if self.token:
            self.invalidate_credentials()
        elif self.link:
            self.link.stop()
        for request in self._pending:
            request.cancel()
        self._pending.clear()
        self._state_workers.clear()
        self._waiting_state.clear()

    def _start(self, path, params, write, done, fail, raw):
        if self._closed:
            return
        self._sequence += 1
        request = _Request()
        version = self._credential_version
        self._pending[request] = (done, fail, path, self._sequence, version)

        def reject(message):
            self._finished.emit(request, 0, message)

        if not self.base:
            return reject(tr("请先设置 Jarvis 服务器地址"))
        if not isinstance(path, str) or not _RESOURCE.fullmatch(path):
            return reject(tr("无效的服务器请求"))
        if type(raw) is int and raw <= 0:
            return reject(tr("无效的读取上限"))
        if write and not self.token:
            return reject(tr("正在等待连接，请稍后再试"))
        state = not write and path == "state"
        if len(self._pending) > 16 or (state and self._waiting_state):
            return reject(tr("当前请求较多，请稍后再试"))
        if params is None and not write:
            params = {}
        if not isinstance(params, dict):
            return reject(tr("无效的请求参数"))
        # Preserve the submitted draft while it may still be edited in the UI.
        token = self.token if write or path == "devices" else ""
        args = (self.base, path, write, token, copy.deepcopy(params), raw, self.link)

        def work():
            try:
                status, result = request.exchange(*args)
            except (TimeoutError, socket.timeout):
                request.transient = True
                status, result = 0, tr("等待服务器响应超时")
            except (OSError, http.client.HTTPException) as exc:
                # Status 0 also covers invalid replies and local validation failures.
                request.transient = isinstance(exc, (OSError, http.client.IncompleteRead))
                status, result = 0, tr("无法连接 Jarvis，请检查网络和设备连接")
            except (TypeError, ValueError, RecursionError, OverflowError):
                status, result = 0, tr("无法处理服务器数据")
            if state or not request.cancelled.is_set():
                try:
                    self._finished.emit(request, status, result)
                except RuntimeError:
                    pass  # Qt destroyed the window while a request was in flight.

        def start():
            if state:
                self._state_workers.add(request)
            try:
                threading.Thread(target=work, name="Jarvis API", daemon=True).start()
            except RuntimeError:
                reject(tr("无法启动连接，请稍后再试"))

        # Cancellation cannot interrupt connect(). Keep the slot until the
        # worker exits. Session cancels the previous navigation before each get.
        if state and len(self._state_workers) >= 2:
            self._waiting_state[request] = start
        else:
            start()
        if not write and (type(raw) is int or path in ("state", "watch", "profile", "turns", "devices")):
            def cancel():
                if self._pending.pop(request, None) is not None:
                    self._waiting_state.pop(request, None)
                    request.cancel()
            return cancel

    @Slot(object, int, object)
    def _deliver(self, request, status, result):
        if self._closed:
            return
        if request in self._state_workers:
            self._state_workers.remove(request)
            if self._waiting_state:
                _, start = self._waiting_state.popitem()
                start()
        # The worker may have queued its signal just before cancellation.
        pending = self._pending.pop(request, None)
        if pending is None:
            return
        done, fail, path, seq, version = pending
        if status == 200 and path == "state":
            token = result.get("token") if isinstance(result, dict) else None
            if not isinstance(token, str) or not _TOKEN.fullmatch(token):
                if self.token and version == self._credential_version:
                    self.invalidate_credentials()
                status, result = 0, tr("服务器没有返回有效的连接凭据")
            elif seq > self._credential_version:
                self.token = token
                self._credential_version = seq
        if status == 200:
            if done is not None:
                done(result)
            return
        # Older servers may require a revision that this client no longer sends.
        if status == 409 and path in ("send", "fork", "queue") and result in (
                tr("记忆已更新，请查看最新记忆后再发送"), tr("记忆已变更，请核对后再发送此消息"),
                tr("记忆已变更，请先核对这条待发消息")):
            result = tr("请先升级 Jarvis 服务器后重试。")
        # A delayed rejection must not disconnect an already refreshed session.
        if status == 403 and version == self._credential_version:
            self.invalidate_credentials()
        if not self._closed:
            (fail or self.error.emit)(RequestError(result, status, request.sent, transient=request.transient))
