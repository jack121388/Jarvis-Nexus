"""Lossless local MP4/MOV metadata edits. No decoder, external URLs or encoder."""
from dataclasses import dataclass
from itertools import chain
from struct import Struct, iter_unpack, pack, unpack_from


@dataclass(frozen=True)
class _Box:
    kind: bytes
    start: int
    body: int
    end: int


def _boxes(read, start, end):
    """A single bounded level of ISO BMFF boxes, including 64-bit sizes."""
    result = []
    while start < end:
        if end - start < 8 or len(result) >= 1024:
            raise ValueError
        head = read(start, min(16, end - start))
        size, kind = unpack_from(">I4s", head)
        body = start + 8
        if size == 1:
            size, = unpack_from(">Q", head, 8)
            body += 8
        elif size == 0 and kind == b"mdat":
            size = end - start
        if size < body - start or size > end - start:
            raise ValueError
        result.append(_Box(kind, start, body, start + size))
        start += size
    return result


def _one(boxes, kind):
    found, = (box for box in boxes if box.kind == kind)
    return found


def _allowed(boxes, names):
    allowed = names.split()
    if any(box.kind not in allowed for box in boxes):
        raise ValueError


def _rotate(data, box, orientation, verify):
    size = box.end - box.body
    if size < 1 or (data[box.body], size) not in ((0, 84), (1, 96)):
        raise ValueError
    width, height = unpack_from(">II", data, box.end - 8)
    if not 0 < width < 2**31 or not 0 < height < 2**31:
        raise ValueError
    if orientation != "keep":
        # Set an absolute display matrix. Pixel and audio samples stay untouched.
        unit = 1 << 16
        matrices = {
            "0": (unit, 0, 0, unit, 0, 0),
            "90": (0, unit, -unit, 0, height, 0),
            "180": (-unit, 0, 0, -unit, width, height),
            "270": (0, -unit, unit, 0, 0, width),
        }
        a, b, c, d, x, y = matrices[orientation]
        matrix = pack(">9i", a, b, 0, c, d, 0, x, y, 1 << 30)
        if verify and data[box.end - 44:box.end - 8] != matrix:
            raise ValueError
        data[box.end - 44:box.end - 8] = matrix


def _clock(data, box, size):
    if (box.end - box.body < size or data[box.body] not in (0, 1)
            or box.end - box.body != size + 12 * data[box.body]
            or not unpack_from(">I", data, box.body + 12 + 8 * data[box.body])[0]):
        raise ValueError


def _entries(data, box, width):
    flags, count = unpack_from(">II", data, box.body)
    if flags or not 1 <= count <= 1_000_000 or box.end != box.body + 8 + count * width:
        raise ValueError
    return count


def _adjust(data, read, table, kind, media, shift, check):
    """Check chunk boundaries, sample counts and references before relocating any stream."""
    description = _one(table, b"stsd")
    if unpack_from(">II", data, description.body) != (0, 1):
        raise ValueError
    sample, = _boxes(read, description.body + 8, description.end)
    if (sample.end - sample.body < (78 if kind == b"vide" else 28)
            or sample.kind in (b"encv", b"enca") or unpack_from(">H", data, sample.body + 6)[0] != 1):
        raise ValueError
    sizes = _one(table, b"stsz")
    flags, fixed, samples = unpack_from(">III", data, sizes.body)
    if (flags or not samples or sizes.end != sizes.body + 12 + (0 if fixed else 4 * samples)):
        raise ValueError
    view = memoryview(data)
    times = _one(table, b"stts")
    _entries(data, times, 8)
    if sum(n for n, _ in iter_unpack(">II", view[times.body + 8:times.end])) != samples:
        raise ValueError
    offsets, = (box for box in table if box.kind in (b"stco", b"co64"))
    entry = Struct(">I" if offsets.kind == b"stco" else ">Q")
    chunks = _entries(data, offsets, entry.size)
    mapping = _one(table, b"stsc")
    _entries(data, mapping, 12)
    runs = iter_unpack(">III", view[mapping.body + 8:mapping.end])
    first, block, ref = next(runs)
    if first != 1:
        raise ValueError
    consumed = 0
    for end, following, index in chain(runs, [(chunks + 1, 0, 0)]):
        if not first < end <= chunks + 1 or ref != 1 or block < 1:
            raise ValueError
        for current in range(first, end):
            if not current % 4096:
                check()
            if consumed + block > samples:
                raise ValueError
            length = fixed * block
            if not fixed:
                start = sizes.body + 12 + 4 * consumed
                length = sum(n for n, in iter_unpack(">I", view[start:start + 4 * block]))
            pos = offsets.body + 8 + entry.size * (current - 1)
            offset, = entry.unpack_from(data, pos)
            if (not length or offset < media.body or offset + length > media.end
                    or offset + shift >= 1 << (8 * entry.size)):
                raise ValueError
            if shift:
                entry.pack_into(data, pos, offset + shift)
            consumed += block
        first, block, ref = end, following, index
    if consumed != samples:
        raise ValueError


