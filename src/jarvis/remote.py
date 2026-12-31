"""Authenticated ICE signaling and local engine message validation."""
from __future__ import annotations

import base64
import ipaddress
import json
import math
import re
import select
import struct
from time import monotonic, time
import unicodedata

MAX_SIGNAL = 256 * 1024
MAX_PACKET = MAX_SIGNAL + 1
MAX_JSON = 8192
MAX_DATA = 12 * 1024  # Application payload, excluding the local D tag.
MAX_WIDTH, MAX_HEIGHT = 2560, 1600
RESOLUTIONS = ("auto", "native", "720p", "1080p", "1440p")
FRAME_RATES = (0, 15, 30, 60)
# One non-accumulating capture grant per two 8 ms UI ticks. The encoder
# enforces the negotiated rate (up to 60 Hz) and its own backpressure.
CAPTURE_INTERVAL = .016
DIRECT_HEADER = "X-Jarvis-Desktop-Direct"
DIRECT_CAPABILITY = "crossdesk/3"
_LENGTH = struct.Struct("!I")
_LAN = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
_SPECIAL = (ipaddress.IPv4Network("192.0.0.0/24"), ipaddress.IPv4Network("192.88.99.0/24"))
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


def _lan(address):
    return any(address in net for net in _LAN)


def _address(value, *, local=False):
    _check(isinstance(value, str) and 7 <= len(value) <= 15)
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError:
        raise ValueError("Invalid ICE address") from None
    # is_global can include multicast and special anycast addresses. Keep
    # the exclusion list consistent with MiniRTC across Python versions.
    public = address.is_global and not address.is_multicast and all(address not in net for net in _SPECIAL)
    _check(str(address) == value and (public or (local and _lan(address))))
    return address


def _ice_servers(ice, here, there, session):
    """Accept only this deployment's short-lived coturn configuration."""
    _check(isinstance(ice, dict) and len(ice) == 7 and type(ice.get("version")) is int
           and ice["version"] == 1 and ice.get("id") == session)
    public = _address(ice.get("local_public_address"))
    relay = _address(ice.get("relay_address"))
    _check(here == public or _lan(here))
    _check(type(ice.get("allow_lan")) is bool and (not ice["allow_lan"] or public == there))
    expires, now = ice.get("expires_at"), int(time())
    _check(type(expires) is int and now + 5 < expires <= now + 3900)
    servers = ice.get("servers")
    _check(isinstance(servers, list) and len(servers) == 2)
    stun, turn = servers
    # The Linux peer can use its own interface when the public relay IP
    # is NATed onto that same server. No arbitrary LAN relay is allowed.
    host = str(relay)
    if public == relay and _lan(here) and stun == {"urls": f"stun:{here}:3478"}:
        host = str(here)
    _check(stun == {"urls": f"stun:{host}:3478"})
    _check(isinstance(turn, dict) and len(turn) == 4 and type(turn.get("expires_at")) is int
           and turn["expires_at"] == expires and turn.get("urls") ==
           [f"turn:{host}:3478?transport=udp", f"turn:{host}:3478?transport=tcp"])
    username, credential = turn.get("username"), turn.get("credential")
    _check(isinstance(username, str) and username.startswith(f"{expires}:")
           and _ID.fullmatch(username.split(":", 1)[1]))
    _check(isinstance(credential, str) and re.fullmatch(r"[0-9A-Za-z+/]{27}=", credential)
           and base64.b64encode(base64.b64decode(credential)).decode("ascii") == credential)


def validate_direct(direct, *, local=None, remote=None, data_only=None) -> dict:
    """Bind one grant to an authenticated peer, session and channel purpose."""
    _check(isinstance(direct, dict) and len(direct) == 8)
    ids = [direct.get(name) for name in ("local_id", "remote_id", "session_id")]
    _check(all(isinstance(value, str) and _ID.fullmatch(value) for value in ids) and len(set(ids)) == 3)
    _check(type(direct.get("data_only")) is bool and type(direct.get("relay_only")) is bool)
    _check(data_only is None or direct["data_only"] is data_only)
    here = _address(direct.get("local_address"), local=True)
    there = _address(direct.get("remote_address"))
    _check(local is None or here == _address(local, local=True))
    _check(remote is None or there == _address(remote))
    _ice_servers(direct.get("ice"), here, there, ids[2])
    return direct


_CANDIDATE = re.compile(
    r"a=candidate:[A-Za-z0-9+/_-]{1,32} 1 UDP ([1-9][0-9]{0,9}) "
    r"([0-9.]{7,15}) ([1-9][0-9]{0,4}) typ (host|srflx|relay)"
)


