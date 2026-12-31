"""Authenticated desktop updates from one fixed release feed.

The relay verifies the feed before staging. The desktop independently verifies
the publisher signature over the original manifest and the complete installer.
"""
from __future__ import annotations

import base64
from email.utils import format_datetime, parsedate_to_datetime
import errno
import hashlib
import http.client
import json
import math
import re
import socket
import ssl
import tempfile
import threading
import time
from urllib.request import getproxies_environment, proxy_bypass_environment

from .. import __version__ as VERSION
from . import _update_signature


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
# A slow response can outlive the cache timer. Keep its verified installer
# available for one reconnect window after the last reader has let go.
_RESUME_GRACE = 90
_STAGE_SECONDS = 300
_RETRY_DELAYS = (0.5, 2.0, 8.0, 20.0)
_RANGE = re.compile(r"bytes=(0|[1-9][0-9]{0,8})-(0|[1-9][0-9]{0,8})?")
_SLOTS = threading.BoundedSemaphore(4)


# The desktop and relay are installed independently. Restrict retries to
# actual transport failures, including Winsock and temporary resolver errors.
_NETWORK_ERRORS = {
    errno.ENETDOWN, errno.ENETUNREACH, errno.ENETRESET, errno.EHOSTUNREACH,
    errno.EHOSTDOWN, errno.EADDRNOTAVAIL, errno.ETIMEDOUT, errno.ECONNRESET,
    errno.ECONNABORTED, errno.ECONNREFUSED, errno.EPIPE,
    10049, 10050, 10051, 10052, 10053, 10054, 10060, 10061, 10064, 10065, 11002,
}
_RETRY_STATUS = (408, 429, 500, 502, 503, 504)


def _transient(error):
    if isinstance(error, ssl.SSLError):
        return isinstance(error, ssl.SSLEOFError)
    if isinstance(error, socket.gaierror):
        return error.errno in (socket.EAI_AGAIN, 11002) or getattr(error, "winerror", None) == 11002
    return (isinstance(error, (ConnectionError, TimeoutError, socket.timeout, http.client.IncompleteRead))
            or isinstance(error, OSError) and (error.errno in _NETWORK_ERRORS
                                               or getattr(error, "winerror", None) in _NETWORK_ERRORS))


def _retry_after(headers):
    values = headers.get_all("Retry-After", [])
    if not values:
        return 0
    if len(values) != 1:
        raise ValueError
    value = values[0]
    if re.fullmatch("[0-9]{1,10}", value):
        return int(value)
    # Accept one canonical HTTP date. Convert to an interval just once so
    # retries and the overall budget still use the monotonic clock.
    if len(value) != 29:
        raise ValueError
    try:
        when = parsedate_to_datetime(value)
        if format_datetime(when, usegmt=True) != value:
            raise ValueError
        return max(0, when.timestamp() - time.time())
    except (OSError, OverflowError, TypeError, ValueError):
        raise ValueError from None


class _InvalidPackage(ValueError):
    """An origin returned bytes that disagree with the authenticated feed."""


class _Interrupted(ConnectionError):
    """Only a transport interruption can extend a partially staged installer."""

    def __init__(self, retry_after=0):
        super().__init__("Release transfer interrupted")
        self.retry_after = retry_after


class _Preparing(_Interrupted):
    """A verified copy may soon become available. Retain the client's prefix."""

    def __init__(self):
        super().__init__(retry_after=3)


def _network(call, *args, **kwargs):
    # Keep local file operations and protocol validation outside this scope.
    try:
        return call(*args, **kwargs)
    except (OSError, http.client.IncompleteRead) as error:
        if _transient(error):
            raise _Interrupted from None
        raise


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


