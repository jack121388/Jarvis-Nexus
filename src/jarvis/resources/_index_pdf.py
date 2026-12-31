"""Best-effort PDF text operators for plain and Flate streams. No renderer."""
from __future__ import annotations

import re
import zlib


_STREAM = re.compile(rb"(?<![a-z])stream\r?\n")
_TOKEN = re.compile(rb"(?<![a-zA-Z])(?:BT|ET|Tj|TJ|Td|TD|T\*)(?![a-zA-Z])|"
                    rb"\(|<[a-fA-F0-9\s]{2,8192}>")
_STRING = re.compile(rb"\((?:[^()\\]|\\[\s\S]){0,8192}\)")
_ESCAPE = re.compile(rb"\\([0-7]{1,3}|\r\n?|[\s\S])")
_HEX = rb"<([a-fA-F0-9]{2,8})>\s*"
_CMAP = re.compile(rb"begin(bfchar|bfrange)")


def _blocks(data):
    budget, at = 4 << 20, 0
    for _ in range(512):
        start = _STREAM.search(data, at)
        if not start:
            if not at and len(data) <= budget:
                yield data
            break
        end = data.find(b"endstream", start.end())
        if end < 0 or budget < 1:
            break
        header = data[max(at, start.start() - 512):start.start()].rsplit(b"obj", 1)[-1]
        at = end + 9
        if b"/Image" in header or b"/FontFile" in header:
            continue
        part = data[start.end():min(end, start.end() + budget)]
        if b"/FlateDecode" in header:
            try:
                part = zlib.decompressobj().decompress(part, budget)
            except zlib.error:
                continue
        elif b"/Filter" in header:
            continue
        budget -= len(part)
        yield part


def _glyphs(blocks):
    mapping, maps, remaining = {}, 64, 8192
    for block in blocks:
        for match in _CMAP.finditer(block):
            if not maps:
                return mapping
            maps -= 1
            end = block.find(b"endbf", match.end(), match.end() + 65536)
            if end < 0:
                break
            entries = block[match.end():end]
            multiple = match[1] == b"bfrange"
            for values in re.findall(_HEX * (3 if multiple else 2), entries):
                low, target = int(values[0], 16), int(values[-1], 16)
                high = int(values[1], 16) if multiple else low
                if high < low or high - low > 1024 or not 0 < target <= target + high - low <= 0xffff:
                    continue
                remaining -= high - low + 1
                if remaining < 0:
                    return mapping
                for i in range(high - low + 1):
                    if not 0xd800 <= target + i <= 0xdfff:
                        mapping[low + i] = chr(target + i)
    return mapping


def _unescape(match):
    value = match[1]
    if value.isdigit():
        return bytes([int(value, 8) % 256]) if value[:1] < b"8" else value
    return {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"\n": b"", b"\r": b"", b"\r\n": b""}.get(value, value)


def _text(token, glyphs):
    if token[:1] == b"<":
        value = b"".join(token[1:-1].split())
        raw = bytes.fromhex(value.decode() + ("0" if len(value) % 2 else ""))
    else:
        raw = _ESCAPE.sub(_unescape, token[1:-1])
    if raw.startswith((b"\xfe\xff", b"\xff\xfe")):
        return raw.decode("utf-16", "ignore")
    if glyphs and len(raw) % 2 == 0 and int.from_bytes(raw[:2], "big") in glyphs:
        return "".join(glyphs.get(int.from_bytes(raw[i:i + 2], "big"), "") for i in range(0, len(raw), 2))
    if b"\0" in raw and len(raw) % 2 == 0:
        return raw.decode("utf-16-be", "ignore")
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return raw.decode("cp1252", "ignore")


def pdf(data):
    if not data.startswith(b"%PDF-") or b"/Encrypt" in data:
        return ""
    blocks, words = list(_blocks(data)), []
    glyphs = _glyphs(blocks)
    budget = 65_536
    for block in blocks:
        if b"BT" not in block:
            continue
        inside, line, at = False, [], 0
        while budget and (match := _TOKEN.search(block, at)):
            budget -= 1
            if match[0] == b"(":
                # Anchor once and abandon a malformed literal. Backtracking
                # from every escaped parenthesis would amplify bad files.
                match = _STRING.match(block, match.start())
                if match is None:
                    break
            at = match.end()
            token = match[0]
            if token in (b"BT", b"ET", b"Td", b"TD", b"T*"):
                if line:
                    words.append("".join(line))
                    line.clear()
                inside = token == b"BT" or (inside and token != b"ET")
            elif inside and token[:1] in (b"(", b"<"):
                line.append(_text(token, glyphs))
            if len(words) + len(line) > 16_384:
                break
        if line:
            words.append("".join(line))
    return " ".join(words)
