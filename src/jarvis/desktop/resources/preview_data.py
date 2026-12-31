"""Version-checked, cancellable preview reads. All I/O and decoding run off the UI thread."""
from __future__ import annotations

import codecs
from dataclasses import dataclass
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib

from PySide6.QtCore import QByteArray, QDataStream
from PySide6.QtGui import QImageReader

from ...resources.protocol import ROLES, ResourceError
from . import preview_media, preview_office, preview_pdf
from .browser_data import absolute, path_module, same_path


_MIB = 1 << 20
_TOTAL = 16 * _MIB
_PREFIX = 256 << 10
_PIXELS = 24_000_000
_NO_TEXT = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f]")
_RASTER = frozenset("png jpg jpeg jfif webp bmp gif tif tiff ico".split())
_SKIP = frozenset("exe dll msi com scr lnk url app dmg pkg deb rpm iso vhd vhdx rar 7z gz bz2 tar zip "
                  "doc xls ppt class pyc wasm so dylib".split())


@dataclass(frozen=True)
class Result:
    message: str = ""
    pages: tuple = ()
    syntax: str = ""
    detail: str = ""
    image: object = None
    pdf: bytes = b""
    count: int = 1


def stat(call, role, path, stop):
    if role not in ROLES or not absolute(path):
        raise ResourceError("invalid")
    if stop.is_set():
        raise ResourceError("cancelled")
    item, _ = call(role, "files.stat", {"path": path})
    if (not isinstance(item, dict) or not absolute(item.get("path")) or not same_path(path, item["path"])
            or type(item.get("size")) is not int or not 0 <= item["size"] < 1 << 63
            or item.get("kind") not in ("file", "dir", "other", "link")
            or not isinstance(item.get("version"), str) or not 0 < len(item["version"]) <= 1024):
        raise ResourceError("invalid")
    return item


class _Source:
    def __init__(self, call, role, path, entry, stop):
        self.call, self.role, self.path = call, role, path
        self.size, self.version, self.stop = entry["size"], entry["version"], stop
        self.budget, self.requests = _TOTAL, 64

    def read(self, offset, count):
        if offset < 0 or count < 0 or offset + count > self.size or count > self.budget:
            raise ValueError
        self.budget -= count
        parts = []
        while count:
            if self.stop.is_set():
                raise ResourceError("cancelled")
            if self.requests <= 0:
                raise ValueError
            self.requests -= 1
            limit = min(_MIB, count)
            params = dict(path=self.path, version=self.version, offset=offset, limit=limit)
            reply, data = self.call(self.role, "files.read", params)
            if self.stop.is_set():
                raise ResourceError("cancelled")
            if (not isinstance(reply, dict) or type(reply.get("offset")) is not int or reply["offset"] != offset
                    or not isinstance(data, bytes) or not 0 < len(data) <= limit
                    or reply.get("eof") is not (offset + len(data) == self.size)):
                raise ResourceError("changed")
            parts.append(data)
            count -= len(data)
            offset += len(data)
        return b"".join(parts)


def _signature(data):
    # Never send a URL, SVG, HTML or arbitrary input through plugin auto-detection.
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return b"webp"
    signatures = ((b"\x89PNG\r\n\x1a\n", b"png"), (b"\xff\xd8\xff", b"jpeg"),
                  (b"GIF87a", b"gif"), (b"GIF89a", b"gif"), (b"BM", b"bmp"),
                  (b"II*\0", b"tiff"), (b"MM\0*", b"tiff"), (b"\0\0\1\0", b"ico"))
    return next((fmt for magic, fmt in signatures if data.startswith(magic)), None)


def _raster(data):
    fmt = _signature(data)
    if not fmt:
        return None
    source = QDataStream(QByteArray(data))
    reader = QImageReader(source.device(), fmt)
    reader.setAutoDetectImageFormat(False)
    reader.setAutoTransform(True)
    size = reader.size()
    if (size.isEmpty() or size.width() * size.height() > _PIXELS
            or max(size.width(), size.height()) > 32768):
        return None
    image = reader.read()  # First frame only, including animated formats.
    if image.isNull() or image.width() * image.height() > _PIXELS:
        return None
    return image