def _fetch(path, limit, seconds, write, *, offset=0, restart=None):
    deadline = time.monotonic() + seconds
    if seconds <= 0 or offset and (restart is None or not 0 < offset < limit):
        raise ValueError
    conn = _network(_connection)
    conn.timeout = min(10, seconds)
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
        request = {"User-Agent": "Jarvis", "Accept-Encoding": "identity"}
        if offset:
            request["Range"] = f"bytes={offset}-"
        _network(conn.request, "GET", _ROOT + path, headers=request)
        transport = conn.sock
        response = _network(conn.getresponse)
        with response:
            headers = response.headers
            length = response.getheader("Content-Length")
            transfer = response.getheader("Transfer-Encoding")
            if (headers.defects
                    or response.getheader("Content-Encoding", "identity").lower() != "identity"
                    or any(value.lower().startswith("multipart/") for value in headers.get_all("Content-Type", []))
                    or transfer is not None and (transfer.lower() != "chunked" or length is not None)
                    or length is not None and (not re.fullmatch("[0-9]{1,9}", length) or int(length) > limit)):
                raise ValueError
            if restart is not None and response.status in _RETRY_STATUS:
                if "Content-Range" in headers:
                    raise ValueError
                raise _Interrupted(_retry_after(headers))
            if response.status == 206:
                if (not offset or length != str(limit - offset)
                        or headers.get_all("Content-Range") != [f"bytes {offset}-{limit-1}/{limit}"]):
                    raise ValueError
            elif response.status == 200 and "Content-Range" not in headers:
                if restart is not None and length is not None and int(length) != limit:
                    raise ValueError
                if offset:
                    restart()
                    offset = 0
            else:
                raise ValueError
            size = offset
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                chunk = _network(response.read1, min(_CHUNK, limit - size + 1))
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise ValueError
                write(chunk)
            if restart is not None and size < limit:
                raise _Interrupted
            if not size or length is not None and int(length) != size - offset or time.monotonic() >= deadline:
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
    if not 0 < len(raw) <= 16384:
        raise ValueError
    envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(envelope, dict) or envelope.keys() != {"payload", "signature"}:
        raise ValueError
    payload = _decode(envelope["payload"])
    if not _update_signature.verify(payload, _decode(envelope["signature"])):
        raise ValueError
    data = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique)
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

    def expires(self, entry):
        with self.lock:
            cached = self.known.get(entry["revision"])
            return cached[0] if cached and cached[1] == entry else 0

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
                    key = entry["revision"]
                    previous = self._lookup(key)
                    if previous is not None and previous != entry:
                        raise ValueError
                except Exception:
                    self.retry = time.monotonic() + 15
                    raise
                now = time.monotonic()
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
        self.throttled = None
        self.readers = 0

    def _close(self):
        timer, handle = self.timer, self.file
        self.file = self.key = self.timer = None
        self.expires = 0
        timer.cancel()
        handle.close()

    def _timer(self, handle, delay):
        timer = threading.Timer(delay, self._expire, args=(handle,))
        timer.daemon = True
        timer.start()
        return timer

    def _expire(self, handle):
        with self.lock:
            if handle is not None and self.file is handle:
                remaining = self.expires - time.monotonic()
                if self.readers or remaining > 0:
                    self.timer = self._timer(handle, _RESUME_GRACE if self.readers else remaining)
                else:
                    self._close()

    def acquire(self, name, entry):
        # The stage lock must not span network writes. A cancelled request can
        # still be flushing TLS when the same device immediately reconnects.
        if not self.lock.acquire(timeout=0.05):
            raise _Preparing
        try:
            self.stage(name, entry)
            self.readers += 1
        finally:
            self.lock.release()

    def read_at(self, offset, count):
        # Each response owns its offset, including overlapping range requests.
        with self.lock:
            self.file.seek(offset)
            return self.file.read(count)

    def release(self):
        with self.lock:
            self.readers -= 1
            if not self.readers:
                self.expires = max(self.expires, time.monotonic() + _RESUME_GRACE)

    def stage(self, name, entry):
        item = entry[name]
        key = (entry["revision"], item["sha256"], item["size"])
        if self.file is not None:
            if self.key == key and (self.readers or time.monotonic() < self.expires):
                self.file.seek(0)
                return self.file
            if self.readers:
                raise _Preparing
            self._close()
        if self.throttled is not None:
            blocked_key, until = self.throttled
            left = until - time.monotonic()
            if blocked_key == key and left > 0:
                raise _Interrupted(left)
            self.throttled = None
        handle = tempfile.TemporaryFile()
        digest = hashlib.sha256()

        def write(chunk):
            nonlocal overlap
            if overlap:
                count = min(overlap, len(chunk))
                replay.update(chunk[:count])
                overlap -= count
                if overlap:
                    return
                if replay.digest() != digest.digest():
                    raise _InvalidPackage
                chunk = chunk[count:]
                if not chunk:
                    return
            if handle.write(chunk) != len(chunk):
                raise OSError("Incomplete update write")
            digest.update(chunk)

        def restart():
            # An origin ignoring Range may drop a second time before catching
            # up. Keep the longest prefix, accepting only identical replays.
            nonlocal overlap, replay
            overlap = handle.tell()
            replay = hashlib.sha256()

        try:
            path = entry["revision"] + "/" + _FILES[name]
            deadline = time.monotonic() + _STAGE_SECONDS
            checkpoint = attempt = stalls = 0
            while True:
                overlap, replay = 0, None
                try:
                    count = _fetch(path, item["size"], deadline - time.monotonic(), write,
                                   offset=handle.tell(), restart=restart)
                    break
                except _Interrupted as error:
                    if error.retry_after:
                        # Preserve the origin's minimum across concurrent or
                        # repeated clicks. Never keep the unverified file.
                        self.throttled = key, time.monotonic() + error.retry_after
                    received = handle.tell()
                    if received - checkpoint >= (1 << 20):
                        checkpoint, attempt = received, 0
                    else:
                        stalls += 1
                    # Recover an existing prefix in this transaction. Once
                    # discarded, asking the desktop to retry the relay would
                    # start another cold fetch from byte zero.
                    if not received and attempt >= 2:
                        raise
                    if stalls > 12 or attempt >= len(_RETRY_DELAYS) or received >= item["size"]:
                        if error.retry_after:
                            raise
                        raise ConnectionError("Release staging interrupted") from None
                    delay = max(_RETRY_DELAYS[attempt], error.retry_after)
                    attempt += 1
                    if time.monotonic() + delay >= deadline:
                        if error.retry_after:
                            raise
                        raise TimeoutError from None
                    time.sleep(delay)
            if count != item["size"] or digest.hexdigest() != item["sha256"]:
                raise _InvalidPackage
            if time.monotonic() >= deadline:
                raise TimeoutError
            self.throttled = None
            handle.seek(0)
            expires = time.monotonic() + _INSTALLER_TTL
            timer = self._timer(handle, _INSTALLER_TTL)
        except BaseException:
            handle.close()
            raise
        self.file, self.key, self.timer, self.expires = handle, key, timer, expires
        return handle


