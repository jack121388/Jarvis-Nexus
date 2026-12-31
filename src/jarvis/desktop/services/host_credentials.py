"""One explicitly enrolled desktop host, isolated from the full desktop identity."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import ssl

from jarvis.link import hosts
from . import credentials as cred


_INVITE = re.compile(cred._INVITATION % "host")
_FILE = "host.json"


class HostError(ValueError):
    """Only a fixed category may cross the host UI boundary."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _parse(text):
    try:
        if type(text) is str and len(text) <= 512 and (m := _INVITE.fullmatch(text.strip(" \t\r\n"))):
            return cred._secure(m[1]), m[2], m[3]
    except ValueError:
        pass
    raise HostError("invalid")


def invitation_base(text):
    """Local preview. This never resolves a host or opens a connection."""
    return _parse(text)[0]


def invitation(base, response):
    """Only the sponsor sees the secret. The server holds the platform and name."""
    if (type(base) is not str or type(response) is not dict
            or set(response) != {"id", "ttl", "server", "secret", "role", "platform", "displayName"}
            or response["role"] != "host" or response["platform"] not in hosts.PLATFORMS
            or not hosts.valid_name(response["displayName"])
            or type(response["id"]) is not str or not cred._ID.fullmatch(response["id"])
            or type(response["ttl"]) is not int or not 0 < response["ttl"] <= 300
            or type(response["server"]) is not str or type(response["secret"]) is not str):
        raise HostError("invalid")
    pin, secret = response["server"], response["secret"]
    code = f"jarvis://{base.removeprefix('https://')}/host#{pin}.{secret}"
    if _parse(code) != (base, pin, secret):
        raise HostError("invalid")
    return code


@contextmanager
def _storage():
    try:
        yield
    except HostError:
        raise
    except (ValueError, OSError, RuntimeError):
        raise HostError("storage") from None


def _seal(data, platform, local, *, decrypt):
    if os.name == "nt":
        return cred._dpapi(data, f"desktop-host/1/{platform}/{local}", decrypt=decrypt)
    return data


@dataclass(frozen=True, repr=False)
class _Record:
    key: tuple
    base: str
    pin: str
    context: ssl.SSLContext

    def connect(self, timeout):
        return cred._connect_pinned(self.base, self.pin, self.context, timeout)


class Account:
    """Compare every operation with the exact file observed by this dialog."""

    def __init__(self, directory):
        if directory is None:
            from .connection import settings_directory
            directory = settings_directory()
        self.directory = Path(directory) / "desktop-host"
        self._seen = self._cached = None

    def _observe(self, folder, *, deleting=False):
        path = folder / _FILE
        try:
            raw = cred._read(path, 2 * cred._LIMIT)
            digest = hashlib.sha256(raw).digest()
        except FileNotFoundError:
            self._seen = self._cached = None
            raise HostError("missing") from None
        except (PermissionError, ValueError):
            # Let the user discard an empty or oversized private file. Never
            # remove a link, a shared file, or a replacement made meanwhile.
            info = cred._metadata(path)
            digest = (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size)
            raw = None
        if self._seen is not None and self._seen != digest:
            raise HostError("changed")
        self._seen = digest
        if raw is None and not deleting:
            raise HostError("storage")
        return raw

    def read(self):
        with _storage():
            folder = cred._directory(self.directory)
            raw = self._observe(folder)
            platform = cred.role()
            local = cred._read(folder / "installation", 32).decode("ascii")
            cred._check(cred._ID.fullmatch(local))
            key = platform, local, self._seen
            if self._cached:
                if self._cached.key != key:
                    raise HostError("changed")
                return self._cached
            data = _seal(raw, platform, local, decrypt=True)
            cred._check(len(data) <= cred._LIMIT)
            doc = cred._decode(data)
            cred._check(type(doc) is dict and set(doc) == {"base", "platform", "credentials"}
                        and doc["platform"] == platform and doc["base"] == cred._secure(doc["base"]))
            bundle = cred._validate(doc["credentials"], local, expected="host")
            self._cached = _Record(key, doc["base"], bundle["server"], cred._client(bundle, folder))
            return self._cached

    def pair(self, invite, cancel, lock):
        base, pin, secret = _parse(invite)
        with _storage():
            folder = cred._directory(self.directory)
            platform = cred.role()
            local = cred._installation(folder)
            original = cred._metadata(folder, folder=True)
            # All processes lock the immutable installation marker. A second
            # pairing cannot consume another code while signing is in flight.
            with cred._record_writer(folder):
                path = folder / _FILE
                if path.exists() or path.is_symlink() or self._seen is not None:
                    raise HostError("busy")
                try:
                    bundle = cred._redeem(base, pin, secret, local, "host", cancel)
                except cred.PairError as exc:
                    raise HostError(exc.code) from None
                data = json.dumps(dict(base=base, platform=platform, credentials=bundle),
                                  separators=(",", ":")).encode()
                cred._check(len(data) <= cred._LIMIT)
                data = _seal(data, platform, local, decrypt=False)
                with lock:
                    if cancel.is_set():
                        raise HostError("cancelled")
                    cred._check(os.path.samestat(original, cred._directory(self.directory).lstat()))
                    cred._check(cred._read(folder / "installation", 32).decode("ascii") == local)
                    context = cred._client(bundle, folder)
                    if cancel.is_set():
                        raise HostError("cancelled")
                    cred._save(path, data, create=True)
                    self._seen = hashlib.sha256(data).digest()
                    self._cached = _Record((platform, local, self._seen), base, pin, context)
                    return base

    def forget(self):
        # Keep the marker. Replacing it must never let an unconfirmed
        # revocation silently enroll this installation a second time.
        if self._seen is None:
            raise HostError("missing")
        with _storage():
            folder = cred._directory(self.directory)
            cred._installation(folder)
            with cred._record_writer(folder):
                self._observe(folder, deleting=True)
                (folder / _FILE).unlink()
                self._seen = self._cached = None
                if os.name != "nt":
                    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)

    def connector(self, key):
        """A delayed stream worker gets no token, offer, service or private TLS key."""
        directory = self.directory.parent

        def connect(base, timeout=10):
            account = Account(directory)
            try:
                record = account.read()
                if record.key != key or record.base != base:
                    raise PermissionError
                sock = record.connect(timeout)
                try:
                    account.read()  # Detect a replacement during DNS or TLS.
                    return sock
                except BaseException:
                    sock.close()
                    raise
            except HostError:
                raise PermissionError from None

        return connect
