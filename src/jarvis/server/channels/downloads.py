"""Short-lived grants for an explicitly selected, oversized phone attachment."""

from contextlib import contextmanager
import hashlib
import hmac
import os
import secrets
import stat
import tempfile
import threading
import time
import weakref

from . import mobile_files
from .media import MAX_MEDIA, require, safe_name
from ..projects import workspace
from ...resources.files_paths import version
from ...resources.protocol import ResourceError


LIMIT = 128 << 20
TTL = 300
TRANSFER_TIMEOUT = 600
CHUNK = 256 << 10


class Source:
    """Retain no inbound URL or token. Revalidate the live gateway and device."""

    def __init__(self, gateway, task, expires, revoked=None):
        self.gateway = weakref.ref(gateway)
        self.revoked = revoked or threading.Event()
        self.channel, self.peer = gateway.channel, gateway.peer
        self.generation, self.expires = gateway.generation, expires
        self.device = mobile_files.Device(gateway.store, task, self.owner)
        self.project = None
        self.device.live()
        if "turn" in task:
            result = mobile_files.selection(gateway.session, self.peer, task)
            require(isinstance(result, tuple), "usage")
            self.project = result
            self.turn = tuple(task["turn"])
            path, info, _ = self._visible()
            self.name, self.length, self.stamp = safe_name(path.name), info.st_size, version(info)
        else:
            self.description = self.device.describe(LIMIT)
            self.name, self.length = self.description[:2]
        require(MAX_MEDIA < self.length <= LIMIT, "download_size")

    def owner(self):
        g = self.gateway()
        require(not self.revoked.is_set(), "cancelled")
        require(g and not g.ending() and g.channel == self.channel and g.generation == self.generation
                and g.peer == self.peer and g.store.channel_peers.get(self.channel) == self.peer
                and g.store.resources is self.device.api
                and time.time_ns() // 1_000_000 < self.expires, "denied")
        if hasattr(g.store, "channel_generations"):
            require(g.store.channel_generations.get(self.channel) == self.generation, "denied")
        return g

    def _visible(self):
        current = self.owner().session.output(self.peer)
        require(current and current[:2] == self.turn and current[2] == self.project[0], "changed")
        try:
            return workspace.visible_artifact(*self.project)
        except ValueError:
            raise ResourceError("artifact") from None

    def validate(self):
        self.device.live()
        if self.project:
            require(version(self._visible()[1]) == self.stamp, "changed")
        else:
            require(self.device.describe(LIMIT) == self.description, "changed")

    def blocks(self):
        if not self.project:
            yield from self.device.blocks(self.description)
            return
        path, before, root = self._visible()
        require(version(before) == self.stamp, "changed")
        try:
            with os.fdopen(workspace._open_leaf(root, path), "rb") as stream:
                info = os.fstat(stream.fileno())
                # Windows lstat and fstat can report different ctime semantics.
                # Compare both path snapshots and both handle snapshots, and
                # bind the handle to that exact regular object in between.
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and os.path.samestat(before, info)
                        and info.st_size == before.st_size and info.st_mtime_ns == before.st_mtime_ns
                        and (os.name == "nt" or version(info) == self.stamp), "changed")
                while True:
                    block = stream.read(CHUNK)
                    if not block:
                        break
                    yield block
                require(version(os.fstat(stream.fileno())) == version(info), "changed")
        except workspace._Unavailable:
            raise ResourceError("artifact") from None

    def stage(self, stream, check):
        seen, tail = 0, b""
        for block in self.blocks():
            check()
            self.device.live()
            seen += len(block)
            require(seen <= self.length, "changed")
            # A key marker can straddle a transfer boundary.
            window = tail + block
            require(not workspace._KEY.search(window), "denied")
            tail = window[-128:]
            require(stream.write(block) == len(block), "io")
        require(seen == self.length, "changed")
        stream.seek(0)
        self.validate()


class _Grant:
    def __init__(self, source, stream, token_hash, pin_hash):
        self.source, self.stream = source, stream
        self.token_hash, self.pin_hash = token_hash, pin_hash
        self.deadline = time.monotonic() + TTL
        self.failures = 0
        self.revoked = source.revoked
        self.active = False

    def check(self):
        require(not self.revoked.is_set() and time.monotonic() < self.deadline, "denied")
        self.source.device.live()


