"""Rendezvous and ICE signaling for a single, explicitly accepted file.

File bytes use a separate data-only CrossDesk peer. These sockets never
accept file data, resource operations, paths or remote desktop controls.
"""
from __future__ import annotations

from contextlib import suppress
import re
import secrets
import select
import socket
import threading
import time

from .. import remote
from ..link import hosts, secure
from ..link.file_offer import FLOW_HEADER, FLOW_VERSION, LinuxFileRef, Offer
from .values import require


FILE_ROUTE = "/api/desktop/v2/file"
_UPGRADE = "Jarvis-File/1"
_MAX_PAIRS = 8  # At most 16 of the API server's 80 request slots.
_WAIT, _REVIEW, _SETUP, _TRANSFER = 90, 120, 35, 3600


class _End(Exception):
    def __init__(self, code):
        self.code = code


class _Side:
    def __init__(self, handler, device, request, gate):
        require(isinstance(request, dict))
        if request.get("deviceId") == "linux":
            if device not in (*hosts.PLATFORMS, "linux"):
                raise PermissionError
            self.ref = LinuxFileRef(request.get("registrationBinding"))
            self.host = device == "linux"
        else:
            if device == "linux":
                raise PermissionError
            self.ref = hosts.DeviceRef.read(request)
            self.host = hosts.is_host(device)
        self.offer = None
        if request.get("role") == "send":
            require(len(request) == 4)
            self.offer = Offer.read(request.get("offer"))
        else:
            require(request.get("role") == "receive" and len(request) == 3)
        self.address = handler.client_address
        self.device, self.headers, self.gate = device, handler.headers, gate
        flow = self.headers.get_all(FLOW_HEADER, [])
        require(flow in ([], [str(FLOW_VERSION)]))
        self.flow = bool(flow)
        self.pins = self.identity()
        self.sock = None
        self.seen = time.monotonic()

    def identity(self):
        if type(self.ref) is LinuxFileRef:
            return self.gate.linux_file_pair(self.address, self.device, self.headers, self.ref)
        return self.gate.host_file_pair(self.address, self.device, self.headers, self.ref)

    def send(self, kind, **fields):
        remote.send(self.sock, remote.message(kind, **fields))

    def end(self, code):
        with suppress(OSError):
            self.sock.settimeout(.5)
            self.send("end", code=code)


class _Pair:
    """One owner thread reads both sockets. The joining handler only waits."""

    def __init__(self, first, closing):
        self.first, self.second = first, None
        self.done = threading.Event()
        self.closing = closing
        self.check_at = 0.
        self._limit(_WAIT)

    def _limit(self, seconds):
        self.start, self.wall, self.limit = time.monotonic(), time.time(), seconds

    def _elapsed(self):
        return max(time.monotonic() - self.start, abs(time.time() - self.wall))

    def _check(self, *, force=False):
        if self.closing.is_set():
            raise _End("updated")
        if self._elapsed() >= self.limit:
            raise _End("expired")
        now = time.monotonic()
        for side in (self.first, self.second):
            if side is not None:
                if now - side.seen >= 14:
                    raise _End("timeout")
                if (force or now >= self.check_at) and side.identity() != side.pins:
                    raise _End("updated")
        if force or now >= self.check_at:
            if self.closing.is_set() or self._elapsed() >= self.limit:
                raise _End("expired")
            self.check_at = now + 1

    def _read(self, sides):
        self._check()
        ready = select.select([s.sock for s in sides], [], [], .2)[0]
        for side in sides:
            if side.sock not in ready:
                continue
            packet = remote.receive(side.sock, deadline=time.monotonic() + 4, check=self._check)
            self._check()
            side.seen = time.monotonic()
            if packet.startswith(b"S"):
                yield side, packet
                continue
            event = remote.parse(packet)
            if event == {"type": "ping"}:
                side.send("pong")
            elif event == {"type": "end", "code": "cancelled"}:
                raise _End("cancelled")
            else:
                yield side, event

    def run(self, ice):
        while self.second is None:
            for _ in self._read((self.first,)):
                raise _End("protocol")
        self._check(force=True)
        sides = (self.first, self.second) if self.first.offer else (self.second, self.first)
        sender, receiver = sides
        tag = secrets.token_hex(16)
        self._limit(_REVIEW)
        for side in sides:
            side.send("waiting", id=tag, offer=sender.offer.fields())
        accepted = False
        while not accepted:
            for side, event in self._read(sides):
                if side is not receiver or not isinstance(event, dict):
                    raise _End("protocol")
                if event == {"type": "end", "code": "declined"}:
                    raise _End("declined")
                if (set(event) != {"type", "id", "confirm"} or event["type"] != "ready"
                        or event["id"] != tag or event["confirm"] is not True):
                    raise _End("protocol")
                accepted = True
        self._check(force=True)
        grants = ice.grants(sender.address[0], receiver.address[0], data_only=True, sibling=True)
        flow = remote.SignalFlow(grants[0], viewer=True)
        # The invitation, both tokens and the pair must survive the ICE policy read.
        self._check(force=True)
        self._limit(_TRANSFER)
        # The upgrade echo confirms server support only. Both authenticated
        # requests must opt in before either side can switch the byte stream.
        options = {"flow": FLOW_VERSION} if sender.flow and receiver.flow else {}
        for side, direct in zip(sides, grants):
            side.send("ready", id=tag, direct=direct, **options)
        checking = sender
        while True:
            if not flow.described and self._elapsed() >= _SETUP:
                raise _End("timeout")
            for side, packet in self._read(sides):
                if isinstance(packet, bytes):
                    flow.check(packet, incoming=side is receiver)
                    remote.send(receiver.sock if side is sender else sender.sock, packet)
                    continue
                if packet == {"type": "end", "code": "ended"}:
                    raise _End("ended")
                # One fresh, ordered check by each side, after receiving the
                # bytes and immediately before authorizing the final rename.
                nonce = packet.get("id")
                if (not flow.described or side is not checking or packet.get("type") != "ping"
                        or len(packet) != 2 or not isinstance(nonce, str)
                        or not re.fullmatch("[0-9a-f]{32}", nonce)):
                    raise _End("protocol")
                self._check(force=True)
                side.send("pong", id=nonce)
                checking = receiver if side is sender else None


