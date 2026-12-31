"""Allowlisted, size-limited text and metadata extraction from an already pinned file."""
from __future__ import annotations

import colorsys
from contextlib import closing
import os
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib

from ._index_images import color, image


_OFFICE = frozenset("docx docm xlsx xlsm pptx pptm ppsx potx odt ods odp".split())
_IMAGES = frozenset("png jpg jpeg gif bmp webp".split())
_XML = re.compile(
    r"(?:word/(?:document|header\d+|footer\d+)|"
    r"ppt/(?:presentation|theme/theme1|slideMasters/slideMaster1|slides/slide\d+|notesSlides/notesSlide\d+)|"
    r"xl/(?:sharedStrings|worksheets/sheet\d+)|docProps/core|content|meta)\.xml")
_LIMIT = 24_576
_PRIVATE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"(?<![a-z0-9])(?:password|api[_-]?key|token|secret|private[_-]?key|密码|密钥|"
    r"(?:access|refresh|api|auth|session)token|clientsecret)[\"']?\s*[:=：]\s*\S|"
    r"(?:authorization\s*:\s*)?bearer\s+[a-z0-9._-]{20,}", re.I)
_ERRORS = (ValueError, OSError, IndexError, LookupError, OverflowError, ET.ParseError, struct.error,
           zipfile.BadZipFile, zlib.error, RuntimeError, EOFError)


def supported(kind, ext):
    return (ext in _OFFICE or ext in _IMAGES or kind in ("text", "code", "pdf")
            or ext in ("csv", "tsv"))


def _text(data):
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "ignore")
    if b"\0" in data:
        return ""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("gb18030", "replace")


def _archive(stream, size):
    # Bound the central directory before zipfile creates any member objects.
    stream.seek(max(0, size - 65557))
    end = stream.read(65557)
    pos = end.rfind(b"PK\x05\x06")
    if pos < 0 or b"PK\x06\x07" in end[max(0, pos - 20):pos]:
        raise ValueError
    count, length = struct.unpack_from("<HI", end, pos + 10)
    if count > 4096 or length > 1024 * 1024:
        raise ValueError
    return zipfile.ZipFile(stream)


class _Tree(ET.TreeBuilder):
    depth = 0

    def doctype(self, name, pubid, system):
        raise ValueError

    def start(self, tag, attrs):
        self.depth += 1
        if self.depth > 80 or len(tag) > 512 or len(attrs) > 256:
            raise ValueError
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


def _local(name):
    return name.rsplit("}", 1)[-1]


def _level(node, name="val"):
    raw = node.get(name, "")
    if not re.fullmatch(r"-?[0-9]{1,7}", raw):
        raise ValueError
    return int(raw) / 100000


def _swatch(node, value):
    # PowerPoint stores linear scRGB and luminance adjustments as thousandths
    # of one percent. A theme's base color can differ from the rendered fill.
    if _local(node.tag) == "scrgbClr":
        def srgb(component):
            x = max(0., min(1., _level(node, component)))
            return 12.92 * x if x <= .0031308 else 1.055 * x ** (1 / 2.4) - .055
        rgb = tuple(srgb(component) for component in "rgb")
    elif re.fullmatch("[0-9a-fA-F]{6}", value):
        rgb = tuple(x / 255 for x in bytes.fromhex(value))
    else:
        return set()
    for effect in node:
        operation = _local(effect.tag)
        if operation in ("lumMod", "lumOff"):
            h, light, s = colorsys.rgb_to_hls(*rgb)
            light = light * _level(effect) if operation == "lumMod" else light + _level(effect)
            rgb = colorsys.hls_to_rgb(h, max(0., min(1., light)), s)
    return color(tuple(round(x * 255) for x in rgb))


