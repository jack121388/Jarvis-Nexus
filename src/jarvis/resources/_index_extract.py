"""Allowlisted, size-limited text and metadata extraction from an already pinned file."""
from __future__ import annotations

import colorsys
from contextlib import closing
from itertools import islice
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
    r"ppt/(?:presentation|slides/slide\d+|notesSlides/notesSlide\d+)|"
    r"xl/(?:sharedStrings|worksheets/sheet\d+)|docProps/core|content|meta)\.xml")
_PARTS = {
    "slideLayout": "slideLayouts/slideLayout",
    "slideMaster": "slideMasters/slideMaster",
    "theme": "theme/theme",
}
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


def _swatch(node, value, effects=()):
    # PowerPoint stores linear scRGB and luminance adjustments as thousandths
    # of one percent. A theme's base color can differ from the rendered fill.
    if len(node) + len(effects) > 32:
        return set()
    if _local(node.tag) == "scrgbClr":
        def srgb(component):
            x = max(0., min(1., _level(node, component)))
            return 12.92 * x if x <= .0031308 else 1.055 * x ** (1 / 2.4) - .055
        rgb = tuple(srgb(component) for component in "rgb")
    elif re.fullmatch("[0-9a-fA-F]{6}", value):
        rgb = tuple(x / 255 for x in bytes.fromhex(value))
    else:
        return set()
    for effect in (*node, *effects):
        operation = _local(effect.tag)
        if operation in ("lumMod", "lumOff"):
            h, light, s = colorsys.rgb_to_hls(*rgb)
            light = light * _level(effect) if operation == "lumMod" else light + _level(effect)
            rgb = colorsys.hls_to_rgb(h, max(0., min(1., light)), s)
        elif operation in ("tint", "shade"):
            weight = max(0., min(1., _level(effect)))
            base = 1 - weight if operation == "tint" else 0.
            rgb = tuple(base + x * weight for x in rgb)
    return color(tuple(round(x * 255) for x in rgb))