def _ufrag(value):
    _check(isinstance(value, str) and re.fullmatch(r"[!-~]{1,256}", value))
    return value


class _Signals:
    """One ICE generation. No raw SDP or credentials are logged."""

    def __init__(self, address, description, direct):
        self.address = _address(address)
        self.relay = _address(direct["ice"]["relay_address"])
        self.lan = direct["ice"]["allow_lan"]
        self.relay_only = direct["relay_only"]
        self.data_only = direct["data_only"]
        self.description = description
        self.seq = self.total = self.candidates = 0
        self.ufrag = None
        self.described = self.complete = False

    def _sdp(self, value):
        # The native engine verifies the codec, DTLS fingerprint and SRTP.
        # The peer can supply network endpoints only via trickle ICE.
        _check(isinstance(value, str) and value.isascii() and 0 < len(value) <= 128 * 1024
               and "\x00" not in value)
        ufrag = None
        data_only = False
        for line in value.split("\n"):
            line = line.removesuffix("\r")
            _check("\r" not in line)
            if line.startswith("a=ice-ufrag:"):
                current = _ufrag(line.removeprefix("a=ice-ufrag:"))
                _check(ufrag is None or current == ufrag)
                ufrag = current
            elif line.startswith("a=x-minirtc-data-only:"):
                _check(not data_only and line == "a=x-minirtc-data-only:required")
                data_only = True
            elif line.startswith("c="):
                _check(line == "c=IN IP4 0.0.0.0")
            elif line.startswith(("a=candidate:", "a=remote-candidates:")):
                raise ValueError("Unexpected remote candidates")
        _check(ufrag is not None and data_only == self.data_only)
        return ufrag

    def _candidate(self, value):
        # The native adapter strips raddr/rport and all other extensions.
        # Neither a related address nor a second component may be signaled.
        _check(self.candidates < 128 and isinstance(value, str))
        candidate = _CANDIDATE.fullmatch(value)
        _check(candidate and int(candidate[1]) <= 0xffffffff)
        ip = _address(candidate[2], local=self.lan)
        port, kind = int(candidate[3]), candidate[4]
        if kind == "relay":
            _check(ip == self.relay and 49160 <= port <= 49259)
        else:
            _check(not self.relay_only and port <= 65535)
            # The broker sees public exits only. MiniRTC additionally
            # checks the local interface and subnet before using LAN hosts.
            _check(ip == self.address or (self.lan and kind == "host" and _lan(ip)
                                           and ip.packed[-1] not in (0, 255)))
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
        _check(type(viewer) is bool)
        self.session = direct["session_id"]
        self.viewer = viewer
        self.local = _Signals(direct["ice"]["local_public_address"], "offer" if viewer else "answer", direct)
        self.remote = _Signals(direct["remote_address"], "answer" if viewer else "offer", direct)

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


def validate_displays(event, previous=None, selected=None):
    """The host may repeat the same inventory and selection on resume."""
    _check(isinstance(event, dict) and event.get("type") == "displays" and len(event) == 3)
    items = event.get("items")
    _check(isinstance(items, list) and 1 <= len(items) <= 32)
    displays = {}
    for index, item in enumerate(items):
        _check(isinstance(item, dict) and len(item) == 4 + ("name" in item)
               and item.get("primary") is (index == 0))
        key = item.get("id")
        _check(isinstance(key, str) and re.fullmatch(r"[!-~]{1,96}", key) and key not in displays)
        # Source pixels can exceed the decoder's limit. They are labels,
        # never allocation sizes or input coordinates.
        _check(all(type(item.get(k)) is int and 64 <= item[k] <= 32768 for k in ("width", "height")))
        if "name" in item:
            name = item["name"]
            _check(isinstance(name, str) and 1 <= len(name.encode("utf-8")) <= 96
                   and not any(unicodedata.category(c) == "Cc" for c in name))
        displays[key] = item
    if previous:
        _check(list(previous.values()) == items and selected in displays)
    else:
        selected = items[0]["id"]
    _check(event.get("selected") == selected)
    return displays


def validate_display(event, displays, *, receipt=False):
    """Only a viewer receipt may advance the local decoded frame sequence."""
    _check(isinstance(event, dict) and event.get("type") == "display" and len(event) == 2 + receipt
           and isinstance(event.get("id"), str) and event["id"] in displays)
    if receipt:
        _check(type(event.get("seq")) is int and 0 <= event["seq"] <= 0xffffffff)
    return event["id"]


def validate_video(event):
    _check(isinstance(event, dict) and event.get("type") == "video" and len(event) == 3
           and event.get("resolution") in RESOLUTIONS
           and type(event.get("fps")) is int and event["fps"] in FRAME_RATES)
    return event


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
