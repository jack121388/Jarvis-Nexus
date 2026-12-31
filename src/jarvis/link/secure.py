"""Single-owner TLS for upgraded signaling streams and local socket relays."""
from __future__ import annotations

from contextlib import suppress
import select
import socket
import ssl
import threading
from time import monotonic


_BLOCK = 16 * 1024
_STALL = 12.0


def bridge(sock: ssl.SSLSocket) -> socket.socket:
    """Take ownership of a handshaken socket. Return its blocking plaintext end.

    Only the pump touches TLS after the handoff. The caller can use independent
    reader and writer threads or pass just the plaintext fd to a local worker.
    """
    app = local = None
    try:
        if not isinstance(sock, ssl.SSLSocket) or not sock.version():
            raise ValueError("Expected an established TLS connection")
        app, local = socket.socketpair()
        if app.family in (socket.AF_INET, socket.AF_INET6):  # Windows loopback
            for end in (app, local):
                end.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        app.setblocking(True)
        local.setblocking(False)
        sock.setblocking(False)
        threading.Thread(target=_pump, args=(sock, local), name="Jarvis TLS", daemon=True).start()
        return app
    except BaseException:
        for end in (sock, app, local):
            if end is not None:
                with suppress(OSError):
                    end.close()
        raise


def finish(plain: socket.socket, timeout=1.0):
    """Finish the local write side and let the pump drain the last frame."""
    deadline = monotonic() + timeout
    with plain, suppress(OSError):
        plain.shutdown(socket.SHUT_WR)
        while (remaining := deadline - monotonic()) > 0:
            plain.settimeout(remaining)
            if not plain.recv(_BLOCK):
                break


def _pump(wire, local):
    with wire, local:
        try:
            _transfer(wire, local)
            # Nonblocking shutdown sends close_notify if possible. Do not
            # wait for an unresponsive peer to acknowledge it.
            with suppress(OSError):
                wire.unwrap()
        except (ValueError, OSError):
            pass
        finally:
            # An HTTP handler can still hold makefile() references.
            with suppress(OSError):
                wire.shutdown(socket.SHUT_RDWR)


def _transfer(wire, local):
    incoming = outgoing = b""
    rx_due = tx_due = float("inf")
    retry = None
    while True:
        # One bounded buffer per direction. Retry a TLS write with exactly
        # the same bytes, even if the record layer needs a read first.
        reads = [] if outgoing else [local]
        writes = [local] if incoming else []
        if retry is not None:
            (reads if retry == "send-read" else writes).append(wire)
        else:
            if incoming == b"":
                reads.append(wire)
            if outgoing:
                writes.append(wire)

        # A previous read (including the HTTP upgrade) can leave decrypted
        # bytes in OpenSSL even when the network fd is no longer readable.
        buffered = retry is None and incoming == b"" and wire.pending()
        timeout = min(rx_due, tx_due) - monotonic()
        if timeout <= 0:
            raise TimeoutError
        ready, writable, _ = select.select(reads, writes, [], 0 if buffered else min(timeout, _STALL))
        if local in ready:
            with suppress(BlockingIOError):
                outgoing = local.recv(_BLOCK)
                if not outgoing:
                    return
                tx_due = monotonic() + _STALL
        if local in writable:
            try:
                count = local.send(incoming)
            except BlockingIOError:
                pass
            except ConnectionError:
                # The caller may shut down both halves to interrupt its
                # reader after queuing an end frame. Drain that final write.
                incoming = None
                rx_due = monotonic() + 1.0
            else:
                if not count:
                    return
                incoming = incoming[count:]
                if not incoming:
                    rx_due = float("inf")
        if not buffered and wire not in ready and wire not in writable:
            continue
        if retry == "recv-write" or (retry is None and (buffered or wire in ready)):
            try:
                incoming = wire.recv(_BLOCK)
            except ssl.SSLWantReadError:
                retry = None
                rx_due = float("inf")
            except ssl.SSLWantWriteError:
                retry = "recv-write"
                rx_due = min(rx_due, monotonic() + _STALL)
            else:
                if not incoming:
                    return
                retry = None
                rx_due = monotonic() + _STALL
        else:
            try:
                count = wire.send(outgoing)
            except ssl.SSLWantReadError:
                retry = "send-read"
            except ssl.SSLWantWriteError:
                retry = "send-write"
            else:
                if not count:
                    return
                retry = None
                outgoing = outgoing[count:]
                if not outgoing:
                    tx_due = float("inf")


def relay(left: socket.socket, right: socket.socket, *, allowed=None, revoked=None):
    """Own two connected local sockets until both directions finish or access ends."""
    with left, right:
        left.setblocking(False)
        right.setblocking(False)
        pending = {left: b"", right: b""}
        peers = {left: right, right: left}
        check_at = monotonic()
        while any(data is not None for data in pending.values()):
            now = monotonic()
            if now >= check_at:
                if allowed is not None and not allowed():
                    return
                check_at = now + 1.0
            # Read again only when the opposite side has drained this block.
            reads = [s for s, data in pending.items() if data == b""]
            writes = [peers[s] for s, data in pending.items() if data]
            ready, writable, _ = select.select(reads, writes, [], max(0., check_at - monotonic()))
            # A local stop can arrive during select, between full policy checks.
            if revoked is not None and revoked.is_set():
                return
            if monotonic() >= check_at:
                continue
            for source in ready:
                try:
                    data = source.recv(_BLOCK)
                except BlockingIOError:
                    continue
                pending[source] = data or None
                if not data:
                    peers[source].shutdown(socket.SHUT_WR)
            for dest in writable:
                if revoked is not None and revoked.is_set():
                    return
                source = peers[dest]
                try:
                    size = dest.send(pending[source])
                except BlockingIOError:
                    continue
                if not size:
                    return
                pending[source] = pending[source][size:]
