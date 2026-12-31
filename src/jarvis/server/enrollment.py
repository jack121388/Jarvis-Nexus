"""Installation-local certificate authority for the Jarvis device link (Linux)."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import hashlib
import os
from pathlib import Path
import secrets
import ssl
import stat
import subprocess


SERVER_NAME = "link.jarvis.invalid"
_CA = "ca.pem"
_CA_KEY = "ca.key"
_SERVER = "server.pem"
_KEY = "server.key"
_PKI_FILES = (_CA, _CA_KEY, _SERVER, _KEY)


def _open_dir(name, parent=None):
    return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)


@contextmanager
def directory(path: Path, *, create=False):
    """Walk directories without following links, including links in ancestors."""
    path = path.absolute()
    if path.anchor != "/" or ".." in path.parts:
        raise ValueError("Invalid configuration path")
    parent = _open_dir("/")
    try:
        for name in path.parts[1:]:
            if create:
                try:
                    os.mkdir(name, 0o700, dir_fd=parent)
                    os.fsync(parent)
                except FileExistsError:
                    pass
            child = _open_dir(name, parent)
            os.close(parent)
            parent = child
        st = os.fstat(parent)
        if st.st_uid != os.geteuid() or st.st_mode & 0o022:
            raise RuntimeError("请确认配置目录属于当前用户，且仅本人有权写入。")
        yield parent
    finally:
        os.close(parent)


def write_new(parent, name, data):
    """Never truncate or follow an existing name; persist before publication."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(name, flags, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        os.unlink(name, dir_fd=parent)
        raise


def _openssl(*args, data=b"", files=()):
    # No shell or caller-supplied OpenSSL configuration. Keys are never passed
    # in arguments. Unexpected output, errors and command details stay local.
    try:
        result = subprocess.run(
            ["/usr/bin/openssl", *args], input=data, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=10, pass_fds=files,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "OPENSSL_CONF": "/dev/null"},
        )
        if result.returncode == 0 and 0 < len(result.stdout) <= 8192:
            return result.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    raise RuntimeError("无法签发或验证设备证书，请检查 OpenSSL 和服务器时间。")


def _key():
    return _openssl("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:prime256v1")


def _serial():
    # Unique positive serial numbers, independent of the device inventory.
    return "0x" + format(secrets.randbits(158) | (1 << 158), "x")


def _fingerprint(pem):
    der = ssl.PEM_cert_to_DER_cert(pem.decode("ascii"))
    if ssl.DER_cert_to_PEM_cert(der).encode("ascii") != pem:
        raise ValueError("Expected one PEM certificate")
    return hashlib.sha256(der).hexdigest()


def _path(fd):
    return f"/proc/self/fd/{fd}"


def _leaf(ca, ca_key, role):
    server = role == "server"
    key = _key()
    # The CSR is constructed here, never submitted by the requesting peer.
    extensions = ["-addext", "subjectAltName=DNS:" + SERVER_NAME] if server else []
    request = _openssl(
        "req", "-new", "-key", "/dev/stdin", "-sha256", "-subj", "/CN=Jarvis-" + role,
        "-addext", "basicConstraints=critical,CA:FALSE",
        "-addext", "keyUsage=critical,digitalSignature",
        "-addext", "extendedKeyUsage=" + ("serverAuth" if server else "clientAuth"),
        *extensions, data=key,
    )
    cert = _openssl(
        "x509", "-req", "-sha256", "-days", "3650", "-set_serial", _serial(),
        "-copy_extensions", "copy", "-CA", _path(ca), "-CAkey", _path(ca_key),
        data=request, files=(ca, ca_key),
    )
    _verify(ca, cert, server)
    return key, cert


def _verify(ca, cert, server):
    checks = ["-verify_hostname", SERVER_NAME] if server else []
    _openssl("verify", "-CAfile", _path(ca), "-no-CApath", "-no-CAstore", "-x509_strict",
             "-purpose", "sslserver" if server else "sslclient", *checks, data=cert, files=(ca,))


def _file(stack, folder, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    stack.callback(os.close, fd)
    st = os.fstat(fd)
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1
            or st.st_mode & 0o077 or not 0 < st.st_size <= 8192):
        raise RuntimeError("证书目录包含无效文件，请检查文件类型和权限。")
    return fd


