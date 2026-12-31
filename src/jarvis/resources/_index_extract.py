"""Allowlisted, size-limited text and metadata extraction from an already pinned file."""
from __future__ import annotations

from contextlib import closing
import os
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib

from ._index_images import image
from ._index_office import fill, integer, layers, local as _local


_OFFICE = frozenset("docx docm xlsx xlsm pptx pptm ppsx potx odt ods odp".split())
_IMAGES = frozenset("png jpg jpeg gif bmp webp".split())
_XML = re.compile(
    r"(?:word/(?:document|header\d+|footer\d+)|"
    r"ppt/(?:presentation|slides/slide\d+|notesSlides/notesSlide\d+)|"
    r"xl/(?:sharedStrings|worksheets/sheet\d+)|docProps/core|content|meta)\.xml")
_PARTS = {
    "slideLayout": "slideLayouts/slideLayout",
    "slideMaster": "slideMasters/slideMaster",
    "notesSlide": "notesSlides/notesSlide",
    "theme": "theme/theme",
    "themeOverride": "theme/theme(?:Override)?",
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


class _Office:
    def __init__(self, archive, desktop):
        self.archive, self.desktop = archive, desktop
        self.budget = 6 << 20
        self.width = self.height = 0
        self.active = None
        self.pages, self.themes = {}, {}
        self.pictures, self.picture_refs = {}, {}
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
        if (member, rid) in self.picture_refs:
            return self.picture_refs[member, rid]
        if not rid or len(self.pictures) >= 3:
            return set()
        self.picture_refs[member, rid] = set()
        parent, name = member.rsplit("/", 1)
        links = self._xml(parent + "/_rels/" + name + ".rels")
        for link in links:
            if (link.get("Id") != rid or link.get("TargetMode", "Internal") != "Internal"
                    or not link.get("Type", "/image").endswith("/image")):
                continue
            match = re.fullmatch(r"(?:\.\./|/ppt/)media/([a-zA-Z0-9_-]+\.(?:png|jpe?g|bmp))",
                                 link.get("Target", ""), re.I)
            if match:
                # Relationship IDs are local to a slide. Count distinct
                # archive members, including failed decodes, against the cap.
                target = "ppt/media/" + match[1]
                if target not in self.pictures:
                    self.pictures[target] = set()
                    description, tags = image(self._read(target, 2 << 20), self.desktop)
                    self.descriptions.append(description[:512])
                    self.pictures[target] = tags - {"landscape", "portrait", "square"}
                self.picture_refs[member, rid] = self.pictures[target]
                return self.pictures[target]
        return set()

    def _links(self, member):
        # Follow only the PowerPoint inheritance chain and local theme
        # overrides. A relationship is never a path to open on the host.
        parent, name = member.rsplit("/", 1)
        result = {}
        try:
            for link in self._xml(parent + "/_rels/" + name + ".rels"):
                kind = link.get("Type", "").rsplit("/", 1)[-1]
                if kind not in _PARTS or link.get("TargetMode", "Internal") != "Internal":
                    continue
                match = re.fullmatch(r"(?:\.\./|/ppt/)(" + _PARTS[kind] + r"[0-9]{1,8}\.xml)",
                                     link.get("Target", ""))
                if match:
                    result.setdefault(kind, "ppt/" + match[1])
        except _ERRORS:
            pass
        return result

    def _active_slides(self, root):
        # Exports may leave slides no longer in the presentation in the ZIP.
        # Older/partial packages with no slide list keep the old fallback.
        listing = root.find("./{*}sldIdLst")
        if listing is None:
            return None
        if not len(listing):
            return {}
        ids = {value: pos for pos, slide in enumerate(listing[:4096]) if _local(slide.tag) == "sldId"
               for key, value in slide.attrib.items() if key.endswith("}id")}
        if not ids:
            return None
        try:
            links = self._xml("ppt/_rels/presentation.xml.rels")
        except _ERRORS:
            return None
        active = {}
        for link in links:
            if (link.get("Id") in ids and link.get("TargetMode", "Internal") == "Internal"
                    and link.get("Type", "/slide").endswith("/slide")):
                match = re.fullmatch(r"(?:/ppt/|\./)?(slides/slide[0-9]{1,8}\.xml)", link.get("Target", ""))
                if match:
                    active["ppt/" + match[1]] = ids[link.get("Id")]
        return active

    def _theme(self, member):
        if member not in self.themes:
            palette, styles = {}, {}
            self.themes[member] = palette, styles
            try:
                root = self._xml(member)
            except _ERRORS:
                return palette, styles
            elements = root.find("./{*}themeElements")
            if elements is None:
                elements = root
            scheme = elements.find("./{*}clrScheme")
            if scheme is not None:
                for key in scheme[:16]:
                    if len(key):
                        palette[_local(key.tag)] = key[0]
            for name, base in (("fillStyleLst", 1), ("bgFillStyleLst", 1001)):
                fills = elements.find("./{*}fmtScheme/{*}" + name)
                if fills is not None:
                    for i, element in enumerate(fills[:32], base):
                        styles[i] = member, element
        return self.themes[member]

    def _page(self, member, master=False):
        if member not in self.pages:
            result = {}, (), {}, True
            if member:
                try:
                    root = self._xml(member)
                    mapping = root.find("./{*}clrMap" if master else
                                        "./{*}clrMapOvr/{*}overrideClrMapping")
                    result = (self._links(member), layers(root, self.width, self.height),
                              mapping.attrib if mapping is not None else {},
                              root.get("showMasterSp") not in ("0", "false", "off"))
                except _ERRORS:
                    pass
            self.pages[member] = result
        return self.pages[member]

    def _slides(self, member, root, links=None):
        if member.endswith("presentation.xml"):
            self.active = self._active_slides(root)
            for item in root:
                if _local(item.tag) == "sldSz":
                    self.width, self.height = integer(item.get("cx", "0")), integer(item.get("cy", "0"))
            return
        if root.get("show") in ("0", "false", "off"):
            return

        backgrounds = layers(root, self.width, self.height)
        if backgrounds:
            top = backgrounds[0]
            if (_local(top.tag) != "fillRef" and top.find("./{*}bgRef") is None
                    and top.find(".//{*}schemeClr") is None):
                # A visible literal slide fill needs no template reads.
                tags = fill(member, top, {}, {}, {}, self._picture)
                if tags is not None or _local(top.tag) == "bg":
                    self.tags.update(tags or ())
                    return

        if links is None:
            links = self._links(member)
        layout = links.get("slideLayout", "")
        layout_links, layout_bg, layout_map, layout_shows_master = self._page(layout)
        master = layout_links.get("slideMaster", "")
        master_links, master_bg, master_map, _ = self._page(master, master=True)
        aliases = {"bg1": "lt1", "tx1": "dk1", "bg2": "lt2", "tx2": "dk2"}
        aliases.update(master_map)
        override = root.find("./{*}clrMapOvr/{*}overrideClrMapping")
        if override is not None:
            aliases.update(override.attrib)
        elif root.find("./{*}clrMapOvr/{*}masterClrMapping") is None:
            aliases.update(layout_map)

        palette, styles = {}, {}
        for path in (master_links.get("theme"), layout_links.get("themeOverride"),
                     links.get("themeOverride")):
            if path:
                colors, fills = self._theme(path)
                palette.update(colors)
                styles.update(fills)
        graphics = root.get("showMasterSp") not in ("0", "false", "off")
        for source, candidates, visible in (
                (member, backgrounds, True), (layout, layout_bg, graphics),
                (master, master_bg, graphics and layout_shows_master)):
            for candidate in candidates:
                explicit = _local(candidate.tag) == "bg"
                if not visible and not explicit:
                    continue
                tags = fill(source, candidate, aliases, palette, styles, self._picture)
                if tags is not None or explicit:
                    self.tags.update(tags or ())
                    return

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
        # Read the manifest before allocating the part budget. A deck's
        # opening slide can have a large part number after edits or imports.
        remaining = 256
        manifest = "ppt/presentation.xml"
        powerpoint = manifest in names
        if powerpoint:
            names.remove(manifest)
            remaining -= 1
            try:
                self._slides(manifest, self._xml(manifest))
            except _ERRORS:
                pass

        def order(name):
            if self.active is not None and name in self.active:
                return 0, self.active[name], name
            for i, prefix in enumerate(("ppt/slides", "word/document", "xl/sharedStrings", "content", "docProps")):
                if name.startswith(prefix):
                    return i, len(name), name
            return 9, len(name), name

        has_notes = any(name.startswith("ppt/notesSlides/") for name in names)
        linked_notes = set()
        for name in sorted(names, key=order):
            if not remaining:
                break
            # Detached parts can still contain deleted titles, notes and
            # picture descriptions. Apply the slide list to all searchable
            # fields, while keeping hidden slides in document text.
            if self.active is not None:
                if name.startswith("ppt/slides/") and name not in self.active:
                    continue
                if name.startswith("ppt/notesSlides/") and name not in linked_notes:
                    continue
            remaining -= 1
            try:
                root = self._xml(name)
                if name.startswith("ppt/slides/"):
                    try:
                        # Follow each slide's actual notes relationship. Its
                        # number need not match the slide number.
                        links = None
                        if self.active is not None and has_notes:
                            links = self._links(name)
                            if note := links.get("notesSlide"):
                                linked_notes.add(note)
                        self._slides(name, root, links)
                    except _ERRORS:
                        pass  # Broken styling must not discard the slide text.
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
        if powerpoint:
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
