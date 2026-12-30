"""Authenticated desktop signaling and local engine message validation."""
from __future__ import annotations

import ipaddress
import json
import math
import re
import select
import struct
from time import monotonic
import unicodedata

MAX_SIGNAL = 256 * 1024
MAX_PACKET = MAX_SIGNAL + 1
MAX_JSON = 8192
MAX_WIDTH, MAX_HEIGHT = 2560, 1600
DIRECT_HEADER = "X-Jarvis-Desktop-Direct"
DIRECT_CAPABILITY = "crossdesk/2"
_LENGTH = struct.Struct("!I")
_TAILNETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
_ID = re.compile(r"[a-f0-9]{32}")
_KIND = re.compile(r"[a-z]{1,20}")
INPUT_TYPES = frozenset(("move", "button", "wheel", "key", "text", "release"))
KEYS = frozenset((
    *"ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", *(f"F{i}" for i in range(1, 13)),
    "Shift", "Ctrl", "Alt", "Meta", "Space", "Backspace", "Tab", "Return",
    "Esc", "Delete", "Home", "End", "PageUp", "PageDown", "Left", "Right",
    "Up", "Down", "Insert", "Minus", "Equal", "BracketLeft", "BracketRight",
    "Backslash", "Semicolon", "Apostrophe", "Comma", "Period", "Slash", "Grave",
))


def _check(ok):
    if not ok:
        raise ValueError("Invalid desktop message")


def _unique(items):
    data = dict(items)
    _check(len(items) == len(data))
    return data


def _invalid(_):
    raise ValueError("Invalid desktop number")