_FEED = _Feed()
_INSTALLERS = {name: _Installer() for name in _FILES}


def _requested(handler, installer):
    """Only a single explicit start, optionally followed by an inclusive end."""
    headers = handler.headers
    if (headers.defects or "Transfer-Encoding" in headers or "Content-Range" in headers
            or "If-Range" in headers or headers.get_all("Content-Length", []) not in ([], ["0"])
            or handler.requestline.split() != ["GET", handler.path, handler.request_version]):
        raise ValueError
    ranges = headers.get_all("Range", [])
    validators = headers.get_all("If-Match", [])
    if not ranges and not validators:
        return None
    if (not installer or len(ranges) != 1 or len(validators) > 1
            or validators and not re.fullmatch(r'"[0-9a-f]{64}"', validators[0])):
        raise ValueError
    match = _RANGE.fullmatch(ranges[0])
    if not match:
        raise ValueError
    first = int(match[1])
    last = int(match[2]) if match[2] else None
    if last is not None and last < first:
        raise ValueError
    return first, last, validators[0] if validators else None


def _send(handler, read_at, item, interval, expires=0):
    size = item["size"]
    first, last = interval or (0, size - 1)
    remaining = last - first + 1 if read_at is not None else 0
    handler._responding = True
    handler.send_response(416 if read_at is None else 206 if interval else 200)
    handler.send_header("Content-Type", "application/octet-stream")
    handler.send_header("Content-Length", str(remaining))
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("ETag", f'"{item["sha256"]}"')
    if interval:
        span = f"{first}-{last}" if remaining else "*"
        handler.send_header("Content-Range", f"bytes {span}/{size}")
    handler.send_header("Connection", "close")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    # The desktop also enforces its own end-to-end deadline.
    deadline = min(time.monotonic() + 720, expires)
    while remaining and time.monotonic() < deadline:
        chunk = read_at(last + 1 - remaining, min(_CHUNK, remaining))
        if not chunk:
            return
        handler.wfile.write(chunk)
        remaining -= len(chunk)


