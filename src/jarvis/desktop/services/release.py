"""Fetch and verify stable desktop releases without trusting the download host."""
from __future__ import annotations

import base64
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, field
from email.utils import format_datetime, parsedate_to_datetime
import errno
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import tempfile
import threading
import time
from time import monotonic
from urllib.parse import urlsplit

from .. import VERSION
from . import credentials, release_signature


_ORIGIN = "raw.githubusercontent.com"
_PROJECT = "/jack121388/Jarvis-Nexus/"
_FILES = {"windows": "Jarvis-Setup-Windows-x64.exe", "macos": "Jarvis-macOS-arm64.dmg"}
_MANIFEST_LIMIT = 16 << 10
_NOTES_LIMIT = 128 << 10
_PACKAGE_LIMIT = 160 << 20
_DOWNLOAD_SECONDS = 900
# The relay can spend five minutes staging and verifying a cold package.
# Keep a separate budget for switching to the direct origin.
_RELAY_WAIT = 330
_CHECK_TTL = 24 * 60 * 60
# A half-open relay write can hold its installer lock for 30 seconds. Give
# an existing prefix time to recover, without delaying initial source fallback.
_RETRY_DELAYS = (0.5, 2.0, 8.0, 20.0)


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


@dataclass(frozen=True)
class Release:
    version: str
    revision: str
    platform: str
    size: int
    sha256: str
    _proof: bytes = field(default=b"", repr=False, compare=False)
    _checked: float = field(default_factory=lambda: monotonic(), repr=False, compare=False)


class ReleaseError(OSError):
    """Only the fixed reason may be shown to the user, never an exception string."""

    def __init__(self, message, reason="source"):
        super().__init__(message)
        self.reason = reason


def _failure(reasons):
    # A failed fallback must not obscure a rejected manifest or installer.
    reason = next((x for x in ("verification", "timeout") if x in reasons), "source")
    return ReleaseError("Release unavailable", reason)


class _Unavailable(ReleaseError):
    """This source failed. Local disk errors and cancellation must never retry."""


class _Interrupted(_Unavailable):
    """A transient failure, as distinct from invalid headers, credentials or proof."""

    def __init__(self, retry_after=0, *, timeout=False, busy=False):
        super().__init__("Release transfer interrupted", "timeout" if timeout else "source")
        self.retry_after = retry_after
        self.busy = busy


def _require(ok, reason="source"):
    if not ok:
        raise _Unavailable("Invalid Jarvis release", reason)


def _version(value):
    parts = value.split(".") if isinstance(value, str) else []
    # Both installers must be able to represent every published version.
    _require(len(parts) == 3 and all(re.fullmatch(r"0|[1-9][0-9]{0,4}", p) and int(p) <= 65535
                                     for p in parts))
    return tuple(map(int, parts))


def _unique(items):
    result = dict(items)
    _require(len(result) == len(items))
    return result


def _decode(value):
    _require(isinstance(value, str))
    data = base64.b64decode(value, validate=True)
    _require(base64.b64encode(data).decode("ascii") == value)
    return data


def _parse(raw):
    try:
        _require(isinstance(raw, bytes) and 0 < len(raw) <= _MANIFEST_LIMIT)
        envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        _require(isinstance(envelope, dict) and set(envelope) == {"payload", "signature"})
        payload, signature = _decode(envelope["payload"]), _decode(envelope["signature"])
        _require(len(signature) == 64 and release_signature.verify(payload, signature))
        doc = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique)
        _require(isinstance(doc, dict) and set(doc) == {"schema", "version", "revision", *_FILES})
        _require(type(doc["schema"]) is int and doc["schema"] == 1)
        _require(isinstance(doc["revision"], str) and re.fullmatch(r"[0-9a-f]{40}", doc["revision"]))
        for key in _FILES:
            item = doc[key]
            _require(isinstance(item, dict) and set(item) == {"size", "sha256"})
            _require(type(item["size"]) is int and 0 < item["size"] <= _PACKAGE_LIMIT)
            _require(isinstance(item["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", item["sha256"]))
        platform = {"win32": "windows", "darwin": "macos"}.get(sys.platform)
        _require(platform in _FILES)
        if _version(doc["version"]) <= _version(VERSION):
            return None
        return Release(doc["version"], doc["revision"], platform, **doc[platform], _proof=raw)
    except (_Unavailable, ValueError, RecursionError):
        raise _Unavailable("Invalid Jarvis release", "verification") from None


def _active(cancel):
    if cancel.is_set():
        raise InterruptedError("Update cancelled")


class _Reader(io.RawIOBase):
    """Keep http.client's parser, but make each TLS receive interruptible.

    On Windows shutdown() alone does not reliably wake a blocked TLS read.
    SocketIO won't resume after a timeout. Poll the socket on its owning
    thread and expose only a final timeout to the buffered HTTP reader.
    """

    def __init__(self, sock, cancel, deadline, idle):
        self.sock, self.cancel, self.deadline, self.idle = sock, cancel, deadline, idle
        self.owner = None

    def response(self, sock, *args, **kwargs):
        _require(sock is self.sock)
        return http.client.HTTPResponse(self, *args, **kwargs)

    def makefile(self, mode):
        # Hold the usual file reference through HTTPConnection.close() when
        # the response announces Connection: close before we read its body.
        self.owner = self.sock.makefile(mode, buffering=0)
        return io.BufferedReader(self)

    def readable(self):
        return True

    def readinto(self, buffer):
        until = min(self.deadline, monotonic() + self.idle)
        while True:
            _active(self.cancel)
            left = until - monotonic()
            if left <= 0:
                raise TimeoutError
            self.sock.settimeout(min(0.25, left))
            try:
                return self.sock.recv_into(buffer)
            except (TimeoutError, socket.timeout):
                # Python 3.9 raises a separate socket.timeout for each poll.
                continue

    def close(self):
        if self.owner is not None:
            self.owner.close()
        super().close()


@contextmanager
def _watch(sock, cancel, deadline):
    # The server may be fetching the package before it can send headers.
    # Interrupt a blocked read at the OS level, keeping TLS on its owner thread.
    done = threading.Event()

    def monitor():
        while not done.wait(0.15):
            if cancel.is_set() or monotonic() >= deadline:
                with suppress(OSError):
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)
                return

    worker = threading.Thread(target=monitor, daemon=True)
    worker.start()
    try:
        yield
    finally:
        done.set()
        worker.join()


