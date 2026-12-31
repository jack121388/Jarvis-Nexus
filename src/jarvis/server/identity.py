"""Bind TLS and multiplexed requests to the live, local device inventory."""
from __future__ import annotations

from contextlib import contextmanager, suppress
import hashlib
import ipaddress
import json
import re
import secrets
import socket
import struct
import threading
import time

from . import enrollment, host_registry, setup, viewer_registry
from ..link import hosts
from ..link.file_offer import LinuxFileRef
from ..resources import protocol


_FORWARDED = {"forwarded", "via", "x-real-ip", "x-client-ip", "true-client-ip", "cf-connecting-ip"}
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?:[1-9][0-9]{0,4}")
_PAIR = "jarvis-pair/1"
_LIFETIME = 300


class PairingInProgress(Exception):
    """The current desktop slot is being committed. No cancellation was confirmed."""


class _Issuance:
    """Serialize cancellation with publication, without holding Gate across signing or I/O."""

    def __init__(self, owner, tag, deadline):
        self.owner, self.tag, self.deadline = owner, tag, deadline
        self._lock = threading.Lock()
        self._cancelled = self._committing = False

    def cancel(self):
        with self._lock:
            if self._committing:
                return False
            self._cancelled = True
            return True

    def before_commit(self):
        # Called under the setup writer lock. Never take Gate's lock here.
        with self._lock:
            if self._cancelled or self._committing or time.monotonic() >= self.deadline:
                raise PermissionError
            self._committing = True


def _one(headers, name):
    values = headers.get_all(name, [])
    if len(values) > 1:
        raise PermissionError
    return values[0] if values else None


def _check_token(headers, expected):
    supplied = _one(headers, "X-Jarvis-Token") or ""
    if not supplied.isascii() or not secrets.compare_digest(supplied, expected):
        raise PermissionError


def _read(sock, size, deadline):
    data = bytearray()
    while len(data) < size:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        sock.settimeout(left)
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError
        data.extend(chunk)
    return bytes(data)


