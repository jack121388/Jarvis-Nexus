"""Dedicated loopback adapter for an operator-managed HTTPS download origin."""

import base64
import hashlib
import hmac
from http.client import HTTPException, HTTPResponse
import ipaddress
import re
import secrets
import socket
import socketserver
import ssl
import threading
import time
from urllib.parse import quote

from .downloads import CHUNK, Registry
from .media import require
from ...resources.protocol import ResourceError


CONFIG = "mobile-downloads.json"
_ROUTE = "/jarvis-download/"
_STYLE = """
:root {color-scheme: light dark; --bg:#f2f5f8; --panel:white; --fg:#142132; --muted:#526371; --line:#ccd4db}
@media(prefers-color-scheme:dark) {
:root {--bg:#10161c; --panel:#1a222a; --fg:#f7fafc; --muted:#bcc8d2; --line:#415162}}
* {box-sizing:border-box}
body {margin:0; padding:1.25rem; min-height:100vh; min-height:100dvh; display:grid;
      place-items:center; background:var(--bg); color:var(--fg); font:1rem/1.6 system-ui,sans-serif}
main {background:var(--panel); border:1px solid var(--line); border-radius:20px;
      padding:clamp(1.3rem,5vw,2rem); width:min(100%,25rem)}
strong {font:700 1rem system-ui; letter-spacing:.08em}
h1 {margin:.7rem 0; font-size:1.6rem}
p {color:var(--muted); margin:.5rem 0 1.5rem}
input,button {width:100%; padding:.8rem; font:inherit; border-radius:12px}
input {background:var(--bg); color:inherit; border:1px solid var(--line); text-align:center;
       letter-spacing:.3em; margin:.35rem 0 1rem; font-size:1.3rem}
button {color:white; font-weight:600; cursor:pointer; background:#185dca; border:0}
button:disabled {opacity:.5; cursor:default}
:focus-visible {outline:3px solid #568ef1; outline-offset:3px}
"""
_SCRIPT = """
(() => {
  const value = location.hash.slice(1);
  history.replaceState(null, "", location.pathname);
  if (/^[A-Za-z0-9_-]{43}$/.test(value)) {
    document.getElementById("token").value = value;
    document.getElementById("submit").disabled = false;
  } else {
    document.querySelector("form").hidden = true;
    document.getElementById("invalid").hidden = false;
  }
})();
"""
_PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Jarvis · {title}</title><style>{style}</style><main><strong>Jarvis</strong>
<h1>{title}</h1><p>{intro}</p><p id="invalid" hidden>{invalid}</p>
<form action="/jarvis-download/file" method="post" autocomplete="off">
<input id="token" type="hidden" name="token"><label for="code">{label}</label>
<input id="code" name="code" inputmode="numeric" type="text" pattern="[0-9]{{6}}"
  minlength="6" maxlength="6" required autocomplete="off">