def _framing(response, limit, exact, offset=0):
    headers = response.headers
    _require(not headers.defects)
    _require(response.getheader("Content-Encoding", "identity").lower() == "identity")
    _require(not any(value.lower().startswith("multipart/") for value in headers.get_all("Content-Type", [])))
    transfer = headers.get_all("Transfer-Encoding", [])
    lengths = headers.get_all("Content-Length", [])
    if transfer:
        _require(len(transfer) == 1 and transfer[0].lower() == "chunked" and not lengths)
    if lengths:
        _require(len(lengths) == 1 and re.fullmatch(r"[0-9]{1,9}", lengths[0]))
    if exact and response.status in _RETRY_STATUS:
        # The authenticated relay marks terminal verification, protocol and
        # staging errors so a generic 502 cannot trigger another origin fetch.
        _require("Content-Range" not in headers)
        if "X-Jarvis-Update-Failed" in headers:
            # This marker only prevents more attempts against the same source.
            reason = ("verification" if headers.get_all("X-Jarvis-Update-Failed") == ["verification"]
                      else "source")
            raise _Unavailable("Release source unavailable", reason)
        raise _Interrupted(_retry_after(headers), timeout=response.status in (408, 504),
                           busy=response.status == 429)
    if response.status == 206:
        _require(exact and 0 < offset < limit)
        _require(headers.get_all("Content-Range") == [f"bytes {offset}-{limit-1}/{limit}"])
        _require(not transfer and lengths == [str(limit - offset)])
        return limit - offset
    # An older relay may ignore Range. Only accept a complete 200 from byte zero.
    _require(response.status == 200 and "Content-Range" not in headers)
    if lengths:
        size = int(lengths[0])
        _require(0 < size <= limit and (not exact or size == limit))
        return size
    return None


