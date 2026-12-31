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
from .upgrade import upgrade


class Link:
    """A disconnected link only affects new API calls. Never retry an in-flight write."""

    def __init__(self, base):
        self.base = base
        self._lock = threading.Lock()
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
            if self._binding == (token, scope):
                return
            if self._stop:
                self._stop.set()
            self._channels = None
            self._binding = (token, scope)
            self._stop = stop = threading.Event()
        threading.Thread(target=self._worker, args=(stop, token, scope), daemon=True,
                         name="Jarvis device link").start()

    def open_api(self):
        with self._lock:
            channels = self._channels
        if channels is not None:
            # A failure to allocate a stream precedes any application bytes.
            with suppress(OSError):
                return channels.open("api")
        return None

    def _publish(self, stop, channels):
        with self._lock:
            if self._stop is stop:
                self._channels = channels

    def _worker(self, stop, token, scope):
        delay = 1
        while not stop.is_set():
            started = time.monotonic()
            try:
                if crossdesk.available():
                    self._connect(stop, token, scope)
            except (EOFError, ValueError, OSError, RuntimeError) as exc:
                logging.info("Device link disconnected (%s)", type(exc).__name__)
            finally:
                self._publish(stop, None)
            if time.monotonic() - started >= 45:
                delay = 1
            if stop.wait(delay):
                return
            delay = min(45, delay * 2)

    def _connect(self, stop, token, scope):
        tls = credentials.connect(self.base, timeout=10)
        sock = None
        try:
            local, public = tls.getsockname()[0], tls.getpeername()[0]
            tls.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            error = upgrade(tls, urlsplit(self.base), token, b'{"version":1}', stop.is_set, link=True)
            if error or stop.is_set():
                return
            sock = secure.bridge(tls)
        finally:
            if sock is None:
                tls.close()
        ended = threading.Event()

        def allowed():
            return not (stop.is_set() or ended.is_set()) and access.enabled(self.base, scope)

        def forward(stream):
            # Only the existing local OpenSSH listener is reachable. Its host key
            # and user authentication still apply end to end.
            try:
                with stream:
                    if allowed():
                        local_ssh = socket.create_connection(("127.0.0.1", 22), timeout=3)
                        secure.relay(stream, local_ssh, allowed=allowed)
            except OSError:
                pass

        def accept(kind, stream):
            if kind != "ssh" or not allowed():
                raise PermissionError
            threading.Thread(target=forward, args=(stream,), name="Jarvis local SSH", daemon=True).start()

        try:
            sock.settimeout(10)
            event = remote.parse(remote.receive(sock, deadline=time.monotonic() + 10))
            if event.get("type") != "ready" or set(event) != {"type", "direct"} or stop.is_set():
                return
            direct = grants.localize(event["direct"], local, public, data_only=True)
            session.run(sock, direct, client=True, accept=accept, active=lambda: not stop.is_set(),
                        publish=lambda channels, _: self._publish(stop, channels))
        finally:
            ended.set()
            secure.finish(sock)
