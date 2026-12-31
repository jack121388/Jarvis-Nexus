"""Capture bounded, immutable results while the verified workspace is still pinned."""
from __future__ import annotations

from hashlib import sha256
import os
from pathlib import Path
import re
import sys

from . import _recipe_artifacts as wire, files_native
from ._recipe_sources import _ordinary
from .files_paths import regular, require, verify, version


_REPORTS = {"python-build": ("py_compile", "verified_bytecode_files"),
            "python-test": ("unittest", "executed_non_skipped_tests"),
            "cmake-test": ("ctest", "executed_non_skipped_tests")}
_MACH = {b"\xfe\xed\xfa\xce": "big", b"\xfe\xed\xfa\xcf": "big",
         b"\xce\xfa\xed\xfe": "little", b"\xcf\xfa\xed\xfe": "little"}
_FAT = (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")
_ARCHIVE = b"!<arch>\n"
_INDEX = (b"/", b"//", b"/SYM64/", b"__.SYMDEF", b"__.SYMDEF SORTED",
          b"__.SYMDEF_64", b"__.SYMDEF_64 SORTED")
_COFF = {0x14c, 0x8664, 0x1c0, 0x1c4, 0xaa64, 0xa641, 0xa64e}


def _host():
    # Describe the worker host, not an inferred target triple. Do not run uname,
    # a compiler probe or any external tool to collect this metadata.
    if os.name == "nt":
        import ctypes

        info = ctypes.create_string_buffer(64)
        ctypes.WinDLL("kernel32", winmode=0x800).GetNativeSystemInfo(info)
        machine = int.from_bytes(info.raw[:2], "little")
        return "windows", {0: "x86", 5: "arm", 9: "x86_64", 12: "arm64"}.get(machine, "unknown")
    arch = os.uname().machine.lower()
    require(sys.platform in ("linux", "darwin"), "unsupported")
    return ("macos" if sys.platform == "darwin" else "linux",
            arch if re.fullmatch("[a-z0-9_]{1,32}", arch) else "unknown")


def _compiled(data, size, kind):
    """Filter sidecars and text. This is a format check, not a trust judgment."""
    if len(data) < 20:
        return False
    if kind == "static_library":
        # Thin archives point to other files and are not standalone objects.
        return size > 68 and data.startswith(_ARCHIVE) and data[66:68] == b"\x60\n"
    if data[:4] == b"\x7fELF" and data[4] in (1, 2) and data[5] in (1, 2) and data[6] == 1:
        fmt = int.from_bytes(data[16:18], "little" if data[5] == 1 else "big")
        return size >= (52 if data[4] == 1 else 64) and fmt in {
            "object_library": (1,), "executable": (2, 3)}.get(kind, (3,))
    if data[:2] == b"MZ" and len(data) >= 64:
        pos = int.from_bytes(data[60:64], "little")
        if not 64 <= pos <= len(data) - 26 or data[pos:pos + 4] != b"PE\0\0":
            return False
        flags = int.from_bytes(data[pos + 22:pos + 24], "little")
        return (kind != "object_library" and flags & 2 != 0
                and bool(flags & 0x2000) == (kind != "executable")
                and data[pos + 24:pos + 26] in (b"\x0b\x01", b"\x0b\x02"))
    if data[:4] in _MACH:
        fmt = int.from_bytes(data[12:16], _MACH[data[:4]])
        return size >= 28 and fmt in {
            "object_library": (1,), "executable": (2,), "module_library": (6, 8)}.get(kind, (6,))
    if kind == "object_library":
        if data[:4] in (b"BC\xc0\xde", b"\xde\xc0\x17\x0b"):  # LLVM bitcode
            return True
        if data[:4] == b"\0\0\xff\xff":
            return ((size >= 56 or data[4:6] == b"\0\0")
                    and int.from_bytes(data[6:8], "little") in _COFF)
        return (int.from_bytes(data[:2], "little") in _COFF
                and 0 < int.from_bytes(data[2:4], "little") <= (size - 20) // 40)
    return False


def _sample(chunks, pos, length):
    """Read a small structure without joining all the captured blocks."""
    part, offset = divmod(pos, wire.CHUNK)
    head = chunks[part][offset:offset + length]
    return head if len(head) == length else head + chunks[part + 1][:length - len(head)]


def _archive(chunks, start, size, check):
    # A generic ar container can hold source files. Walk its member headers
    # without extracting paths and require actual compiled objects.
    pos, end = start + 8, start + size
    objects = members = 0
    while pos < end:
        require(pos + 60 <= end and members < 32768, "verification")
        if members % 32 == 0:
            check()
        header = _sample(chunks, pos, 60)
        name = header[:16].rstrip()
        length = header[48:58].strip()
        require(name and header[58:] == b"\x60\n" and length.isdigit(), "verification")
        length = int(length)
        pos += 60
        following = pos + length + length % 2
        require(following <= end, "verification")
        if name.startswith(b"#1/"):  # BSD extended member name
            require(name[3:].isdigit(), "verification")
            extra = int(name[3:])
            require(0 < extra <= min(4096, length), "verification")
            name = _sample(chunks, pos, extra).rstrip(b"\0")
            length -= extra
            pos += extra
        if name not in _INDEX:
            require(length >= 20 and _compiled(_sample(chunks, pos, min(length, 64)),
                                               length, "object_library"), "verification")
            objects += 1
        members += 1
        pos = following
    require(objects and pos == end, "verification")


def _contents(chunks, size, kind, check):
    first = chunks[0]
    if first[:4] not in _FAT:
        if kind == "static_library":
            _archive(chunks, 0, size, check)
        return
    # Universal macOS binaries have a separate Mach-O image or ar archive
    # for each architecture. Check each bounded slice, including its type.
    count = int.from_bytes(first[4:8], "big")
    width, stride = (8, 32) if first[3] == 0xbf else (4, 20)
    end = 8 + count * stride
    require(1 <= count <= 32 and end <= len(first), "verification")
    for index in range(count):
        base = 16 + index * stride
        pos = int.from_bytes(first[base:base + width], "big")
        length = int.from_bytes(first[base + width:base + 2 * width], "big")
        require(end <= pos and 28 <= length <= size - pos, "verification")
        header = _sample(chunks, pos, min(length, 68))
        require((kind == "static_library" or header[:4] in _MACH)
                and _compiled(header, length, kind), "verification")
        if kind == "static_library":
            _archive(chunks, pos, length, check)
        end = pos + length


def _blocks(fd, size, check):
    while size:
        length = min(wire.CHUNK, size)
        check()
        block = os.read(fd, length)
        require(block, "changed")
        if len(block) < length:
            buffer = bytearray(block)
            while len(buffer) < length:
                check()
                piece = os.read(fd, length - len(buffer))
                require(piece, "changed")
                buffer.extend(piece)
            block = bytes(buffer)
        yield block
        size -= length
    require(not os.read(fd, 1), "changed")


class Capture:
    """Only one collector per host. The worker has exited before collection."""

    def __init__(self, snapshot, recipe, tools, worker):
        self.source = snapshot.digest
        self.files, self.size = len(snapshot.files), snapshot.size
        self.tools = sha256(wire.encoded([worker, tools])).hexdigest()
        self.platform, self.arch = _host()
        self.sources = ({sha256(data).hexdigest() for _, data in snapshot.files}
                        if recipe == "cmake-build" else set())
        self.entries = []
        self.total = 0
        self.limited = False

    def _name(self, name):
        require(wire.safe_part(name), "verification")
        used = {item["name"].casefold() for item, _ in self.entries}
        suffix = Path(name).suffix.lower()
        if wire.binary_name(name) and name.casefold() not in used:
            return name
        suffix = suffix if suffix in (".exe", ".dll", ".lib", ".obj", ".so", ".a", ".o", ".dylib") else ".bin"
        index = len(used) + 1
        while f"artifact-{index}{suffix}" in used:
            index += 1
        return f"artifact-{index}{suffix}"

    def binary(self, folder, name, info, kind, check):
        """Copy from one regular pinned descriptor. Never archive a directory tree."""
        _ordinary(info)
        regular(info)
        require(kind in wire.KINDS and info.st_dev == folder.info.st_dev, "verification")
        if self.limited:
            return
        if len(self.entries) >= wire.MAX_ITEMS or self.total + info.st_size > wire.MAX_BYTES:
            # Never pass a truncated set off as a complete build.
            self.entries.clear()
            self.limited = True
            return
        before = version(info)
        chunks, digest = [], sha256()
        with folder.file(name) as fd:
            verify(files_native.snapshot(fd), before)
            for block in _blocks(fd, info.st_size, check):
                if not chunks:
                    require(block[:4] in _FAT or _compiled(block, info.st_size, kind), "verification")
                digest.update(block)
                chunks.append(block)
            verify(files_native.snapshot(fd), before)
        verify(folder.stat(name), before)
        folder.check()
        require(chunks and digest.hexdigest() not in self.sources, "verification")
        _contents(chunks, info.st_size, kind, check)
        entry = dict(kind=kind, name=self._name(name), size=info.st_size, sha256=digest.hexdigest())
        self.entries.append((entry, chunks))
        self.total += info.st_size

    def finish(self, params, owner, server, checks, created):
        recipe = params["recipe"]
        manifest = dict(version=wire.VERSION, context=params["context"], recipe=recipe,
                        source=self.source, tools=self.tools, platform=self.platform, arch=self.arch,
                        checks=checks, created=created, expires=created + wire.LIFETIME, items=[])
        if recipe in _REPORTS:
            method, unit = _REPORTS[recipe]
            report = {k: v for k, v in manifest.items() if k != "items"}
            report.update(status="completed", code="verified", method=method, unit=unit,
                          source_files=self.files, source_bytes=self.size)
            payload = wire.encoded(report) + b"\n"
            entry = dict(kind="report", name=recipe + "-report.json", size=len(payload),
                         sha256=sha256(payload).hexdigest())
            self.entries = [(entry, [payload])]
            self.total = len(payload)
        for item, _ in self.entries:
            item["id"] = wire.item_id(manifest, item, params, owner, server)
            manifest["items"].append(item)
        require(self.total == wire.validate_manifest(
            manifest, params, owner, server, checks, self.source), "verification")
        return manifest