class _Office:
    def __init__(self, archive, desktop):
        self.archive, self.desktop = archive, desktop
        self.budget = 6 << 20
        self.images = 0
        self.width = self.height = 0
        self.pages, self.themes, self.pictures = {}, {}, {}
        self.tags = set()
        self.words, self.notes, self.descriptions = [], [], []
        self.title, self.picture_text = "", []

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
        rid = next((v for k, v in element.attrib.items() if _local(k) == "embed"), None)
        if (member, rid) in self.pictures:
            return self.pictures[member, rid]
        if not rid or self.images >= 3:
            return set()
        self.images += 1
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
                self.pictures[member, rid] = tags - {"landscape", "portrait", "square"}
                return self.pictures[member, rid]
        return set()

    def _fill(self, member, element, aliases, palette, styles):
        reference = element if _local(element.tag) == "fillRef" else element.find("./{*}bgRef")
        if reference is not None:
            # A background style may supply its own fill. Only phClr takes
            # the color (and its transforms) from the slide's reference.
            index = int(reference.get("idx", "0"))
            if index in styles:
                member, element = styles[index]
        for item in islice(element.iter(), 64):
            tag, value = _local(item.tag), item.get("val", "")
            effects = ()
            if tag == "schemeClr" and value == "phClr" and reference is not None and len(reference):
                item, effects = reference[0], item
                tag, value = _local(item.tag), item.get("val", "")
            if tag == "blip":
                try:
                    return self._picture(member, item)
                except _ERRORS:
                    return set()
            if tag == "schemeClr":
                value = palette.get(aliases.get(value, value), "")
            elif tag == "prstClr":
                value = {"black": "000000", "white": "FFFFFF"}.get(value, "")
            elif tag not in ("srgbClr", "sysClr", "scrgbClr"):
                continue
            try:
                return _swatch(item, item.get("lastClr", value), effects)
            except ValueError:
                return set()
        return set()

    def _related(self, member, kind):
        # Follow exactly one internal slide -> layout -> master -> theme
        # edge at a time. Never resolve arbitrary paths or external targets.
        parent, name = member.rsplit("/", 1)
        path = parent + "/_rels/" + name + ".rels"
        try:
            for link in self._xml(path):
                if (link.get("TargetMode", "Internal") != "Internal"
                        or not link.get("Type", "").endswith("/" + kind)):
                    continue
                match = re.fullmatch(r"(?:\.\./|/ppt/)(" + _PARTS[kind] + r"[0-9]{1,8}\.xml)",
                                     link.get("Target", ""))
                if match:
                    return "ppt/" + match[1]
        except _ERRORS:
            pass
        return ""

    def _theme(self, member):
        if member not in self.themes:
            palette, styles = {"dk1": "000000", "lt1": "FFFFFF"}, {}
            self.themes[member] = palette, styles
            if member:
                try:
                    theme = self._xml(member)
                except _ERRORS:
                    return palette, styles
                scheme = theme.find(".//{*}clrScheme")
                if scheme is not None:
                    for key in scheme[:16]:
                        if len(key):
                            palette[_local(key.tag)] = key[0].get("lastClr", key[0].get("val", ""))
                for name, base in (("fillStyleLst", 1), ("bgFillStyleLst", 1001)):
                    fills = theme.find(".//{*}fmtScheme/{*}" + name)
                    if fills is not None:
                        for i, fill in enumerate(fills[:32], base):
                            styles[i] = member, fill
        return self.themes[member]

    def _page(self, member, kind):
        if member not in self.pages:
            result = "", None, {}
            if member:
                try:
                    root = self._xml(member)
                    mapping = root.find("./{*}clrMap" if kind == "theme" else
                                        "./{*}clrMapOvr/{*}overrideClrMapping")
                    result = (self._related(member, kind), self._background(root),
                              mapping.attrib if mapping is not None else {})
                except _ERRORS:
                    pass
            self.pages[member] = result
        return self.pages[member]

    def _slides(self, member, root):
        if member.endswith("presentation.xml"):
            for item in root:
                if _local(item.tag) == "sldSz":
                    self.width, self.height = int(item.get("cx", 0)), int(item.get("cy", 0))
            return
        background = self._background(root)
        if (background is not None and _local(background.tag) != "fillRef"
                and background.find("./{*}bgRef") is None and background.find(".//{*}schemeClr") is None):
            # A literal slide fill is independent of every template.
            self.tags.update(self._fill(member, background, {}, {}, {}))
            return
        layout = self._related(member, "slideLayout")
        master, layout_bg, layout_map = self._page(layout, "slideMaster")
        theme, master_bg, master_map = self._page(master, "theme")
        aliases = {"bg1": "lt1", "tx1": "dk1", "bg2": "lt2", "tx2": "dk2"}
        aliases.update(master_map)
        override = root.find("./{*}clrMapOvr/{*}overrideClrMapping")
        if override is not None:
            aliases.update(override.attrib)
        elif root.find("./{*}clrMapOvr/{*}masterClrMapping") is None:
            aliases.update(layout_map)
        for source, bg in ((member, background), (layout, layout_bg), (master, master_bg)):
            if bg is not None:
                self.tags.update(self._fill(source, bg, aliases, *self._theme(theme)))
                break

    def _cover(self, item):
        # Only count the portion of a full-bleed shape visible on the slide.
        props = item.find("./*/{*}cNvPr")
        if props is not None and props.get("hidden") in ("1", "true"):
            return None
        size = item.find("./{*}spPr/{*}xfrm/{*}ext")
        if size is None:
            return None
        offset = item.find("./{*}spPr/{*}xfrm/{*}off")
        for axis, extent in (("x", self.width), ("y", self.height)):
            origin = int(offset.get(axis, 0)) if offset is not None else 0
            end = origin + int(size.get("c" + axis, 0))
            if min(extent, end) - max(0, origin) < .95 * extent:
                return None
        fill = item.find("./{*}spPr/{*}solidFill")
        if fill is not None:
            alpha = fill.find("./*/{*}alpha")
            if alpha is not None and _level(alpha) < .5:
                return None
            return fill
        if _local(item.tag) == "pic":
            return item.find("./{*}blipFill")
        props = item.find("./{*}spPr")
        if any(_local(child.tag).endswith("Fill") for child in props):
            return None
        reference = item.find("./{*}style/{*}fillRef")
        if reference is not None and reference.get("idx") not in (None, "0", "1000"):
            return reference
        return None

    def _background(self, root):
        background = None
        for item in root.iter():
            tag = _local(item.tag)
            if tag == "bg":
                background = item
            elif tag in ("sp", "pic") and min(self.width, self.height) > 0:
                try:
                    fill = self._cover(item)
                except ValueError:
                    continue
                if fill is not None:
                    background = fill
        return background

    def _content(self, root, member):
        words = self.notes if member.startswith("ppt/notesSlides/") else self.words
        line = []
        for node in root.iter():
            tag = _local(node.tag)
            if tag in ("p", "si", "c", "br", "tab") and line:
                words.append("".join(line))
                line.clear()
            if node.text:
                if tag in ("t", "v") or (member == "content.xml" and tag in ("p", "span", "h")):
                    line.append(node.text)
                elif tag in ("title", "subject", "description", "keywords", "keyword"):
                    if tag == "title" and member == "docProps/core.xml":
                        self.title = node.text[:512]
                    self.descriptions.append(node.text[:512])
                    words.append(node.text[:512])
            if tag in ("cNvPr", "docPr"):
                self.descriptions.extend(node.get(k)[:512] for k in ("descr", "title") if node.get(k))
            elif tag == "nvPicPr" and member.startswith("ppt/slides/"):
                props = node.find("./{*}cNvPr")
                if props is not None:
                    self.picture_text.extend(props.get(k)[:512] for k in ("title", "descr") if props.get(k))
            elif tag == "cSld" and node.get("name") and member.startswith("ppt/slides/"):
                words.append(node.get("name")[:512])
        if line:
            words.append("".join(line))

    def read(self):
        names = self.archive.namelist()
        if len(names) > 4096 or len(names) != len(set(names)):
            raise ValueError
        names = [n for n in names if len(n) < 128 and _XML.fullmatch(n)]

        def order(name):
            # Read dimensions first, then actual slides before speaker notes.
            for i, prefix in enumerate(("ppt/presentation", "ppt/slides",
                                        "word/document", "xl/sharedStrings", "content", "docProps")):
                if name.startswith(prefix):
                    return i, len(name), name
            return 9, len(name), name

        for name in sorted(names, key=order)[:256]:
            try:
                root = self._xml(name)
                if name.startswith("ppt/") and not name.startswith("ppt/notes"):
                    try:
                        self._slides(name, root)
                    except _ERRORS:
                        pass  # Broken styling must not discard the slide text.
                    if "/slides/" not in name:
                        continue
                self._content(root, name)
            except _ERRORS:
                continue
        text = " ".join(self.words)
        if self.notes:
            # Keep a speaker-note excerpt even when the slides alone would
            # exhaust the existing text limit. Short notes leave room for text.
            notes = " ".join(self.notes)
            text = text[:_LIMIT - 1 - min(len(notes), 4096)] + " " + notes
        descriptions = self.descriptions
        if "ppt/presentation.xml" in names:
            # Preserve the document title and picture alternatives before
            # repeated shape descriptions consume the metadata budget.
            if self.title:
                self.picture_text.insert(0, self.title)
            descriptions = dict.fromkeys(self.picture_text + descriptions)
        return text[:_LIMIT], " ".join(descriptions), self.tags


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
