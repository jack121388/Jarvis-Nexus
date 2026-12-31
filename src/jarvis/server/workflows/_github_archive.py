"""Read a fixed GitHub ZIP in one pass without storing unrelated file bodies.

The central directory and the local records of selected source files retain
their original offsets. The seekable view fills skipped regions with zeroes
for ZIP end-of-directory probes. A skipped member cannot become a source file:
all central-directory entries must agree with the original local headers.
"""
from __future__ import annotations

from bisect import bisect_right
import struct

from ...resources import _recipe_sources as sources


WIRE = 256 << 20
EXPANDED = 320 << 20
SPOOL = 40 << 20
ENTRIES = 8192
_DIRECTORY = 4 << 20
_HEADER = struct.Struct("<4s5H3I2H")


class TooLarge(Exception):
    """The response exceeds a wire or aggregate expanded-size budget."""


def _valid(condition):
    if not condition:
        raise ValueError("invalid archive")


class Archive:
    def __init__(self, spool, select):
        self.spool, self.select = spool, select
        self._headers = {}
        self._prefix = bytearray()
        self._need = 4
        self._remaining = 0
        self._selected = False
        self._directory = None
        self._starts, self._spans = [], []
        self._position = self._length = self._stored = 0
        self._expanded = self._files = self._bytes = 0
        self._closed = False

    def _store(self, offset, data):
        _valid(self._stored + len(data) <= SPOOL)
        if self.spool.write(data) != len(data):
            raise OSError("archive write")
        if self._spans and self._spans[-1][0] == offset:
            self._spans[-1][0] += len(data)
        else:
            self._starts.append(offset)
            self._spans.append([offset + len(data), self._stored])
        self._stored += len(data)

    def _header(self):
        raw = self._prefix
        if self._need == 4:
            if raw == b"PK\x01\x02":
                self._directory = self._length - 4
                self._store(self._directory, raw)
                raw.clear()
            else:
                _valid(raw == b"PK\x03\x04" and len(self._headers) < ENTRIES)
                self._need = _HEADER.size
            return
        _, version, flags, method, _, _, crc, packed, size, width, extra = _HEADER.unpack_from(raw)
        if self._need == _HEADER.size:
            # No encryption, trailing descriptors, unknown sizes or ZIP64.
            # Never guess the end of a file by searching its body for a marker.
            _valid(version <= 20 and flags in (0, 0x800) and method in (0, 8)
                   and (method != 0 or packed == size) and 0 < width <= 1280 and extra <= 1024)
            self._need += width + extra
            return
        name = raw[_HEADER.size:_HEADER.size + width].decode("utf8" if flags else "cp437")
        _valid(name.isprintable() and "\\" not in name and ":" not in name)
        if self._length + packed > WIRE or self._expanded + size > EXPANDED:
            raise TooLarge
        self._expanded += size
        offset = self._length - len(raw)
        self._headers[offset] = (name, flags, method, crc, packed, size)
        self._selected = self.select(name)
        if self._selected:
            self._files += 1
            self._bytes += size
            _valid(self._files <= sources.MAX_FILES and self._bytes <= sources.MAX_BYTES
                   and size <= 8 << 20)
            self._store(offset, raw)
        self._remaining = packed
        self._need = 4
        raw.clear()

    def write(self, data):
        _valid(not self._closed)
        if self._length + len(data) > WIRE:
            raise TooLarge
        block = memoryview(data)
        while block:
            if self._directory is not None:
                _valid(self._length + len(block) - self._directory <= _DIRECTORY + 22 + 64)
                self._store(self._length, block)
                self._length += len(block)
                break
            if self._remaining:
                take = min(len(block), self._remaining)
                if self._selected:
                    self._store(self._length, block[:take])
                self._length += take
                self._remaining -= take
            else:
                take = min(len(block), self._need - len(self._prefix))
                self._prefix.extend(block[:take])
                self._length += take
                if len(self._prefix) == self._need:
                    self._header()
            block = block[take:]
        return len(data)

    def finish(self):
        _valid(not self._closed and self._directory is not None and self._headers)
        self._closed = True
        self._position = 0

    def check_index(self, archive):
        _valid(self._closed and archive.start_dir == self._directory
               and len(archive.infolist()) == len(self._headers))
        seen = set()
        for row in archive.infolist():
            key = row.header_offset
            _valid(key not in seen and self._headers.get(key) == (
                row.orig_filename, row.flag_bits, row.compress_type, row.CRC,
                row.compress_size, row.file_size))
            seen.add(key)

    def tell(self):
        return self._position

    def seekable(self):
        return self._closed

    def seek(self, offset, whence=0):
        _valid(self._closed and whence in (0, 1, 2))
        pos = (0, self._position, self._length)[whence] + offset
        if pos < 0 or pos > self._length:
            raise OSError("archive seek")
        self._position = pos
        return pos

    def read(self, amount=-1):
        _valid(self._closed)
        start = self._position
        end = self._length if amount < 0 else min(self._length, start + amount)
        # zipfile reads the central directory, the small end probe or one
        # bounded source block. Never allocate the full logical ZIP.
        _valid(0 <= end - start <= 9 << 20)
        result = bytearray(end - start)
        idx = max(0, bisect_right(self._starts, start) - 1)
        while idx < len(self._starts) and self._starts[idx] < end:
            begin = self._starts[idx]
            limit, disk = self._spans[idx]
            left, right = max(begin, start), min(limit, end)
            if left < right:
                self.spool.seek(disk + left - begin)
                if self.spool.readinto(memoryview(result)[left - start:right - start]) != right - left:
                    raise OSError("archive read")
            idx += 1
        self._position = end
        return bytes(result)
