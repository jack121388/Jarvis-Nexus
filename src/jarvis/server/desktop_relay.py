"""Broker authenticated CrossDesk signaling for one approved pair.

Keep invitations only in memory. A username, a screen name or a green
presence indicator never authorizes sharing. Both sockets must pass Gate.
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
from functools import partial
import re
import secrets
import select
import socket
import threading
import time

from .. import remote
from ..link import hosts, secure
from . import desktop_linux
from .values import require, validate_request_id


_PEERS = ("mac", "windows")
_VIEWERS = (*_PEERS, "linux")
_WAIT = 45
# A visible prompt checks in every 1.7 seconds. Tolerate two missed checks.
_OFFER_LEASE = 6
# A companion only advertises the visible listener. Allow a short gap
# between successive HTTPS requests, but never treat presence as consent.
_HOST_POLL = 5
_HOST_LEASE = _HOST_POLL + 2
_HOST_WAITERS = 24
_HOST_RETRY = 3


class _Closed(Exception):
    def __init__(self, code):
        self.code = code


def _allowed(condition):
    if not condition:
        raise _Closed("protocol")


class _Peer:
    """Only one reader. Serialize pongs, forwards and terminal messages."""

    def __init__(self, sock, device, check, *, direct, ip, ice, pin):
        self.sock = sock
        self.ip = ip
        self.ice = ice
        self.device = device
        self.pin = pin
        self.check = check
        self.direct = direct
        self.lock = threading.Lock()
        self.last_rx = self.last_ping = time.monotonic()

    def write(self, packet):
        with self.lock:
            remote.send(self.sock, packet)

    def end(self, code):
        # Never hold the matching lock during socket IO.
        with suppress(OSError, ValueError):
            self.write(remote.message("end", code=code))

    def read(self, delay, stop, *, prompt=None):
        def check():
            if stop.is_set():
                # The caller preserves the first recorded terminal reason.
                raise _Closed("ended")
            if prompt:
                prompt()
            now = time.monotonic()
            if now - self.last_rx >= 12:
                raise _Closed("timeout")
            if now - self.last_ping >= 3:
                self.write(remote.message("ping"))
                self.last_ping = now

        check()
        if not select.select([self.sock], [], [], delay)[0]:
            return None
        packet = remote.receive(self.sock, deadline=self.last_rx + 12, check=check)
        check()
        self.last_rx = time.monotonic()
        if packet.startswith(b"S"):
            return packet
        event = remote.parse(packet)
        kind = event["type"]
        if kind == "end":
            code = event.get("code")
            _allowed(len(event) == 2 and isinstance(code, str))
            raise _Closed(code if code in ("cancelled", "locked", "permission", "screen",
                                           "unready", "failed", "protocol", "network", "timeout",
                                           "unsupported", "updated", "denied") else "ended")
        _allowed(kind in ("ping", "pong") and len(event) == 1)
        if kind == "ping":
            self.write(remote.message("pong"))
        return None


def _grants(viewer, host=None):
    # Only TLS-derived peer addresses can reach the ICE issuer.
    return viewer.ice.grants(viewer.ip, host.ip if host else None)


class _Call:
    def __init__(self, viewer, target, control, target_pin, target_check=None, *, ref=None):
        self.id = None
        self.reoffer_at = 0.
        self.viewer = viewer
        self.target = target
        self.target_pin = target_pin
        self.target_check = target_check
        self.ref = ref
        self.control = control
        self.host = None
        self.deadline = time.monotonic() + _WAIT
        self.ready = threading.Event()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.reason = "ended"
        self.flow = None

    def finish(self, code):
        with self.lock:
            if not self.stop.is_set():
                self.reason = code
                self.stop.set()

    def _authorize(self):
        # Recheck at admission too. A long-poll invitation can outlive the
        # grant or registration that existed when the viewer first joined.
        for peer in (self.viewer, self.host):
            if peer and not peer.check():
                raise _Closed("denied")
        if self.target_check and self.target_check() != self.target_pin:
            raise _Closed("updated")
        if self.ref:
            self._check_prompt()
        if self.stop.is_set():
            raise _Closed(self.reason)

    def _check_prompt(self):
        if self.host is not None:
            return
        now = time.monotonic()
        remaining = self.deadline - now
        if remaining <= 0 or (self.id is None and remaining < _WAIT - 9):
            raise _Closed("timeout" if self.id else "offline")
        # A dismissed or disconnected companion must not occupy the single
        # call until the full deadline. Allow a lost poll to get a new ID,
        # but the old ID can no longer be approved during this retry window.
        if self.ref and self.reoffer_at and now >= self.reoffer_at + _HOST_RETRY:
            raise _Closed("expired")

    def revalidate(self):
        try:
            self._authorize()
        except _Closed as exc:
            self.finish(exc.code)
        except Exception:
            self.finish("denied")

    def monitor(self):
        # Keep checking both socket peers after the direct link is up.
        # A valid media path never substitutes for current authorization.
        while not self.stop.wait(2):
            self.revalidate()

    def _prepare_grants(self):
        self._authorize()
        grants = _grants(self.viewer, self.host)
        # Issuing ICE credentials reads local policy and can race revocation.
        # Recheck before sending ready or launching the managed desktop.
        self._authorize()
        return grants

    def pump(self, source, dest):
        while not self.stop.is_set():
            packet = source.read(0.25, self.stop)
            with self.lock:
                if self.stop.is_set():
                    return
                if time.monotonic() >= self.deadline and not self.flow.described:
                    raise _Closed("timeout")
                if packet is None:
                    continue
                self.flow.check(packet, incoming=source is self.host)
            dest.write(packet)

    def view(self):
        viewer = self.viewer
        viewer.write(remote.message("waiting"))
        threading.Thread(target=self.monitor, daemon=True, name="Desktop identity").start()
        if self.target == "server":
            status = desktop_linux.status()
            if status != "ready":
                raise _Closed(status)
            outgoing, incoming = self._prepare_grants()
            viewer.write(remote.message("ready", control=self.control, direct=outgoing))
            self.ready.set()
            desktop_linux.serve(viewer.sock, self.control, self.stop, direct=incoming)
            return
        while self.host is None:
            if self.stop.is_set():
                return
            if self.ref:
                # Keep observing the prompt lease even mid-packet.
                packet = viewer.read(0.15, self.stop, prompt=self._check_prompt)
            else:
                self._check_prompt()
                packet = viewer.read(0.15, self.stop)
            _allowed(packet is None)
        outgoing, incoming = self._prepare_grants()
        self.flow = remote.SignalFlow(outgoing, viewer=True)
        self.deadline = time.monotonic() + 30
        self.host.write(remote.message("ready", control=self.control, direct=incoming))
        viewer.write(remote.message("ready", control=self.control, direct=outgoing))
        self.ready.set()
        self.pump(viewer, self.host)

    def share(self, peer):
        while not self.ready.wait(0.2):
            if self.stop.is_set():
                return
            if time.monotonic() > self.deadline + 1:
                raise _Closed("timeout")
        self.pump(peer, self.viewer)


class DesktopHub:
    """One desktop call at a time. A Linux workstation can only be the viewer."""

    def __init__(self, gate):
        self.gate = gate
        self.changed = threading.Condition()
        self.call = None
        self._viewer_file = None
        self.closed = False
        self.listeners = {}
        self.seen = {}

    @contextmanager
    def viewer_file(self, pins):
        """Serialize sponsor consent with desktop calls, including other app instances."""
        with self.changed:
            call = self.call
            admitted = (not self.closed and self._viewer_file is None
                        and (call is None or call.viewer.pin not in pins and call.target_pin not in pins))
            if admitted:
                self._viewer_file = pins
        try:
            yield admitted
        finally:
            if admitted:
                with self.changed:
                    self._viewer_file = None
                    self.changed.notify_all()

    def disconnect(self, device, pin):
        """Cancel pending offers as well as joined calls for the removed certificate."""
        with self.changed:
            if self.listeners.get(device) == pin:
                del self.listeners[device]
            if device in self.seen and self.seen[device][0] == pin:
                del self.seen[device]
            call = self.call
            if call and ((call.viewer.device == device and call.viewer.pin == pin)
                         or (call.target == device and call.target_pin == pin)):
                call.finish("denied")
            elif call and call.viewer.device == "linux":
                # Removing the sponsor must also stop a call to the server.
                call.revalidate()
            self.changed.notify_all()

    def revalidate_linux(self):
        # A revoke response may race a fresh pairing. Only end the old grant.
        with self.changed:
            if self.call and self.call.viewer.device == "linux":
                self.call.revalidate()
                self.changed.notify_all()

    def close(self):
        with self.changed:
            self.closed = True
            call = self.call
            if call:
                call.finish("updated")
            self.changed.notify_all()
            if call and call.target == "server":
                # The viewer's daemon thread owns the virtual display and
                # temporary Xauthority. Wait for its cleanup before CLI exit.
                self.changed.wait_for(lambda: self.call is not call, timeout=5)

    def _pending(self, device, pin):
        c = self.call
        if not c or c.target != device or c.target_pin != pin or c.host or c.stop.is_set():
            return False
        if c.viewer.device == "linux" or c.target_check:
            c.revalidate()
        return not c.stop.is_set() and time.monotonic() < c.deadline

    def _listen(self, device, pin, deadline, *, linux=False, once=False):
        # A restarted client can leave an old long poll behind. Issuing its
        # HTTP response does not mean a prompt was displayed. Wait for a
        # check or a decision before offering again to this same device.
        while not self.closed and self.listeners.get(device) == pin:
            now = time.monotonic()
            wait = deadline - now
            if wait <= 0:
                break
            if self._pending(device, pin):
                call = self.call
                if call.viewer.device == "linux" and not linux:
                    # A legacy listener cannot consent to this kind of caller.
                    return {}
                if now >= call.reoffer_at:
                    remaining = int(call.deadline - now)
                    if remaining < 1:
                        break
                    # Invalidate any delayed decision from the old prompt.
                    # The caller's original deadline and requested mode stand.
                    call.id = secrets.token_hex(16)
                    call.reoffer_at = now + _OFFER_LEASE
                    return {"id": call.id, "from": call.viewer.device,
                            "control": call.control, "remaining": remaining}
                wait = min(wait, call.reoffer_at - now)
            if once:
                break
            self.changed.wait(wait)
        return {}

    def host_status(self):
        """Snapshot only. Gate filters by sponsor and matches the current pin."""
        with self.changed:
            if self.closed:
                return {}
            now = time.monotonic()
            active = {}
            for device, (pin, last) in tuple(self.seen.items()):
                if not hosts.is_host(device):
                    continue
                if now - last < _HOST_LEASE:
                    active[device] = pin, "listening"
                else:
                    del self.seen[device]
            call = self.call
            if call and call.ref and not call.stop.is_set():
                if call.host:
                    active[call.target] = call.target_pin, "connected"
                elif now < call.deadline and (not call.id or now < call.reoffer_at + _HOST_RETRY):
                    active[call.target] = call.target_pin, "pending"
            return active

    def host_request(self, device, req, peer):
        require(hosts.is_host(device) and isinstance(req, dict) and len(peer) == 3)
        return self._request(device, req, peer, companion=True)

    def request(self, device, req, peer):
        require(device in _PEERS and isinstance(req, dict))
        if req == {"action": "status"}:
            with self.changed:
                active = [key for key, (pin, last) in self.seen.items()
                          if key in _PEERS and time.monotonic() - last < 30
                          and self.gate.registration(key) == pin]
            return {"linux": desktop_linux.status(), "active": active}
        return self._request(device, req, peer)

    def _request(self, device, req, peer, *, companion=False):
        with self.changed:
            if not self.gate.valid(peer, device):
                raise PermissionError
            pin = peer[2]
            if req.get("action") in ("check", "decline"):
                require(set(req) == {"action", "id"} or
                        (req["action"] == "decline" and set(req) == {"action", "id", "reason"}
                         and req["reason"] in ("locked", "screen", "permission", "unready",
                                               "declined", "unsupported", "updated")))
                validate_request_id(req.get("id"))
                current = bool(self._pending(device, pin) and self.call.id == req["id"])
                if req["action"] == "check":
                    if current and companion and time.monotonic() >= self.call.reoffer_at:
                        return {"pending": False}
                    if current:
                        self.call.reoffer_at = time.monotonic() + _OFFER_LEASE
                    return {"pending": current}
                if current:
                    self.call.finish(req.get("reason", "declined"))
                    self.changed.notify_all()
                return {}
            linux = (not companion and req == {"action": "listen", "linuxViewer": 1}
                     and type(req["linuxViewer"]) is int)
            require(linux or req == {"action": "listen"})
            if self.closed or self.listeners.get(device) == pin:
                return {}
            now = time.monotonic()
            # A second poll cannot renew a visible prompt or leave a stale
            # listener behind after this call is declined or stopped.
            if (companion and self.call and self.call.target == device
                    and (self.call.host or now < self.call.reoffer_at)):
                return {}
            self.listeners[device] = pin
            self.seen[device] = pin, now
            try:
                # Leave room for primary requests. Excess listeners can still
                # collect an offer on this poll, without holding a worker.
                once = companion and sum(map(hosts.is_host, self.listeners)) > _HOST_WAITERS
                offer = self._listen(device, pin, now + (_HOST_POLL if companion else 20),
                                     linux=linux, once=once)
                if companion and offer:
                    # An outstanding prompt is not a standing listener.
                    self.seen.pop(device, None)
                return offer
            finally:
                if self.listeners.get(device) == pin:
                    del self.listeners[device]

    def _join_companion(self, peer, req, ref):
        # Under self.changed. Neither platform nor a display name is a target.
        if req["role"] == "viewer":
            target_check = partial(self.gate.host_target, peer.pin, peer.device, ref)
            pin = target_check()
            if pin is None:
                raise _Closed("updated")
            if self.call:
                raise _Closed("busy")
            listener = self.seen.get(ref.device_id)
            if not listener or listener[0] != pin or time.monotonic() - listener[1] >= _HOST_LEASE:
                raise _Closed("offline")
            self.call = _Call(peer, ref.device_id, False, pin, target_check, ref=ref)
            self.changed.notify_all()
        else:
            if (not self._pending(peer.device, peer.pin) or self.call.ref != ref
                    or self.call.id != req["id"] or time.monotonic() >= self.call.reoffer_at):
                raise _Closed("superseded")
            self.call.host = peer
        return self.call

    def _join(self, peer, req, *, ref=None):
        with self.changed:
            if self.closed:
                raise _Closed("updated")
            if not peer.check():
                raise _Closed("denied")
            if self._viewer_file and peer.pin in self._viewer_file:
                raise _Closed("busy")
            if ref is not None:
                return self._join_companion(peer, req, ref)
            _allowed(type(req.get("control")) is bool)
            if req.get("role") == "viewer":
                target = req.get("target")
                bound = "targetBinding" in req
                _allowed(peer.device in _VIEWERS and len(req) == (4 if bound else 3)
                         and target in (*_PEERS, "server") and target != peer.device)
                if bound:
                    binding = req["targetBinding"]
                    _allowed(peer.device in _PEERS and target in _PEERS and isinstance(binding, str)
                             and re.fullmatch("[0-9a-f]{64}", binding))
                if not peer.direct:
                    raise _Closed("updated")
                if self.call:
                    raise _Closed("busy")
                target_pin = target_check = None
                if bound:
                    # A fresh lookup by role after checking the binding could
                    # select a new enrollment. Keep only the pin checked here.
                    target_check = partial(self.gate.desktop_target, peer.pin, peer.device, target, binding)
                    target_pin = target_check()
                    if target_pin is None:
                        raise _Closed("updated")
                elif target != "server":
                    # Legacy viewers and the separately sponsored Linux viewer
                    # keep their original wire and exact pending-offer pin.
                    target_pin = self.gate.registration(target)
                    if target_pin is None:
                        raise _Closed("offline")
                if self._viewer_file and target_pin in self._viewer_file:
                    raise _Closed("busy")
                self.call = _Call(peer, target, req["control"], target_pin, target_check)
                self.changed.notify_all()
            else:
                _allowed(peer.device in _PEERS and req.get("role") == "host")
                validate_request_id(req.get("id"))
                if not self._pending(peer.device, peer.pin) or self.call.id != req["id"]:
                    raise _Closed("superseded")
                if self.call.viewer.device == "linux":
                    _allowed(len(req) == 4 and req.get("viewer") == "linux")
                else:
                    _allowed(len(req) == 3)
                if not peer.direct:
                    # Only a current offer to this host may end the caller's
                    # wait. A late response to an obsolete offer is harmless.
                    self.call.finish("updated")
                    self.changed.notify_all()
                    raise _Closed("updated")
                _allowed(self.call.control or not req["control"])
                self.call.control = req["control"]
                self.call.host = peer
            return self.call

    def host_stream(self, handler, device, req):
        ref = hosts.validate_stream(req)
        require(len(handler.client_address) == 3
                and (device in _PEERS if req["role"] == "viewer" else device == ref.device_id))
        return self._stream(handler, device, req, ref)

    def stream(self, handler, device, req):
        require(device in _VIEWERS and isinstance(req, dict))
        return self._stream(handler, device, req, None)

    def _stream(self, handler, device, req, ref):
        protocol = "Jarvis-Desktop/2" if ref else "Jarvis-Desktop/1"
        require(handler.request_version == "HTTP/1.1"
                and handler.headers.get_all("Connection", []) == ["Upgrade"]
                and handler.headers.get_all("Upgrade", []) == [protocol])
        ip = handler.client_address[0]
        require(ip == handler.connection.getpeername()[0])
        direct = handler.headers.get_all(remote.DIRECT_HEADER, []) == [remote.DIRECT_CAPABILITY]
        if ref:
            require(direct)
        if device == "linux":
            # Deny a host role, a second target or an old transport before 101.
            require(direct and len(handler.client_address) == 3 and req.get("role") == "viewer"
                    and set(req) == {"role", "target", "control"} and type(req["control"]) is bool
                    and req["target"] in (*_PEERS, "server"))
            if not self.gate.linux_allows(handler.client_address, req["target"]):
                return handler.respond({"error": "设备未授权或连接已更新，请重新连接"}, code=403)
        # A standing grant is local to one approved device registration. Check
        # it against the current gate, including when enrollment changed while
        # an old HTTP listener was waiting.
        scope = None
        if "scope" in req:
            require(req.get("role") == "host" and isinstance(req["scope"], str) and len(req["scope"]) == 64)
            req = req.copy()
            scope = req.pop("scope")

        def authorized():
            gate = handler.server.gate
            return (gate.authorize(handler.client_address, handler.headers, write=True) == device
                    and (device != "linux" or gate.linux_allows(handler.client_address, req["target"]))
                    and (scope is None or scope == gate.desktop_scope(device, handler.client_address)))

        handler.close_connection = True
        handler._responding = True
        handler.connection.settimeout(10)
        handler.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        handler.send_response(101, "Switching Protocols")
        handler.send_header("Connection", "Upgrade")
        handler.send_header("Upgrade", protocol)
        handler.send_header(remote.DIRECT_HEADER, remote.DIRECT_CAPABILITY)
        handler.end_headers()
        handler.wfile.flush()
        peer = _Peer(secure.bridge(handler.connection), device, authorized,
                     direct=direct, ip=ip, ice=handler.server.ice, pin=handler.client_address[2])
        call, code = None, "ended"
        try:
            peer.sock.settimeout(10)
            if not ref and direct and req.get("role") == "host" and scope is None:
                raise _Closed("denied")
            call = self._join(peer, req, ref=ref)
            if call.viewer is peer:
                call.view()
            else:
                call.share(peer)
        except _Closed as exc:
            code = exc.code
        except PermissionError:
            code = "denied"
        except TimeoutError:
            code = "timeout"
        except (EOFError, OSError):
            code = "network"
        except ValueError:
            code = "protocol"
        except Exception:
            code = "failed"
        finally:
            if call:
                call.finish(code)
                code = call.reason
                if call.viewer is peer:
                    with self.changed:
                        if self.call is call:
                            self.call = None
                        self.changed.notify_all()
            if not (call and call.target == "server" and call.ready.is_set() and code == "ended"):
                peer.end(code)
            secure.finish(peer.sock)
