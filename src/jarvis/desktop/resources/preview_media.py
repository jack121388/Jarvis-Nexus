"""Read bounded container headers and embedded cover art, never media URLs or codecs."""

from dataclasses import dataclass
import math
import struct


EXTENSIONS = frozenset("mp4 mov m4v 3gp m4a webm mkv avi wav flac".split())
_HEADER = 192 << 10
_MOVIE = 2 << 20


@dataclass
class Metadata:
    width: int = 0
    height: int = 0
    duration: float = 0
    codec: str = ""
    cover: bytes = b""

    def size(self, w, h):
        if 0 < w <= 100000 and 0 < h <= 100000 and w * h > self.width * self.height:
            self.width, self.height = w, h

    def summary(self):
        parts = []
        if self.width and self.height:
            parts.append(f"{self.width} × {self.height}")
        if math.isfinite(self.duration) and 0 < self.duration < 365 * 86400:
            hours, rest = divmod(int(self.duration), 3600)
            parts.append(f"{hours:02d}:{rest // 60:02d}:{rest % 60:02d}")
        if self.codec:
            parts.append(self.codec)
        return "   ·   ".join(parts)


def _atom(head, remaining):
    size = int.from_bytes(head[:4], "big")
    if size == 1 and len(head) >= 16:
        size, start = int.from_bytes(head[8:16], "big"), 16
    else:
        size, start = size or remaining, 8
    if not start <= size <= remaining:
        raise ValueError
    return head[4:8], start, size


def _movie(data, info, depth=0):
    if depth > 8:
        return
    at = 0
    for _ in range(2048):
        if at + 8 > len(data):
            return
        key, start, size = _atom(data[at:at + 16], len(data) - at)
        payload = data[at + start:at + size]
        at += size
        if key == b"mvhd" and len(payload) >= 32:
            at_scale, length = (20, 8) if payload[0] == 1 else (12, 4)
            scale = int.from_bytes(payload[at_scale:at_scale + 4], "big")
            if scale:
                info.duration = int.from_bytes(payload[at_scale + 4:at_scale + 4 + length], "big") / scale
        elif key == b"tkhd" and len(payload) >= 84:
            pos = 88 if payload[0] == 1 else 76
            if len(payload) >= pos + 8:
                w, h = struct.unpack_from(">II", payload, pos)
                a, b = struct.unpack_from(">ii", payload, pos - 36)
                if a == 0 and b:
                    w, h = h, w
                info.size(w >> 16, h >> 16)
        elif key == b"stsd":
            codec = {b"avc1": "H.264", b"avc3": "H.264", b"hev1": "HEVC", b"hvc1": "HEVC",
                     b"av01": "AV1", b"vp09": "VP9", b"mp4v": "MPEG-4", b"apch": "ProRes"}
            info.codec = codec.get(payload[12:16], info.codec)
        elif key == b"covr" and payload[4:8] == b"data":
            info.cover = payload[16:]
        elif key in (b"trak", b"mdia", b"minf", b"stbl", b"udta", b"meta", b"ilst"):
            _movie(payload[4:] if key == b"meta" else payload, info, depth + 1)


def _mp4(source, head, info):
    # moov may follow several GiB of video data. Jump by validated box lengths.
    at = start = 0
    for _ in range(24):
        if at + 8 > source.size:
            return
        pos = at - start
        if pos + 16 > len(head):
            head = source.read(at, min(4096, source.size - at))
            start, pos = at, 0
        key, skip, size = _atom(head[pos:pos + 16], source.size - at)
        if key == b"moov":
            data = head[pos + skip:pos + min(size, _MOVIE)]
            if size > _MOVIE:
                # A large sample table often follows the movie/track headers.
                # Read only the prefix, keeping any complete metadata boxes.
                if not data:
                    data = source.read(at + skip, min(size - skip, _HEADER))
            elif len(data) < size - skip:
                data = source.read(at + skip, size - skip)
            _movie(data, info)
            return
        at += size


def _vint(data, at, keep_marker):
    if at >= len(data) or not data[at]:
        raise ValueError
    n = 9 - data[at].bit_length()
    if at + n > len(data):
        raise ValueError
    value = int.from_bytes(data[at:at + n], "big")
    return (value if keep_marker else value & ((1 << (7 * n)) - 1)), at + n


def _matroska(data, info):
    fields = {}

    def walk(start, end, depth):
        for _ in range(1024):
            if depth > 6 or start >= end:
                return
            key, at = _vint(data, start, True)
            n, at = _vint(data, at, False)
            start = min(end, at + n)
            if key in (0x18538067, 0x1549A966, 0x1654AE6B, 0xAE, 0xE0):
                walk(at, start, depth + 1)
            elif at + n <= end and n <= 32:
                value = data[at:start]
                if key in (0x2AD7B1, 0xB0, 0xBA):
                    fields[key] = int.from_bytes(value, "big")
                elif key == 0x4489 and n in (4, 8):
                    fields[key] = struct.unpack(">f" if n == 4 else ">d", value)[0]
                elif key == 0x86:
                    info.codec = {b"V_VP9": "VP9", b"V_VP8": "VP8", b"V_AV1": "AV1",
                                  b"V_MPEG4/ISO/AVC": "H.264", b"V_MPEGH/ISO/HEVC": "HEVC"}.get(value, info.codec)

    walk(0, len(data), 0)
    info.size(fields.get(0xB0, 0), fields.get(0xBA, 0))
    info.duration = fields.get(0x4489, 0) * fields.get(0x2AD7B1, 1_000_000) / 1e9


def inspect(source):
    info = Metadata()
    head = source.read(0, min(source.size, _HEADER))
    try:
        if head[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"wide"):
            _mp4(source, head, info)
        elif head.startswith(b"\x1aE\xdf\xa3"):
            _matroska(head, info)
        elif head.startswith(b"RIFF") and head[8:12] == b"AVI ":
            at = head.find(b"avih")
            if at >= 0:
                micros, frames, w, h = struct.unpack_from("<I12xI12xII", head, at + 8)
                info.size(w, h)
                info.duration = micros * frames / 1e6
        elif head.startswith(b"RIFF") and head[8:12] == b"WAVE" and head[12:16] == b"fmt ":
            rate, per_second = struct.unpack_from("<II", head, 24)
            at = head.find(b"data", 20 + int.from_bytes(head[16:20], "little"))
            if at >= 0 and per_second:
                info.duration = int.from_bytes(head[at + 4:at + 8], "little") / per_second
                info.codec = f"{rate:,} Hz"
        elif head.startswith(b"fLaC") and len(head) >= 42:
            packed = int.from_bytes(head[18:26], "big")
            rate, samples = packed >> 44, packed & ((1 << 36) - 1)
            if rate:
                info.duration, info.codec = samples / rate, f"{rate:,} Hz"
    except (ValueError, struct.error):
        pass  # A partial header may still contain validated fields.
    return info