<button type="submit" id="submit" disabled>{submit}</button></form>
<noscript>{noscript}</noscript></main><script>{script}</script></html>""".format(
    style=_STYLE, script=_SCRIPT, title="一次性文件下载",
    intro="请输入 Jarvis 私聊中的 6 位取件码。下载仅限一次，请确认网络稳定后再继续。",
    invalid="链接不完整。请从原私聊重新打开完整链接。",
    label="取件码", submit="下载文件", noscript="请用支持 JavaScript 的浏览器打开链接。",
).encode("utf-8")
_DENIED = "下载不可用。请核对私聊中的取件码，或返回私聊重新申请。".encode("utf-8")


def _digest(value):
    return base64.b64encode(hashlib.sha256(value.encode("utf-8")).digest()).decode("ascii")


def _headers(status, content, length, extra="", *, landing=False):
    policy = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
    policy += (f"form-action 'self'; script-src 'sha256-{_digest(_SCRIPT)}'; "
               f"style-src 'sha256-{_digest(_STYLE)}'") if landing else "form-action 'none'"
    referrer = "same-origin" if landing else "no-referrer"
    return (f"HTTP/1.1 {status}\r\nContent-Type: {content}\r\nContent-Length: {length}\r\n"
            "Connection: close\r\nCache-Control: private, no-store\r\nPragma: no-cache\r\n"
            "X-Content-Type-Options: nosniff\r\nX-Frame-Options: DENY\r\nX-Accel-Buffering: no\r\n"
            "Cross-Origin-Resource-Policy: same-origin\r\nCross-Origin-Opener-Policy: same-origin\r\n"
            "Strict-Transport-Security: max-age=31536000\r\n"
            f"Referrer-Policy: {referrer}\r\nContent-Security-Policy: {policy}\r\n{extra}\r\n").encode("ascii")


class Front:
    """No bearer, file path, auth header or PIN is sent in the origin probe."""

    def __init__(self, config):
        require(set(config) == {"enabled", "origin", "port", "proxySecret"} and config["enabled"] is True)
        self.origin, self.port = config["origin"], config["port"]
        require(isinstance(self.origin, str) and len(self.origin) <= 253 and re.fullmatch(
            r"https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", self.origin))
        self.host = self.origin[8:]
        require(not self.host.endswith((".local", ".localhost", ".lan", ".home", ".internal", ".arpa")))
        require(type(self.port) is int and 1024 <= self.port <= 65535)
        secret = config["proxySecret"]
        require(isinstance(secret, str) and re.fullmatch("[0-9a-f]{64}", secret))
        self._proxy = hashlib.sha256(secret.encode("ascii")).digest()
        self._proof = secrets.token_bytes(32)

    def allow(self, headers):
        key = hashlib.sha256(headers.get("x-jarvis-proxy-key", "").encode("ascii")).digest()
        return (headers.get("host") == self.host and headers.get("x-forwarded-proto") == "https"
                and hmac.compare_digest(key, self._proxy))

    def proof(self, challenge):
        return hmac.digest(self._proof, challenge.encode("ascii"), "sha256").hex()

    def verify(self):
        try:
            addresses = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
            for _, _, _, _, remote in addresses:
                ip = ipaddress.ip_address(remote[0])
                if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_link_local
                        or getattr(ip, "ipv4_mapped", None) or getattr(ip, "sixtofour", None)
                        or getattr(ip, "teredo", None)):
                    return False
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_default_certs()
            challenge = secrets.token_hex(16)
            request = (f"GET {_ROUTE}check HTTP/1.1\r\nHost: {self.host}\r\n"
                       f"X-Jarvis-Challenge: {challenge}\r\nConnection: close\r\n\r\n").encode("ascii")
            # Dial only a previously checked numeric address. No environment
            # proxy, second DNS lookup or redirect can change the destination.
            for family, kind, proto, _, remote in addresses[:2]:
                with socket.socket(family, kind, proto) as raw:
                    raw.settimeout(4)
                    try:
                        raw.connect(remote)
                    except OSError:
                        continue
                    with context.wrap_socket(raw, server_hostname=self.host) as conn:
                        conn.sendall(request)
                        with HTTPResponse(conn) as response:
                            response.begin()
                            return response.status == 200 and hmac.compare_digest(
                                response.getheader("X-Jarvis-Proof", ""), self.proof(challenge))
        except (OSError, HTTPException, TypeError, ValueError):
            pass
        return False


def _read(stream, front):
    """One tiny HTTP/1.1 request from the local proxy. Never reflect a request."""
    line = stream.readline(128)
    routes = {f"GET {_ROUTE} HTTP/1.1\r\n": "landing",
              f"GET {_ROUTE}check HTTP/1.1\r\n": "check",
              f"POST {_ROUTE}file HTTP/1.1\r\n": "file"}
    route = routes.get(line.decode("ascii"))
    require(route)
    headers, budget = {}, 8192
    while True:
        line = stream.readline(min(2048, budget + 1))
        budget -= len(line)
        require(budget >= 0 and line.endswith(b"\r\n"))
        if line == b"\r\n":
            break
        key, separator, value = line[:-2].decode("ascii").partition(":")
        key = key.lower()
        require(separator and re.fullmatch("[a-z0-9-]+", key) and key not in headers
                and value.isprintable() and len(headers) < 32)
        headers[key] = value.strip()
    require(front.allow(headers) and not headers.keys() & {
        "transfer-encoding", "expect", "range", "content-encoding", "upgrade"})
    if route != "file":
        require(headers.get("content-length", "0") == "0")
        return route, headers
    require(headers.get("origin") == front.origin and headers.get("content-length") == "61"
            and headers.get("content-type") == "application/x-www-form-urlencoded")
    body = stream.read(61).decode("ascii")
    fields = re.fullmatch(r"token=([A-Za-z0-9_-]{43})&code=([0-9]{6})", body)
    require(fields)
    return route, fields.groups()


def handle(stream, write, front, registry):
    """One connection, one action. Neither access nor exception logs contain URLs."""
    started = False
    try:
        route, args = _read(stream, front)
        registry._enabled()
        if route == "landing":
            started = True
            write(_headers("200 OK", "text/html; charset=utf-8", len(_PAGE), landing=True) + _PAGE)
        elif route == "check":
            challenge = args.get("x-jarvis-challenge", "")
            require(re.fullmatch("[a-f0-9]{32}", challenge))
            extra = "X-Jarvis-Proof: " + front.proof(challenge) + "\r\n"
            started = True
            write(_headers("200 OK", "text/plain", 0, extra))
        else:
            with registry.redeem(*args) as grant:
                title = quote(grant.source.name, safe="")
                extra = f"Content-Disposition: attachment; filename=\"download.bin\"; filename*=UTF-8''{title}\r\n"
                grant.check()
                started = True
                write(_headers("200 OK", "application/octet-stream", grant.source.length, extra))
                remaining = grant.source.length
                while remaining:
                    grant.check()
                    part = grant.stream.read(min(CHUNK, remaining))
                    require(part, "io")
                    # Revocation or a config change during a blocking read
                    # must take effect before the next bytes leave the host.
                    registry._enabled()
                    grant.check()
                    write(part)
                    remaining -= len(part)
    except Exception:
        if not started:
            write(_headers("404 Not Found", "text/plain; charset=utf-8", len(_DENIED)) + _DENIED)


class _Handler(socketserver.StreamRequestHandler):
    timeout = 10

    def handle(self):
        handle(self.rfile, self.wfile.write, self.server.front, self.server.registry)


class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    timeout = .5

    def __init__(self, front, registry):
        self.front, self.registry = front, registry
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(("127.0.0.1", front.port), _Handler)

    def process_request(self, request, client_address):
        if client_address[0] != "127.0.0.1" or not self.slots.acquire(False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        pass  # Includes socket timeouts. No HTTP request or credential logging.


def start(store, directory):
    """Opt in via a private file. A config change immediately retires this listener."""
    from .service import _decode, _read as read_config

    path = directory / CONFIG
    store.mobile_downloads = None
    try:
        raw = read_config(path)
        front = Front(_decode(raw))
        fingerprint = hashlib.sha256(raw).digest()
    except (OSError, ValueError, TypeError, RuntimeError, ResourceError):
        return lambda: None

    def configured():
        try:
            return hmac.compare_digest(fingerprint, hashlib.sha256(read_config(path)).digest())
        except (OSError, RuntimeError):
            return False

    registry = Registry(front.origin, front.verify, configured)
    try:
        listener = _Server(front, registry)
    except OSError:
        return lambda: None

    def serve():
        try:
            next_purge = 0
            while not registry.closed.is_set():
                listener.handle_request()
                if time.monotonic() >= next_purge:
                    registry.sweep()
                    next_purge = time.monotonic() + 1
        except Exception:
            # Retire on listener failure without printing a request or a grant.
            pass
        finally:
            registry.close()
            listener.server_close()
            if store.mobile_downloads is registry:
                store.mobile_downloads = None

    store.mobile_downloads = registry
    thread = threading.Thread(target=serve, name="Jarvis private downloads", daemon=True)
    try:
        thread.start()
    except RuntimeError:
        store.mobile_downloads = None
        registry.close()
        listener.server_close()
        return lambda: None

    def close():
        registry.close()
        thread.join(timeout=2)

    return close
