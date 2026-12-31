"""Background authenticated MiniRTC link for this desktop session."""
from __future__ import annotations

from contextlib import suppress
import logging
import re
import socket
import threading
import time
from urllib.parse import urlsplit

from ... import crossdesk, remote
from ...link import grants, secure, session
from ..remote import access
from . import credentials
from .network_watch import NetworkWatch
from .resource_link import Resources
from .upgrade import upgrade


class Link:
    """A disconnected link only affects new API calls. Never retry an in-flight write."""

    def __init__(self, base):
        self.base = base
        self.resources = Resources()
        self._lock = threading.Lock()
        self._thread = None
        self._binding = self._stop = self._channels = None

    def stop(self):
        with self._lock:
            if self._stop:
                self._stop.set()
            self._binding = self._stop = self._channels = None

    def ensure(self, token, scope):
        if (not self.base.startswith("https://") or not isinstance(token, str)
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", token)
                or not isinstance(scope, str) or not re.fullmatch("[0-9a-f]{64}", scope)):
            self.stop()
            return
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            if running and self._binding == (token, scope):
                return
            if self._stop:
                self._stop.set()
            self._channels = None
            self._binding = (token, scope)
            self._stop = threading.Event()
            # A prior connect() may still be blocked in DNS or TLS. Let its
            # owner pick up the latest credentials instead of racing it.
            if not running:
                self._thread = threading.Thread(target=self._worker, daemon=True,
                                                name="Jarvis device link")
                try:
                    self._thread.start()
                except RuntimeError:
                    # Keep HTTPS usable. A later state refresh can try again.
                    self._thread = None
                    logging.info("Device link worker unavailable")

    def open_api(self):
        with self._lock:
            current = self._channels
        if current is not None:
            channels, network = current
            if network.changed():
                return None
            # A failure to allocate a stream precedes any application bytes.
            with suppress(OSError):
                stream = channels.open("api")
                if not network.changed():
                    with self._lock:
                        if self._channels is current:
                            return stream
                stream.close()
        return None

    def _publish(self, stop, channels, network=None):
        with self._lock:
            if self._stop is stop:
                self._channels = (channels, network) if channels is not None else None

    def _worker(self):
        while True:
            with self._lock:
                if self._stop is None:
                    self._thread = None
                    return
                stop = self._stop
                token, scope = self._binding
            self._run(stop, token, scope)

    def _run(self, stop, token, scope):
        delay = 1
        peer = None
        while not stop.is_set():
            started = time.monotonic()
            network = NetworkWatch(peer)
            try:
                if crossdesk.available() and not stop.is_set():
                    self._connect(stop, token, scope, network)
            except (EOFError, ValueError, OSError, RuntimeError) as exc:
                logging.info("Device link disconnected (%s)", type(exc).__name__)
            finally:
                self._publish(stop, None)
            peer = network.peer
            if time.monotonic() - started >= 45:
                delay = 1
            delay = 1 if network.wait(stop, delay) else min(45, delay * 2)

    def _connect(self, stop, token, scope, network):
        try:
            consent = access.consent(self.base, scope)
        except (ValueError, OSError):
            # Keep the authenticated API available without hosting this connection.
            consent = None

        def stopped():
            return stop.is_set() or network.changed()

        def check():
            if stopped():
                raise InterruptedError

        tls = credentials.connect(self.base, timeout=10)
        sock = None
        try:
            if stop.is_set():
                return
            network.follow(tls.getpeername())
            local, public = tls.getsockname()[0], network.peer[0]
            tls.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            error = upgrade(tls, urlsplit(self.base), token, b'{"version":1}', stopped, link=True)
            if error or stopped():
                return
            sock = secure.bridge(tls)
        finally:
            if sock is None:
                tls.close()
        ended = threading.Event()

        def allowed():
            return (consent is not None and not (ended.is_set() or stopped())
                    and access.enabled(self.base, scope, expected=consent)
                    and not (ended.is_set() or stopped()))

        def forward(stream, revoked):
            def live():
                return not revoked.is_set() and allowed() and not revoked.is_set()

            # Only the existing local OpenSSH listener is reachable. Its host key
            # and user authentication still apply end to end.
            try:
                with stream:
                    if live():
                        local_ssh = socket.create_connection(("127.0.0.1", 22), timeout=3)
                        if not live():
                            local_ssh.close()
                            return
                        secure.relay(stream, local_ssh, allowed=live, revoked=revoked)
            except OSError:
                pass

        def accept(kind, stream):
            if kind in ("resource", "roster", "pair"):
                self.resources.accept(registration, kind, stream)
                return
            if kind != "ssh" or consent is None:
                raise PermissionError
            # Pin this stream before dispatch, including a still queued worker.
            revoked = consent.revoked
            if not allowed() or revoked.is_set():
                raise PermissionError
            threading.Thread(target=forward, args=(stream, revoked), name="Jarvis local SSH", daemon=True).start()

        def publish(channels, _):
            self._publish(stop, channels, network)
            self.resources.publish(registration, channels)

        try:
            sock.settimeout(10)
            event = remote.parse(remote.receive(sock, deadline=time.monotonic() + 10, check=check))
            if (event.get("type") != "ready" or stopped()
                    or ("resources" in event and not isinstance(event["resources"], dict)) or set(event) not in
                    ({"type", "direct"}, {"type", "direct", "resources"})):
                return
            direct = grants.localize(event["direct"], local, public, data_only=True)
            registration = self.resources.negotiate(
                event.get("resources"), credentials.role() if "resources" in event else "", scope,
                local, public, direct, lambda: stopped() or ended.is_set(), allowed)
            session.run(sock, direct, client=True, accept=accept, active=lambda: not stopped(),
                        publish=publish, mode="resources" if registration.server else "legacy")
        finally:
            ended.set()
            secure.finish(sock)
