"""Watch the route to an authenticated IPv4 peer without sending probe traffic."""
from functools import lru_cache
import socket
import sys
import threading
import time


_INTERVAL = 1.0
_SUSPEND = 6.0


@lru_cache(maxsize=1)
def _best_interface():
    import ctypes as ct

    lookup = ct.WinDLL("iphlpapi", winmode=0x800).GetBestInterface
    lookup.argtypes = [ct.c_uint32, ct.POINTER(ct.c_uint32)]
    lookup.restype = ct.c_uint32
    return lookup


def _interface(probe, peer, local):
    # A different adapter can have the same private address. Ignore unrelated
    # adapters, and fall back to the source IP if the OS cannot identify it.
    try:
        if sys.platform == "win32":
            import ctypes as ct

            index = ct.c_uint32()
            address = int.from_bytes(socket.inet_aton(peer[0]), sys.byteorder)
            if _best_interface()(address, ct.byref(index)) == 0:
                return index.value
        elif sys.platform == "darwin":
            import fcntl

            address = socket.inet_aton(local)
            for index, name in socket.if_nameindex():
                try:
                    # Darwin SIOCGIFADDR uses a 16-byte name and sockaddr_in.
                    record = fcntl.ioctl(probe, 0xC0206921, name.encode().ljust(32, b"\0"))
                except OSError:
                    continue
                if record[20:24] == address:
                    return index
    except (AttributeError, ImportError, OSError, OverflowError, ValueError):
        pass
    return None


def _source(peer):
    if peer is not None:
        try:
            # getpeername() supplies a numeric address. UDP connect only asks
            # the kernel to select a route. No DNS, datagrams or third parties.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect(peer)
                local = probe.getsockname()[0]
                return local, _interface(probe, peer, local)
        except OSError:
            pass
    return None


class NetworkWatch:
    """One attempt, polled by the link owner and before allocating API streams."""

    def __init__(self, peer=None):
        self._lock = threading.Lock()
        self._changed = False
        self._polled = False
        self.follow(peer)

    def follow(self, peer):
        # Only called during setup, before the channel is published. Compare
        # like routes even when a VPN sends TCP and UDP over different paths.
        self.peer = peer
        self._source = _source(peer)
        self._missing = False
        self._sample = time.monotonic(), time.time()

    def _route_changed(self):
        source = _source(self.peer)
        if source is None:
            # A single failed local probe needn't interrupt live streams.
            lost = self._missing and self._source is not None
            self._missing = True
            return lost
        self._missing = False
        if self._source is None or source[0] != self._source[0]:
            return True
        if self._source[1] is None:
            self._source = source
        return source[1] is not None and source[1] != self._source[1]

    def changed(self):
        with self._lock:
            self._polled = True
            if self._changed:
                return True
            now, wall = time.monotonic(), time.time()
            elapsed = now - self._sample[0]
            # Some monotonic clocks pause in sleep. In either case the old
            # peer's transport lease may have elapsed while we were suspended.
            if max(elapsed, wall - self._sample[1]) >= _SUSPEND:
                self._changed = True
            elif elapsed >= _INTERVAL:
                self._sample = now, wall
                self._changed = self._route_changed()
            return self._changed

    def wait(self, stop, delay):
        """Return True to bypass backoff on a new route or after waking up."""
        with self._lock:
            # A failed TLS connect can itself take ten seconds. Once monitoring
            # began, preserve the gap if the socket died during sleep.
            now = time.monotonic()
            if not self._polled:
                self._sample = now, time.time()
            deadline = now + delay
        while not stop.is_set():
            if self.changed():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0 or stop.wait(min(remaining, _INTERVAL)):
                break
        return False
