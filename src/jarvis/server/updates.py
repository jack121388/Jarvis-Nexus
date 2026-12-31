"""Authenticated desktop updates from one fixed release feed.

The server supplies connectivity and bounds downloads. The desktop verifies the
publisher signature over the original manifest before trusting an installer.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import re
import socket
import ssl
import tempfile
import threading
import time
from urllib.request import getproxies_environment, proxy_bypass_environment

from .. import __version__ as VERSION


MIN_DESKTOP = "1.1.0"
_HOST = "raw.githubusercontent.com"
_ROOT = "/jack121388/Jarvis-Nexus/"
_FILES = {"windows": "Jarvis-Setup-Windows-x64.exe", "macos": "Jarvis-macOS-arm64.dmg"}
_REVISION = re.compile("[0-9a-f]{40}")
_PART = r"(?:0|[1-9][0-9]{0,4})"
_VERSION = re.compile(rf"{_PART}\.{_PART}\.{_PART}")
_MAX_SIZE = 160 << 20
_NOTES_LIMIT = 128 << 10
_CHUNK = 64 << 10
_INSTALLER_TTL = 600
_SLOTS = threading.BoundedSemaphore(4)


def _connection():
    # Do not forward incoming headers or use a user-supplied URL. An existing
    # loopback proxy may carry CONNECT, but TLS always terminates at GitHub.
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    proxies = getproxies_environment()
    proxy = proxies.get("https")
    if not proxy or proxy_bypass_environment(_HOST, proxies):
        return http.client.HTTPSConnection(_HOST, timeout=10, context=context)
    match = re.fullmatch(r"http://(127\.0\.0\.1|localhost|\[::1\]):([1-9][0-9]{0,4})/?", proxy, re.I)
    if not match or int(match[2]) > 65535:
        raise ValueError
    local = "::1" if match[1] == "[::1]" else "127.0.0.1"
    conn = http.client.HTTPSConnection(local, int(match[2]), timeout=10, context=context)
    conn.set_tunnel(_HOST, 443)
    return conn


def _fetch(path, limit, seconds, write):
    deadline = time.monotonic() + seconds
    conn = _connection()
    transport = None

    def interrupt():
        # An inactivity timeout alone cannot stop a slow stream of header
        # bytes. HTTPConnection may detach the socket on "Connection: close".
        sock = transport or conn.sock
        if sock is not None:
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass

    watchdog = threading.Timer(seconds, interrupt)
    watchdog.daemon = True
    watchdog.start()
    try:
        conn.request("GET", _ROOT + path, headers={"User-Agent": "Jarvis", "Accept-Encoding": "identity"})
        transport = conn.sock
        with conn.getresponse() as response:
            # HTTPConnection never follows redirects. Accept only a complete,
            # unencoded response, framed by a length, chunks or connection EOF.
            headers = response.headers
            length = response.getheader("Content-Length")
            transfer = response.getheader("Transfer-Encoding")
            if (response.status != 200 or headers.defects or "Content-Range" in headers
                    or response.getheader("Content-Encoding", "identity").lower() != "identity"
                    or transfer is not None and (transfer.lower() != "chunked" or length is not None)
                    or length is not None and (not re.fullmatch("[0-9]{1,9}", length) or int(length) > limit)):
                raise ValueError
            size = 0
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                chunk = response.read1(min(_CHUNK, limit - size + 1))
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise ValueError
                write(chunk)
            if not size or length is not None and int(length) != size or time.monotonic() >= deadline:
                raise ValueError
            return size
    finally:
        watchdog.cancel()
        watchdog.join()
        conn.close()


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _decode(data):
    if not isinstance(data, str):
        raise ValueError
    value = base64.b64decode(data, validate=True)
    if base64.b64encode(value).decode("ascii") != data:
        raise ValueError
    return value


def _parse(raw):
    envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if (not isinstance(envelope, dict) or envelope.keys() != {"payload", "signature"}
            or len(_decode(envelope["signature"])) != 64):
        raise ValueError
    data = json.loads(_decode(envelope["payload"]).decode("utf-8"), object_pairs_hook=_unique)
    if (not isinstance(data, dict) or data.keys() != {"schema", "version", "revision", *_FILES}
            or type(data["schema"]) is not int or data["schema"] != 1
            or not isinstance(data["version"], str) or not _VERSION.fullmatch(data["version"])
            or any(int(part) > 65535 for part in data["version"].split("."))
            or not isinstance(data["revision"], str) or not _REVISION.fullmatch(data["revision"])):
        raise ValueError
    for name in _FILES:
        item = data[name]
        if (not isinstance(item, dict) or item.keys() != {"size", "sha256"}
                or type(item["size"]) is not int or not 0 < item["size"] <= _MAX_SIZE
                or not isinstance(item["sha256"], str) or not re.fullmatch("[0-9a-f]{64}", item["sha256"])):
            raise ValueError
    return data


class _Feed:
    """Keep the two most recent published revisions for checks followed by a later click."""

    def __init__(self):
        self.lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self.known = {}
        self.current = b""
        self.refresh = self.retry = 0

    def _lookup(self, revision):
        with self.lock:
            cached = self.known.get(revision)
            if cached and cached[0] > time.monotonic():
                return cached[1]
            return None

    def read(self, revision=None):
        # A slow feed refresh must not stall notes or downloads for a revision
        # we already know. Only refreshes and cache misses wait for the origin.
        if revision is not None:
            cached = self._lookup(revision)
            if cached is not None:
                return cached
        with self._refresh_lock:
            now = time.monotonic()
            if now >= self.refresh:
                if now < self.retry:
                    raise ConnectionError
                body = bytearray()
                try:
                    _fetch("main/packaging/update.json", 16384, 18, body.extend)
                    entry = _parse(body)
                except Exception:
                    self.retry = time.monotonic() + 15
                    raise
                now = time.monotonic()
                key = entry["revision"]
                with self.lock:
                    self.known = {k: v for k, v in self.known.items() if v[0] > now and k != key}
                    self.known[key] = (now + 86400, entry)
                    if len(self.known) > 2:
                        del self.known[next(iter(self.known))]
                self.current = bytes(body)
                self.refresh = now + 120
            return self.current if revision is None else self._lookup(revision)


class _Installer:
    """One verified temporary file per platform, including in-flight downloads."""

    def __init__(self):
        self.lock = threading.Lock()
        self.file = None
        self.key = None
        self.timer = None
        self.expires = 0

    def _expire(self, handle):
        with self.lock:
            if self.file is handle:
                self.file = self.key = self.timer = None
                self.expires = 0
                handle.close()

    def stage(self, name, entry):
        item = entry[name]
        key = (entry["revision"], item["sha256"], item["size"])
        if self.file is not None:
            # A long response can hold the lock past the timer's deadline.
            if self.key == key and time.monotonic() < self.expires:
                self.file.seek(0)
                return self.file
            self.timer.cancel()
            self.file.close()
            self.file = self.key = self.timer = None
            self.expires = 0
        handle = tempfile.TemporaryFile()
        digest = hashlib.sha256()

        def write(chunk):
            handle.write(chunk)
            digest.update(chunk)

        try:
            count = _fetch(entry["revision"] + "/" + _FILES[name], item["size"], 150, write)
            if count != item["size"] or digest.hexdigest() != item["sha256"]:
                raise ValueError
            handle.seek(0)
            expires = time.monotonic() + _INSTALLER_TTL
            timer = threading.Timer(_INSTALLER_TTL, self._expire, args=(handle,))
            timer.daemon = True
            timer.start()
        except BaseException:
            handle.close()
            raise
        self.file, self.key, self.timer, self.expires = handle, key, timer, expires
        return handle


_FEED = _Feed()
_INSTALLERS = {name: _Installer() for name in _FILES}


def _send(handler, handle, size):
    handler._responding = True
    handler.send_response(200)
    handler.send_header("Content-Type", "application/octet-stream")
    handler.send_header("Content-Length", str(size))
    handler.send_header("Connection", "close")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    # Leave room for staging inside the desktop's 15-minute overall budget.
    deadline = time.monotonic() + 720
    while time.monotonic() < deadline:
        chunk = handle.read(_CHUNK)
        if not chunk:
            return
        handler.wfile.write(chunk)


def serve(handler, path, query):
    """Called only after normal device authentication and GET validation."""
    handler.close_connection = True
    revision = None
    if path == "/api/update/manifest":
        valid = not query and handler.path == path
    else:
        name = path.rsplit("/", 1)[-1]
        if (name != "notes" and name not in _FILES) or path != "/api/update/" + name:
            return handler.respond({"error": "找不到内容"}, code=404)
        values = query.get("revision", [])
        revision = values[0] if len(values) == 1 else ""
        valid = (len(query) == 1 and _REVISION.fullmatch(revision)
                 and handler.path == path + "?revision=" + revision)
    if not valid:
        return handler.respond({"error": "请求内容有误"}, code=400)
    if not _SLOTS.acquire(blocking=False):
        return handler.respond({"error": "服务暂不可用，请稍后重试"}, code=429)
    try:
        result = _FEED.read(revision)
        if revision is None:
            return handler.respond(result)
        if result is None:
            return handler.respond({"error": "找不到内容"}, code=404)
        if name == "notes":
            # Only allow revisions from the feed, never caller-selected paths.
            # Keep optional text separate from the signed schema-1 manifest.
            body = bytearray()
            _fetch(result["revision"] + "/packaging/release-notes.json", _NOTES_LIMIT, 8, body.extend)
            notes = json.loads(body.decode("utf-8"), object_pairs_hook=_unique)
            if (not isinstance(notes, dict) or notes.keys() != {"schema", "version", "notes"}
                    or type(notes["schema"]) is not int or notes["schema"] != 1
                    or notes["version"] != result["version"] or not isinstance(notes["notes"], dict)):
                raise ValueError
            return handler.respond(bytes(body))
        cache = _INSTALLERS[name]
        if not cache.lock.acquire(blocking=False):
            return handler.respond({"error": "服务暂不可用，请稍后重试"}, code=429)
        try:
            handle = cache.stage(name, result)
            _send(handler, handle, result[name]["size"])
        finally:
            cache.lock.release()
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        # A failed or truncated response must not be followed by a second status line.
        if not handler._responding:
            handler.respond({"error": "服务暂不可用，请稍后重试"}, code=502)
    finally:
        _SLOTS.release()