class Registry:
    """One live grant per private channel. A restart invalidates every grant."""

    def __init__(self, origin, probe, configured):
        self.origin, self.probe, self.configured = origin, probe, configured
        self._secret = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._grants = {}
        self._preparing = {}
        self.closed = threading.Event()

    def _pin(self, token_hash, pin):
        return hmac.digest(self._secret, token_hash + pin.encode("ascii"), "sha256")

    def _enabled(self):
        if not self.closed.is_set() and not self.configured():
            self.close()
        require(not self.closed.is_set(), "download_disabled")

    def _discard(self, grant):
        grant.revoked.set()
        if not grant.active:
            self._grants.pop(grant.source.channel, None)
            grant.stream.close()

    def revoke(self, channel, peer):
        with self._lock:
            pending = self._preparing.get(channel)
            if pending and pending[0] == peer:
                pending[1].set()
            grant = self._grants.get(channel)
            if grant and grant.source.peer == peer:
                self._discard(grant)

    def sweep(self):
        if not self.configured():
            self.close()
            return
        with self._lock:
            for grant in list(self._grants.values()):
                try:
                    grant.check()
                except (ResourceError, OSError):
                    self._discard(grant)

    def close(self):
        self.closed.set()
        with self._lock:
            for _, revoked in self._preparing.values():
                revoked.set()
            for grant in list(self._grants.values()):
                self._discard(grant)

    def issue(self, gateway, task, expires, check):
        require(check(), "cancelled")
        self._enabled()
        channel, revoked = gateway.channel, threading.Event()
        with self._lock:
            prev = self._grants.get(channel)
            require(channel not in self._preparing and not (prev and prev.active), "download_busy")
            require(not self.closed.is_set(), "download_disabled")
            self._preparing[channel] = gateway.peer, revoked
        try:
            source = Source(gateway, task, expires, revoked)
            return self._issue(gateway, source, check)
        finally:
            with self._lock:
                self._preparing.pop(channel, None)

    def _issue(self, gateway, source, check):
        # A bad certificate, private address or misrouted proxy must never
        # receive a bearer. No user data enters the route verification.
        require(self.probe(), "download_disabled")
        verified = time.monotonic()
        require(check(), "cancelled")
        source.device.live()
        self._enabled()
        with self._lock:
            prev = self._grants.get(source.channel)
            if prev:
                require(not prev.active, "download_busy")
                self._discard(prev)
        # Only a private unlinked temporary descriptor survives staging.
        # One sequential reply worker per channel bounds temporary storage.
        root = gateway.store.root
        require(root.resolve() == root, "denied")
        if os.name == "posix":
            folder = root.lstat()
            require(stat.S_ISDIR(folder.st_mode) and folder.st_uid == os.geteuid()
                    and not folder.st_mode & 0o022, "denied")
        stream = tempfile.TemporaryFile(dir=root)
        try:
            if os.name == "posix":
                temp = os.fstat(stream.fileno())
                require(stat.S_ISREG(temp.st_mode) and temp.st_nlink == 0
                        and not temp.st_mode & 0o077, "denied")
            source.stage(stream, check)
            if time.monotonic() - verified > 30:
                require(self.probe(), "download_disabled")
            require(check(), "cancelled")
            source.device.live()
            self._enabled()
            token = secrets.token_urlsafe(32)
            key = hashlib.sha256(token.encode("ascii")).digest()
            pin = f"{secrets.randbelow(1000000):06d}"
            grant = _Grant(source, stream, key, self._pin(key, pin))
            with self._lock:
                require(not source.revoked.is_set(), "cancelled")
                require(not self.closed.is_set() and source.channel not in self._grants, "download_busy")
                self._grants[source.channel] = grant
        except BaseException:
            stream.close()
            raise
        name = source.name
        seconds = (source.expires - time.time_ns() // 1_000_000) // 1000
        window = "5 分钟" if seconds >= TTL else f"{max(1, seconds)} 秒"
        return (f"{name} 的取件码为 {pin}。请勿转发。\n"
                f"请在 {window}内开始下载，仅限一次。下载中断后请重新申请。发送 /撤销下载 可取消。\n"
                f"{self.origin}/jarvis-download/#{token}")

    @contextmanager
    def redeem(self, token, pin):
        self._enabled()
        key = hashlib.sha256(token.encode("ascii")).digest()
        with self._lock:
            grant = next((g for g in self._grants.values()
                          if not g.active and hmac.compare_digest(key, g.token_hash)), None)
            require(grant, "denied")
            if not hmac.compare_digest(self._pin(key, pin), grant.pin_hash):
                grant.failures += 1
                if grant.failures >= 5:
                    self._discard(grant)
                raise ResourceError("denied")
            # Consume before opening a source or writing any response, including
            # failures, dropped connections, racing claims and stale grants.
            grant.active = True
            grant.token_hash = grant.pin_hash = b""
        try:
            grant.check()
            grant.source.validate()
            self._enabled()
            grant.check()
            grant.deadline = time.monotonic() + TRANSFER_TIMEOUT
            yield grant
        finally:
            with self._lock:
                grant.active = False
                self._discard(grant)
