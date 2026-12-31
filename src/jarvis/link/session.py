"""One long-lived MiniRTC data peer, with mutual-TLS signaling and revocation."""
from __future__ import annotations

from contextlib import suppress
import re
import select
import socket
from time import monotonic

from .. import crossdesk, remote
from .channels import Channels


UPGRADE = "Jarvis-Link/1"
# Multiplexer operation numbers occupy the low part of the first octet.
_HELLO = b"\xf0"
_ALIVE = b"\xf1"


class _Inactive(Exception):
    """The owner retired this session during signaling or publication."""


def run(sock, direct, *, client, accept, active, publish, mode="legacy", approval=None):
    """Publish only a fully connected data plane. Never replay an interrupted stream."""
    if (mode == "file") != (approval is not None):
        raise ValueError("Invalid approval mode")
    file_flow = mode == "file" and getattr(approval, "flow", None) is not None
    challenge = None
    remote.validate_direct(direct, data_only=True)
    flow = remote.SignalFlow(direct, viewer=client)
    nonce = bytes.fromhex(direct["session_id"])
    hello = _HELLO + bytes((int(client),)) + nonce
    expected = _HELLO + bytes((int(not client),)) + nonce
    channels = Channels(client=client, accept=accept, mode=mode)
    sock.settimeout(4)
    engine = crossdesk.Engine(direct, viewer=client, control=False)
    connected = sent = received = ready = False
    last_signal = last_data = last_ping = last_heartbeat = monotonic()
    deadline = last_signal + 35

    def check():
        if not active():
            raise _Inactive

    def signal(packet):
        remote.send(sock, packet)
        check()  # A blocked signaling write may outlive the data grant.

    try:
        while active():
            now = monotonic()
            if (not ready and now >= deadline) or now - last_signal >= 16:
                raise TimeoutError("Device signaling timeout")
            if ready and now - last_data > 20:
                raise TimeoutError("Device data timeout")
            if now - last_ping >= 4:
                signal(remote.message("ping"))
                last_ping = now
            if ready and approval is not None and challenge is None:
                # A normal heartbeat cannot authorize a final file publication.
                challenge = approval.pending()
                if challenge is not None:
                    if not isinstance(challenge, str) or not re.fullmatch("[0-9a-f]{32}", challenge):
                        raise ValueError("Invalid publication check")
                    signal(remote.message("ping", id=challenge))
            if select.select([sock], [], [], 0)[0]:
                # Observe cancellation between fragments and after the final
                # read, before passing a late file proof to the copy worker.
                packet = remote.receive(sock, deadline=now + 4, check=check)
                check()
                last_signal = monotonic()
                if packet.startswith(b"S"):
                    flow.check(packet, incoming=True)
                    engine.send(packet)
                else:
                    event = remote.parse(packet)
                    if event == {"type": "ping"}:
                        signal(remote.message("pong"))
                    elif challenge and event == {"type": "pong", "id": challenge}:
                        approval.approve(challenge)
                        challenge = ""
                    elif event.get("type") == "end":
                        # Only the authenticated server can report cancellation
                        # or expiry. Engine EOF and loss remain ambiguous.
                        if file_flow and len(event) == 2 and event.get("code") in ("cancelled", "expired"):
                            return event["code"]
                        return
                    elif event != {"type": "pong"}:
                        raise ValueError("Unexpected signaling event")

            for _ in range(48):
                packet = engine.receive()
                if packet is None:
                    break
                if packet.startswith(b"S"):
                    flow.check(packet, incoming=False)
                    signal(packet)
                elif packet.startswith(b"D"):
                    if not connected:
                        raise ValueError("Premature data")
                    last_data = monotonic()
                    data = packet[1:]
                    if not received:
                        if data != expected:
                            raise ValueError("Wrong device session")
                        received = True
                        # Publish the authenticated channels before processing
                        # any OPEN already queued behind the peer's hello.
                        break
                    elif data != _ALIVE:
                        channels.receive(data)
                else:
                    event = remote.parse(packet)
                    if event.get("type") == "end":
                        raise ConnectionError("Device engine ended", event.get("code"))
                    if connected or event != {"type": "connected"} or not flow.described:
                        raise ValueError("Unexpected engine event")
                    connected = True
            if connected and not sent:
                sent = engine.try_send_data(hello)
            if sent and received and not ready:
                check()
                publish(channels, engine)
                check()
                ready = True
                last_heartbeat = monotonic()
            if ready:
                if now - last_heartbeat >= 4 and engine.try_send_data(_ALIVE):
                    last_heartbeat = now
                channels.pump(engine.try_send_data, timeout=0.008)
            else:
                select.select([sock], [], [], 0.01)
    except _Inactive:
        return
    finally:
        cancelled = file_flow and approval.should_notify_cancel()
        if cancelled:
            # Give the signaling peer the reason before tearing down the data
            # path. No retry or inferred cancellation on an interrupted write.
            with suppress(OSError):
                sock.settimeout(0.25)
                remote.send(sock, remote.message("end", code="cancelled"))
        try:
            publish(None, None)
        finally:
            try:
                channels.close()
            finally:
                engine.close()
            if not cancelled:
                with suppress(OSError):
                    sock.settimeout(0.25)
                    remote.send(sock, remote.message("end", code="ended"))