class Gate:
    """Never infer a peer's identity from its address, HTTP headers or claimed role."""

    def __init__(self, config, path, *, dev=False):
        self._dev = dev
        self._path = path
        self._host = f"{config['ip']}:{config['port']}"
        self._port = config["port"]
        self._server = config.get("server")
        self._lock = threading.RLock()
        self._invitation = None
        self._issuing = None
        self._peers = {}
        self._connections = {}
        self._self_replies = set()
        self._tokens = {}
        self._last = {}
        if dev:
            if not ipaddress.ip_address(config["ip"]).is_loopback:
                raise ValueError("Development requires loopback")
            self._tokens["dev"] = secrets.token_urlsafe(32)
            self.context = None
            return
        if not path:
            raise ValueError("A protected device inventory is required")
        self.context = enrollment.server_context(path, setup.checked(config))
        self._linux = viewer_registry.Registry(path, self._server, self._disconnect)
        self._hosts = host_registry.Registry(path, self._server, self._disconnect)
        self._refresh()

    def _refresh(self):
        if self._dev:
            return
        try:
            original = setup.read_config(self._path)
            config = setup.checked(json.loads(original, object_pairs_hook=setup._unique))
            if (config["server"] != self._server
                    or f"{config['ip']}:{config['port']}" != self._host):
                raise ValueError
            peers = {v["fingerprint"]: v for v in config["devices"]}
        except (KeyError, TypeError, ValueError, OSError, RuntimeError, RecursionError):
            self._replace({})
            raise PermissionError from None
        self._replace(peers)
        return original, config

    def _disconnect(self, pin):
        for sock in self._connections.get(pin, ()):
            if sock in self._self_replies:
                continue
            # Wake blocked reads/writes without taking TLS ownership
            # away from the HTTP handler or signaling pump.
            with suppress(OSError):
                socket.socket.shutdown(sock, socket.SHUT_RDWR)

    def _replace(self, peers):
        if self._peers == peers:
            return
        self._linux.inventory_changed(peers)
        self._hosts.inventory_changed(peers)
        for pin, device in self._peers.items():
            if peers.get(pin) != device:
                self._last.pop(pin, None)
                self._disconnect(pin)
        self._tokens = {
            pin: self._tokens[pin] if device == self._peers.get(pin) else secrets.token_urlsafe(32)
            for pin, device in peers.items()
        }
        self._peers = peers
        self._invitation = None
        if self._issuing and self._issuing.cancel():
            self._issuing = None

    @contextmanager
    def connection(self, peer, sock):
        """Track direct and multiplexed sockets until their handler exits."""
        if self._dev:
            yield
            return
        pin = peer[2]
        with self._lock:
            if pin == self._linux.pin or pin in self._hosts.rows:
                # Reconcile an external revocation before tracking this socket.
                # Close older streams, but leave the new request able to receive
                # the explicit 403 from authorize() on a revoked certificate.
                with suppress(PermissionError):
                    self.identify(peer)
            sockets = self._connections.setdefault(pin, set())
            sockets.add(sock)
        try:
            yield
        finally:
            with self._lock:
                sockets.discard(sock)
                if not sockets:
                    del self._connections[pin]

    def authenticate(self, sock, address):
        """Return a server-constructed request address, or handle pairing separately."""
        if self._dev:
            return address
        protocol = sock.selected_alpn_protocol()
        der = sock.getpeercert(binary_form=True)
        if protocol == _PAIR and not der:
            self._pair(sock)
            return None
        if protocol != "http/1.1" or not der:
            raise PermissionError
        # A previously issued but revoked certificate still proves it was
        # signed here. Reject it with an explicit 403 at HTTP admission.
        return (*address[:2], hashlib.sha256(der).hexdigest())

    def identify(self, peer, *, seen=False):
        if self._dev:
            if not ipaddress.ip_address(peer[0]).is_loopback:
                raise PermissionError
            return "dev"
        with self._lock:
            inventory = self._refresh()
            if len(peer) < 3:
                raise PermissionError
            if peer[2] not in self._peers:
                if len(peer) != 3:
                    raise PermissionError
                if self._refresh_hosts(inventory):
                    device = self._hosts.identify(peer[2], seen=seen)
                    if device:
                        return device
                return self._linux.identify(peer, self._peers, seen=seen)
            if seen:
                self._last[peer[2]] = time.monotonic()
            return self._peers[peer[2]]["id"]

    def valid(self, peer, device):
        try:
            return self.identify(peer, seen=True) == device
        except PermissionError:
            return False

    def token(self, device, peer):
        with self._lock:
            if self.identify(peer) != device:
                raise PermissionError
            if device == "linux":
                return self._linux.token
            if hosts.is_host(device):
                return self._hosts.tokens[peer[2]]
            return self._tokens["dev" if self._dev else peer[2]]

    def desktop_scope(self, device, peer):
        """Local consent survives restarts but never a new device certificate or server."""
        if self._dev:
            return ""
        with self._lock:
            if self.identify(peer) != device:
                raise PermissionError
            if device == "linux" or hosts.is_host(device):
                return None
            return self._scope(device, self._peers[peer[2]])

    def _refresh_hosts(self, inventory=None):
        # A concurrent SSH enrollment can change the primary inventory while
        # the sidecar is read. Retry a coherent pair without dropping other hosts.
        for _ in range(8):
            inventory = inventory or self._refresh()
            try:
                return inventory if self._hosts.refresh(*inventory) else None
            except host_registry.InventoryChanged:
                inventory = None

    def _host_inventory(self, peer, *, host=False):
        if self._dev or len(peer) != 3:
            raise PermissionError
        inventory = self._refresh_hosts()
        pin = peer[2]
        if not inventory:
            raise RuntimeError("Invalid desktop host registry")
        if pin not in (self._hosts.rows if host else self._peers):
            raise PermissionError
        return inventory

    def host_directory(self, peer, statuses, *, stats_headers=None):
        with self._lock:
            self._host_inventory(peer)
            if stats_headers is not None:
                _check_token(stats_headers, self._tokens[peer[2]])
            return self._hosts.directory(self._peers[peer[2]], statuses, stats=stats_headers is not None)

    def host_stats(self, peer, headers, request):
        with self._lock:
            self._host_inventory(peer, host=True)
            _check_token(headers, self._hosts.tokens[peer[2]])
            return self._hosts.publish_stats(peer[2], request)

    def host_file_pair(self, peer, device, headers, ref):
        """Revalidate the exact registration and both pins on each side of a file offer."""
        with self._lock:
            host = hosts.is_host(device)
            self._host_inventory(peer, host=host)
            pin = peer[2]
            if host:
                _check_token(headers, self._hosts.tokens[pin])
                if self._hosts.refs[pin] == ref and ref.device_id == device:
                    self._hosts.identify(pin, seen=True)
                    return self._hosts.rows[pin]["sponsor"]["fingerprint"], pin
            else:
                _check_token(headers, self._tokens[pin])
                owner = self._peers[pin]
                if owner["id"] == device:
                    target = self._hosts.target(owner, ref)
                    if target:
                        return pin, target
            raise PermissionError

    def linux_file_pair(self, peer, device, headers, ref):
        """The two live mTLS identities of exactly this viewer and its own sponsor."""
        if (self._dev or len(peer) != 3 or device not in (*hosts.PLATFORMS, "linux")
                or type(ref) is not LinuxFileRef):
            raise PermissionError
        with self._lock:
            if self.identify(peer, seen=True) != device:
                raise PermissionError
            pins = self._linux.file_pair(self._peers, ref.binding)
            viewer = device == "linux"
            if peer[2] != pins[1 if viewer else 0]:
                raise PermissionError
            _check_token(headers, self._linux.token if viewer else self._tokens[peer[2]])
            return pins

    def expire_host_stats(self):
        if not self._dev and self._lock.acquire(blocking=False):
            try:
                self._hosts.expire_stats()
            finally:
                self._lock.release()

    def host_view(self, peer):
        with self._lock:
            self._host_inventory(peer, host=True)
            return self._hosts.view(peer[2])

    def host_invite(self, peer, req):
        with self._lock:
            self._host_inventory(peer)
            return self._hosts.invite(self._peers[peer[2]], req)

    def host_target(self, owner_pin, owner_id, ref):
        """Resolve only the exact, currently authorized owner/host pair."""
        if (self._dev or not setup._matches(setup._PIN, owner_pin)
                or owner_id not in hosts.PLATFORMS or not isinstance(ref, hosts.DeviceRef)):
            return None
        with self._lock:
            if not self._refresh_hosts():
                return None
            owner = self._peers.get(owner_pin)
            if owner and owner["id"] == owner_id:
                return self._hosts.target(owner, ref)

    def host_revoke(self, peer, req, *, self_socket=None):
        ref = hosts.DeviceRef.read(req)
        if set(req) != {"deviceId", "registrationBinding", "confirm"} or req["confirm"] is not True:
            raise ValueError("设备解绑请求无效")
        with self._lock:
            snapshot, config = self._host_inventory(peer, host=self_socket is not None)
            if self_socket is None:
                pin = self._hosts.target(self._peers[peer[2]], ref)
                if pin is None:
                    return None
            else:
                pin = peer[2]
                if self_socket not in self._connections.get(pin, ()):
                    raise PermissionError
                if self._hosts.refs[pin] != ref:
                    return None
                # Keep only the current one-shot HTTP reply alive. The stream
                # and every other connection are invalidated immediately.
                self._self_replies.add(self_socket)
            row = self._hosts.rows[pin]
        removed = False
        try:
            removed = self._hosts.revoke(snapshot, config, row)
            if removed:
                return ref.device_id, pin
        finally:
            with self._lock:
                if removed:
                    self._hosts.removed(row)
                else:
                    # A concurrent revoke or failed directory fsync can
                    # leave the row gone even without a successful receipt.
                    with suppress(PermissionError):
                        self._refresh_hosts()
                self._self_replies.discard(self_socket)

    def linux_status(self, peer):
        return self.linux_manage(peer, {"action": "status"})

    def linux_manage(self, peer, request, *, files=False):
        """Only an existing full desktop registration may sponsor or revoke."""
        if self._dev:
            raise PermissionError
        with self._lock:
            snapshot, _ = self._refresh()
            if len(peer) < 3 or peer[2] not in self._peers:
                raise PermissionError
            if not isinstance(request, dict) or request.get("action") != "revoke":
                result = self._linux.manage(self._peers[peer[2]], request, self._peers)
                if files and request == {"action": "status"}:
                    result.update(self._linux.file_status(peer[2]))
                return result
            record = self._linux.confirm_revoke(request, self._peers)
        # Deployment or SSH enrollment may hold the directory lock. Keep
        # servicing existing desktop sessions while comparing both snapshots.
        if not record or not self._linux.revoke(snapshot, record):
            return None
        return self.linux_status(peer)

    def linux_allows(self, peer, target):
        """Revalidate both the viewer certificate and its sponsor for every call."""
        try:
            with self._lock:
                return self.identify(peer) == "linux" and target in ("server", self._linux.sponsor)
        except PermissionError:
            return False

    def linux_view(self, peer, *, files=False):
        """Do not hold the enrollment lock across the server's readiness probe."""
        from . import desktop_linux

        if self.identify(peer) != "linux":
            raise PermissionError
        ready = desktop_linux.status() == "ready"
        with self._lock:
            if self.identify(peer, seen=True) != "linux":
                raise PermissionError
            sponsor = self._linux.sponsor
            optional = self._linux.file_status(peer[2]) if files else {}
            return dict(device="linux", sponsor=sponsor, token=self._linux.token,
                        online={"server": ready, sponsor: self._online()[sponsor]}, **optional)

    def _scope(self, device, entry):
        fields = ["Jarvis Desktop 2", self._server, device, entry["install"], entry["fingerprint"]]
        return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()

    def resource_identity(self, device):
        """A stable, non-authorizing identifier for a currently enrolled peer."""
        if self._dev:
            return ""
        with self._lock:
            self._refresh()
            for entry in self._peers.values():
                if entry["id"] == device:
                    return protocol.binding(self._scope(device, entry))
        return ""

    def authorize(self, peer, headers, *, write=False):
        host = _one(headers, "Host") or ""
        if self._dev:
            if host != self._host:
                raise PermissionError
        elif not _HOST.fullmatch(host) or not host.endswith(f":{self._port}"):
            raise PermissionError
        for name in headers.keys():
            key = name.lower().replace("_", "-")
            if key in _FORWARDED or key.startswith(("x-forwarded", "x-original-")):
                raise PermissionError
        base = ("http://" if self._dev else "https://") + host
        origin, referer = _one(headers, "Origin"), _one(headers, "Referer")
        if ((write or origin is not None) and origin != base
                or referer is not None and not referer.startswith(base + "/")
                or _one(headers, "Sec-Fetch-Site") not in (None, "none", "same-origin")):
            raise PermissionError
        device = self.identify(peer, seen=True)
        if write:
            _check_token(headers, self.token(device, peer))
        return device

    def _online(self):
        cutoff = time.monotonic() - 45
        return {d["id"]: self._last.get(pin, float("-inf")) > cutoff
                for pin, d in self._peers.items()}

    def online(self):
        with self._lock:
            self._refresh()
            return self._online()

    def registration(self, device):
        """Internal certificate pin for a desktop offer, including a waiting one."""
        with self._lock:
            self._refresh()
            return next((pin for pin, d in self._peers.items() if d["id"] == device), None)

    def _binding(self, owner, target):
        # A role or an installation ID can be reused after pairing again.
        # Bind the confirmation to both exact registrations on this server.
        fields = ["Jarvis Pair 1", self._server, owner, target]
        return hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def desktop_target(self, owner_pin, owner_id, target_id, binding):
        """Resolve the selected pair and its exact target pin in a single snapshot."""
        if (self._dev or not setup._matches(setup._PIN, owner_pin)
                or owner_id not in ("windows", "mac") or target_id not in ("windows", "mac")
                or owner_id == target_id or not setup._matches(setup._PIN, binding)):
            return None
        with self._lock:
            self._refresh()
            owner = self._peers.get(owner_pin)
            if not owner or owner["id"] != owner_id:
                return None
            for pin, target in self._peers.items():
                if target["id"] == target_id and secrets.compare_digest(self._binding(owner, target), binding):
                    return pin
            return None

    def paired_device(self, peer):
        if self._dev:
            return None
        with self._lock:
            if self.identify(peer) not in setup.SYSTEMS:
                raise PermissionError
            for pin, target in self._peers.items():
                if pin != peer[2]:
                    return dict(id=target["id"], binding=self._binding(self._peers[peer[2]], target))
            return None

    def presence(self, peer):
        """Use one inventory snapshot for both presence and the confirmation binding."""
        with self._lock:
            paired = self.paired_device(peer)
            return dict(online=self._online(), pairedDevice=paired)

    def revoke(self, peer, request):
        """Return the removed pin for local cleanup, or None for a stale confirmation."""
        if (self._dev or not isinstance(request, dict) or set(request) != {"id", "binding"}
                or request["id"] not in ("mac", "windows") or not isinstance(request["binding"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", request["binding"])):
            raise ValueError("设备解绑请求无效")
        with self._lock:
            original, config = self._refresh()
            if len(peer) < 3 or peer[2] not in self._peers:
                raise PermissionError
            owner = self._peers[peer[2]]
            if request["id"] == owner["id"]:
                raise ValueError("不能解绑当前设备")
            devices = config["devices"]
            target = next((d for d in devices if d["id"] == request["id"]), None)
            if not target or not secrets.compare_digest(request["binding"], self._binding(owner, target)):
                return None
            config["devices"] = [d for d in devices if d != target]
            # The setup writer compares the complete snapshot under its
            # directory lock, including changes from local SSH enrollment.
            try:
                setup.save(self._path, original, config, quiet=True)
            except RuntimeError:
                if self._refresh()[0] != original:
                    return None
                raise
            self._replace({d["fingerprint"]: d for d in config["devices"]})
            return target["fingerprint"]

    def invite(self, peer, request):
        """One outstanding invitation, revocable by its issuer and lost on restart."""
        if self._dev or not isinstance(request, dict):
            raise ValueError("无法配对设备")
        with self._lock:
            owner = self.identify(peer)
            if owner not in setup.SYSTEMS:
                raise PermissionError
            invite = self._invitation
            issuing = self._issuing
            role = "mac" if owner == "windows" else "windows"
            occupied = any(d["id"] == role for d in self._peers.values())
            if request.get("action") == "cancel" and set(request) == {"action", "id"}:
                if not isinstance(request["id"], str) or not re.fullmatch("[0-9a-f]{32}", request["id"]):
                    raise ValueError("配对请求无效")
                if occupied:
                    return None
                if issuing and (issuing.owner, issuing.tag) == (peer[2], request["id"]):
                    if not issuing.cancel():
                        raise PairingInProgress
                    self._issuing = None
                if invite and invite[0] == peer[2] and invite[1] == request["id"]:
                    self._invitation = None
                return {"ok": True}
            if request != {"action": "create"}:
                raise ValueError("配对请求无效")
            if occupied:
                return None
            if issuing:
                raise PairingInProgress
            # Generating a new invitation invalidates any unconsumed copy.
            tag, code = secrets.token_hex(16), secrets.token_urlsafe(32)
            self._invitation = (peer[2], tag, role, time.monotonic() + _LIFETIME,
                                hashlib.sha256(code.encode()).digest())
            return dict(id=tag, ttl=_LIFETIME, secret=code, server=self._server, role=role)

    def _redeem(self, data):
        if self._dev or not isinstance(data, dict):
            raise ValueError
        secret = data.get("secret")
        if not isinstance(secret, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", secret):
            raise ValueError
        digest = hashlib.sha256(secret.encode()).digest()
        if data.get("id") == "host":
            if (set(data) != {"v", "id", "platform", "install", "secret"}
                    or type(data["v"]) is not int or data["v"] != 1
                    or data["platform"] not in hosts.PLATFORMS
                    or not setup._matches(setup._INSTALL, data["install"])):
                raise ValueError
            with self._lock:
                inventory = self._refresh_hosts()
                if not inventory:
                    raise PermissionError
                claim = self._hosts.consume(data["platform"], digest)
            try:
                return self._hosts.issue(*inventory, claim, data["install"])
            finally:
                with self._lock:
                    self._hosts.done(claim)
        if set(data) != {"id", "install", "secret"}:
            raise ValueError
        data = dict(id=data["id"], install=data["install"])
        if data["id"] == "linux":
            with self._lock:
                snapshot, _ = self._refresh()
                claim = self._linux.consume(self._peers, data["install"], digest)
            try:
                return self._linux.issue(snapshot, claim, data["install"])
            finally:
                with self._lock:
                    self._linux.issuing = None
        with self._lock:
            self._refresh()
            invite = self._invitation
            if (not invite or invite[2] != data["id"] or time.monotonic() >= invite[3]
                    or not secrets.compare_digest(digest, invite[4])):
                raise PermissionError
            self._invitation = None
            self._issuing = claim = _Issuance(invite[0], invite[1], invite[3])
        try:
            return setup.enroll(self._path, data, approver=claim.owner, before_commit=claim.before_commit)
        finally:
            with self._lock:
                if self._issuing is claim:
                    self._issuing = None

    def _pair(self, sock):
        deadline = time.monotonic() + 5
        size, = struct.unpack("!I", _read(sock, 4, deadline))
        if not 0 < size <= 512:
            return
        raw = _read(sock, size, deadline)
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=setup._unique)
            reply = self._redeem(data)
        except (TypeError, KeyError, ValueError, RuntimeError, OSError, RecursionError):
            reply = {"ok": False}
        encoded = json.dumps(reply, separators=(",", ":")).encode()
        if len(encoded) <= 16384:
            sock.settimeout(5)
            sock.sendall(struct.pack("!I", len(encoded)) + encoded)
