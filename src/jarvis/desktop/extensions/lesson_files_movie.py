"""Local, non-fragmented MP4/MOV edits without decoding or following data references."""
from array import array
from bisect import bisect_right
from dataclasses import dataclass
from heapq import merge
from itertools import chain
from struct import Struct, iter_unpack, pack, pack_into, unpack_from


# Keep ordinary self-contained camera and desktop movie entries. A mislabeled
# audio sample entry must never become the surviving picture track on mute.
_VIDEO = frozenset(
    b"avc1 avc2 avc3 avc4 hvc1 hev1 dvhe dvh1 dva1 dvav av01 vp08 vp09 mp4v "
    b"jpeg mjpa mjpb mjpg h263 s263 apco apcs apcn apch ap4h ap4x aprh aprn "
    b"dvcp dvcv dvpp dv5n dv5p".split()
) | {b"raw ", b"png ", b"rle ", b"dvc "}
_AUDIO = frozenset(
    b"mp4a alac ac-3 ec-3 ac-4 fLaC Opus samr sawb lpcm sowt twos in24 in32 fl32 "
    b"fl64 ulaw alaw ima4 .mp3 aach aacl aace aacf".split()
) | {b"raw ", b"aac "}
_SAMPLES = {b"vide": (78, _VIDEO), b"soun": (28, _AUDIO),
            b"meta": (8, (b"mebx", b"gpmd")), b"tmcd": (26, (b"tmcd",))}
_LOCAL_REFERENCES = tuple(pack(">III4sI", 0, 1, 12, name, 1) for name in (b"url ", b"alis"))


class UnknownOrientation(ValueError):
    """The existing transform cannot be interpreted as a plain quarter turn."""


@dataclass(frozen=True)
class _Box:
    kind: bytes
    start: int
    body: int
    end: int

    @property
    def size(self):
        return self.end - self.start


@dataclass(frozen=True)
class _Track:
    kind: bytes
    parts: tuple
    table: tuple
    identity: int
    duration: int
    angles: tuple


def _boxes(read, start, end):
    """A single bounded level of ISO BMFF boxes, including 64-bit sizes."""
    result = []
    while start < end:
        if end - start < 8 or len(result) >= 1024:
            raise ValueError
        size, kind = unpack_from(">I4s", read(start, 8))
        body = start + 8
        if size == 1:
            if end - body < 8:
                raise ValueError
            size, = unpack_from(">Q", read(body, 8))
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
    width, height = unpack_from(">II", data, box.end - 8)
    if not 0 < width < 2**31 or not 0 < height < 2**31:
        raise ValueError
    if orientation == "keep":
        return ()
    unit, scale = 1 << 16, 1 << 30
    matrices = {
        "0": (unit, 0, 0, 0, unit, 0, 0, 0, scale),
        "90": (0, unit, 0, -unit, 0, 0, height, 0, scale),
        "180": (-unit, 0, 0, 0, -unit, 0, width, height, scale),
        "270": (0, -unit, 0, unit, 0, 0, 0, width, scale),
    }
    original = unpack_from(">9i", data, box.end - 44)
    # Some encoders leave translation at zero. Never infer an angle from a
    # mirrored, scaled, cropped or otherwise custom transform.
    current = next((key for key, matrix in matrices.items() if original == matrix
                    or original == (*matrix[:6], 0, 0, scale)), None)
    if orientation in ("cw", "ccw"):
        # Verification needs the absolute target recorded during input preview.
        if verify:
            raise ValueError
        if current is None:
            raise UnknownOrientation
        orientation = str((int(current) + (90 if orientation == "cw" else -90)) % 360)
    if orientation not in matrices or verify and original != matrices[orientation]:
        raise ValueError
    pack_into(">9i", data, box.end - 44, *matrices[orientation])
    return (current, orientation) if current is not None else ()


def _clock(data, box, size):
    if (box.end - box.body < size or data[box.body] not in (0, 1)
            or box.end - box.body != size + 12 * data[box.body]
            or not unpack_from(">I", data, box.body + 12 + 8 * data[box.body])[0]):
        raise ValueError


def _entries(data, box, width, *, versioned=False):
    flags, count = unpack_from(">II", data, box.body)
    if (flags not in ((0, 1 << 24) if versioned else (0,))
            or not 1 <= count <= 1_000_000 or box.end != box.body + 8 + count * width):
        raise ValueError
    return count


