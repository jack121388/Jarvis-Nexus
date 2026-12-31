"""Bounded private HTTPS transport shared by the two official media APIs."""

from http.client import HTTPException, HTTPSConnection, IncompleteRead
import json
import re
import socket
import time
from urllib.parse import urlsplit

from . import ReplyRejected, ReplySender
from ...resources.protocol import ResourceError
from ..projects import workspace
from ..values import filename


MAX_MEDIA = 20 * 1024 * 1024
MAX_AI = 16 * 1024 * 1024


class _DownloadInterrupted(ReplyRejected):
    """No data was published. Only a read-only download may restart."""


def require(value, code="invalid"):
    if not value:
        raise ResourceError(code)


def field(value, maximum=8192):
    require(isinstance(value, str) and len(value) <= maximum and re.fullmatch(r"[!-~]+", value), "provider")
    return value


def size(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}", value):
        value = int(value)
    require(type(value) is int and value >= 0)
    require(value <= MAX_MEDIA, "too_large")
    return value


def safe_name(value):
    try:
        name = filename(value)
    except ValueError:
        raise ResourceError("invalid_name") from None
    require(name == value and name.isprintable() and not name.endswith(".")
            and workspace._allowed(name, mention=True)
            and not re.fullmatch(r"CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]",
                                 name.split(".", 1)[0].rstrip(" "), flags=re.I), "invalid_name")
    return name


def image_extension(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1"):
        return "heic"
    return ""


def cdn_address(url, allowed):
    """Do not follow redirects or forward any API credentials to the CDN."""
    try:
        parsed = urlsplit(field(url, 16384))
        host = parsed.hostname
        require(parsed.scheme == "https" and host and parsed.netloc in (host, host + ":443")
                and re.fullmatch(r"[a-z0-9.-]+", host) and not parsed.fragment
                and parsed.path.startswith("/") and not parsed.path.startswith("//")
                and "\\" not in url and allowed(host, parsed.path), "provider")
        return host, parsed.path + ("?" + parsed.query if parsed.query else "")
    except ValueError:
        raise ResourceError("provider") from None


def request(host, path, check, *, body=None, headers=None, limit=65536, delivery=False):
    """HTTPS to a fixed API or an allowlisted CDN. A final send is claimed once."""
    require(check(), "cancelled")
    download = body is None and not delivery
    conn = HTTPSConnection(host, timeout=15)
    try:
        try:
            conn.request("GET" if body is None else "POST", path, body=body, headers=headers or {})
        except (ConnectionRefusedError, socket.gaierror):
            raise ReplyRejected from None
        response = conn.getresponse()
        if response.status == 429:
            raise ReplyRejected(response.getheader("Retry-After"))
        if response.status in (401, 403):
            raise ResourceError("provider_denied")
        if response.status == 413:
            raise ResourceError("too_large")
        if download and response.status in (408, 500, 502, 503, 504):
            raise _DownloadInterrupted(response.getheader("Retry-After"))
        if response.status != 200:
            ambiguous = response.status >= 500 or response.status == 408 or 200 <= response.status < 300
            raise ResourceError("uncertain" if delivery and ambiguous else "provider")
        # The platform may already have accepted the final user-visible send.
        # Malformed or oversized acknowledgements cannot prove a rejection.
        invalid = "uncertain" if delivery else "provider"
        overflow = "too_large" if not delivery and limit > 65536 else invalid
        length = response.getheader("Content-Length")
        if length is not None:
            require(re.fullmatch("[0-9]{1,18}", length), invalid)
            require(int(length) <= limit, overflow)
        output = bytearray()
        deadline = time.monotonic() + 90
        while True:
            if not delivery:
                require(check(), "cancelled")
            if time.monotonic() > deadline:
                raise TimeoutError
            chunk = response.read1(min(128 * 1024, limit + 1 - len(output)))
            if not chunk:
                break
            output.extend(chunk)
            require(len(output) <= limit, overflow)
        if length is not None and int(length) != len(output):
            raise ConnectionError
        if not delivery:
            require(check(), "cancelled")
        return bytes(output), response.getheader("x-encrypted-param")
    except (ConnectionError, TimeoutError, socket.timeout, IncompleteRead):
        if download:
            raise _DownloadInterrupted from None
        raise ResourceError("uncertain" if delivery else "provider") from None
    except (OSError, HTTPException, ValueError):
        raise ResourceError("uncertain" if delivery else "provider") from None
    finally:
        conn.close()


def exchange(stop, check, host, path, **kwargs):
    """At most one retry, never after an ambiguous user-visible delivery."""
    code = "provider"

    def attempt():
        nonlocal code
        try:
            return request(host, path, check, **kwargs)
        except ReplyRejected as exc:
            code = "provider_timeout" if isinstance(exc, _DownloadInterrupted) else "provider"
            raise

    result = ReplySender(stop, check).post(attempt)
    if result is None:
        require((stop is None or not stop.is_set()) and check(), "cancelled")
        raise ResourceError(code)
    return result


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def decode(data, *, delivery=False):
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
        require(isinstance(value, dict), "uncertain" if delivery else "provider")
        return value
    except (ValueError, RecursionError):
        raise ResourceError("uncertain" if delivery else "provider") from None