class _Office:
    def __init__(self, archive, desktop):
        self.archive, self.desktop = archive, desktop
        self.budget = 6 << 20
        self.images = 0
        self.width = self.height = 0
        self.palette = {"dk1": "000000", "lt1": "FFFFFF"}
        self.aliases = {"bg1": "lt1", "tx1": "dk1"}
        self.master, self.tags = set(), set()
        self.layouts = {}
        self.words, self.descriptions = [], []

    def _read(self, name, limit):
        info = self.archive.getinfo(name)
        if (info.file_size > min(limit, self.budget) or info.compress_size > 2 << 20 or info.flag_bits & 1 or
                info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or info.file_size > 200 * max(info.compress_size, 1)):
            raise ValueError
        self.budget -= info.file_size
        # Read exact document members only. No expansion onto disk or path
        # resolution, no macros, linked files, archives or active content.
        with self.archive.open(info) as member:
            return member.read(info.file_size + 1)

    def _xml(self, name):
        data = self._read(name, 2 << 20)
        if (b"\0" in data or b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper()
                or data.count(b"<") > 65_536):
            raise ValueError
        return ET.fromstring(data, parser=ET.XMLParser(target=_Tree()))

    def _picture(self, member, element):
        if self.images >= 3:
            return set()
        self.images += 1
        rid = next((v for k, v in element.attrib.items() if _local(k) == "embed"), None)
        if not rid:
            return set()
        parent, name = member.rsplit("/", 1)
        links = self._xml(parent + "/_rels/" + name + ".rels")
        for link in links:
            if link.get("Id") != rid or link.get("TargetMode", "Internal") != "Internal":
                continue
            match = re.fullmatch(r"(?:\.\./|/ppt/)media/([a-zA-Z0-9_-]+\.(?:png|jpe?g|bmp))",
                                 link.get("Target", ""), re.I)
            if match:
                description, tags = image(self._read("ppt/media/" + match[1], 2 << 20), self.desktop)
                self.descriptions.append(description[:512])
                return tags - {"landscape", "portrait", "square"}
        return set()

    def _fill(self, member, element):
        for item in element.iter():
            tag, value = _local(item.tag), item.get("val", "")
            if tag == "blip":
                try:
                    return self._picture(member, item)
                except _ERRORS:
                    return set()
            if tag == "schemeClr":
                value = self.palette.get(self.aliases.get(value, value), "")
            elif tag == "prstClr":
                value = {"black": "000000", "white": "FFFFFF"}.get(value, "")
            elif tag not in ("srgbClr", "sysClr", "scrgbClr"):
                continue
            try:
                return _swatch(item, item.get("lastClr", value))
            except ValueError:
                return set()
        return set()

    def _layout(self, member):
        # Only the layout actually referenced by this slide contributes.
        # Unused templates and all external relationships are ignored.
        name = member.rsplit("/", 1)[-1]
        try:
            for link in self._xml("ppt/slides/_rels/" + name + ".rels"):
                if (link.get("TargetMode", "Internal") != "Internal"
                        or not link.get("Type", "").endswith("/slideLayout")):
                    continue
                match = re.fullmatch(r"(?:\.\./|/ppt/)(slideLayouts/slideLayout[0-9]{1,8}\.xml)",
                                     link.get("Target", ""))
                if match:
                    path = "ppt/" + match[1]
                    if path not in self.layouts:
                        self.layouts[path] = self._background(path, self._xml(path))
                    return self.layouts[path]
        except _ERRORS:
            pass
        return set()

    def _slides(self, member, root):
        if "/theme/" in member:
            for scheme in root.iter():
                if _local(scheme.tag) == "clrScheme":
                    for key in scheme:
                        if len(key):
                            self.palette[_local(key.tag)] = key[0].get("lastClr", key[0].get("val", ""))
            return
        if member.endswith("presentation.xml"):
            for item in root:
                if _local(item.tag) == "sldSz":
                    self.width, self.height = int(item.get("cx", 0)), int(item.get("cy", 0))
            return
        master = "/slideMasters/" in member
        if master:
            for item in root:
                if _local(item.tag) == "clrMap":
                    self.aliases.update(item.attrib)
            self.master = self._background(member, root)
        else:
            self.tags.update(self._background(member, root) or self._layout(member) or self.master)

    def _background(self, member, root):
        background = set()
        for item in root.iter():
            tag = _local(item.tag)
            if tag == "bg":
                background = self._fill(member, item)
            elif tag in ("sp", "pic") and self.width and self.height:
                # Cover slides often use a full-bleed rectangle or picture in
                # place of an explicit background. Ignore small shapes/text.
                ext = item.find("./{*}spPr/{*}xfrm/{*}ext")
                if (ext is not None and int(ext.get("cx", 0)) >= .95 * self.width
                        and int(ext.get("cy", 0)) >= .95 * self.height):
                    fill = item.find("./{*}spPr/{*}solidFill")
                    if fill is None:
                        fill = item.find("./{*}blipFill")
                    if fill is not None:
                        background = self._fill(member, fill) or background
        return background

    def _content(self, root, member):
        line = []
        for node in root.iter():
            tag = _local(node.tag)
            if tag in ("p", "si", "c", "br", "tab") and line:
                self.words.append("".join(line))
                line.clear()
            if node.text:
                if tag in ("t", "v") or (member == "content.xml" and tag in ("p", "span", "h")):
                    line.append(node.text)
                elif tag in ("title", "subject", "description", "keywords", "keyword"):
                    self.descriptions.append(node.text[:512])
                    self.words.append(node.text[:512])
            if tag in ("cNvPr", "docPr"):
                self.descriptions.extend(node.get(k)[:512] for k in ("descr", "title") if node.get(k))
        if line:
            self.words.append("".join(line))

    def read(self):
        names = self.archive.namelist()
        if len(names) > 4096 or len(names) != len(set(names)):
            raise ValueError
        names = [n for n in names if len(n) < 128 and _XML.fullmatch(n)]

        def order(name):
            # Resolve the palette and master before any slide. Read the
            # actual slides before speaker notes for the bounded excerpt.
            for i, prefix in enumerate(("ppt/theme", "ppt/presentation", "ppt/slideMasters", "ppt/slides",
                                        "word/document", "xl/sharedStrings", "content", "docProps")):
                if name.startswith(prefix):
                    return i, len(name), name
            return 9, len(name), name

        for name in sorted(names, key=order)[:256]:
            try:
                root = self._xml(name)
                if name.startswith("ppt/") and not name.startswith("ppt/notes"):
                    self._slides(name, root)
                    if "/slides/" not in name:
                        continue
                self._content(root, name)
            except _ERRORS:
                continue
        return " ".join(self.words), " ".join(self.descriptions), self.tags


def extract(fd, size, kind, ext, desktop):
    """Unsupported, too large, malformed or encrypted files keep name search."""
    text, description, tags = "", "", set()
    try:
        with closing(os.fdopen(os.dup(fd), "rb")) as stream:
            if ext in _OFFICE and size <= 256 << 20:
                with _archive(stream, size) as archive:
                    text, description, tags = _Office(archive, desktop).read()
            elif ext in _IMAGES and size <= 12 << 20:
                description, tags = image(stream.read(size), desktop)
                text = description
            elif kind == "pdf" and size <= 12 << 20:
                from ._index_pdf import pdf
                text = pdf(stream.read(size))
            elif kind in ("text", "code") or ext in ("csv", "tsv"):
                text = _text(stream.read(96 << 10))
    except _ERRORS:
        pass
    text, description = text[:_LIMIT], description[:2048]
    if _PRIVATE.search(text) or _PRIVATE.search(description):
        return "", "", set()
    return " ".join(text.split()), " ".join(description.split()), tags