class HostFiles:
    """One ephemeral offer per registration. No persistent or offline queue."""

    def __init__(self, gate):
        self._gate = gate
        self._pairs = {}
        self._lock = threading.Lock()
        self._closing = threading.Event()

    def close(self):
        self._closing.set()
        with self._lock:
            for pair in self._pairs.values():
                for side in (pair.first, pair.second):
                    if side is not None:
                        with suppress(OSError):
                            side.sock.shutdown(socket.SHUT_RDWR)

    def _join(self, side):
        with self._lock:
            if self._closing.is_set():
                raise _End("updated")
            pair = self._pairs.get(side.ref)
            if pair is None:
                if len(self._pairs) >= _MAX_PAIRS:
                    raise _End("busy")
                self._pairs[side.ref] = pair = _Pair(side, self._closing)
            elif (pair.second or pair.first.host == side.host or pair.first.pins != side.pins
                  or bool(pair.first.offer) == bool(side.offer)):
                raise _End("busy")
            else:
                pair.second = side
            return pair

    def _serve(self, side, ice):
        try:
            side.send("waiting")
            pair = self._join(side)
        except _End as exc:
            side.end(exc.code)
            return
        if pair.first is not side:
            pair.done.wait()
            return
        code = "failed"
        try:
            pair.run(ice)
        except _End as exc:
            code = exc.code
        except PermissionError:
            code = "denied"
        except TimeoutError:
            code = "timeout"
        except (OSError, EOFError):
            code = "network"
        except (ValueError, TypeError, KeyError):
            code = "protocol"
        finally:
            with self._lock:
                self._pairs.pop(side.ref, None)
            try:
                if pair.second:
                    pair.second.end(code)
                side.end(code)
            finally:
                pair.done.set()

    def stream(self, handler, device, request):
        headers = handler.headers
        require(handler.request_version == "HTTP/1.1"
                and headers.get_all("Connection", []) == ["Upgrade"]
                and headers.get_all("Upgrade", []) == [_UPGRADE]
                and headers.get_all(remote.DIRECT_HEADER, []) == [remote.DIRECT_CAPABILITY]
                and len(headers.get_all("Content-Type", [])) == 1 and "Content-Encoding" not in headers
                and handler.connection.getpeername()[0] == handler.client_address[0])
        try:
            side = _Side(handler, device, request, self._gate)
        except PermissionError:
            return handler.respond({"error": "设备未授权或连接已更新，请重新连接"}, code=403)
        handler.close_connection = handler._responding = True
        handler.connection.settimeout(10)
        handler.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        handler.send_response(101, "Switching Protocols")
        handler.send_header("Connection", "Upgrade")
        handler.send_header("Upgrade", _UPGRADE)
        handler.send_header(remote.DIRECT_HEADER, remote.DIRECT_CAPABILITY)
        if side.flow:
            handler.send_header(FLOW_HEADER, str(FLOW_VERSION))
        handler.end_headers()
        handler.wfile.flush()
        try:
            side.sock = secure.bridge(handler.connection)
            side.sock.settimeout(4)
            if type(side.ref) is LinuxFileRef and not side.host:
                # A viewer alone must not be able to block its sponsor's desktop.
                with handler.server.desktops.viewer_file(side.pins) as admitted:
                    if not admitted:
                        return side.end("busy")
                    self._serve(side, handler.server.ice)
            else:
                self._serve(side, handler.server.ice)
        except (OSError, EOFError, ValueError, RuntimeError):
            # Only an authenticated protocol frame may follow a successful 101.
            pass
        finally:
            if side.sock is not None:
                secure.finish(side.sock)
