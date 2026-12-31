"""Closed set of types eligible for explicit, download-only receipts.

File signatures reject mismatched containers. They do not establish publisher
identity or safety. The server never mounts, extracts or executes these files.
"""
from __future__ import annotations

from pathlib import Path
import struct


INSTALLERS = frozenset((".exe", ".msi", ".pkg", ".dmg", ".deb", ".rpm"))
MEDIA = frozenset((".mov", ".mp4", ".m4v", ".m4a", ".mkv", ".webm", ".avi",
                   ".wav", ".mp3", ".flac", ".ogg"))
TYPES = INSTALLERS | MEDIA


def extension(name):
    suffix = Path(name).suffix
    return suffix.lower() if suffix.isascii() else ""


def _pe(head, size):
    # A PE application, not a renamed DLL, driver or arbitrary MZ file.
    if len(head) < 64 or not head.startswith(b"MZ"):
        return False
    offset = int.from_bytes(head[60:64], "little")
    if offset < 64 or offset + 96 > len(head) or head[offset:offset + 4] != b"PE\0\0":
        return False
    machine, sections, _, _, _, optional, flags = struct.unpack_from("<HHIIIHH", head, offset + 4)
    version = int.from_bytes(head[offset + 24:offset + 26], "little")
    subsystem = int.from_bytes(head[offset + 92:offset + 94], "little")
    return (machine in (0x14c, 0x8664, 0xaa64, 0x1c4) and 0 < sections <= 96
            and flags & 2 and not flags & 0x3000 and version in (0x10b, 0x20b)
            and optional >= 72 and offset + 24 + optional + sections * 40 <= size
            and subsystem in (2, 3))


def _msi(head, size, stream):
    if (not head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") or len(head) < 512
            or head[28:30] != b"\xfe\xff"):
        return False
    shift = int.from_bytes(head[30:32], "little")
    if shift not in (9, 12):
        return False
    # The first CFB directory entry must identify the Windows Installer class.
    offset = (1 + int.from_bytes(head[48:52], "little")) << shift
    if offset + 128 > size:
        return False
    stream.seek(offset)
    entry = stream.read(128)
    return (len(entry) == 128 and entry[66] == 5
            and entry[80:96] == bytes.fromhex("84100c0000000000c000000000000046"))


def matches(ext, head, tail, size, stream):
    if ext == ".exe":
        return _pe(head, size)
    if ext == ".msi":
        return _msi(head, size, stream)
    if ext == ".pkg":
        return (head.startswith(b"xar!\x00\x1c\x00\x01") and len(head) >= 28
                and 0 < int.from_bytes(head[8:16], "big") <= size - 28)
    if ext == ".dmg":
        return (size > 512 and tail[-512:-500] == b"koly\x00\x00\x00\x04\x00\x00\x02\x00"
                and 0 < int.from_bytes(tail[-480:-472], "big") <= size - 512)
    if ext == ".deb":
        return (size >= 72 and head.startswith(b"!<arch>\ndebian-binary")
                and head[66:72] == b"\x60\n2.0\n")
    if ext == ".rpm":
        return size >= 112 and head.startswith(b"\xed\xab\xee\xdb\x03") and head[96:100] == b"\x8e\xad\xe8\x01"
    if ext in (".mp4", ".m4a", ".m4v", ".mov"):
        return head[4:8] == b"ftyp" and 16 <= int.from_bytes(head[:4], "big") <= size
    if ext in (".mkv", ".webm"):
        return head.startswith(b"\x1aE\xdf\xa3")
    if ext in (".avi", ".wav"):
        return head.startswith(b"RIFF") and head[8:12] == (b"AVI " if ext == ".avi" else b"WAVE")
    if ext == ".mp3":
        return head.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"))
    if ext == ".flac":
        return head.startswith(b"fLaC")
    return ext == ".ogg" and head.startswith(b"OggS")
