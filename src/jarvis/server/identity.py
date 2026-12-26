"""Authenticate a direct HTTP connection from one of the owner's Tailscale devices."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import secrets
import subprocess
import threading
import time
from dataclasses import dataclass
from http.client import HTTPMessage


_TAILNETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
_FORWARDED = {"forwarded", "via", "x-real-ip", "x-client-ip", "true-client-ip", "cf-connecting-ip"}


def _address(value: str, dev: bool = False) -> str:
    ip = ipaddress.ip_address(value)
    allowed = ip.is_loopback if dev else any(ip in net for net in _TAILNETS)
    if not allowed or str(ip) != value or "%" in value:
        raise ValueError("Unexpected bind or peer address")
    return value


def _query(*args: str) -> dict:
    """Read only the local CLI. Never pass its raw output or errors to HTTP clients."""
    try:
        result = subprocess.run(
            ["tailscale", *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=3, check=False,
        )
        data = json.loads(result.stdout) if result.returncode == 0 else None
        return data if isinstance(data, dict) else {}
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        return {}


def _one(headers: HTTPMessage, name: str) -> str | None:
    values = headers.get_all(name, [])
    if len(values) > 1:
        raise PermissionError
    return values[0] if values else None


@dataclass(frozen=True)
class _Device:
    id: str
    ip: str
    node: str
    user: str

    def verify(self) -> bool:
        result = _query("whois", "--json", self.ip)
        node = result.get("Node")
        profile = result.get("UserProfile")
        if not isinstance(node, dict) or not isinstance(profile, dict):
            return False
        addresses = node.get("Addresses")
        prefix = "/128" if ":" in self.ip else "/32"
        return (
            node.get("StableID") == self.node
            and str(profile.get("ID")) == self.user
            # Existing Linux peers can omit this field. An explicit false or null fails.
            and node.get("MachineAuthorized", True) is True
            and str(node.get("User", self.user)) == self.user
            and not node.get("Expired")
            and isinstance(addresses, list)
            and self.ip + prefix in addresses
        )

    def online(self, peer: dict) -> bool:
        ips = peer.get("TailscaleIPs")
        return (
            peer.get("ID") == self.node
            and str(peer.get("UserID")) == self.user
            and isinstance(ips, list) and self.ip in ips
            and peer.get("Online") is True
            and not peer.get("Expired")
        )


class UnknownPeer(PermissionError):
    """A direct request passed the header checks, but its IP is not enrolled."""


class Gate:
    """Pass the actual socket peer IP on each request."""

    def __init__(self, host: str, devices: list[dict], *, dev: bool = False):
        address, _, port = host.rpartition(":")
        literal = address[1:-1] if address.startswith("[") and address.endswith("]") else address
        _address(literal, dev)
        expected = f"[{literal}]" if ":" in literal else literal
        if address != expected or not port.isascii() or not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError("Expected a literal IP and port")
        if not dev and not devices:
            raise ValueError("No devices configured")

        self._host = host
        self._origin = "http://" + host
        self._dev = dev
        self._peers: dict[str, _Device] = {}
        seen_ids, seen_nodes = set(), set()
        for entry in devices:
            peer = _Device(entry["id"], _address(entry["ip"]), entry["node"], str(entry["user"]))
            if (
                peer.id not in {"windows", "mac"} or not isinstance(peer.node, str) or not peer.node
                or not peer.user.isascii() or not peer.user.isdigit() or int(peer.user) == 0
                or peer.ip == literal or peer.ip in self._peers
                or peer.id in seen_ids or peer.node in seen_nodes
            ):
                raise ValueError("Invalid or duplicate device")
            self._peers[peer.ip] = peer
            seen_ids.add(peer.id)
            seen_nodes.add(peer.node)
        self._tokens = {key: secrets.token_urlsafe(32) for key in ({"dev"} if dev else seen_ids)}
        self._valid_until = {}
        self._locks = {key: threading.Lock() for key in seen_ids}
        self._online_lock = threading.Lock()
        self._online_until = 0.0
        self._online = dict.fromkeys(seen_ids, False)

    def with_enrollment(self, config: dict, ip: str) -> tuple[Gate, _Device]:
        """Build a candidate without changing the gate used by ongoing requests."""
        host = f"{config['ip']}:{config['port']}"
        if (self._dev or host != self._host or type(config["port"]) is not int
                or not isinstance(config["devices"], list) or ip in self._peers):
            raise PermissionError
        candidate = Gate(host, config["devices"])
        if (set(candidate._peers) != set(self._peers) | {ip}
                or any(candidate._peers[key] != peer for key, peer in self._peers.items())):
            raise PermissionError
        candidate._tokens.update(self._tokens)
        return candidate, candidate._peers[ip]

    def token(self, device_id: str) -> str:
        if device_id not in self._tokens:
            raise PermissionError
        return self._tokens[device_id]

    def desktop_scope(self, device_id: str) -> str:
        """A non-secret name for this device's approved management group.

        A new registration under the same owner can be added after setup.
        A different owner, a different local node or another server requires
        its own local grant. The name is never accepted as authentication.
        """
        if self._dev:
            return ""
        local = next((p for p in self._peers.values() if p.id == device_id), None)
        if local is None:
            return ""
        other_owners = sorted((p.id, p.node, p.user) for p in self._peers.values()
                              if p.user != local.user)
        group = ["Jarvis Desktop 1", self._host, local.id, local.node, local.user, other_owners]
        return hashlib.sha256(json.dumps(group, separators=(",", ":")).encode()).hexdigest()

    def authorize(self, ip: str, headers: HTTPMessage, *, write: bool = False) -> str:
        if _one(headers, "Host") != self._host:
            raise PermissionError
        for name in headers.keys():
            key = name.lower().replace("_", "-")
            if key in _FORWARDED or key.startswith(("x-forwarded", "x-original-")):
                raise PermissionError
        origin = _one(headers, "Origin")
        referer = _one(headers, "Referer")
        if (write or origin is not None) and origin != self._origin:
            raise PermissionError
        if referer is not None and not referer.startswith(self._origin + "/"):
            raise PermissionError
        if _one(headers, "Sec-Fetch-Site") not in (None, "none", "same-origin"):
            raise PermissionError

        peer = self._peers.get(ip)
        if self._dev:
            try:
                _address(ip, dev=True)
            except ValueError:
                raise PermissionError from None
            device_id = "dev"
        elif peer:
            device_id = peer.id
        else:
            try:
                _address(ip)
            except ValueError:
                raise PermissionError from None
            raise UnknownPeer

        if write:
            supplied = _one(headers, "X-Jarvis-Token") or ""
            if not supplied.isascii() or not secrets.compare_digest(supplied, self.token(device_id)):
                raise PermissionError

        if not self._dev:
            with self._locks[device_id]:
                now = time.monotonic()
                if now >= self._valid_until.get(device_id, 0.0):
                    if not peer.verify():
                        raise PermissionError
                    self._valid_until[device_id] = now + 20
        return device_id

    def online(self) -> dict[str, bool]:
        """Presence is cosmetic. It never authenticates a request."""
        with self._online_lock:
            now = time.monotonic()
            if not self._dev and now >= self._online_until:
                status = _query("status", "--json")
                peers = status.get("Peer")
                if status.get("BackendState") != "Running" or not isinstance(peers, dict):
                    peers = {}
                self._online = {
                    p.id: any(p.online(q) for q in peers.values() if isinstance(q, dict))
                    for p in self._peers.values()
                }
                self._online_until = now + 5
            return self._online.copy()
