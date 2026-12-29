"""Bounded messages shared by Jarvis desktop viewers and approved hosts.

The server authenticates both connections before switching protocols. Keep
the byte framing independent of Qt so Linux can also run a virtual display.
"""
from __future__ import annotations

import json
import math
import re
import struct
import unicodedata

MAX_PACKET = 4 * 1024 * 1024
MAX_JSON = 8192
MAX_WIDTH, MAX_HEIGHT = 2560, 1600
VIDEO_HEADER = "X-Jarvis-Desktop-Video"
VIDEO_CAPABILITY = "av1-ivf/1"
_LENGTH = struct.Struct("!I")
_REGION = struct.Struct("!I6H")
_VIDEO = struct.Struct("!IHH")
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


def parse(packet: bytes) -> dict:
    _check(isinstance(packet, bytes) and packet.startswith(b"J") and len(packet) <= MAX_JSON)
    try:
        data = json.loads(packet[1:].decode("utf-8"), object_pairs_hook=_unique,
                          parse_constant=_invalid)
    except (UnicodeError, ValueError, RecursionError, OverflowError):
        raise ValueError("Invalid desktop message") from None
    _check(isinstance(data, dict) and isinstance(data.get("type"), str) and _KIND.fullmatch(data["type"]))
    return data


def _image(seq, cw, ch, x, y, w, h, jpeg):
    _check(all(type(n) is int for n in (seq, cw, ch, x, y, w, h)))
    _check(0 < seq <= 0xffffffff and 0 <= x < x + w <= cw <= MAX_WIDTH
           and 0 <= y < y + h <= ch <= MAX_HEIGHT)
    _check(isinstance(jpeg, bytes) and len(jpeg) <= MAX_PACKET - 1 - _REGION.size
           and jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9"))


def frame(seq, cw, ch, x, y, w, h, jpeg) -> bytes:
    _image(seq, cw, ch, x, y, w, h, jpeg)
    return b"F" + _REGION.pack(seq, cw, ch, x, y, w, h) + jpeg


def unframe(packet: bytes) -> tuple:
    _check(isinstance(packet, bytes) and packet.startswith(b"F")
           and 1 + _REGION.size < len(packet) <= MAX_PACKET)
    fields = (*_REGION.unpack_from(packet, 1), packet[1 + _REGION.size:])
    _image(*fields)
    return fields


def _video(seq, w, h, data):
    _check(all(type(n) is int for n in (seq, w, h)))
    _check(0 < seq <= 0xffffffff and 64 <= w <= MAX_WIDTH and 64 <= h <= MAX_HEIGHT
           and w % 2 == 0 and h % 2 == 0)
    _check(0 < len(data) <= MAX_PACKET - 1 - _VIDEO.size and data[:4] != b"DKIF")


def video_frame(seq, w, h, data) -> bytes:
    """One AV1 access unit. IVF headers belong only to the local codec pipes."""
    _check(isinstance(data, bytes))
    _video(seq, w, h, data)
    return b"V" + _VIDEO.pack(seq, w, h) + data


def _video_header(packet):
    _check(isinstance(packet, bytes) and packet.startswith(b"V")
           and 1 + _VIDEO.size < len(packet) <= MAX_PACKET)
    fields = _VIDEO.unpack_from(packet, 1)
    # The relay and stream validate headers without copying the compressed data.
    _video(*fields, memoryview(packet)[1 + _VIDEO.size:])
    return fields


def unvideo(packet: bytes) -> tuple:
    return (*_video_header(packet), packet[1 + _VIDEO.size:])


class FrameFlow:
    """Ordered two-frame window. Only a painted frame grants input."""

    def __init__(self, video=False):
        self.seq = self.consumed = self.ack = 0
        self._video = video
        self._last_video = 0
        self._video_limit = None
        self._jpeg_size = None

    def frame(self, packet: bytes):
        _check(isinstance(packet, bytes))
        if packet.startswith(b"V"):
            _check(self._video and self._jpeg_size is None)
            seq, _, _ = _video_header(packet)
            _check(self._video_limit is None or seq <= self._video_limit)
            size = None
        else:
            seq, cw, ch, x, y, w, h, _ = unframe(packet)
            size = cw, ch
            # A JPEG patch cannot depend on a possibly discarded AV1 frame.
            _check(self._jpeg_size == size or (x, y, w, h) == (0, 0, cw, ch))
        _check(seq == self.seq + 1 and seq <= self.consumed + 2)
        self.seq = seq
        self._jpeg_size = size
        if size is None:
            self._last_video = seq

    def feedback(self, event: dict, *, delivered=None):
        """Cumulative ACK or decoder failure, bounded by frames actually delivered."""
        _check(isinstance(event, dict) and len(event) == 2)
        seq = event.get("seq")
        _check(type(seq) is int and self.consumed < seq <= self.seq
               and (delivered is None or seq <= delivered))
        if event.get("type") == "discard":
            _check(seq <= self._last_video)
            if self._video_limit is None:
                # The old window can contain one more AV1 unit. Further
                # discards must not open another window for a failed decoder.
                self._video_limit = self.consumed + 2
        else:
            _check(event.get("type") == "ack")
            _check(self._video_limit is None or seq > self._last_video)
            self.ack = seq
        self.consumed = seq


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


def send(sock, packet: bytes):
    _check(isinstance(packet, bytes) and 0 < len(packet) <= MAX_PACKET)
    sock.sendall(_LENGTH.pack(len(packet)) + packet)


def _read(sock, size):
    data = bytearray(size)
    view = memoryview(data)
    while view:
        count = sock.recv_into(view)
        if not count:
            raise EOFError
        view = view[count:]
    return bytes(data)


def receive(sock) -> bytes:
    size, = _LENGTH.unpack(_read(sock, _LENGTH.size))
    _check(0 < size <= MAX_PACKET)
    return _read(sock, size)
