"""Best-effort offline OCR after the ordinary incremental scan has committed."""
from __future__ import annotations

from contextlib import ExitStack
import os
import re
import struct
import subprocess
import sys
import time
import zlib

from ._index_query import normalize
from .protocol import ResourceError


_MAX_INPUT = 4 << 20
_MAX_BATCH = 64 << 20
_BATCH = 64
_SECONDS = 18.
_TIMEOUT = 4.
_PNG = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"
_CJK_SPACE = re.compile(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])")
# Recognizers may insert spaces between characters or drop punctuation. Reject
# the entire OCR result on a credential heading, even without an exact delimiter.
_PRIVATE_OCR = re.compile(
    r"passw(?:or)?d|passphrase|privatekey|apikey|accesskey|bearer|token|secret|authorization|"
    r"recoverycode|verificationcode|one[- ]?timecode|seedphrase|mnemonic|"
    r"密码|口令|密钥|私钥|助记词|验证码|恢复码|令牌|身份证|银行卡|信用卡")
_LONG_NUMBER = re.compile(r"(?:[0-9][ -]?){12}[0-9]")


def _jpeg_size(data):
    offset = 2
    for _ in range(256):
        if offset + 11 > len(data) or data[offset] != 255:
            break
        marker, size = struct.unpack_from(">BH", data, offset + 1)
        if size < 2 or offset + 2 + size > len(data) or marker in (0xd9, 0xda):
            break
        if marker in (0xc0, 0xc1, 0xc2):
            if size < 11 or data[offset + 4] != 8:
                break
            return struct.unpack_from(">HH", data, offset + 5)
        offset += 2 + size
    return 0, 0


def _eligible(data):
    if not 33 <= len(data) <= _MAX_INPUT:
        return False
    if data.startswith(_PNG):
        w, h, depth, kind, compression, filtering, interlace, checksum = struct.unpack_from(">IIBBBBBI", data, 16)
        if (depth not in (8, 16) or kind not in (0, 2, 3, 4, 6) or compression or filtering or interlace > 1
                or zlib.crc32(data[12:29]) != checksum or not data.endswith(b"\0\0\0\0IEND\xaeB\x60\x82")):
            return False
    elif data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        h, w = _jpeg_size(data)
    else:
        return False
    return min(w, h) >= 48 and max(w, h) <= 4096 and w * h <= 8_000_000


def _clean(text):
    from ._index_extract import _PRIVATE

    if len(text) > 8192 or "\0" in text:
        return ""
    literal = normalize(text)
    compact = re.sub(r"[\W_]+", "", literal)
    if _PRIVATE.search(literal) or _PRIVATE_OCR.search(compact) or _LONG_NUMBER.search(literal):
        return ""
    return _CJK_SPACE.sub("", " ".join(text.split()))


def available():
    """Report installed local tools. A status request never launches OCR."""
    try:
        if sys.platform == "win32":
            from ._index_read_windows import system_tools
            system_tools()
        elif sys.platform in ("darwin", "linux"):
            from ._index_read_unix import _command
            _command()
        else:
            return False
    except (OSError, ImportError, ValueError, AttributeError):
        return False
    return True


def _provider():
    if sys.platform == "win32":
        from ._index_read_windows import open_reader
    elif sys.platform in ("darwin", "linux"):
        from ._index_read_unix import open_reader
    else:
        raise OSError
    return open_reader()


class _Batch:
    def __init__(self, stack, check):
        self.stack, self.check = stack, check
        self.budget, self.deadline = _MAX_BATCH, time.monotonic() + _SECONDS
        self.reader = None
        self.timed_out = False

    def read(self, fd, info):
        """Empty text completes a file. None defers it and ends the pass."""
        if not 33 <= info.st_size <= _MAX_INPUT or getattr(info, "st_file_attributes", 0) & 0x2000:
            return ""
        if info.st_size > self.budget:
            return None
        self.budget -= info.st_size
        with os.fdopen(os.dup(fd), "rb") as source:
            data = source.read(info.st_size)
        if not _eligible(data):
            return ""
        self.check()
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            if self.reader is None:
                self.reader = self.stack.enter_context(_provider())
            result = self.reader(data, min(_TIMEOUT, remaining), self.check)
        except TimeoutError:
            # One pathological file must not monopolize every pass. A partial
            # allotment at the end of a batch doesn't count as a full attempt.
            if self.reader is None or remaining < _TIMEOUT:
                return None
            self.timed_out = True
            return ""
        except OSError:
            return None
        return _clean(result)


def _process(scan, rows, stack):
    from ._index_extract import _LIMIT

    batch = _Batch(stack, scan._guard)
    for row in rows:
        scan._guard()
        if batch.timed_out or batch.budget <= 0 or time.monotonic() >= batch.deadline:
            break
        # Retry inaccessible or deferred entries on the next wrap. One
        # unreadable prefix must not hide all later images indefinitely.
        scan.session.ocr_cursor = scan.revision, row["id"]
        # Reopen the exact indexed version under the original permission and
        # identity checks. Never give the recognizer a path or a file handle.
        try:
            with scan.session._pinned(row, scan.config["roots"], scan.remote, recheck=True) as (fd, _, info):
                result = batch.read(fd, info)
        except (OSError, ValueError, ResourceError):
            scan._guard()
            continue
        if result is None:
            break
        body = original = ""
        if result:
            source = row["original"] or row["body"]
            original = (source + " " + result).strip()[:_LIMIT]
            body = normalize(original)
            if original == body:
                original = ""
        scan._guard()
        scan.session.store.image_text(scan.db, scan.revision, row, body, original, scan._guard)
        if batch.reader is not None and not batch.timed_out:
            scan.session.stop.wait(.04)


def read_images(scan):
    if not scan.config["content"] or not scan.config["ocrEnabled"]:
        return
    # Empty tags also include files suppressed by the existing privacy filter.
    # Deferred items and pre-upgrade images are picked up on later passes.
    revision, after = scan.session.ocr_cursor
    if revision != scan.revision:
        after = 0
    statement = """SELECT * FROM documents d WHERE kind='image' AND d.id>?
        AND ext IN ('png','jpg','jpeg') AND length(tags)>2
        AND NOT EXISTS (SELECT 1 FROM image_reads WHERE id=d.id)
        ORDER BY d.id LIMIT ?"""
    rows = scan.db.execute(statement, (after, _BATCH)).fetchall()
    if not rows and after:
        scan.session.ocr_cursor = scan.revision, 0
        rows = scan.db.execute(statement, (0, _BATCH)).fetchall()
    if rows:
        try:
            with ExitStack() as stack:
                _process(scan, rows, stack)
        except (OSError, ImportError, ValueError, RuntimeError, subprocess.SubprocessError):
            # A missing local language pack or a blocked/failed provider must
            # leave name, color and description search working.
            pass