def _track(data, read, children, track, orientation, verify):
    parts = children(track)
    _allowed(parts, b"tkhd edts mdia udta tref tapt free")
    header = _one(parts, b"tkhd")
    # Version 1 has 64-bit creation time, modification time and duration.
    _clock(data, header, 84)  # At +12/+20 the required nonzero field is track_ID.
    version = data[header.body]
    position = header.body + 12 + 8 * version
    identity, = unpack_from(">I", data, position)
    duration, = unpack_from(">Q" if version else ">I", data, position + 8)
    if any(part.kind == b"edts" for part in parts):
        edits = children(_one(parts, b"edts"))
        _allowed(edits, b"elst free")
        timeline = _one(edits, b"elst")
        _entries(data, timeline, 20 if data[timeline.body] else 12, versioned=True)
    mdia = children(_one(parts, b"mdia"))
    _allowed(mdia, b"mdhd hdlr minf elng free")
    _clock(data, _one(mdia, b"mdhd"), 24)
    handler = _one(mdia, b"hdlr")
    kind = bytes(data[handler.body + 8:handler.body + 12])
    # iOS recordings can carry a timed metadata track alongside picture and sound.
    if handler.end - handler.body < 12 or kind not in _SAMPLES:
        raise ValueError
    angles = _rotate(data, header, orientation, verify) if kind == b"vide" else ()
    info = children(_one(mdia, b"minf"))
    _allowed(info, b"vmhd smhd gmhd nmhd hdlr dinf stbl free")
    headers = [box.kind for box in info if box.kind in (b"vmhd", b"smhd", b"gmhd", b"nmhd")]
    if (len(headers) > 1 or b"vmhd" in headers and kind != b"vide"
            or b"smhd" in headers and kind != b"soun"):
        raise ValueError
    links = children(_one(info, b"dinf"))
    _allowed(links, b"dref free")
    refs = _one(links, b"dref")
    # A self-contained QuickTime alias consists solely of the local flag.
    # Neither URL nor alias records may contain a path or any trailing payload.
    if data[refs.body:refs.end] not in _LOCAL_REFERENCES:
        raise ValueError
    table = children(_one(info, b"stbl"))
    _allowed(table, b"stsd stts ctts cslg stss sdtp stsc stsz stco co64 sgpd sbgp subs padb stps free")
    description = _one(table, b"stsd")
    if unpack_from(">II", data, description.body) != (0, 1):
        raise ValueError
    sample, = _boxes(read, description.body + 8, description.end)
    minimum, formats = _SAMPLES[kind]
    if (sample.end - sample.body < minimum or sample.kind not in formats
            or unpack_from(">H", data, sample.body + 6)[0] != 1):
        raise ValueError
    return _Track(kind, tuple(parts), tuple(table), identity, duration, angles)


def _timing(data, track, samples, check):
    """Cross-check decode times, composition offsets and sync sample numbers."""
    view = memoryview(data)
    table = track.table
    if any(box.kind == b"sdtp" for box in table):
        flags = _one(table, b"sdtp")
        if flags.end - flags.body != 4 + samples or data[flags.body:flags.body + 4] != bytes(4):
            raise ValueError
    for name in (b"stts", b"ctts", b"stss", b"stps"):
        if name != b"stts" and not any(box.kind == name for box in table):
            continue
        box = _one(table, name)
        pairs = name in (b"stts", b"ctts")
        _entries(data, box, 8 if pairs else 4, versioned=name == b"ctts")
        total = duration = 0
        for i, row in enumerate(iter_unpack(">II" if pairs else ">I", view[box.body + 8:box.end])):
            if not i % 4096:
                check()
            if pairs:
                if not row[0]:
                    raise ValueError
                total += row[0]
                if name == b"stts":
                    duration += row[0] * row[1]
            else:
                if not total < row[0] <= samples:
                    raise ValueError
                total = row[0]
        if pairs and total != samples:
            raise ValueError
        if name == b"stts" and track.kind in (b"vide", b"soun") and not duration:
            raise ValueError


def _chunks(data, track, check):
    """Yield source spans in track order. No allocation proportional to sample count."""
    table = track.table
    sizes = _one(table, b"stsz")
    flags, fixed, samples = unpack_from(">III", data, sizes.body)
    if (flags or not samples or sizes.end != sizes.body + 12 + (0 if fixed else 4 * samples)):
        raise ValueError
    view = memoryview(data)
    _timing(data, track, samples, check)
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
                for n, (size,) in enumerate(iter_unpack(">I", view[start:start + 4 * block])):
                    if not size:
                        raise ValueError
                    if n and not n % 4096:
                        check()
                    length += size
            pos = offsets.body + 8 + entry.size * (current - 1)
            offset, = entry.unpack_from(data, pos)
            yield offset, length, track.kind, entry, pos
            consumed += block
        first, block, ref = end, following, index
    if consumed != samples:
        raise ValueError


def _rewrite(data, head, orientation, check, verify):
    def read(start, size):
        return data[start:start + size]

    def children(box):
        return _boxes(read, box.body, box.end)

    movie = _boxes(read, head, len(data))
    _allowed(movie, b"mvhd trak udta meta free skip")
    clock = _one(movie, b"mvhd")
    _clock(data, clock, 100)
    for item in movie:
        if item.kind == b"meta":
            # Both QuickTime and full-box metadata. Exclude iloc, dinf and references.
            pos = item.body + (4 if data[item.body:item.body + 4] == bytes(4) else 0)
            metadata = _boxes(read, pos, item.end)
            _allowed(metadata, b"hdlr keys ilst free")
            handler = _one(metadata, b"hdlr")
            if handler.end - handler.body < 12:
                raise ValueError
    boxes = [box for box in movie if box.kind == b"trak"]
    if not 1 <= len(boxes) <= 16:
        raise ValueError
    tracks = []
    for box in boxes:
        check()
        tracks.append(_track(data, read, children, box, orientation, verify))
    identities = {track.identity for track in tracks}
    if len(identities) != len(tracks):
        raise ValueError
    for track in tracks:
        if any(part.kind == b"tref" for part in track.parts):
            for refs in children(_one(track.parts, b"tref")):
                if not 4 <= refs.end - refs.body <= 4 * len(tracks) or (refs.end - refs.body) % 4:
                    raise ValueError
                for identity, in iter_unpack(">I", data[refs.body:refs.end]):
                    if identity == track.identity or identity not in identities:
                        raise ValueError
    video, = (track for track in tracks if track.kind == b"vide")
    return clock, tracks, video