def _chunks(base, package, cancel, *, notes=False, offset=0, deadline=None):
    """Yield bytes, or one None before a validated full response to a range request."""
    _active(cancel)
    installer = package is not None and not notes
    if notes:
        relay = f"notes?revision={package.revision}"
        origin = f"{package.revision}/packaging/release-notes.json"
        limit, seconds = _NOTES_LIMIT, 12
    elif installer:
        relay = f"{package.platform}?revision={package.revision}"
        origin = f"{package.revision}/{_FILES[package.platform]}"
        limit, seconds = package.size, _DOWNLOAD_SECONDS
    else:
        relay, origin = "manifest", "main/packaging/update.json"
        limit, seconds = _MANIFEST_LIMIT, 35
    _require(not offset or installer and 0 < offset < limit)
    local_deadline = monotonic() + seconds
    deadline = local_deadline if deadline is None else min(deadline, local_deadline)
    timeout = min(8, deadline - monotonic())
    _require(timeout > 0)
    try:
        if base:
            base = credentials.normalize_base(base)
            _require(base.startswith("https://"))
            host = urlsplit(base).netloc
            target = "/api/update/" + relay
            connection = http.client.HTTPConnection(host, timeout=timeout)
        else:
            target = _PROJECT + origin
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_default_certs()
            connection = http.client.HTTPSConnection(_ORIGIN, timeout=timeout, context=context)
        with closing(connection):
            if base:
                try:
                    connection.sock = credentials.connect(base, timeout=timeout)
                except OSError as error:
                    # credentials._open collapses failed TCP addresses to one
                    # error without errno. Never include credential/TLS errors.
                    if type(error) is OSError and error.args == ("Server unavailable",):
                        raise _Interrupted from None
                    raise
            else:
                connection.connect()
            # No implicit reconnect, redirect, auth forwarding or protocol downgrade.
            connection.auto_open = False
            sock = connection.sock
            # Slow header bytes must not refresh the preparation allowance.
            # After a valid response the body can use the full transfer budget.
            preparing = installer and bool(base)
            headers_until = min(deadline, monotonic() + _RELAY_WAIT) if preparing else deadline
            reader = _Reader(sock, cancel, headers_until, _RELAY_WAIT if preparing else 25)
            connection.response_class = reader.response
            with _watch(sock, cancel, deadline):
                _running(cancel, deadline)
                headers = {"Connection": "close", "Accept-Encoding": "identity", "User-Agent": "Jarvis"}
                if offset:
                    headers["Range"] = f"bytes={offset}-"
                    if base:
                        headers["If-Match"] = f'"{package.sha256}"'
                connection.request("GET", target, headers=headers)
                with connection.getresponse() as response:
                    _running(cancel, headers_until)
                    length = _framing(response, limit, installer, offset)
                    if installer and base and "ETag" in response.headers:
                        _require(response.headers.get_all("ETag") == [f'"{package.sha256}"'], "verification")
                    if offset and response.status == 200:
                        offset = 0
                        yield None
                    reader.deadline, reader.idle = deadline, 25
                    total = offset
                    while True:
                        _running(cancel, deadline)
                        data = response.read1(min(128 << 10, limit - total + 1))
                        # A blocked read can return buffered data or an apparent
                        # EOF after the watchdog shuts down the transport.
                        _running(cancel, deadline)
                        if not data:
                            break
                        total += len(data)
                        _require(total <= limit)
                        yield data
                    if installer and total < limit:
                        raise _Interrupted
                    _require(length is None or total - offset == length)
    except _Unavailable:
        _active(cancel)
        raise
    except (OSError, http.client.HTTPException, ValueError, OverflowError) as error:
        _active(cancel)
        if _transient(error):
            raise _Interrupted(timeout=isinstance(error, (socket.timeout, TimeoutError))) from None
        raise _Unavailable("Release source unavailable") from None


def check(base: str, cancel: threading.Event, *, deadline=None) -> Release | None:
    """Return only a verified, strictly newer stable version for this system."""
    reasons = set()
    for source in ((base, None) if base else (None,)):
        _active(cancel)
        try:
            release = _parse(b"".join(_chunks(source, None, cancel, deadline=deadline)))
            _active(cancel)
            return release
        except _Unavailable as error:
            reasons.add(error.reason)
    _active(cancel)
    if deadline is not None:
        _running(cancel, deadline)
    raise _failure(reasons)


def _verified(release):
    _require(type(release) is Release, "verification")
    verified = _parse(release._proof)
    _require(verified is not None and verified == release, "verification")
    return verified