def _rewrite(data, head, media, shift, orientation, check, verify=False):
    def read(start, size):
        return data[start:start + size]

    def children(box):
        return _boxes(read, box.body, box.end)

    movie = _boxes(read, head, len(data))
    _allowed(movie, b"mvhd trak udta free skip")
    _clock(data, _one(movie, b"mvhd"), 100)
    tracks = [box for box in movie if box.kind == b"trak"]
    if not 1 <= len(tracks) <= 16:
        raise ValueError
    videos = 0
    for track in tracks:
        check()
        parts = children(track)
        _allowed(parts, b"tkhd edts mdia udta tref tapt free")
        mdia = children(_one(parts, b"mdia"))
        _allowed(mdia, b"mdhd hdlr minf elng free")
        _clock(data, _one(mdia, b"mdhd"), 24)
        handler = _one(mdia, b"hdlr")
        kind = bytes(data[handler.body + 8:handler.body + 12])
        if handler.end - handler.body < 12 or kind not in (b"vide", b"soun"):
            raise ValueError
        if kind == b"vide":
            videos += 1
            _rotate(data, _one(parts, b"tkhd"), orientation, verify)
        info = children(_one(mdia, b"minf"))
        _allowed(info, b"vmhd smhd hdlr dinf stbl free")
        refs = _one(children(_one(info, b"dinf")), b"dref")
        # Require a single self-contained data reference. No aliases or paths.
        local = pack(">III4sI", 0, 1, 12, b"url ", 1)
        if data[refs.body:refs.end] != local:
            raise ValueError
        table = children(_one(info, b"stbl"))
        _allowed(table, b"stsd stts ctts cslg stss sdtp stsc stsz stco co64 sgpd sbgp subs padb stps free")
        _adjust(data, read, table, kind, media, shift, check)
    if videos != 1:
        raise ValueError


def layout(stream, size, fast, orientation, check, *, verify=False):
    """Return a sequence of byte ranges and a single edited metadata block."""
    def read(start, length):
        stream.seek(start)
        return stream.read(length)

    top = _boxes(read, 0, size)
    _allowed(top, b"ftyp moov mdat free wide skip")
    movie, media = _one(top, b"moov"), _one(top, b"mdat")
    if (top[0] != _one(top, b"ftyp") or top[0].end - top[0].body < 8
            or movie.end - movie.start > 16 * 1024**2 or media.end <= media.body):
        raise ValueError
    data = bytearray(read(movie.start, movie.end - movie.start))
    if len(data) != movie.end - movie.start:
        raise ValueError
    shift = 0
    if fast and movie.start > media.start:
        if verify:
            raise ValueError
        top.remove(movie)
        top.insert(1, movie)
        shift = len(data)
    _rewrite(data, movie.body - movie.start, media, shift, orientation, check, verify)
    return [data if box is movie else (box.start, box.end) for box in top]
