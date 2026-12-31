"""Device-local Jarvis credentials and authenticated connections to one server."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import stat
import struct
import sys
import tempfile
import threading
from time import monotonic
from urllib.parse import urlsplit


_ENDPOINT = re.compile(
    r"(?:(https?)://)?([a-z0-9.-]{1,253}|\[::1\])(?::([1-9][0-9]{0,4}))?/?", re.ASCII | re.I)
_INVITATION = r"jarvis://([a-zA-Z0-9.-]{1,253}:[1-9][0-9]{0,4})/%s#([0-9a-f]{64})\.([A-Za-z0-9_-]{43})"
_INVITE = re.compile(_INVITATION % "join")
_LINUX_INVITE = re.compile(_INVITATION % "linux")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_ID = re.compile(r"[0-9a-f]{32}")
_PIN = re.compile(r"[0-9a-f]{64}")
_SERVER_NAME = "link.jarvis.invalid"
_PAIR = "jarvis-pair/1"
_LIMIT = 16384
_LOCK = threading.RLock()
_cached = None


def _check(ok):
    if not ok:
        raise ValueError("Invalid Jarvis device credentials")


def normalize_base(value: str) -> str:
    """Canonical endpoint. The only cleartext addresses are local development servers."""
    if not isinstance(value, str) or len(value) > 300:
        raise ValueError("Invalid server address")
    match = _ENDPOINT.fullmatch(value.strip(" "))
    if not match:
        raise ValueError("Invalid server address")
    host, port = match[2].lower(), int(match[3] or 8787)
    if port > 65535:
        raise ValueError("Invalid port")
    if (match[1] or "").lower() == "http":
        if match[3] and host in ("127.0.0.1", "[::1]"):
            return f"http://{host}:{port}"
        raise ValueError("HTTPS required")
    # Do not let the OS resolve a shortened, hexadecimal or octal IPv4 address.
    if re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*", host):
        address = ipaddress.IPv4Address(host)
        if (str(address) != host or address.is_multicast or address.is_reserved
                or address.is_link_local or host.startswith("0.")):
            raise ValueError("Invalid IPv4 address")
    elif not all(_LABEL.fullmatch(label) for label in host.split(".")):
        raise ValueError("Invalid host")
    return f"https://{host}:{port}"


def _secure(base):
    base = normalize_base(base)
    if not base.startswith("https://"):
        raise ValueError("HTTPS required")
    return base


def parse_invite(code: str) -> tuple[str, str, str]:
    if not isinstance(code, str) or len(code) > 512:
        raise ValueError("Invalid invitation")
    match = _INVITE.fullmatch(code.strip())
    if not match:
        raise ValueError("Invalid invitation")
    return _secure(match[1]), match[2], match[3]


def parse_linux_invite(code: str) -> tuple[str, str, str]:
    """The remote-only Linux invitation is never a regular desktop invitation."""
    if not isinstance(code, str) or len(code) > 512:
        raise ValueError("Invalid invitation")
    match = _LINUX_INVITE.fullmatch(code.strip(" \t\r\n"))
    if not match:
        raise ValueError("Invalid invitation")
    return _secure(match[1]), match[2], match[3]


def role() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "mac"
    raise ValueError("Unsupported device")


def _metadata(path, *, folder=False, root=False):
    info = path.lstat()
    _check(not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    if folder:
        _check(stat.S_ISDIR(info.st_mode))
    else:
        _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    if os.name != "nt":
        _check(info.st_uid == os.getuid() and not info.st_mode & (0o022 if root else 0o077))
    return info


def _directory(directory):
    if directory is None:
        from .connection import settings_directory
        directory = settings_directory()
    root = Path(directory)
    if sys.platform == "darwin" and root.parts[:2] in (("/", "var"), ("/", "tmp")):
        root = "/private" / root.relative_to("/")
    _check(root.is_absolute() and not root.drive.startswith("\\\\") and root.resolve() == root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _metadata(root, folder=True, root=True)
    path = root / "link"
    path.mkdir(mode=0o700, exist_ok=True)
    _metadata(path, folder=True)
    return path


def _read(path, limit):
    info = _metadata(path)
    _check(0 < info.st_size <= limit)
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with open(path, "rb", opener=lambda p, mode: os.open(p, mode | flags)) as stream:
        _check(os.path.samestat(info, os.fstat(stream.fileno())))
        data = stream.read(limit + 1)
    _check(len(data) == info.st_size)
    return data


def _save(path, data, *, create=False):
    pending = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, prefix=".update-")
    try:
        with pending:
            pending.write(data)
            pending.flush()
            os.fsync(pending.fileno())
        if not create:
            os.replace(pending.name, path)
        elif os.name == "nt":
            # rename() on Windows never replaces an existing installation ID.
            os.rename(pending.name, path)
        else:
            os.link(pending.name, path)
    finally:
        Path(pending.name).unlink(missing_ok=True)
    if os.name != "nt":
        folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


def _installation(folder):
    path = folder / "installation"
    try:
        data = _read(path, 32)
    except FileNotFoundError:
        try:
            _save(path, secrets.token_hex(16).encode("ascii"), create=True)
        except FileExistsError:
            pass
        data = _read(path, 32)
    value = data.decode("ascii")
    _check(_ID.fullmatch(value))
    return value


def installation(*, directory=None) -> str:
    """Stable per-install identifier. Possession of the identifier grants no access."""
    with _LOCK:
        return _installation(_directory(directory))


def _dpapi(data, base, *, decrypt):
    """Use only the current Windows user's DPAPI scope, bound to the server name."""
    import ctypes as ct
    from ctypes import wintypes

    class Blob(ct.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ct.c_void_p)]

    crypto = ct.WinDLL("crypt32", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    free = ct.WinDLL("kernel32", winmode=0x800).LocalFree
    free.argtypes, free.restype = [ct.c_void_p], ct.c_void_p
    fn = crypto.CryptUnprotectData if decrypt else crypto.CryptProtectData
    ptr = ct.POINTER(Blob)
    fn.argtypes = [ptr, ct.c_void_p, ptr, ct.c_void_p, ct.c_void_p, wintypes.DWORD, ptr]
    fn.restype = wintypes.BOOL
    binding = b"Jarvis device\0" + base.encode("ascii")
    raw = Blob(len(data), ct.cast(ct.c_char_p(data), ct.c_void_p))
    extra = Blob(len(binding), ct.cast(ct.c_char_p(binding), ct.c_void_p))
    out = Blob()
    try:
        # CRYPTPROTECT_UI_FORBIDDEN. No machine-wide fallback.
        if not fn(ct.byref(raw), None, ct.byref(extra), None, None, 1, ct.byref(out)):
            raise OSError("Device credential protection failed")
        return ct.string_at(out.data, out.size)
    finally:
        if out.data:
            ct.memset(out.data, 0, out.size)
            free(out.data)


def _pem(value, kinds):
    _check(type(value) is str and value.isascii() and len(value) <= 8192)
    lines = value.splitlines()
    _check(len(lines) > 2 and any(lines[0] == f"-----BEGIN {kind}-----" and
                                 lines[-1] == f"-----END {kind}-----" for kind in kinds))
    _check(base64.b64decode("".join(lines[1:-1]), validate=True))


def _validate(data, local, *, expected=None):
    _check(type(data) is dict and set(data) == {"v", "id", "install", "server", "ca", "cert", "key"})
    _check(type(data["v"]) is int and data["v"] == 1 and data["id"] == (expected or role())
           and data["install"] == local and type(data["server"]) is str and _PIN.fullmatch(data["server"]))
    _pem(data["ca"], ("CERTIFICATE",))
    _pem(data["cert"], ("CERTIFICATE",))
    _pem(data["key"], ("PRIVATE KEY", "EC PRIVATE KEY"))
    return data


def _context(*, pairing=False):
    # No system roots, environment proxies, session key log or ambient user identity.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_ciphers("ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:"
                    "ECDHE-ECDSA-CHACHA20-POLY1305")
    ctx.options |= ssl.OP_NO_COMPRESSION | ssl.OP_NO_TICKET
    ctx.options |= getattr(ssl, "OP_NO_RENEGOTIATION", 0)
    ctx.set_alpn_protocols([_PAIR if pairing else "http/1.1"])
    if pairing:
        # First contact authenticates the exact leaf from the invitation before
        # sending the single-use secret. No device certificate is offered here.
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _client(bundle, folder):
    ctx = _context()
    ctx.load_verify_locations(cadata=bundle["ca"])
    _check(ctx.cert_store_stats()["x509_ca"] == 1)
    # CPython's SSL loader requires a pathname. The only cleartext staging file
    # lives in this user's private directory for the duration of the load.
    pending = tempfile.NamedTemporaryFile(dir=folder, delete=False, prefix=".tls-")
    try:
        with pending:
            pending.write((bundle["cert"] + "\n" + bundle["key"] + "\n").encode("ascii"))
        ctx.load_cert_chain(pending.name, password=lambda: b"")
    finally:
        Path(pending.name).unlink(missing_ok=True)
    return ctx


