"""One direct, non-streaming chat completion. No proxy, redirect, retry or tool use."""
from contextlib import ExitStack, suppress
import http.client
import ipaddress
import json
import socket
import ssl
import threading
import time

from ._profile import contains_key, endpoint


_SLOTS = threading.BoundedSemaphore(4)
_TIMEOUT = 85
_RESPONSE_LIMIT = 1 << 20
_CANCELLED = "已停止等待模型回复，已发送的问题可能仍会计费"
_TIMEOUT_MESSAGE = "模型响应超时，请检查结果后再决定是否重新发送"
_FAILED = "无法连接模型服务或请求未完成，请核对接口和网络"
_INVALID = "模型没有返回有效的文本回答"
_BUSY = "模型请求较多，请稍后再试"
_DENIED = "模型接口没有解析到安全的公共地址"


class _Rejected(ValueError):
    """Only fixed, local error messages can cross the transport boundary."""


def _public(address):
    ip = ipaddress.ip_address(address)
    if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback
            or ip.is_link_local or ip.is_unspecified):
        return False
    if ip.version == 4:
        return ip not in ipaddress.ip_network("192.0.0.0/24")
    return (ip in ipaddress.ip_network("2000::/3") and not ip.ipv4_mapped
            and ip.sixtofour is None and ip.teredo is None and "%" not in address)


def _addresses(target):
    if not target.tls:
        # Never resolve "localhost" through DNS.
        if target.host == "::1":
            return [(socket.AF_INET6, "::1")]
        return [(socket.AF_INET, "127.0.0.1")]
    records = socket.getaddrinfo(target.host + ".", target.port,
                                 socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    addresses = []
    for family, _, _, _, peer in records:
        if family not in (socket.AF_INET, socket.AF_INET6) or not _public(peer[0]):
            raise _Rejected(_DENIED)
        if (family, peer[0]) not in addresses:
            addresses.append((family, peer[0]))
    if not addresses:
        raise _Rejected(_DENIED)
    # Connect only to the validated numeric addresses. TLS still verifies
    # the configured hostname. No library performs another name lookup.
    return addresses[:4]


def _answer(response, secret):
    if response.status in (401, 403):
        raise _Rejected("模型服务拒绝访问，请核对密钥和模型权限")
    if response.status == 429:
        raise _Rejected("模型服务已限流，请检查额度或稍后再试")
    if response.status != 200:
        raise _Rejected("模型服务未接受请求，请核对接口、模型编号和用途")
    if (response.headers.get_content_type() != "application/json"
            or response.getheader("Content-Encoding", "identity").lower() != "identity"
            or response.length is not None and response.length > _RESPONSE_LIMIT):
        raise _Rejected(_INVALID)
    payload = response.read(_RESPONSE_LIMIT + 1)
    if len(payload) > _RESPONSE_LIMIT or response.length:
        raise _Rejected(_INVALID)
    try:
        data = json.loads(payload.decode("utf-8"))
        message = data["choices"][0]["message"]
        text = message["content"]
        if isinstance(text, list):
            if not all(item.get("type") == "text" for item in text):
                raise _Rejected(_INVALID)
            text = "".join(item["text"] for item in text)
        if (message.get("role", "assistant") != "assistant"
                or any(message.get(k) for k in ("tool_calls", "function_call", "audio", "images"))
                or not isinstance(text, str) or not 0 < len(text) <= 65536
                or not text.strip() or "\0" in text or contains_key(secret, text)):
            raise _Rejected(_INVALID)
        text.encode("utf-8")
        return text
    except (AttributeError, ValueError, TypeError, KeyError, IndexError, RecursionError):
        raise _Rejected(_INVALID) from None


class Call:
    """Interrupt the socket on cancel, profile changes, revocation or a hard deadline."""

    def __init__(self, owner, request_id, model_id):
        self.owner, self.request_id, self.model_id = owner, request_id, model_id
        self.cancelled = threading.Event()
        self.deadline = time.monotonic() + _TIMEOUT
        self.sock = None

    def cancel(self):
        self.cancelled.set()
        sock = self.sock
        if sock is not None:
            # Preserve TLS ownership in the sender thread.
            with suppress(OSError):
                socket.socket.shutdown(sock, socket.SHUT_RDWR)

    def check(self):
        if time.monotonic() >= self.deadline:
            raise _Rejected(_TIMEOUT_MESSAGE)
        if self.cancelled.is_set():
            raise _Rejected(_CANCELLED)

    def _open(self, stack, target):
        # A second address is usable only before a connection is established.
        for family, address in _addresses(target):
            self.check()
            sock = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
            self.sock = sock
            sock.settimeout(7)
            self.check()
            try:
                sock.connect((address, target.port))
            except OSError:
                sock.close()
                continue
            if target.tls:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.minimum_version = ssl.TLSVersion.TLSv1_2
                context.load_default_certs()
                sock = stack.enter_context(context.wrap_socket(
                    sock, server_hostname=target.host, do_handshake_on_connect=False))
                self.sock = sock
                self.check()
                sock.do_handshake()
            self.check()
            sock.settimeout(max(.1, self.deadline - time.monotonic()))
            return sock
        raise _Rejected(_FAILED)

    def _exchange(self, profile, content, authorize):
        target = endpoint(profile["endpoint"])
        body = json.dumps({"model": profile["model"], "stream": False,
                           "messages": [{"role": "user", "content": content}]},
                          ensure_ascii=False, separators=(",", ":")).encode()
        headers = {"Accept": "application/json", "Content-Type": "application/json",
                   "Accept-Encoding": "identity", "Connection": "close"}
        if target.tls:
            headers["Host"] = target.host
        if profile["apiKey"]:
            headers["Authorization"] = "Bearer " + profile["apiKey"]
        with ExitStack() as stack:
            conn = http.client.HTTPConnection(target.host, target.port)
            conn.set_debuglevel(0)
            conn.auto_open = False
            self.check()
            authorize()
            self.check()
            conn.sock = self._open(stack, target)
            stack.callback(conn.close)
            self.check()
            authorize()
            self.check()
            conn.request("POST", target.path + "/chat/completions", body, headers)
            with conn.getresponse() as response:
                return _answer(response, profile["apiKey"])

    def run(self, profile, content, authorize):
        # Blocking platform DNS lookups cannot always be interrupted. Limit
        # outstanding workers, even if the original caller has already left.
        done, result = threading.Event(), []

        def exchange():
            try:
                result.append((True, self._exchange(profile, content, authorize)))
            except _Rejected as error:
                result.append((False, str(error)))
            except (TimeoutError, socket.timeout):
                result.append((False, _TIMEOUT_MESSAGE))
            except Exception:
                # Never forward HTTP errors, response bodies, headers or URLs.
                result.append((False, _FAILED))
            finally:
                self.sock = None
                _SLOTS.release()
                done.set()

        self.check()
        if not _SLOTS.acquire(False):
            raise _Rejected(_BUSY)
        try:
            threading.Thread(target=exchange, name="Jarvis model request", daemon=True).start()
        except RuntimeError:
            _SLOTS.release()
            raise _Rejected(_BUSY) from None
        try:
            while not done.wait(.5):
                self.check()
                authorize()
            self.check()
            authorize()
            ok, value = result[0]
            if not ok:
                raise _Rejected(value)
            return value
        finally:
            if not done.is_set():
                self.cancel()
