"""Create inert DOCX copies from UTF-8 text and validated Word/Writer lessons.

Only our own output is parsed. Never open Office, load a template or take a
ZIP package, XML part, field instruction, link or style name from the user.
"""
from __future__ import annotations

from dataclasses import dataclass
from html import escape
from io import BytesIO
import re
import unicodedata
from xml.etree import ElementTree as ET
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from . import lesson_model, teaching
from .teaching_common import TeachingError


_FORMAT = "只支持 UTF-8 纯文本。DOCX 每份最多 50000 行，请检查控制字符或缩小文件。"
_COUNT = "请填写一组共用参数，或按预览的文件名顺序为每个文件各填一组。"
_NAMED = "按文件名指定样式时，每行请填写“文件名 | 参数”。只接受同一类型的 TXT 或 MD 文件名，不含路径。"
_DUPLICATE = "同一个文件只能指定一组参数，请检查文件名是否重复。"
_MISMATCH = "文件名与参数行不匹配。请核对大小写和扩展名，确保所选文件与参数行一一对应。"
_SEPARATOR = re.compile(r"[|｜]")
_BAD = "操作参数无效"
_VERIFY = "导出校验失败，已停止。"
_SCOPE = {"all": "全文", "first": "首个非空行"}
_OPTIONS = (("format", {"docx": "DOCX"}), ("scope", _SCOPE))
_TAGS = {"bold": "b", "italic": "i", "underline": "u"}
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_NS = "{" + _W + "}"
_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '</Types>'
)
_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
    'relationships/officeDocument" Target="word/document.xml"/>'
    '</Relationships>'
)
_DOC = "word/document.xml"
_PARTS = {"[Content_Types].xml": _TYPES, "_rels/.rels": _RELS}
_INVALID = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


@dataclass(frozen=True)
class Recipe:
    """This snapshot belongs to the current session and is never serialized."""
    app: str
    name: str
    saved: bool
    steps: tuple
    styles: tuple
    targets: tuple = ()

    def matches(self, items):
        name = lesson_model.name_of(self.name)
        matches = [item for item in items if lesson_model.name_of(item["name"]) == name]
        return (len(matches) == 1 and matches[0]["app"] == self.app and matches[0]["name"] == self.name
                and self.steps == _steps(matches[0]["steps"]))

    def for_files(self, count, *, names=()):
        if self.targets:
            # Match only the names that came from the picker. A single named
            # row is never a wildcard, including during checkpoint recovery.
            if not count == len(self.styles) == len(self.targets) == len(names):
                raise TeachingError(_MISMATCH)
            bound = dict(zip(self.targets, self.styles))
            actual = tuple(unicodedata.normalize("NFC", name) for name in names)
            if len(bound) != count or set(actual) != set(bound):
                raise TeachingError(_MISMATCH)
            return tuple(bound[name] for name in actual)
        if len(self.styles) == 1:
            return self.styles * count
        if len(self.styles) != count:
            raise TeachingError(_COUNT)
        return self.styles


def _steps(items):
    return tuple((item["action"], item["value"]) for item in items)


def has_targets(text):
    return bool(_SEPARATOR.search(text))


def _split_targets(text):
    """Names are local match labels only. Never use them to construct a path."""
    if len(text) > 8192:
        raise TeachingError(lesson_model.BAD_BATCH)
    if not has_targets(text):
        return (), text
    lines = text.strip().splitlines()
    if not 1 <= len(lines) <= lesson_model.MAX_ROWS:
        raise TeachingError(lesson_model.BAD_BATCH)
    names, values, seen = [], [], set()
    suffix = None
    for index, line in enumerate(lines, 1):
        pair = _SEPARATOR.split(line)
        if len(pair) != 2:
            raise lesson_model.RowError(_NAMED, index)
        name, params = (part.strip() for part in pair)
        name = unicodedata.normalize("NFC", name)
        stem, _, ext = name.rpartition(".")
        ext = ext.lower()
        if (not params or not stem or not name.isprintable() or name.startswith(".")
                or any(char in name for char in '<>:"/\\?*') or len(name.encode()) > 255
                or ext not in ("txt", "md") or suffix and ext != suffix):
            raise lesson_model.RowError(_NAMED, index)
        if name.casefold() in seen:
            raise lesson_model.RowError(_DUPLICATE, index)
        seen.add(name.casefold())
        names.append(name)
        values.append(params)
        suffix = ext
    return tuple(names), "\n".join(values)


