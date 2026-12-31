"""Local, stateless checks for the single question sent to a model provider."""
import base64
import binascii
import re


_CREDENTIAL = re.compile(
    r"-----BEGIN[ \t]+(?:[A-Z0-9]+[ \t]+)*PRIVATE[ \t]+KEY(?:[ \t]+BLOCK)?-----|"
    r"(?<![a-z0-9])(?:sk-[a-z0-9_-]{16,}|gh[pousr]_[a-z0-9]{20,}|"
    r"github_pat_[a-z0-9_]{16,}|eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{4,}\.[a-z0-9_-]{8,})",
    re.I | re.ASCII)
_BEARER = re.compile(r"""(?<![a-z0-9_])bearer\s+(?:\\?["'\x60])?([a-z0-9_~+./-]+=*)""", re.I)
_EXAMPLES = frozenset(("token", "tokens", "your_token", "access_token", "your_api_key", "api_key",
                       "your_access_token", "token_here", "redacted", "placeholder", "auth", "authentication",
                       "authorization", "scheme", "header", "of", "bond", "bonds"))
_INVALID = re.compile(r"[\0\ud800-\udfff]")
PROMPT_LIMIT = 16000


def malformed(text):
    return not isinstance(text, str) or len(text) > PROMPT_LIMIT or _INVALID.search(text) is not None


def sensitive(text):
    """Match literals in prose and code alike, leaving empty headers and templates usable."""
    if _CREDENTIAL.search(text):
        return True
    for match in _BEARER.finditer(text):
        if text[match.end():match.end() + 1] == ":" and "\n" in match[0]:
            continue  # An empty header followed by a separate header line.
        value = match[1].rstrip(".")
        if value.lower() not in _EXAMPLES and any(c.isalnum() for c in value):
            return True
    return False


def contains_key(token, text):
    """Short loopback placeholders can occur inside ordinary words. Match
    them at token boundaries without caching any secrets in a regex."""
    if not token:
        return False
    if len(token) >= 8:
        return token in text
    position = text.find(token)
    while position >= 0:
        end = position + len(token)
        before = text[position - 1] if position else ""
        after = text[end:end + 1]
        if not (before.isascii() and before.isalnum() or after.isascii() and after.isalnum()):
            return True
        position = text.find(token, position + 1)
    return False


def image_shape(value):
    return (isinstance(value, dict) and set(value) == {"mime", "data"}
            and value["mime"] in ("image/png", "image/jpeg")
            and isinstance(value["data"], str) and 0 < len(value["data"]) <= 4 << 20)


def clean_image(value):
    """Allow image data without user metadata, even from a non-desktop client.

    Check the container only. Never inflate metadata, decode pixels or read a path.
    """
    if not image_shape(value):
        return False
    try:
        data = base64.b64decode(value["data"], validate=True)
    except (binascii.Error, ValueError):
        return False
    return _png(data) if value["mime"] == "image/png" else _jpeg(data)


_PNG_DISPLAY = {b"pHYs": (9,), b"gAMA": (4,), b"cHRM": (32,), b"sRGB": (1,),
                b"sBIT": (1, 2, 3, 4), b"bKGD": (1, 2, 6)}


def _png(data):
    if not data.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"):
        return False
    # Keep pixel, palette and fixed display chunks. Exclude free-form text,
    # compressed profiles, EXIF and unknown application-specific chunks.
    offset = 33
    pixels = False
    for _ in range(4096):
        if offset + 12 > len(data):
            return False
        size = int.from_bytes(data[offset:offset + 4], "big")
        name = data[offset + 4:offset + 8]
        if name == b"IEND":
            return pixels and data[offset:] == b"\0\0\0\0IEND\xaeB\x60\x82"
        if name == b"IDAT":
            pixels |= size > 0
        elif name == b"PLTE":
            if not 0 < size <= 768 or size % 3:
                return False
        elif name == b"tRNS":
            if not 0 < size <= 256:
                return False
        elif size not in _PNG_DISPLAY.get(name, ()):
            return False
        offset += size + 12
    return False


_SCAN_END = re.compile(b"\xff[^\x00\xd0-\xd7]")


def _jpeg(data):
    if not data.startswith(b"\xff\xd8\xff"):
        return False
    offset = 2
    pixels = False
    for _ in range(4096):
        if offset + 2 > len(data) or data[offset] != 255:
            return False
        tag = data[offset + 1]
        if tag == 0xd9:
            return pixels and offset + 2 == len(data)
        size = int.from_bytes(data[offset + 2:offset + 4], "big")
        end = offset + 2 + size
        if size < 2 or end > len(data):
            return False
        if tag == 0xe0:
            # Standard JFIF header only, without a thumbnail.
            if size != 16 or data[offset + 4:offset + 9] != b"JFIF\0" or data[end - 2:end] != b"\0\0":
                return False
        elif tag == 0xda:
            # Continue after each entropy-coded scan so a later comment or
            # application block cannot ride along with a progressive JPEG.
            marker = _SCAN_END.search(data, end)
            if not marker or marker.start() == end:
                return False
            pixels = True
            end = marker.start()
        elif tag not in (0xc0, 0xc1, 0xc2, 0xc4, 0xdb, 0xdd):
            return False
        offset = end
    return False