def _file(folder, base):
    return folder / (hashlib.sha256(base.encode("ascii")).hexdigest() + ".json")


def _protected_record(folder, base, credentials):
    """Prepare exactly the same validated, endpoint-bound bytes for pairing and SSH."""
    local = _installation(folder)
    bundle = _validate(credentials, local).copy()
    data = json.dumps({"base": base, "credentials": bundle}, separators=(",", ":")).encode()
    _check(len(data) <= _LIMIT)
    ctx = _client(bundle, folder)
    if os.name == "nt":
        data = _dpapi(data, base, decrypt=False)
    return data, (role(), local, hashlib.sha256(data).digest(), bundle["server"], ctx)


@contextmanager
def _record_writer(folder):
    """Serialize the short compare-and-replace step across desktop processes."""
    marker = folder / "installation"
    expected = _metadata(marker)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(marker, flags)
    try:
        _check(os.path.samestat(expected, os.fstat(fd)))
        if os.name == "nt":
            import msvcrt

            # Windows locks are mandatory. Reserve a byte well beyond buffered
            # reads of the immutable 32-byte ID. Seeking does not grow the file.
            os.lseek(fd, 1 << 30, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _check(os.path.samestat(expected, _metadata(marker)))
        yield
    finally:
        os.close(fd)


def install(base, credentials, *, directory=None) -> None:
    """Commit a bundle received through verified SSH or the pinned invitation."""
    global _cached
    base = _secure(base)
    with _LOCK:
        folder = _directory(directory)
        data, cached = _protected_record(folder, base, credentials)
        path = _file(folder, base)
        with _record_writer(folder):
            _check(_read(folder / "installation", 32).decode("ascii") == cached[1])
            _save(path, data)
            _cached = (path, *cached)


def _unique(pairs):
    obj = dict(pairs)
    _check(len(obj) == len(pairs))
    return obj


def _decode(data):
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise ValueError("Invalid device record") from None


def _record(data, base, local):
    if os.name == "nt":
        data = _dpapi(data, base, decrypt=True)
    _check(len(data) <= _LIMIT)
    doc = _decode(data)
    _check(type(doc) is dict and set(doc) == {"base", "credentials"} and doc["base"] == base)
    return _validate(doc["credentials"], local)


def load(base, *, directory=None) -> dict:
    base = _secure(base)
    with _LOCK:
        folder = _directory(directory)
        data = _read(_file(folder, base), 2 * _LIMIT)
        return _record(data, base, _installation(folder))


def _session(base):
    # Recheck the actual record before each request. Reuse an immutable SSL
    # context only while the identity, directory and sealed contents match.
    global _cached
    with _LOCK:
        path = _file(_directory(None), base)
        local = _installation(path.parent)
        data = _read(path, 2 * _LIMIT)
        key = (path, role(), local, hashlib.sha256(data).digest())
        if _cached is None or _cached[:4] != key:
            bundle = _record(data, base, local)
            _cached = (*key, bundle["server"], _client(bundle, path.parent))
        return _cached[4:]


def _remaining(deadline):
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _open(base, pin, ctx, deadline):
    endpoint = urlsplit(base)
    for _, _, _, _, address in socket.getaddrinfo(
            endpoint.hostname, endpoint.port, socket.AF_INET, socket.SOCK_STREAM):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as raw:
            raw.settimeout(_remaining(deadline))
            raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                raw.connect(address)
            except OSError:
                continue
            raw.settimeout(_remaining(deadline))
            sock = ctx.wrap_socket(raw, server_hostname=_SERVER_NAME)
            try:
                leaf = sock.getpeercert(binary_form=True)
                if not leaf or not hmac.compare_digest(hashlib.sha256(leaf).hexdigest(), pin):
                    raise ssl.SSLCertVerificationError("Server identity mismatch")
                return sock
            except BaseException:
                sock.close()
                raise
    raise OSError("Server unavailable")


class CredentialError(PermissionError):
    """A local device record could not be used to authenticate this installation."""


class ProtocolError(ssl.SSLError):
    """The pinned server did not select the Jarvis API protocol."""


def connect(base, timeout=10) -> ssl.SSLSocket:
    base = _secure(base)
    try:
        pin, ctx = _session(base)
    except FileNotFoundError:
        raise
    except (ValueError, OSError):
        raise CredentialError("Invalid local device credentials") from None
    return _connect_pinned(base, pin, ctx, timeout)


def _connect_pinned(base, pin, ctx, timeout):
    sock = _open(base, pin, ctx, monotonic() + timeout)
    try:
        if sock.selected_alpn_protocol() != "http/1.1":
            raise ProtocolError("Server did not negotiate the Jarvis API protocol")
        sock.settimeout(timeout)
    except BaseException:
        sock.close()
        raise
    return sock


class PairError(ValueError):
    """A fixed category safe for local display. Never propagate a code or key."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _read_exact(sock, size, deadline, *, cancel=None):
    data = bytearray()
    while len(data) < size:
        if cancel is not None and cancel.is_set():
            raise PairError("cancelled")
        left = _remaining(deadline)
        sock.settimeout(min(.25, left) if cancel is not None else left)
        try:
            part = sock.recv(size - len(data))
        except socket.timeout:
            if cancel is None:
                raise
            continue
        if not part:
            raise ConnectionError
        data.extend(part)
    return data


def _redeem(base, pin, secret, local, device, cancel):
    """Authenticate the exact invitation leaf before disclosing the secret."""
    stage = "network"
    try:
        if cancel.is_set():
            raise PairError("cancelled")
        with _open(base, pin, _context(pairing=True), monotonic() + 10) as sock:
            if sock.selected_alpn_protocol() != _PAIR:
                raise PairError("protocol")
            request = dict(id=device, install=local, secret=secret)
            if device == "host":
                request.update(v=1, platform=role())
            body = json.dumps(request, separators=(",", ":")).encode()
            if cancel.is_set():
                raise PairError("cancelled")
            deadline = monotonic() + 20
            sock.settimeout(_remaining(deadline))
            sock.sendall(struct.pack("!I", len(body)) + body)
            interrupt = cancel if device in ("linux", "host") else None
            size, = struct.unpack("!I", _read_exact(sock, 4, deadline, cancel=interrupt))
            if not 0 < size <= _LIMIT:
                raise PairError("protocol")
            data = _read_exact(sock, size, deadline, cancel=interrupt)
        stage = "protocol"
        reply = _decode(data)
        _check(type(reply) is dict and type(reply.get("ok")) is bool)
        if not reply["ok"]:
            raise PairError("rejected")
        if device in ("linux", "host"):
            _check(set(reply) == {"ok", "port", "changed", "credentials"} and reply["changed"] is True)
        _check(type(reply.get("port")) is int and reply["port"] == urlsplit(base).port)
        bundle = _validate(reply.get("credentials"), local, expected=device)
        if not hmac.compare_digest(bundle["server"], pin):
            raise PairError("identity")
        if cancel.is_set():
            raise PairError("cancelled")
        return bundle
    except PairError:
        raise
    except ssl.SSLCertVerificationError:
        raise PairError("identity") from None
    except (ValueError, OSError, NotImplementedError):
        raise PairError(stage) from None


def pair(code, cancel) -> str:
    """Redeem a single invitation, with no redirects or POST retries."""
    stage = "invalid"
    try:
        base, pin, secret = parse_invite(code)
        if cancel.is_set():
            raise PairError("cancelled")
        device = role()
        stage = "storage"
        local = installation()
        bundle = _redeem(base, pin, secret, local, device, cancel)
        install(base, bundle)
        return base
    except PairError:
        raise
    except (ValueError, OSError, NotImplementedError):
        raise PairError(stage) from None