def _video_parts(data, clock, video, verify):
    """Keep only the surviving track and use its duration in the movie time scale."""
    version = data[clock.body]
    duration = Struct(">Q" if version else ">I")
    pos = clock.body + 16 + 8 * version
    header = _one(video.parts, b"tkhd")
    if (not 0 < video.duration < (1 << (8 * duration.size)) - 1
            or not data[header.body] and video.duration == 0xffffffff
            or verify and duration.unpack_from(data, pos)[0] != video.duration):
        raise ValueError
    duration.pack_into(data, pos, video.duration)
    # No track references, user metadata or padding from discarded tracks.
    return [box for box in video.parts if box.kind in (b"tkhd", b"edts", b"tapt", b"mdia")]


def _video_only(data, clock, parts, brand, spans, length, wide):
    """Stream only referenced video bytes into a new mdat. Never copy gaps or audio."""
    track_size = 8 + sum(part.size for part in parts)
    movie = bytearray(pack(">I4s", 8 + clock.size + track_size, b"moov"))
    movie.extend(data[clock.start:clock.end])
    movie.extend(pack(">I4s", track_size, b"trak"))
    for part in parts:
        movie.extend(data[part.start:part.end])
    header = pack(">I4sQ", 1, b"mdat", length + 16) if wide else pack(">I4s", length + 8, b"mdat")
    yield brand.start, brand.end
    yield movie
    yield bytearray(header)
    for i in range(0, len(spans), 2):
        yield spans[i], spans[i + 1]


def layout(stream, size, fast, orientation, check, *, verify=False, mute=False, describe=None):
    """Validate the entire layout before returning byte ranges and replacement headers."""
    def read(start, length):
        stream.seek(start)
        return stream.read(length)

    top = _boxes(read, 0, size)
    _allowed(top, b"ftyp moov mdat free wide skip")
    movie, brand = _one(top, b"moov"), _one(top, b"ftyp")
    media = [box for box in top if box.kind == b"mdat"]
    if (top[0] != brand or brand.end - brand.body < 8 or (brand.end - brand.body) % 4
            or movie.size > 16 * 1024**2 or not media or any(box.end <= box.body for box in media)):
        raise ValueError
    data = bytearray(read(movie.start, movie.size))
    if len(data) != movie.size:
        raise ValueError
    clock, tracks, video = _rewrite(data, movie.body - movie.start, orientation, check, verify)
    move = fast and movie.start > media[0].start
    if verify and move:
        raise ValueError
    if mute:
        parts = _video_parts(data, clock, video, verify)
        # A source over 4 GiB can shrink to a small output. Honour the actual
        # exported header on verification even when its payload is now small.
        wide = media[0].body - media[0].start == 16 if verify else size >= 1 << 32
        base = brand.size + 16 + clock.size + sum(part.size for part in parts) + (16 if wide else 8)
        spans = array("Q")
        if verify and (len(tracks) != 1 or top != [brand, movie, media[0]] or base != media[0].body):
            raise ValueError
    positions = [box.body for box in media]
    last = length = 0
    # Common MP4/MOV tracks are monotone, but different tracks interleave. A
    # physical-order merge catches overlaps within and between them in bounded space.
    streams = (_chunks(data, track, check) for track in tracks)
    for offset, count, kind, entry, pos in merge(*streams, key=lambda chunk: chunk[0]):
        index = bisect_right(positions, offset) - 1
        if index < 0 or offset < last or offset + count > media[index].end:
            raise ValueError
        last = offset + count
        if mute:
            if kind != b"vide":
                continue
            target = base + length
            if verify and target != offset:
                raise ValueError
            length += count
            if spans and spans[-1] == offset:
                spans[-1] = last
            else:
                spans.extend((offset, last))
        else:
            # Moving moov only shifts chunks physically preceding its old location.
            target = offset + (movie.size if move and offset < movie.start else 0)
        if target >= 1 << (8 * entry.size):
            raise ValueError
        if offset != target:
            entry.pack_into(data, pos, target)
    if describe is not None:
        describe(video.angles)
    if mute:
        if verify and base + length != size:
            raise ValueError
        return _video_only(data, clock, parts, brand, spans, length, wide)
    if move:
        top.remove(movie)
        top.insert(1, movie)
    return [data if box is movie else (box.start, box.end) for box in top]
