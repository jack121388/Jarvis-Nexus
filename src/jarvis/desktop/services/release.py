"""Fetch and verify stable desktop releases without trusting the download host."""
from __future__ import annotations

import base64
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import tempfile
import threading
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


@dataclass(frozen=True)
class Release:
    version: str
    revision: str
    platform: str
    size: int
    sha256: str
    _proof: bytes = field(default=b"", repr=False, compare=False)


class _Unavailable(OSError):
    """This source failed. Local disk errors and cancellation must never retry."""


def _require(ok):
    if not ok:
        raise _Unavailable("Invalid Jarvis release")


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
    except (ValueError, RecursionError):
        raise _Unavailable("Invalid Jarvis release") from None


def _active(cancel):
    if cancel.is_set():
        raise InterruptedError("Update cancelled")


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


def _framing(response, limit, exact):
    headers = response.headers
    _require(response.status == 200 and not headers.defects and "Content-Range" not in headers)
    _require(response.getheader("Content-Encoding", "identity").lower() == "identity")
    transfer = headers.get_all("Transfer-Encoding", [])
    lengths = headers.get_all("Content-Length", [])
    if transfer:
        _require(len(transfer) == 1 and transfer[0].lower() == "chunked" and not lengths)
    if lengths:
        _require(len(lengths) == 1 and re.fullmatch(r"[0-9]{1,9}", lengths[0]))
        size = int(lengths[0])
        _require(0 < size <= limit and (not exact or size == limit))
        return size
    return None


def _chunks(base, package, cancel, *, notes=False):
    """An authenticated relay or a fresh, cookie-free connection to the fixed origin."""
    _active(cancel)
    installer = package is not None and not notes
    if notes:
        relay = f"notes?revision={package.revision}"
        origin = f"{package.revision}/packaging/release-notes.json"
        limit, seconds = _NOTES_LIMIT, 12
    elif installer:
        relay = f"{package.platform}?revision={package.revision}"
        origin = f"{package.revision}/{_FILES[package.platform]}"
        limit, seconds = package.size, 900
    else:
        relay, origin = "manifest", "main/packaging/update.json"
        limit, seconds = _MANIFEST_LIMIT, 35
    deadline = monotonic() + seconds
    try:
        if base:
            base = credentials.normalize_base(base)
            _require(base.startswith("https://"))
            host = urlsplit(base).netloc
            target = "/api/update/" + relay
            connection = http.client.HTTPConnection(host, timeout=8)
        else:
            target = _PROJECT + origin
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_default_certs()
            connection = http.client.HTTPSConnection(_ORIGIN, timeout=8, context=context)
        with closing(connection):
            if base:
                connection.sock = credentials.connect(base, timeout=8)
            else:
                connection.connect()
            # No implicit reconnect, redirect, auth forwarding or protocol downgrade.
            connection.auto_open = False
            sock = connection.sock
            sock.settimeout(180 if installer and base else 25)
            with _watch(sock, cancel, deadline):
                _active(cancel)
                headers = {"Connection": "close", "Accept-Encoding": "identity", "User-Agent": "Jarvis"}
                connection.request("GET", target, headers=headers)
                with connection.getresponse() as response:
                    length = _framing(response, limit, installer)
                    sock.settimeout(25)
                    total = 0
                    while True:
                        _active(cancel)
                        _require(monotonic() < deadline)
                        data = response.read1(min(128 << 10, limit - total + 1))
                        # A blocked read can return buffered data or an apparent
                        # EOF after the watchdog shuts down the transport.
                        _active(cancel)
                        _require(monotonic() < deadline)
                        if not data:
                            break
                        total += len(data)
                        _require(total <= limit)
                        yield data
                    _require(length is None or total == length)
                    _require(not installer or total == limit)
    except (OSError, http.client.HTTPException, ValueError, OverflowError):
        _active(cancel)
        raise _Unavailable("Release source unavailable") from None


def check(base: str, cancel: threading.Event) -> Release | None:
    """Return only a verified, strictly newer stable version for this system."""
    for source in ((base, None) if base else (None,)):
        _active(cancel)
        try:
            release = _parse(b"".join(_chunks(source, None, cancel)))
            _active(cancel)
            return release
        except _Unavailable:
            pass
    _active(cancel)
    raise OSError("Unable to check for updates")


def _verified(release):
    _require(type(release) is Release)
    verified = _parse(release._proof)
    _require(verified is not None and verified == release)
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


def download(base: str, release: Release, directory: Path, cancel: threading.Event, progress) -> Path:
    """Stage in a private directory. Only verified bytes get an installer filename."""
    _active(cancel)
    release = _verified(release)
    target = directory / _FILES[release.platform]
    temporary = tempfile.NamedTemporaryFile(dir=directory, suffix=".part", delete=False)
    try:
        with temporary as output:
            for source in ((base, None) if base else (None,)):
                _active(cancel)
                output.seek(0)
                output.truncate()
                digest = hashlib.sha256()
                received = 0
                last = 0.0
                progress(0, release.size)
                try:
                    with closing(_chunks(source, release, cancel)) as stream:
                        for block in stream:
                            output.write(block)
                            digest.update(block)
                            received += len(block)
                            now = monotonic()
                            if now - last >= 0.1 and received < release.size:
                                progress(received, release.size)
                                last = now
                    _require(received == release.size and digest.hexdigest() == release.sha256)
                    break
                except _Unavailable:
                    continue
            else:
                _active(cancel)
                raise OSError("Unable to verify update package")
            output.flush()
            os.fsync(output.fileno())
        _active(cancel)
        progress(release.size, release.size)
        _active(cancel)
        os.link(temporary.name, target)  # Publish atomically without replacing an existing file.
        return target
    finally:
        Path(temporary.name).unlink(missing_ok=True)
