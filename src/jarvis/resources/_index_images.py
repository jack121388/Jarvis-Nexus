"""Bounded visual descriptors from local image bytes, without a viewer or OCR."""
from __future__ import annotations

import colorsys
from collections import Counter
import re
import struct
import zlib


def color(rgb):
    if isinstance(rgb, str):
        if not re.fullmatch("[0-9a-fA-F]{6}", rgb):
            return set()
        rgb = bytes.fromhex(rgb)
    r, g, b = rgb[:3]
    h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
    brightness = .2126 * r + .7152 * g + .0722 * b
    tags = {"dark"} if brightness < 94 else {"light"} if brightness > 185 else set()
    if v < .22 or (brightness < 62 and s < .25):
        tags.add("black")
    elif s < .14:
        tags.add("white" if v > .86 else "gray")
    else:
        tags.add(next(name for end, name in (
            (16, "red"), (42, "orange"), (68, "yellow"), (162, "green"),
            (193, "cyan"), (257, "blue"), (294, "purple"), (342, "pink"), (361, "red")
        ) if h * 360 < end))
    return tags


def _summary(width, height, samples):
    result = {"landscape" if width > height else "portrait" if width < height else "square"}
    counts = Counter(tag for pixel in samples for tag in color(pixel))
    for tag, count in counts.items():
        if count >= .4 * len(samples):
            result.add(tag)
    return result


def _qt(data):
    # Read a fixed set of raster formats only from a memory buffer. Do not let
    # Qt choose a document/vector plugin or dereference a file name or URL.
    from PySide6.QtCore import QBuffer, QIODevice, QSize
    from PySide6.QtGui import QImageReader

    buffer = QBuffer()
    buffer.setData(data)
    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buffer)
    if bytes(reader.format()) not in (b"png", b"jpeg", b"gif", b"bmp", b"webp"):
        return "", set()
    size = reader.size()
    width, height = size.width(), size.height()
    if min(width, height) < 1 or max(width, height) > 16384 or width * height > 16_000_000:
        return "", set()
    reader.setScaledSize(QSize(min(width, 48), min(height, 48)))
    image = reader.read()
    if image.isNull():
        return "", set()
    samples = []
    for i in range(24):
        x, y = i * image.width() // 24, i * image.height() // 24
        for point in ((x, 0), (x, image.height() - 1), (0, y), (image.width() - 1, y)):
            pixel = image.pixelColor(*point)
            if pixel.alpha() >= 128:
                samples.append(pixel.getRgb())
    names = ("title", "description", "comment", "keywords", "subject", "caption")
    description = " ".join(image.text(k)[:512] for k in image.textKeys()[:32] if k.casefold() in names)
    return description, _summary(width, height, samples)


def _png(data):
    # On a headless Python installation, limit decoding to the first scanline.
    # None/Up and Sub/Paeth are equivalent there. No complete raster allocation.
    if not data.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"):
        return "", set()
    width, height, depth, kind, _, _, interlace = struct.unpack_from(">IIBBBBB", data, 16)
    if not 1 <= width <= 16384 or not height:
        return "", set()
    offset, chunks, words = 33, [], []
    for _ in range(256):
        if offset + 12 > len(data):
            break
        length, tag = struct.unpack_from(">I4s", data, offset)
        start = offset + 8
        offset += 12 + length
        if offset > len(data) or tag == b"IEND":
            break
        if tag == b"IDAT":
            chunks.append(data[start:start + length])
        elif tag == b"tEXt" and length <= 2048:
            name, _, text = data[start:start + length].partition(b"\0")
            if name.lower() in (b"title", b"description", b"comment", b"keywords", b"subject"):
                words.append(text.decode("latin1"))
    samples = []
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(kind, 0)
    if chunks and channels and not interlace and depth == 8:
        n = width * channels + 1
        row = bytearray(zlib.decompressobj().decompress(b"".join(chunks), n))
        if len(row) == n and row[0] in range(5):
            if row[0] in (1, 3, 4):
                factor = 2 if row[0] == 3 else 1
                for at in range(channels + 1, n):
                    row[at] = (row[at] + row[at - channels] // factor) & 255
            for i in range(48):
                pos = 1 + i * width // 48 * channels
                if kind in (4, 6) and row[pos + channels - 1] < 128:
                    continue
                samples.append(row[pos:pos + 3] if channels > 2 else (row[pos],) * 3)
    return " ".join(words), _summary(width, height, samples)


def _jpeg(data):
    offset, notes = 2, []
    for _ in range(256):
        if offset + 4 >= len(data) or data[offset] != 255:
            break
        code, size = struct.unpack_from(">BH", data, offset + 1)
        if size < 2 or code in (0xda, 0xd9):
            break
        if code == 0xfe:
            notes.append(data[offset + 4:offset + min(size + 2, 514)].decode("utf-8", "ignore"))
        if code in (0xc0, 0xc1, 0xc2, 0xc3) and size > 7:
            height, width = struct.unpack_from(">HH", data, offset + 5)
            return " ".join(notes), _summary(width, height, [])
        offset += size + 2
    return " ".join(notes), set()


def image(data, desktop):
    if desktop:
        try:
            description, tags = _qt(data)
            if tags:
                return description, tags
        except ImportError:
            pass
    if data.startswith(b"\xff\xd8"):
        return _jpeg(data)
    return _png(data)