def _text(data, ext, partial):
    encodings = ["utf-8-sig"]
    if data.startswith((codecs.BOM_UTF32_BE, codecs.BOM_UTF32_LE)):
        encodings = ["utf-32"]
    elif data.startswith((codecs.BOM_UTF16_BE, codecs.BOM_UTF16_LE)):
        encodings = ["utf-16"]
    elif ext in ("txt", "log", "csv", "ini", "srt") and not data.startswith(codecs.BOM_UTF8):
        encodings.append("gb18030")
    for encoding in encodings:
        try:
            text = codecs.getincrementaldecoder(encoding)().decode(data, final=not partial)
        except UnicodeDecodeError:
            continue
        if _NO_TEXT.search(text):
            break
        return text, "UTF-8" if encoding == "utf-8-sig" else encoding.upper()
    return None, ""


def _lines(text):
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\u2028", "\n").replace("\u2029", "\n")


def _bounded(text):
    # Bound the worst case for Qt's paragraph layout, including minified code.
    offset = 0
    for _ in range(12000):
        end = text.find("\n", offset, offset + 16385)
        if end < 0:
            return text[:offset + 16384]
        offset = end + 1
    return text[:offset]


def load(call, role, path, entry, stop):
    if entry["kind"] != "file":
        return Result("仅可预览普通文件")
    if entry["size"] == 0:
        return Result("文件内容为空")
    return _render(_Source(call, role, path, entry, stop), path, stop)


class _Bytes:
    """Already verified delivery bytes. Never open a peer-reported path."""
    def __init__(self, data, stop):
        self.data, self.stop = data, stop
        self.size, self.budget = len(data), _TOTAL

    def read(self, offset, count):
        if self.stop.is_set() or offset < 0 or not 0 <= count <= self.budget or offset + count > self.size:
            raise ValueError
        self.budget -= count
        return self.data[offset:offset + count]


def from_bytes(name, data, stop):
    return _render(_Bytes(data, stop), name, stop)


def _render(source, path, stop):
    if source.size == 0:
        return Result("文件内容为空")
    ext = path_module(path).splitext(path)[-1][1:].lower()
    if ext in _SKIP:
        return Result("此文件无法预览，可另存原件")
    if ext in preview_office.EXTENSIONS:
        source.budget = 8 * _MIB
        try:
            pages, partial = preview_office.extract(source)
        except (ValueError, LookupError, OSError, EOFError, ET.ParseError, zipfile.BadZipFile,
                NotImplementedError, zlib.error):
            return Result("文档过大、已加密或格式不受支持，可另存原件")
        pages = tuple((name, _lines(text)) for name, text in pages)
        bounded = tuple((name, _bounded(text)) for name, text in pages)
        note = "仅预览部分文字和缓存值" if partial or pages != bounded else "仅预览文字和缓存值"
        return Result(note, bounded, count=len(pages))
    if ext in preview_media.EXTENSIONS:
        source.budget = 3 * _MIB
        info = preview_media.inspect(source)
        image = _raster(info.cover) if info.cover else None
        if not info.summary() and image is None:
            return Result("此文件无法预览，可另存原件")
        return Result("仅显示媒体信息和内嵌封面" if image is not None else "仅显示媒体信息",
                      detail=info.summary(), image=image)
    if ext in _RASTER or ext == "pdf":
        if source.size > _TOTAL:
            return Result("超过 16 MiB 的图片或 PDF 可另存后查看")
        data = source.read(0, min(_MIB, source.size))
        if ext == "pdf" and not data.startswith(b"%PDF-"):
            return Result("无法渲染此 PDF，可另存原件")
        if ext != "pdf" and not _signature(data):
            return Result("图片过大或格式不受支持，可另存原件")
        if len(data) < source.size:
            data += source.read(len(data), source.size - len(data))
        if ext == "pdf":
            try:
                image, count = preview_pdf.render(data, 0, stop)
            except (AttributeError, ValueError, OSError):
                return Result("无法渲染此 PDF，可另存原件")
            return Result(image=image, pdf=data, count=count)
        image = _raster(data)
        if image is None:
            return Result("图片过大或格式不受支持，可另存原件")
        return Result(detail=f"{image.width()} × {image.height()}", image=image)
    partial = source.size > _PREFIX
    text, encoding = _text(source.read(0, min(source.size, _PREFIX)), ext, partial)
    if text is None:
        return Result("此文件无法预览，可另存原件")
    text = _lines(text)
    view = _bounded(text)
    note = "仅显示文件开头，另存可获取完整内容" if partial or view != text else ""
    return Result(note, (("", view),), syntax=ext, detail=encoding)