def recipe(app, name, steps, text, *, saved=False):
    """Reduce a demonstration to its final explicit button states."""
    if app not in ("word", "libreoffice"):
        raise TeachingError(_BAD)
    if name:
        lesson_model.name_of(name)
        lesson_model.safe_labels(name)
    targets, values_text = _split_targets(text)
    rows = lesson_model.prepare(app, steps, values_text)
    styles = []
    for params, _ in rows:
        values = {step["action"]: step["value"] for step in teaching._bind(app, steps, params)}
        styles.append(tuple((key, values[key]) for key in _TAGS if key in values))
    return Recipe(app, name, saved, _steps(steps), tuple(styles), targets)


def _attributes(styles):
    if not styles or len(styles) > len(_TAGS):
        raise TeachingError(_BAD)
    result = {}
    for action, value in styles:
        if action not in _TAGS or value not in ("on", "off") or _TAGS[action] in result:
            raise TeachingError(_BAD)
        if action == "underline":
            result["u"] = "single" if value == "on" else "none"
        else:
            result[_TAGS[action]] = "1" if value == "on" else "0"
    return result


def _verify(payload, lines, formatted, attrs, check):
    """Round-trip text, tabs and direct formatting in the fixed three-part package."""
    with ZipFile(BytesIO(payload)) as archive:
        if archive.namelist() != [*_PARTS, _DOC] or any(
                archive.read(key) != value.encode() for key, value in _PARTS.items()):
            raise TeachingError(_VERIFY)
        body = ET.fromstring(archive.read(_DOC)).find(_NS + "body")
    if body is None or len(body) != len(lines):
        raise TeachingError(_VERIFY)
    for i, (paragraph, text) in enumerate(zip(body, lines)):
        if not i % 256:
            check()
        run = paragraph.find(_NS + "r")
        if run is None:
            raise TeachingError(_VERIFY)
        properties = run.find(_NS + "rPr")
        actual = {} if properties is None else {
            item.tag.removeprefix(_NS): item.get(_NS + "val") for item in properties
        }
        restored = "".join("\t" if item.tag == _NS + "tab" else item.text or ""
                           for item in run if item is not properties)
        if restored != text or actual != (attrs if formatted(i) else {}):
            raise TeachingError(_VERIFY)


def render(text, styles, scope, check):
    """A paragraph per line. Keep terminal blank lines, tabs and spaces."""
    if scope not in _SCOPE:
        raise TeachingError(_BAD)
    if (_INVALID.search(text) or text.count("\n") >= 50000 or text.count("\t") > 80000
            or not text.strip()):
        raise TeachingError(_FORMAT)
    attrs = _attributes(styles)
    tags = "".join(f'<w:{key} w:val="{value}"/>' for key, value in attrs.items())
    lines = text.split("\n")
    first = next(i for i, line in enumerate(lines) if line.strip())

    def formatted(i):
        return scope == "all" or i == first

    xml = BytesIO()
    xml.write((f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               f'<w:document xmlns:w="{_W}"><w:body>').encode())
    for i, line in enumerate(lines):
        if not i % 256:
            check()
        properties = f"<w:rPr>{tags}</w:rPr>" if formatted(i) else ""
        parts = escape(line, quote=False).replace("\t", '</w:t><w:tab/><w:t xml:space="preserve">')
        xml.write((f'<w:p><w:r>{properties}<w:t xml:space="preserve">{parts}</w:t></w:r></w:p>').encode())
        if xml.tell() > 16 * 1024 * 1024:
            raise TeachingError(_FORMAT)
    xml.write(b"</w:body></w:document>")
    output = BytesIO()
    with ZipFile(output, mode="w", compression=ZIP_STORED) as archive:
        for key, value in {**_PARTS, _DOC: xml.getvalue()}.items():
            check()
            # A fixed timestamp makes the exact preview bytes reproducible.
            archive.writestr(ZipInfo(key, date_time=(1980, 1, 1, 0, 0, 0)), value)
    payload = output.getvalue()
    check()
    _verify(payload, lines, formatted, attrs, check)
    return payload