def _parse_notes(raw, version):
    """Display-only text. It cannot change the install target or compatibility policy."""
    _require(0 < len(raw) <= _NOTES_LIMIT)
    doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    _require(isinstance(doc, dict) and doc.keys() == {"schema", "version", "notes"})
    _require(type(doc["schema"]) is int and doc["schema"] == 1 and doc["version"] == version)
    notes = doc["notes"]
    _require(isinstance(notes, dict) and 1 <= len(notes) <= 80)
    for tag, lines in notes.items():
        _require(re.fullmatch(r"[a-z]{2,3}(?:-(?:[A-Z]{2}|[A-Z][a-z]{3}|[0-9]{3}))?", tag))
        _require(isinstance(lines, list) and 1 <= len(lines) <= 16)
        for line in lines:
            _require(isinstance(line, str) and 1 <= len(line) <= 320 and line.strip())
            _require(not re.search(r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069\ud800-\udfff]", line))
    return notes


def notes(base: str, release: Release, cancel: threading.Event) -> dict:
    """Fetch optional notes from the exact commit named in the verified manifest."""
    _active(cancel)
    release = _verified(release)
    for source in ((base, None) if base else (None,)):
        _active(cancel)
        try:
            raw = b"".join(_chunks(source, release, cancel, notes=True))
            result = _parse_notes(raw, release.version)
            _active(cancel)
            return result
        except (_Unavailable, ValueError, RecursionError):
            pass
    _active(cancel)
    return {}


def _running(cancel, deadline):
    _active(cancel)
    if monotonic() >= deadline:
        raise TimeoutError("Update timed out")


def _transfer(source, release, output, cancel, progress, deadline):
    """Only this source may extend its own prefix, and only during this call."""
    output.seek(0)
    output.truncate()
    progress(0, release.size)
    digest = hashlib.sha256()
    received = reported = 0
    last = started = monotonic()
    checkpoint = stalls = consecutive = busy = 0
    while True:
        _running(cancel, deadline)
        overlap, replay = 0, None
        try:
            with closing(_chunks(source, release, cancel, offset=received, deadline=deadline)) as stream:
                for block in stream:
                    _running(cancel, deadline)
                    if block is None:
                        # A full 200 can itself be interrupted before it catches
                        # up. Never throw away a longer prefix or report a source
                        # switch. Compare every replayed byte before appending.
                        overlap = received
                        replay = hashlib.sha256()
                        continue
                    if overlap:
                        count = min(overlap, len(block))
                        replay.update(block[:count])
                        overlap -= count
                        if overlap:
                            continue
                        _require(replay.digest() == digest.digest(), "verification")
                        block = block[count:]
                        if not block:
                            continue
                    if output.write(block) != len(block):
                        raise OSError("Incomplete update write")
                    digest.update(block)
                    received += len(block)
                    now = monotonic()
                    if (not reported or now - last >= 0.1) and received < release.size:
                        progress(received, release.size)
                        last, reported = now, received
            _require(received == release.size and digest.hexdigest() == release.sha256, "verification")
            return
        except _Interrupted as error:
            _running(cancel, deadline)
            if received >= release.size:
                raise
            if received > reported:
                progress(received, release.size)
                last, reported = monotonic(), received
            if source and error.busy and error.retry_after:
                # The authenticated relay is still preparing a verified copy.
                # 3 + 6 + 12 + twenty 15s pauses cover a five-minute stage.
                if busy >= 23:
                    raise
                delay = min(15, 3 * 2**busy)
                busy += 1
            else:
                # Repeated breaks several MiB apart can still make useful
                # progress. Never renew the budget for a replayed 200 prefix.
                if received - checkpoint >= (1 << 20):
                    checkpoint, consecutive = received, 0
                else:
                    stalls += 1
                if stalls > 12 or consecutive >= len(_RETRY_DELAYS) or (not received and consecutive >= 2):
                    raise
                delay = _RETRY_DELAYS[consecutive]
                consecutive += 1
            until = min(deadline, started + _RELAY_WAIT) if source and not received else deadline
            left = until - monotonic()
            if max(delay, error.retry_after) >= left:
                raise  # Do not shorten a server-imposed minimum to fit the budget.
            cancel.wait(max(delay, error.retry_after))


def download(base: str, release: Release, directory: Path, cancel: threading.Event, progress) -> Path:
    """Stage in a private directory. Only verified bytes get an installer filename."""
    _active(cancel)
    deadline = monotonic() + _DOWNLOAD_SECONDS
    package = _verified(release)
    # Schema 1 has no signed timestamp. Match the relay's 24h revision window.
    # Refresh a long-idle offer without silently switching the clicked target.
    if not 0 <= monotonic() - release._checked < _CHECK_TTL - _DOWNLOAD_SECONDS:
        _require(check(base, cancel, deadline=deadline) == package, "verification")
    _running(cancel, deadline)
    target = directory / _FILES[package.platform]
    with ExitStack() as stack:
        # POSIX unlinks immediately. Windows deletes the staging name on last
        # handle close, including process termination. Never search for old parts.
        output = stack.enter_context(tempfile.TemporaryFile(dir=directory, suffix=".part"))
        reasons = set()
        for source in ((base, None) if base else (None,)):
            _running(cancel, deadline)
            try:
                _transfer(source, package, output, cancel, progress, deadline)
                break
            except _Unavailable as error:
                reasons.add(error.reason)
        else:
            _running(cancel, deadline)
            raise _failure(reasons)

        _running(cancel, deadline)
        if os.name != "nt":
            # An unnamed POSIX file cannot be hard-linked portably. Only copy
            # after verifying the complete package, retaining no failed prefix.
            output.seek(0)
            copy = stack.enter_context(tempfile.NamedTemporaryFile(dir=directory, suffix=".part"))
            digest = hashlib.sha256()
            while block := output.read(128 << 10):
                _running(cancel, deadline)
                if copy.write(block) != len(block):
                    raise OSError("Incomplete update write")
                digest.update(block)
            _require(digest.hexdigest() == package.sha256, "verification")
            output = copy
        output.flush()
        os.fsync(output.fileno())
        _require(os.fstat(output.fileno()).st_size == package.size)
        _verified(package)
        _running(cancel, deadline)
        progress(package.size, package.size)
        _running(cancel, deadline)
        os.link(output.name, target)  # Atomic publication, never replace a prior file.
    return target