def message(kind: str, **fields) -> bytes:
    _check(isinstance(kind, str) and _KIND.fullmatch(kind) and "type" not in fields)
    data = json.dumps({"type": kind, **fields}, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")
    _check(len(data) < MAX_JSON)
    return b"J" + data


def _parse(packet: bytes) -> dict:
    try:
        data = json.loads(packet[1:].decode("utf-8"), object_pairs_hook=_unique,
                          parse_constant=_invalid)
    except (UnicodeError, ValueError, RecursionError, OverflowError):
        raise ValueError("Invalid desktop message") from None
    _check(isinstance(data, dict) and isinstance(data.get("type"), str) and _KIND.fullmatch(data["type"]))
    return data


def parse(packet: bytes) -> dict:
    _check(isinstance(packet, bytes) and packet.startswith(b"J") and len(packet) <= MAX_JSON)
    return _parse(packet)


def _address(value):
    _check(isinstance(value, str) and "%" not in value)
    address = ipaddress.ip_address(value)
    _check(str(address) == value and any(address in net for net in _TAILNETS))
    return address


def validate_direct(direct, *, local=None, remote=None) -> dict:
    """Bind a one-call grant to the authenticated Tailnet socket endpoints."""
    _check(isinstance(direct, dict) and len(direct) == 5)
    ids = [direct.get(name) for name in ("local_id", "remote_id", "session_id")]
    _check(all(isinstance(value, str) and _ID.fullmatch(value) for value in ids) and len(set(ids)) == 3)
    here = _address(direct.get("local_address"))
    there = _address(direct.get("remote_address"))
    _check(here.version == there.version and here != there)
    _check(local is None or here == _address(local))
    _check(remote is None or there == _address(remote))
    return direct


def _candidate(value, address):
    """MiniRTC direct mode admits one UDP host component, with no extensions."""
    _check(isinstance(value, str) and value.isascii() and 0 < len(value) <= 2048)
    fields = value.removesuffix("\r\n").split(" ")
    _check(len(fields) == 8 and re.fullmatch(r"(?:a=)?candidate:[!-~]{1,32}", fields[0]))
    _check(fields[1] == "1" and fields[2] in ("UDP", "udp") and fields[6:] == ["typ", "host"])
    _check(fields[3].isdecimal() and int(fields[3]) <= 0xffffffff)
    _check(_address(fields[4]) == address and fields[5].isdecimal() and 0 < int(fields[5]) <= 65535)


def _ufrag(value):
    _check(isinstance(value, str) and re.fullmatch(r"[!-~]{1,256}", value))
    return value


class _Signals:
    """One ICE generation. No raw SDP or credentials are logged."""

    def __init__(self, address, description):
        self.address = _address(address)
        self.description = description
        self.seq = self.total = self.candidates = 0
        self.ufrag = None
        self.described = self.complete = False

    def _sdp(self, value):
        # The native engine verifies the codec, DTLS fingerprint and SRTP.
        # Check the embedded network endpoints here as well as trickled ICE.
        _check(isinstance(value, str) and value.isascii() and 0 < len(value) <= 128 * 1024
               and "\x00" not in value)
        ufrag = None
        for line in value.split("\n"):
            line = line.removesuffix("\r")
            _check("\r" not in line)
            if line.startswith("a=ice-ufrag:"):
                current = _ufrag(line.removeprefix("a=ice-ufrag:"))
                _check(ufrag is None or current == ufrag)
                ufrag = current
            elif line.startswith("a=candidate:"):
                self._candidate(line)
            elif line.startswith("c="):
                fields = line.split()
                _check(len(fields) == 3 and fields[0] == "c=IN" and fields[1] in ("IP4", "IP6"))
                _check(fields[2] in ("0.0.0.0", "::") or _address(fields[2]) == self.address)
            elif line.startswith("a=remote-candidates:"):
                raise ValueError("Unexpected remote candidates")
        _check(ufrag is not None)
        return ufrag

    def _candidate(self, value):
        _check(self.candidates < 128)
        _candidate(value, self.address)
        self.candidates += 1

    def accept(self, event, size):
        _check(self.total + size <= 1024 * 1024 and self.seq < 256)
        _check(type(event.get("seq")) is int and event["seq"] == self.seq + 1)
        if event["type"] == self.description:
            _check(not self.described and len(event) == 5)
            ufrag = self._sdp(event.get("sdp"))
            self.described = True
        else:
            _check(event["type"] == "candidate" and len(event) == 6 and not self.complete)
            ufrag = _ufrag(event.get("ufrag"))
            if event.get("end_of_candidates") is True:
                self.complete = True
            else:
                self._candidate(event.get("candidate"))
        _check(self.ufrag is None or self.ufrag == ufrag)
        self.ufrag = ufrag
        self.seq += 1
        self.total += size


class SignalFlow:
    """Validate CrossDesk v2 signaling in both directions of one direct call."""

    def __init__(self, direct, *, viewer: bool):
        validate_direct(direct)
        self.session = direct["session_id"]
        self.viewer = viewer
        self.local = _Signals(direct["local_address"], "offer" if viewer else "answer")
        self.remote = _Signals(direct["remote_address"], "answer" if viewer else "offer")

    @property
    def described(self):
        return self.local.described and self.remote.described

    def check(self, packet: bytes, *, incoming: bool):
        _check(isinstance(packet, bytes) and packet.startswith(b"S") and 1 < len(packet) <= MAX_PACKET)
        event = _parse(packet)
        _check(type(event.get("version")) is int and event["version"] == 2
               and event.get("session_id") == self.session)
        # The answerer's first candidates can race its own SDP, but nothing
        # can precede the offer. Both directions have independent sequences.
        offerer = self.local if self.viewer else self.remote
        source = self.remote if incoming else self.local
        _check(offerer.described or (source is offerer and event["type"] == "offer"))
        source.accept(event, len(packet) - 1)


def coordinate(value):
    return type(value) in (int, float) and 0 <= value <= 1 and math.isfinite(value)


def validate_input(event: dict) -> dict:
    """Validate a single input on the granted display, never an OS command."""
    _check(isinstance(event, dict) and type(event.get("type")) is str)
    kind = event["type"]
    if kind in ("move", "button", "wheel"):
        _check(coordinate(event.get("x")) and coordinate(event.get("y")))
        if kind == "move":
            _check(len(event) == 3)
        elif kind == "button":
            _check(len(event) == 5 and event.get("button") in ("left", "right", "middle")
                   and type(event.get("down")) is bool)
        else:
            _check(len(event) == 5 and all(type(event.get(k)) is int and abs(event[k]) <= 2400
                                           for k in ("dx", "dy")))
    elif kind == "key":
        _check(len(event) == 3 and type(event.get("down")) is bool
               and type(event.get("key")) is str and event["key"] in KEYS)
    elif kind == "text":
        value = event.get("text")
        _check(len(event) == 2 and type(value) is str and 1 <= len(value) <= 64
               and not any(unicodedata.category(c) in ("Cc", "Cs") for c in value))
    else:
        _check(kind == "release" and len(event) == 1)
    return event


def _wire(packet):
    # Local video, cursor, quality and input packets must never enter the
    # server signaling stream, even when an engine and a socket share a loop.
    _check(isinstance(packet, bytes) and 1 < len(packet) <= MAX_PACKET)
    if not packet.startswith(b"S"):
        _check(parse(packet)["type"] in ("waiting", "ready", "end", "ping", "pong"))


def send(sock, packet: bytes):
    _wire(packet)
    sock.sendall(_LENGTH.pack(len(packet)) + packet)


def _read(sock, size, deadline, check):
    data = bytearray(size)
    view = memoryview(data)
    while view:
        # A peer sending a partial frame must not reset the idle deadline
        # on every byte. The opposite direction may share this socket.
        if check is not None:
            check()
        if deadline is not None or check is not None:
            remaining = deadline - monotonic() if deadline is not None else float("inf")
            if remaining <= 0:
                raise TimeoutError
            # During a partial packet the broker must still observe a stop
            # and send heartbeats. Leave the socket's write side untouched.
            wait = min(.1, remaining) if check is not None else remaining
            if not select.select([sock], [], [], wait)[0]:
                continue
        count = sock.recv_into(view)
        if not count:
            raise EOFError
        view = view[count:]
    return bytes(data)


def receive(sock, *, deadline=None, check=None) -> bytes:
    size, = _LENGTH.unpack(_read(sock, _LENGTH.size, deadline, check))
    _check(1 < size <= MAX_PACKET)
    packet = _read(sock, size, deadline, check)
    _wire(packet)
    return packet