def _initialize(parent):
    # Publish the whole identity in one rename. If setup was interrupted after
    # this point but before server.json was written, reuse the same identity.
    temp = ".link-" + secrets.token_hex(16)
    os.mkdir(temp, 0o700, dir_fd=parent)
    with ExitStack() as stack:
        folder = _open_dir(temp, parent)
        stack.callback(os.close, folder)
        try:
            ca_key = _key()
            ca = _openssl(
                "req", "-new", "-x509", "-key", "/dev/stdin", "-days", "7300",
                "-set_serial", _serial(), "-sha256", "-subj", "/CN=Jarvis-Link-CA",
                "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                "-addext", "subjectKeyIdentifier=hash", data=ca_key,
            )
            write_new(folder, _CA_KEY, ca_key)
            write_new(folder, _CA, ca)
            key, cert = _leaf(_file(stack, folder, _CA), _file(stack, folder, _CA_KEY), "server")
            write_new(folder, _KEY, key)
            write_new(folder, _SERVER, cert)
            os.fsync(folder)
            os.rename(temp, "link", src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            for name in _PKI_FILES:
                try:
                    os.unlink(name, dir_fd=folder)
                except FileNotFoundError:
                    pass
            os.rmdir(temp, dir_fd=parent)
            raise
    os.fsync(parent)


@contextmanager
def _identity(parent, expected):
    with ExitStack() as stack:
        try:
            folder = _open_dir("link", parent)
        except FileNotFoundError:
            if expected is not None:
                raise RuntimeError("服务器身份文件缺失，请恢复原有证书。") from None
            _initialize(parent)
            folder = _open_dir("link", parent)
        stack.callback(os.close, folder)
        st = os.fstat(folder)
        if st.st_uid != os.geteuid() or st.st_mode & 0o077:
            raise RuntimeError("请确认服务器证书目录归当前用户独占。")
        ca, ca_key, cert, key = (_file(stack, folder, name) for name in _PKI_FILES)
        # Reject appended trust anchors and mismatched issuer material.
        _fingerprint(os.pread(ca, 8192, 0))
        public = _openssl("x509", "-in", _path(ca), "-pubkey", "-noout", files=(ca,))
        if _openssl("pkey", "-in", _path(ca_key), "-pubout", files=(ca_key,)) != public:
            raise RuntimeError("设备签发证书和私钥不匹配。")
        pem = os.pread(cert, 8192, 0)
        pin = _fingerprint(pem)
        if expected is not None and pin != expected:
            raise RuntimeError("服务器身份与现有设备配置不符。")
        _verify(ca, pem, True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.options |= ssl.OP_NO_COMPRESSION | ssl.OP_NO_TICKET | ssl.OP_NO_RENEGOTIATION
        context.num_tickets = 0
        context.set_ciphers("ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:"
                            "ECDHE-ECDSA-CHACHA20-POLY1305")
        context.load_cert_chain(_path(cert), _path(key), password=b"")
        context.load_verify_locations(cafile=_path(ca))
        context.verify_flags |= ssl.VERIFY_X509_STRICT
        # Only the separate one-use pairing protocol may omit a certificate.
        # HTTP always checks the presented fingerprint in the live registry.
        context.verify_mode = ssl.CERT_OPTIONAL
        context.set_alpn_protocols(["jarvis-pair/1", "http/1.1"])
        yield context, pin, ca, ca_key


def server_context(path: Path, config: dict) -> ssl.SSLContext:
    """Load an existing server identity. Never create keys on a running server."""
    if not isinstance(config.get("server"), str):
        raise ValueError("Server certificate fingerprint required")
    with directory(path.parent) as parent, _identity(parent, config["server"]) as state:
        return state[0]


def issue(parent, expected, role, install):
    """Called with the configuration directory locked by the enrollment writer."""
    if role not in ("windows", "mac"):
        raise ValueError
    return _issue(parent, expected, role, install)


def issue_viewer(parent, expected, install):
    """A sponsored viewer must use the existing CA. It cannot bootstrap one."""
    if not expected:
        raise ValueError
    return _issue(parent, expected, "linux", install)


def issue_host(parent, expected, install):
    """A desktop host has its own credential type and cannot bootstrap a CA."""
    if not expected:
        raise ValueError
    return _issue(parent, expected, "host", install)


def _issue(parent, expected, role, install):
    with _identity(parent, expected) as (_, pin, ca, ca_key):
        key, cert = _leaf(ca, ca_key, role)
        credentials = dict(v=1, id=role, install=install, server=pin,
                           ca=os.pread(ca, 8192, 0).decode("ascii"),
                           cert=cert.decode("ascii"), key=key.decode("ascii"))
        return _fingerprint(cert), credentials
