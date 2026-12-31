"""Server side of the device data plane and its local OpenSSH endpoints."""
from __future__ import annotations

from contextlib import suppress
import logging
import os
from pathlib import Path
import socket
import stat
import threading
import time

from .. import remote
from ..link import secure, session
from .resource_link import Resources
from .values import require


class DeviceLinks:
    """Only a live, authenticated registration can offer API or SSH streams."""

    def __init__(self, server, config_path, *, server_pin=None):
        self._server = server
        self.resources = Resources(server, server_pin)
        self._peers = {}
        self._sockets = []
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._slots = threading.BoundedSemaphore(12)
        if config_path is not None:
            directory = Path(config_path).parent / "link"
            info = directory.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077):
                raise PermissionError("Unsafe device socket directory")
            try:
                for device in ("mac", "windows"):
                    self._listen(directory, device)
            except BaseException:
                self.close()
                raise

    def _listen(self, directory, device):
        # The HTTP listener and the data directory lease are already held.
        # Remove only a stale, owned Unix socket in the private directory.
        path = directory / (device + ".sock")
        with suppress(FileNotFoundError):
            st = path.lstat()
            if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.geteuid():
                raise PermissionError("Unexpected path at device socket")
            with socket.socket(socket.AF_UNIX) as check:
                check.settimeout(0.5)
                try:
                    check.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise OSError("Device link active")
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.bind(str(path))
            os.chmod(path, 0o600)
            sock.listen(8)
            sock.settimeout(1)
            self._sockets.append((sock, path, path.lstat().st_ino))
            threading.Thread(target=self._accept, args=(sock, device), daemon=True,
                             name="Jarvis local SSH link").start()
        except BaseException:
            sock.close()
            raise

    def _accept(self, listener, device):
        while not self._closed.is_set():
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if not self._slots.acquire(False):
                conn.close()
                continue
            try:
                threading.Thread(target=self._forward, args=(conn, device), daemon=True,
                                 name="Jarvis SSH stream").start()
            except RuntimeError:
                conn.close()
                self._slots.release()

    def _forward(self, local, device):
        try:
            with local:
                with self._lock:
                    record = self._peers.get(device)
                if record:
                    stop, peer, channels, _ = record

                    def authorized():
                        return not stop.is_set() and self._server.gate.valid(peer, device)

                    if channels and authorized():
                        secure.relay(local, channels.open("ssh"), allowed=authorized)
        except OSError:
            pass
        finally:
            self._slots.release()

    def close(self):
        self._closed.set()
        self.resources.close()
        with self._lock:
            for stop, *_ in self._peers.values():
                stop.set()
            self._peers.clear()
        for listener, path, inode in self._sockets:
            listener.close()
            with suppress(OSError):
                if path.lstat().st_ino == inode:
                    path.unlink()
        self._sockets.clear()

    def status(self, device):
        with self._lock:
            record = self._peers.get(device)
            if record and record[2] is not None:
                return record[3].stats.get("path", "connected")
        return "https"

    def disconnect(self, device, pin):
        """Stop this registration's streams without disturbing a new pairing."""
        with self._lock:
            record = self._peers.get(device)
            if not record or record[1][2] != pin:
                return
            self._peers.pop(device)
            record[0].set()
        # Closing the multiplexer also wakes idle SSH and API relays.
        # Its receive callback can be checking Gate, so hold no other locks.
        if record[2] is not None:
            record[2].close()

    def stream(self, handler, device, request):
        peer = handler.client_address
        require(device in ("windows", "mac") and request == {"version": 1}
                and type(request["version"]) is int and len(peer) == 3
                and handler.request_version == "HTTP/1.1"
                and handler.headers.get_all("Connection", []) == ["Upgrade"]
                and handler.headers.get_all("Upgrade", []) == [session.UPGRADE]
                and handler.headers.get_all(remote.DIRECT_HEADER, []) == [remote.DIRECT_CAPABILITY])
        stop = threading.Event()
        registration, extra = self.resources.offer(device, peer, stop, handler.headers)
        outgoing, incoming = self._server.ice.grants(peer[0], None, data_only=True)
        handler.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        handler._responding = handler.close_connection = True
        handler.send_response(101, "Switching Protocols")
        handler.send_header("Connection", "Upgrade")
        handler.send_header("Upgrade", session.UPGRADE)
        handler.send_header(remote.DIRECT_HEADER, remote.DIRECT_CAPABILITY)
        handler.end_headers()
        handler.wfile.flush()
        sock = secure.bridge(handler.connection)
        check_at = 0.0

        def active():
            nonlocal check_at
            if self._closed.is_set() or stop.is_set():
                return False
            if time.monotonic() >= check_at:
                check_at = time.monotonic() + 1
                if not self._server.gate.valid(peer, device):
                    stop.set()
                    return False
            return True

        def accept(kind, stream):
            if not active():
                raise PermissionError
            if kind == "resource" and registration.identity:
                self.resources.accept(registration, stream)
            elif kind == "api":
                self._server.channel_request(stream, peer)
            else:
                raise PermissionError

        def publish(channels, engine):
            with self._lock:
                record = self._peers.get(device)
                if record and record[0] is stop:
                    self._peers[device] = (stop, peer, channels, engine)
            self.resources.publish(registration, channels)

        try:
            with self._lock:
                # An older handshake must not evict a newly paired device.
                if not active():
                    return
                previous = self._peers.get(device)
                if previous:
                    previous[0].set()
                self._peers[device] = (stop, peer, None, None)
            if active():
                sock.settimeout(5)
                remote.send(sock, remote.message("ready", direct=outgoing, **extra))
                session.run(sock, incoming, client=False, accept=accept, active=active, publish=publish,
                            mode="resources" if registration.identity else "legacy")
        except (EOFError, OSError, ValueError, RuntimeError) as exc:
            # Never log the ICE credentials, session description, or a user's data.
            logging.info("Jarvis link %s stopped (%s)", device, type(exc).__name__)
        finally:
            stop.set()
            self.resources.publish(registration, None)
            with self._lock:
                record = self._peers.get(device)
                if record and record[0] is stop:
                    self._peers.pop(device, None)
            secure.finish(sock)