def _package_error(handler, error):
    """Propagate backoff without exposing origin headers or diagnostics."""
    transient = isinstance(error, _Interrupted)
    if transient and not error.retry_after:
        return handler.respond({"error": "服务暂不可用，请稍后重试"}, code=502)
    body = json.dumps({"error": "服务暂不可用，请稍后重试"}, ensure_ascii=False).encode()
    handler._responding = True
    handler.send_response(429 if isinstance(error, _Preparing) else 503 if transient else 502)
    if transient:
        handler.send_header("Retry-After", str(math.ceil(error.retry_after)))
    else:
        handler.send_header("X-Jarvis-Update-Failed", "verification" if isinstance(error, _InvalidPackage) else "1")
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Connection", "close")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(body)


def serve(handler, path, query):
    """Called only after normal device authentication and GET validation."""
    handler.close_connection = True
    revision = None
    name = path.rsplit("/", 1)[-1]
    if path == "/api/update/manifest":
        valid = not query and handler.path == path
    else:
        if (name != "notes" and name not in _FILES) or path != "/api/update/" + name:
            return handler.respond({"error": "找不到内容"}, code=404)
        values = query.get("revision", [])
        revision = values[0] if len(values) == 1 else ""
        valid = (len(query) == 1 and _REVISION.fullmatch(revision)
                 and handler.path == path + "?revision=" + revision)
    if not valid:
        return handler.respond({"error": "请求内容有误"}, code=400)
    try:
        requested = _requested(handler, name in _FILES)
    except ValueError:
        return handler.respond({"error": "请求内容有误"}, code=400)
    if not _SLOTS.acquire(blocking=False):
        if name in _FILES:
            return _package_error(handler, _Preparing())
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
        item = result[name]
        interval = None
        if requested is not None:
            first, last, validator = requested
            if validator is not None and validator != f'"{item["sha256"]}"':
                return handler.respond({"error": "请求内容有误"}, code=412)
            interval = first, item["size"] - 1 if last is None else last
            if first >= item["size"] or interval[1] >= item["size"]:
                return _send(handler, None, item, interval)
        cache = _INSTALLERS[name]
        cache.acquire(name, result)
        try:
            # A cold fetch can outlive the revision window or a feed update.
            # Never expose even a prefix based only on the installer cache.
            expires = _FEED.expires(result)
            if expires <= time.monotonic():
                return handler.respond({"error": "找不到内容"}, code=404)
            _send(handler, cache.read_at, item, interval, expires)
        finally:
            cache.release()
    except (OSError, http.client.HTTPException, ValueError, RecursionError) as error:
        # A failed or truncated response must not be followed by a second status line.
        if not handler._responding:
            if name in _FILES:
                return _package_error(handler, error)
            handler.respond({"error": "服务暂不可用，请稍后重试"}, code=502)
    finally:
        _SLOTS.release()
