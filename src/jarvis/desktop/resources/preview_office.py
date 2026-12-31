"""Bounded text-only OOXML and OpenDocument views. Never extract ZIP entries."""

import io
import re
import zipfile
import xml.etree.ElementTree as ET


EXTENSIONS = frozenset("docx docm dotx xlsx xlsm xltx pptx pptm ppsx odt ods odp".split())
_LIMIT = 192 << 10


class _Archive:
    """A small read-ahead cache avoids transferring embedded media or packages."""

    def __init__(self, source):
        self.source = source
        self.at = self.start = 0
        self.cache = b""

    def tell(self):
        return self.at

    def seekable(self):
        return True

    def seek(self, offset, whence=0):
        pos = (0, self.at, self.source.size)[whence] + offset
        if pos < 0:
            raise OSError
        self.at = pos
        return pos

    def read(self, n=-1):
        remaining = max(0, self.source.size - self.at)
        count = remaining if n < 0 else min(n, remaining)
        # Also bounds the central directory read before zipfile creates ZipInfos.
        if count > 768 << 10:
            raise ValueError
        if not count:
            return b""
        if not self.start <= self.at <= self.start + len(self.cache) - count:
            self.start = max(0, min(self.at, self.source.size - 65536))
            amount = min(self.source.size - self.start, max(65536, count + self.at - self.start))
            self.cache = self.source.read(self.start, amount)
        pos = self.at - self.start
        self.at += count
        return self.cache[pos:pos + count]


class _Tree(ET.TreeBuilder):
    depth = nodes = 0

    def doctype(self, name, pubid, system):
        raise ValueError

    def start(self, tag, attrs):
        self.nodes += 1
        self.depth += 1
        if (self.depth > 80 or self.nodes > 80_000 or len(tag) > 512
                or len(attrs) > 256 or any(len(name) > 512 for name in attrs)):
            raise ValueError
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


class _Document:
    def __init__(self, archive, stop):
        self.archive = archive
        self.stop = stop
        self.xml_budget = 6 << 20
        self.left = _LIMIT
        self.pages = []
        self.partial = False

    def xml(self, name):
        if self.stop.is_set():
            raise ValueError
        item = self.archive.getinfo(name)
        if (item.flag_bits & 1 or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or item.file_size > min(self.xml_budget, 3 << 20) or item.compress_size > 2 << 20):
            raise ValueError
        self.xml_budget -= item.file_size
        parser = ET.XMLParser(target=_Tree())
        with self.archive.open(item) as stream:
            while True:
                part = stream.read(32 << 10)
                if not part:
                    break
                if self.stop.is_set():
                    raise ValueError
                parser.feed(part)
        return parser.close()

    def append(self, name, lines):
        parts = []
        for line in lines:
            if self.left <= 0:
                self.partial = True
                break
            if len(line) > self.left:
                line = line[:self.left]
                self.partial = True
            self.left -= len(line) + 1
            parts.append(line)
        self.pages.append((name[:120], "\n".join(parts)))

    def read(self):
        names = self.archive.namelist()
        if len(names) > 4096 or len(names) != len(set(names)):
            raise ValueError
        if "word/document.xml" in names:
            self.append("", _paragraphs(self.xml("word/document.xml")))
        elif "content.xml" in names:
            self.append("", _opendocument(self.xml("content.xml")))
        else:
            shared = []
            sheets = "xl/workbook.xml" in names
            if sheets and "xl/sharedStrings.xml" in names:
                shared = [_strings(si) for si in self.xml("xl/sharedStrings.xml")]
            for title, path in self.ordered(names, sheets):
                if len(self.pages) >= 48 or self.left <= 0 or self.xml_budget <= 0:
                    self.partial = True
                    break
                root = self.xml(path)
                self.append(title, _rows(root, shared) if sheets else _paragraphs(root))
        if not self.pages:
            raise ValueError
        return tuple(self.pages), self.partial

    def ordered(self, names, sheets):
        # Follow logical order, but only map relationship IDs to known members.
        # Never resolve external relationships or arbitrary paths from the file.
        prefix, base, part, record = (("xl/", "workbook", "worksheets/sheet", "sheet") if sheets
                                      else ("ppt/", "presentation", "slides/slide", "sldId"))
        pattern = re.compile(re.escape(prefix + part) + r"([0-9]{1,7})\.xml")
        members = {path: int(m[1]) for path in names if (m := pattern.fullmatch(path))}
        main, rels = prefix + base + ".xml", prefix + "_rels/" + base + ".xml.rels"
        if main in names and rels in names:
            paths = {}
            for link in self.xml(rels):
                target = link.get("Target", "")
                key = target[1:] if target.startswith("/") else prefix + target
                if key in members and link.get("TargetMode") != "External":
                    paths[link.get("Id")] = key
            for node in self.xml(main).iter():
                if _tag(node) == record:
                    key = next((v for k, v in node.attrib.items() if k.endswith("}id")), "")
                    path = paths.get(key)
                    if path in members:
                        yield node.get("name", ""), path
                        del members[path]
        for path in sorted(members, key=members.get):
            yield "", path


def _tag(node):
    return node.tag.rsplit("}", 1)[-1]


def _paragraphs(root):
    breaks = {"tab": "\t", "br": "\n", "cr": "\n"}
    for p in root.iter():
        if _tag(p) == "p":
            yield "".join((n.text or "") if _tag(n) == "t" else breaks.get(_tag(n), "") for n in p.iter())


def _opendocument(root):
    for p in root.iter():
        if _tag(p) in ("p", "h"):
            yield "".join(p.itertext())


def _strings(node):
    return "".join(t.text or "" for t in node.iter() if _tag(t) == "t")[:_LIMIT + 1]


def _rows(root, shared):
    for row in root.iter():
        if _tag(row) != "row":
            continue
        values = []
        length = 0
        for cell in row:
            if _tag(cell) != "c":
                continue
            match = re.fullmatch(r"([A-Z]{1,3})\d+", cell.get("r", ""))
            if match:
                column = 0
                for char in match[1]:
                    column = column * 26 + ord(char) - 64
                values.extend([""] * max(0, min(64, column - 1) - len(values)))
            value = next((n.text or "" for n in cell if _tag(n) == "v"), "")
            kind = cell.get("t")
            if kind == "s":
                if not re.fullmatch(r"\d{1,8}", value) or int(value) >= len(shared):
                    raise ValueError
                value = shared[int(value)]
            elif kind == "inlineStr":
                value = _strings(cell)
            elif kind == "b" and value in ("0", "1"):
                value = "TRUE" if value == "1" else "FALSE"
            values.append(value)
            length += len(value)
            if length > _LIMIT or len(values) > 2048:
                yield "\t".join(values) + "…"
                break
        else:
            yield "\t".join(values)


def extract(source):
    with zipfile.ZipFile(_Archive(source)) as archive:
        return _Document(archive, source.stop).read()
