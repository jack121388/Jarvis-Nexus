"""The only clipboard representations accepted on either side of a desktop link."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from html import escape
from html.parser import HTMLParser
import json
from pathlib import PurePosixPath, PureWindowsPath
import re
import struct
import unicodedata
import zlib

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QImage

from ...resources.clipboard import LIMITS
from ...resources.protocol import ResourceError

MAX_FILES = 32
_HEADER = struct.Struct("!II")
_ECHO_TEXT = str.maketrans({"\r": "\n", "\u2028": "\n", "\u2029": "\n", "\u00a0": " "})
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
# Native privacy marks take precedence. Text heuristics are an extra guard, never
# a guarantee that an application did not put an unmarked secret on the clipboard.
_PRIVATE_LABEL = (r"密[码碼钥鑰]|金鑰|[验驗][证證][码碼]|口令|安全[码碼]|配[对對][码碼]|"
                  r"私[钥鑰]|登[录錄入][码碼]|[动動][态態][码碼]|[凭憑][据據]")
_SECRET = re.compile(
    r"(?:jarvis|otpauth)://|-----BEGIN [A-Z0-9 ]*PRIVATE KEY|"
    r"(?:password|passwd|passphrase|passcode|pin\s*code|one[- ]time (?:code|password)|"
    rf"verification code|{_PRIVATE_LABEL})|"
    r"(?:\b(?:pwd|pin|otp|secret|cookie|authorization|session(?:id)?|token)|"
    r"(?:auth|access|refresh|api|session|secret|private)[_. -]?(?:token|key|secret))['\"\s]{0,12}[:=]|"
    r"\b(?:2fa|otp|pin|code)\b[\s:=.-]{0,12}(?:is\s+)?\d(?:[ \u2010-]?\d){3,9}\b|"
    r"(?:^|[/\\])(?:\.ssh[/\\]|\.env\b|id_(?:rsa|dsa|ed25519)\b)|"
    r"\bbearer\s+\S+|[a-z][a-z0-9+.-]{0,15}://[^/\s:@]+:[^/\s@]+@|"
    r"(?:sk-(?:proj-)?|gh[pousr]_|github_pat_|xox[baprs]-|AKIA|ASIA)[a-z0-9_-]{12,}|"
    r"eyJ[a-z0-9_=-]{5,}\.[a-z0-9_=-]{5,}\.[a-z0-9_=-]{5,}|"
    r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)", re.I)
_CODE = re.compile(r"(?:\d[ -]?){4,12}")
_TOKEN = re.compile(r"[a-zA-Z0-9+/_=-]{24,}")
_PRIVATE = re.compile(r"(?:.*(?:passw(?:or)?d|1password|keychain|bitwarden|lastpass|secret|"
                      rf"{_PRIVATE_LABEL}).*|login data|cookies|wallet\.dat|"
                      r".*\.(?:ovpn|kdb|p8|age|keytab))", re.I)


def _check(condition, code="invalid"):
    if not condition:
        raise ResourceError(code)


def sensitive(text):
    value = _CONTROL.sub("", unicodedata.normalize("NFKC", text)).strip()
    if _SECRET.search(value) or _CODE.fullmatch(value):
        return True
    for token in _TOKEN.finditer(value):
        if any(ch.isdigit() for ch in token[0]) and any(ch.isalpha() for ch in token[0]):
            return True
    if 6 <= len(value) <= 128 and not any(ch.isspace() for ch in value):
        if re.match(r"^https?://", value, re.I):
            return False
        groups = (any(ch.islower() for ch in value), any(ch.isupper() for ch in value),
                  any(ch.isdigit() for ch in value), any(not ch.isalnum() for ch in value))
        return sum(groups) >= 3 or (groups[2] and (groups[0] or groups[1]) and len(value) >= 8)
    return False


_TAGS = frozenset("b strong i em u s strike del sub sup small big span p div br pre code blockquote "
                  "ul ol li h1 h2 h3 h4 h5 h6 table tr td th tbody thead tfoot".split())
_STYLE = re.compile(
    r"(?:(?:background-)?color:\s*(?:#[0-9a-f]{3,8}|[a-z]{1,18}|rgba?\([\d,.% ]{3,40}\))|"
    r"font-weight:\s*(?:[1-9]00|normal|bold)|font-style:\s*(?:normal|oblique|italic)|"
    r"font-size:\s*\d{1,2}(?:\.\d{1,2})?(?:pt|px)|text-align:\s*(?:left|center|right|justify)|"
    r"text-decoration:\s*(?:underline|line-through))", re.I)


class _Formatting(HTMLParser):
    """Keep basic formatting. Never export embedded resources, URLs, scripts or arbitrary CSS."""

    def __init__(self):
        super().__init__()
        self.out, self.plain, self.skip = [], [], []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head", "template", "iframe", "object"):
            self.skip.append(tag)
        if self.skip or tag not in _TAGS:
            return
        _check(len(self.out) < 40000, "too_large")
        css = (dict(attrs).get("style") or "")[:2048]
        fields = [field.strip() for field in css.split(";") if _STYLE.fullmatch(field.strip())]
        style = ' style="' + ";".join(fields) + '"' if fields else ""
        self.out.append("<" + tag + style + ">")
        if tag == "br":
            self.plain.append("\n")

    def handle_endtag(self, tag):
        if self.skip:
            if self.skip[-1] == tag:
                self.skip.pop()
        elif tag in _TAGS and tag != "br":
            self.out.append("</" + tag + ">")
            if tag in ("p", "div", "li", "tr"):
                self.plain.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(escape(data, quote=False))
            self.plain.append(data)


@dataclass(frozen=True, repr=False)
class Clip:
    kind: str
    data: bytes
    size: int
    preview: str = ""
    width: int = 0
    height: int = 0
    thumbnail: QImage | None = None
    paths: tuple = ()
    versions: tuple = ()
    sizes: tuple = ()
    pixels_digest: bytes = b""


def echo_key(clip, paths=None):
    """Match short-lived OS reflections even when other apps drop custom MIME formats."""
    if clip.kind == "image":
        return "image", clip.pixels_digest
    if clip.kind == "files":
        paths = paths or clip.paths
    else:
        text = clip.data.partition(b"\0")[0].decode()
        text = unicodedata.normalize("NFC", text.replace("\r\n", "\n").translate(_ECHO_TEXT)).strip("\n")
        # Some clipboard managers turn file URLs into a list of paths or URI text.
        if (text.count("\n") < MAX_FILES
                and (text.startswith(("file://", "/", '"')) or re.match(r"^[A-Za-z]:[\\/]", text))):
            candidates = []
            for line in text.split("\n", MAX_FILES):
                if len(line) > 32768:
                    break
                path = line.strip('"')
                if path.startswith("file://"):
                    path = QUrl(path).toLocalFile()
                    if re.match(r"^/[A-Za-z]:/", path):
                        path = path[1:]
                if not path.startswith("/") and not re.match(r"^[A-Za-z]:[\\/]", path):
                    break
                candidates.append(path)
            else:
                paths = candidates
        if not paths:
            return "text", sha256(text.encode()).digest()
    names = sorted(unicodedata.normalize("NFC", path.replace("\\", "/")).casefold() for path in paths)
    return "files", sha256("\0".join(names).encode()).digest()


def text_clip(text, html=""):
    _check(len(text) + len(html) <= LIMITS["text"], "too_large")
    _check("\0" not in text + html)
    if html:
        parser = _Formatting()
        try:
            parser.feed(html)
            parser.close()
        except (AssertionError, ValueError, RecursionError):
            raise ResourceError("invalid") from None
        plain = "".join(parser.plain).strip()
        _check(not sensitive(plain), "sensitive")
        # Plain-text previews must not conceal a different paste in rich editors.
        consistent = not text or "".join(text.split()) == "".join(plain.split())
        html = "".join(parser.out) if plain and consistent else ""
        text = text or plain
    _check(bool(text.strip()), "empty")
    _check(not sensitive(text), "sensitive")
    data = (text + "\0" + html if html else text).encode("utf-8")
    _check(len(data) <= LIMITS["text"], "too_large")
    preview = " ".join(_CONTROL.sub("", text[:512]).split())[:200]
    return Clip("html" if html else "text", data, len(data), preview)


def dimensions(width, height):
    _check(0 < width <= 16384 and 0 < height <= 16384 and width * height <= 16 * 1024 * 1024, "too_large")


def image_clip(image, encoded=None):
    width, height = image.width(), image.height()
    dimensions(width, height)
    # Compare the decoded pixels. zlib versions on two systems can encode them differently.
    pixels = image.convertToFormat(QImage.Format_RGBA8888)
    if pixels.bytesPerLine() != width * 4:
        pixels = pixels.copy()
    _check(not pixels.isNull())
    header = _HEADER.pack(width, height)
    digest = sha256(header)
    digest.update(pixels.constBits())
    if encoded is None:
        # Fixed RGBA rows carry no image metadata, thumbnails, paths or color profiles.
        encoded = header + zlib.compress(pixels.constBits(), 3)
    _check(len(encoded) <= LIMITS["image"], "too_large")
    thumb = image.scaled(min(width, 160), min(height, 120), Qt.KeepAspectRatio, Qt.SmoothTransformation)
    return Clip("image", encoded, len(encoded), width=width, height=height, thumbnail=thumb,
                pixels_digest=digest.digest())


def image_of(data):
    _check(len(data) > _HEADER.size)
    width, height = _HEADER.unpack_from(data)
    dimensions(width, height)
    size = width * height * 4
    stream = zlib.decompressobj()
    try:
        pixels = stream.decompress(memoryview(data)[_HEADER.size:], size + 1)
    except zlib.error:
        raise ResourceError("invalid") from None
    _check(len(pixels) == size and stream.eof and not stream.unused_data)
    return QImage(pixels, width, height, width * 4, QImage.Format_RGBA8888).copy()


def file_name(role, path):
    from ...resources.files_paths import is_private_name

    _check(isinstance(path, str) and 0 < len(path) <= 32760 and not _CONTROL.search(path)
           and not re.search(r"[\t\r\n\ud800-\udfff]", path))
    if role == "windows":
        _check(bool(re.match(r"^[a-zA-Z]:[\\/]", path)) and not re.search(r'[:*?"<>|]', path[2:]))
        parsed = PureWindowsPath(path)
    else:
        _check(role == "mac" and path.startswith("/") and not path.startswith("//"))
        parsed = PurePosixPath(path)
    _check(bool(parsed.name) and ".." not in parsed.parts)
    for name in parsed.parts[1:]:
        _check(not is_private_name(name) and not _PRIVATE.fullmatch(name), "sensitive")
    return parsed.name


def file_clip(role, rows):
    _check(type(rows) is list and 0 < len(rows) <= MAX_FILES)
    paths, versions, total, preview = [], [], 0, ""
    for row in rows:
        _check(type(row) is list and len(row) == 3)
        path, version, size = row
        name = file_name(role, path)
        _check(path not in paths and type(version) is str and 1 <= len(version) <= 128)
        _check(type(size) is int and 0 <= size < 2 ** 63)
        preview = preview or name[:200]
        paths.append(path)
        versions.append(version)
        total += size
    data = json.dumps(rows, separators=(",", ":"), ensure_ascii=False).encode()
    _check(len(data) <= LIMITS["files"], "too_large")
    return Clip("files", data, total, preview, paths=tuple(paths), versions=tuple(versions),
                sizes=tuple(row[2] for row in rows))


def verify_files(role, clip, call, cancelled):
    """A file reference must not turn into a recursive directory operation or a new file."""
    for path, version, size in zip(clip.paths, clip.versions, clip.sizes):
        _check(not cancelled.is_set(), "denied")
        entry, _ = call(role, "files.stat", {"path": path})
        _check(entry.get("kind") == "file" and entry.get("version") == version
               and entry.get("size") == size and entry.get("path") == path, "changed")


def _check_alternates(text, html):
    """Inspect alternate representations of the same copy, without exporting them."""
    if text or html:
        try:
            text_clip(text, html)
        except ResourceError as exc:
            if exc.code != "empty":
                raise


def prepare(role, snapshot, call):
    """Encode the immutable GUI snapshot and pin file references on a worker."""
    kind, value, *alternate = snapshot
    if kind == "image":
        image, text, html = value
        _check_alternates(text, html)
        return image_clip(image)
    if kind == "files":
        if alternate:
            _check_alternates(*alternate[0])
        rows = []
        for path in value:
            file_name(role, path)
            entry, _ = call(role, "files.stat", {"path": path})
            _check(entry["kind"] == "file", "unsupported")
            rows.append([entry["path"], entry["version"], entry["size"]])
        return file_clip(role, rows)
    return text_clip(*value)


def incoming(role, kind, data):
    """Normalize remote data independently. Do not trust the sender's privacy checks."""
    try:
        if kind == "image":
            image = image_of(data)
            return image_clip(image, data), image
        if kind == "files":
            return file_clip(role, json.loads(data.decode())), None
        text, separator, rich = data.decode().partition("\0")
        _check((kind == "html" and separator and rich) or (kind == "text" and not separator))
        return text_clip(text, rich), None
    except (ValueError, RecursionError, OverflowError):
        raise ResourceError("invalid") from None
