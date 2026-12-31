"""Read bounded project metadata. Never load code, pixels or embedded files."""
from __future__ import annotations

from collections import Counter
import hashlib
from html.parser import HTMLParser
import re
import struct
import zipfile

from ...resources._index_extract import _archive


def _read(stream, length):
    raw = stream.read(length)
    if len(raw) != length:
        raise ValueError
    return raw


class _Bookmarks(HTMLParser):
    """Count exact repeated web URLs without retaining titles or URL strings."""

    def __init__(self):
        super().__init__()
        self.web = self.skipped = 0
        self.unique = set()

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        address = dict(attrs).get("href") or ""
        if len(address) > 8192 or not re.fullmatch(r"https?://[^/\s?#@]{1,255}(?:[/#?]\S*)?", address, re.I):
            self.skipped += 1
            return
        self.web += 1
        self.unique.add(hashlib.sha256(address.encode("utf-8")).digest())


def bookmarks(stream, size, suffix):
    text = _read(stream, size).decode("utf-8-sig").lstrip()
    if not text.startswith("<!DOCTYPE NETSCAPE-Bookmark-file-1>") or text.count("<") > 100_000:
        raise ValueError
    parser = _Bookmarks()
    try:
        parser.feed(text)
        parser.close()
    except AssertionError:  # Older HTMLParser versions reject unknown declarations this way.
        raise ValueError from None
    return {"HTTP / HTTPS": parser.web, "不同网址": len(parser.unique),
            "重复书签": parser.web - len(parser.unique), "已跳过": parser.skipped}


def blender(stream, size, suffix):
    header = _read(stream, 12)
    if not re.fullmatch(rb"BLENDER[_-][vV][2-4][0-9][0-9]", header):
        raise ValueError
    version = int(header[9:])
    order = "<" if header[8:9] == b"v" else ">"
    width = 24 if header[7:8] == b"-" else 20
    counts = Counter()
    offset = 12
    for _ in range(131_072):
        code, length = struct.unpack(order + "4si", _read(stream, 8))
        offset += width + length
        if length < 0 or offset > size:
            raise ValueError
        if code == b"ENDB":
            if length or offset != size or not counts[b"DNA1"]:
                raise ValueError
            return {"Blender": f"{version // 100}.{version % 100}",
                    "场景": counts[b"SC"], "对象": counts[b"OB"], "网格": counts[b"ME"],
                    "材质": counts[b"MA"], "图像": counts[b"IM"], "外部库": counts[b"LI"]}
        counts[code.strip(b"\0")] += 1
        stream.seek(offset)
    raise ValueError


_MODES = {0: "Bitmap", 1: "Grayscale", 2: "Indexed", 3: "RGB", 4: "CMYK",
          7: "Multichannel", 8: "Duotone", 9: "Lab"}


def photoshop(stream, size, suffix):
    sig, version, reserved, channels, h, w, depth, mode = struct.unpack(
        ">4sH6sHIIHH", _read(stream, 26))
    limit = 30_000 if version == 1 else 300_000
    if (sig != b"8BPS" or version != (1 if suffix == ".psd" else 2) or any(reserved)
            or not 1 <= channels <= 56 or not 1 <= h <= limit or not 1 <= w <= limit
            or depth not in (1, 8, 16, 32) or mode not in _MODES):
        raise ValueError

    def length(n):
        return int.from_bytes(_read(stream, n), "big")

    for _ in range(2):  # Color mode data and image resources.
        count = length(4)
        if stream.tell() + count > size:
            raise ValueError
        stream.seek(count, 1)
    width = 4 if version == 1 else 8
    section = length(width)
    end = stream.tell() + section
    if end + 2 > size:
        raise ValueError
    # Some versions store additional layers in tagged blocks. Report only
    # records in the primary layer section, never infer visible layer counts.
    layers = 0
    if section:
        info = length(width)
        if stream.tell() + info > end or info == 1:
            raise ValueError
        if info:
            layers = abs(struct.unpack(">h", _read(stream, 2))[0])
            if layers * 34 + 2 > info:
                raise ValueError
    stream.seek(end)
    if length(2) > 3:
        raise ValueError
    return {"Photoshop": suffix[1:].upper(), "画布": f"{w} × {h} px", "色彩模式": _MODES[mode],
            "每通道位深": f"{depth} bit", "通道": channels, "主图层记录": layers}


def office(stream, size, suffix):
    try:
        # Shared indexer bounds the ZIP central directory before parsing it.
        with _archive(stream, size) as archive:
            entries = archive.infolist()
    except (zipfile.BadZipFile, struct.error, NotImplementedError):
        raise ValueError from None
    if len(entries) > 4096 or any(i.flag_bits & 1 or i.orig_filename != i.filename for i in entries):
        raise ValueError
    names = {i.filename.lower() for i in entries if not i.is_dir()}
    kind, main = {".do": ("Word", "word/document.xml"), ".xl": ("Excel", "xl/workbook.xml"),
                  ".pp": ("PowerPoint", "ppt/presentation.xml")}[suffix[:3]]
    if main not in names or "[content_types].xml" not in names or len(names) != sum(
            not item.is_dir() for item in entries):
        raise ValueError

    def count(pattern):
        return sum(bool(re.fullmatch(pattern, name)) for name in names)

    result = {"Office": kind}
    if kind == "Excel":
        result["工作表文件"] = count(r"xl/worksheets/sheet[0-9]+\.xml")
    elif kind == "PowerPoint":
        result["幻灯片文件"] = count(r"ppt/slides/slide[0-9]+\.xml")
        result["备注页文件"] = count(r"ppt/notesslides/notesslide[0-9]+\.xml")
    result.update({"媒体文件": count(r"(?:word|xl|ppt)/media/[^/]+"),
                   "嵌入对象": count(r"(?:word|xl|ppt)/embeddings/[^/]+"),
                   "批注文件": count(r"(?:word|xl|ppt)/(?:comments/)?comments?[0-9]*\.xml"),
                   "vbaProject.bin": count(r"(?:word|xl|ppt)/vbaproject\.bin")})
    return result
