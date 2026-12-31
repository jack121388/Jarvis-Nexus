"""Linux viewer with single-file consent. No general session, command API or resource link."""
from __future__ import annotations

from contextlib import contextmanager, suppress
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import threading
from urllib.parse import urlsplit
import weakref

from . import credentials
from ...link.file_offer import LinuxFileRef


class ViewerError(Exception):
    """Only fixed error categories may leave this service."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def invitation_base(text: str) -> str:
    """Local preview. Never resolve an address before the user confirms."""
    try:
        return credentials.parse_linux_invite(text)[0]
    except ValueError:
        raise ViewerError("invalid") from None


def _check_cancelled(cancel):
    if cancel.is_set():
        raise ViewerError("cancelled")


def _read_status(response):
    if response.status in (401, 403):
        raise ViewerError("denied")
    if response.status in (408, 429) or 500 <= response.status <= 599:
        raise ViewerError("network")
    size = response.getheader("Content-Length", "")
    if (response.status != 200 or response.version != 11 or not re.fullmatch(r"[1-9][0-9]{0,3}", size)
            or int(size) > 4096 or response.getheader("Transfer-Encoding") is not None
            or response.getheader("Content-Encoding", "identity") != "identity"
            or len(response.headers.get_all("Content-Type", [])) != 1
            or response.headers.get_content_type() != "application/json"):
        raise ViewerError("protocol")
    raw = response.read()
    if len(raw) != int(size):
        raise ViewerError("network")
    data = credentials._decode(raw)
    required = {"device", "sponsor", "online", "token"}
    if (type(data) is not dict or set(data) not in (required, required | {"viewerFile"})
            or data["device"] != "linux" or data["sponsor"] not in ("mac", "windows")
            or type(data["online"]) is not dict or set(data["online"]) != {"server", data["sponsor"]}
            or not all(type(value) is bool for value in data["online"].values())
            or type(data["token"]) is not str or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", data["token"])):
        raise ViewerError("protocol")
    return data


def _status(base, pin, context, cancel):
    # Do not expose a path, request body, redirect or cleartext fallback.
    host = urlsplit(base).netloc
    conn = http.client.HTTPConnection(host, timeout=8)
    conn.auto_open = False
    try:
        conn.sock = credentials._connect_pinned(base, pin, context, conn.timeout)
        _check_cancelled(cancel)
        conn.request("GET", "/api/linux-viewer", headers={"Host": host, "Connection": "close",
                                                         "X-Jarvis-Viewer-File": "1"})
        with conn.getresponse() as response:
            return _read_status(response)
    except ssl.SSLCertVerificationError:
        raise ViewerError("identity") from None
    except credentials.ProtocolError:
        raise ViewerError("protocol") from None
    except ssl.SSLError as exc:
        # TLS 1.3 can reject the client certificate on the first read.
        reason = getattr(exc, "reason", "") or ""
        if "_ALERT_" in reason and reason.endswith(("UNKNOWN_CA", "ACCESS_DENIED", "CERTIFICATE_REQUIRED",
                                                    "BAD_CERTIFICATE", "UNSUPPORTED_CERTIFICATE",
                                                    "CERTIFICATE_REVOKED", "CERTIFICATE_EXPIRED",
                                                    "CERTIFICATE_UNKNOWN")):
            raise ViewerError("denied") from None
        if "NO_APPLICATION_PROTOCOL" in reason:
            raise ViewerError("protocol") from None
        raise ViewerError("network") from None
    except (TimeoutError, socket.timeout):
        raise ViewerError("timeout") from None
    except (http.client.IncompleteRead, http.client.RemoteDisconnected, OSError):
        raise ViewerError("network") from None
    except (http.client.HTTPException, ValueError, OverflowError):
        raise ViewerError("protocol") from None
    finally:
        conn.close()


@contextmanager
def _storage():
    try:
        yield
    except (OSError, ValueError, RuntimeError):
        raise ViewerError("storage") from None


def _folder(directory):
    if sys.platform != "linux":
        raise ViewerError("storage")
    return credentials._directory(directory)


@contextmanager
def _pairing(directory):
    """Another instance must not consume a second invite for this slot."""
    folder = _folder(directory)
    import fcntl

    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ViewerError("busy") from None
        yield folder, os.fstat(fd)
    finally:
        os.close(fd)


def _record(directory, cached=None):
    """Recheck the local identity before every request, including a stream dial."""
    with _storage():
        folder = _folder(directory)
        try:
            raw = credentials._read(folder / "viewer.json", credentials._LIMIT)
        except FileNotFoundError:
            raise ViewerError("missing") from None
        local = credentials._read(folder / "installation", 32).decode("ascii")
        credentials._check(credentials._ID.fullmatch(local))
        key = (local, hashlib.sha256(raw).digest())
        if cached is not None and cached[0] == key:
            return cached
        doc = credentials._decode(raw)
        credentials._check(type(doc) is dict and set(doc) == {"base", "credentials"})
        base = credentials._secure(doc["base"])
        credentials._check(base == doc["base"])
        bundle = credentials._validate(doc["credentials"], local, expected="linux")
        return key, base, bundle["server"], credentials._client(bundle, folder)


def _connector(directory, key):
    # A DNS worker may outlive the GUI. Never capture the service, its token
    # or a request it could submit independently after cancellation.
    def connect(base, timeout):
        try:
            actual, origin, pin, context = _record(directory)
        except ViewerError:
            raise PermissionError from None
        if actual != key or origin != base:
            raise PermissionError
        return credentials._connect_pinned(base, pin, context, timeout)
    return connect


class LinuxService:
    """The GUI owns one instance and runs pair/status in a worker thread."""

    def __init__(self, directory=None):
        if directory is None:
            from .connection import settings_directory
            directory = settings_directory() / "linux-viewer"
        self._directory = Path(directory)
        self._lock = threading.RLock()
        self._pending = self._grant = self._stream = self._cached = None
        self._file_ref = self._file_epoch = None
        self._base = ""

    @property
    def base(self):
        with self._lock:
            return self._base

    @contextmanager
    def _request(self, cancel):
        with self._lock:
            if self._pending is not None:
                raise ViewerError("busy")
            self._pending = cancel = cancel or threading.Event()
        try:
            _check_cancelled(cancel)
            yield cancel
        finally:
            with self._lock:
                self._pending = None

    def _record(self):
        record = _record(self._directory, self._cached)
        if self._grant and self._grant[0][0] != record[0]:
            self._invalidate()
        self._cached = record
        self._base = record[1]
        return record

    def has_credentials(self) -> bool:
        if sys.platform != "linux":
            return False
        with self._lock:
            try:
                self._record()
            except ViewerError as exc:
                self._base = ""
                self._invalidate()
                if exc.code == "missing":
                    return False
                # Keep an unreadable record visible so the user can forget it.
                return True
            return True

    def _invalidate(self):
        self.stop_file()
        self._grant = self._cached = None
        stream = self._stream() if self._stream else None
        self._stream = None
        if stream is not None:
            with suppress(RuntimeError):
                stream.close("denied")

    def forget(self):
        """Forget only this viewer. Server-side revocation stays with W/M."""
        with self._lock, _storage():
            if self._pending is not None:
                self._pending.set()
            self._invalidate()
            self._base = ""
            folder = _folder(self._directory)
            for name in ("viewer.json", "installation"):
                (folder / name).unlink(missing_ok=True)
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def pair(self, invite: str, cancel=None) -> str:
        try:
            base, pin, secret = credentials.parse_linux_invite(invite)
        except ValueError:
            raise ViewerError("invalid") from None
        with self._request(cancel) as cancel, _storage(), _pairing(self._directory) as slot:
            folder, identity = slot
            with self._lock:
                _check_cancelled(cancel)
                path = folder / "viewer.json"
                if path.exists() or path.is_symlink():
                    raise ViewerError("busy")
                local = credentials._installation(folder)
            try:
                bundle = credentials._redeem(base, pin, secret, local, "linux", cancel)
            except credentials.PairError as exc:
                raise ViewerError(exc.code) from None
            with self._lock:
                _check_cancelled(cancel)
                credentials._check(os.path.samestat(_folder(self._directory).lstat(), identity))
                credentials._check(credentials._read(folder / "installation", 32).decode("ascii") == local)
                data = json.dumps({"base": base, "credentials": bundle}, separators=(",", ":")).encode()
                credentials._check(len(data) <= credentials._LIMIT)
                context = credentials._client(bundle, folder)
                _check_cancelled(cancel)
                credentials._save(path, data, create=True)
                self._invalidate()
                self._cached = (local, hashlib.sha256(data).digest()), base, pin, context
                self._base = base
                return base

    def status(self, cancel=None) -> dict:
        with self._request(cancel) as cancel:
            try:
                with self._lock:
                    self.stop_file()
                    key, base, pin, context = self._record()
                data = _status(base, pin, context, cancel)
                with self._lock:
                    _check_cancelled(cancel)
                    if self._record()[0] != key:
                        raise ViewerError("denied")
                    binding = key, data.pop("token"), data["sponsor"]
                    if self._grant and self._grant[0] != binding:
                        self._invalidate()
                    self._grant = binding, data["online"].copy()
                    self._file_ref = LinuxFileRef.from_status(data)
                    data.pop("viewerFile", None)
                    return data
            except ViewerError as exc:
                with self._lock:
                    if exc.code not in ("network", "timeout", "cancelled"):
                        self._invalidate()
                    else:
                        self._grant = None
                raise

    @property
    def file_ref(self):
        """A snapshot for this status only. Never expose a token to the window."""
        with self._lock:
            return self._file_ref

    def stop_file(self):
        with self._lock:
            if self._file_epoch is not None:
                self._file_epoch.set()
            self._file_epoch = self._file_ref = None

    def file_peer(self, expected_ref):
        """One explicit action with this viewer's connector and this sponsor only."""
        from .host_peer import FilePeer
        with self._lock:
            if not self._grant or self._file_ref is None or self._file_ref is not expected_ref:
                raise ViewerError("denied")
            previous = self._stream() if self._stream else None
            if (self._pending or self._file_epoch is not None
                    or previous is not None and previous.active):
                raise ViewerError("busy")
            grant = self._grant
            key, token, _ = grant[0]
            base = self._base
            dial = _connector(self._directory, key)
            self._file_epoch = revoked = threading.Event()

        def current():
            with self._lock:
                if revoked.is_set() or self._file_epoch is not revoked or self._grant is not grant:
                    return False
                try:
                    if self._record()[0] == key and self._base == base:
                        return True
                except ViewerError:
                    pass
                self._invalidate()
                return False

        def connect(address, timeout=10):
            # A DNS worker may outlive cancellation. Capture no service or token here.
            if revoked.is_set() or address != base:
                raise PermissionError
            return dial(address, timeout)

        return FilePeer(base, token, expected_ref, connect, current)

    def stream(self, target: str, parent=None, *, control=True):
        """Only a viewer upgrade is available, using this status and certificate."""
        with self._lock:
            if not self._grant:
                raise ViewerError("denied")
            binding, online = self._grant
            key, token, sponsor = binding
            if type(target) is not str or target not in ("server", sponsor) or type(control) is not bool:
                raise ViewerError("denied")
            if not online[target]:
                raise ViewerError("offline")
            previous = self._stream() if self._stream else None
            if self._file_epoch is not None or previous is not None and previous.active:
                raise ViewerError("busy")

            from ..remote.stream import Stream
            self.stop_file()
            request = {"role": "viewer", "target": target, "control": control}
            stream = Stream(self._base, token, request, parent, connector=_connector(self._directory, key))
            self._stream = weakref.ref(stream)
            return stream
