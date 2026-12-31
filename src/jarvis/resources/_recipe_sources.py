"""Bounded, immutable source snapshots for locally reviewed workflow actions."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
import sys

from . import files_native
from .files_paths import (Access, component, contains, directory, is_private_name, kind,
                          regular, require, verify, version)
from .protocol import ResourceError


RECIPES = ("python-build", "python-test", "cmake-build", "cmake-test")
MAX_FILES, MAX_BYTES = 2048, 32 << 20
_SKIP = frozenset(("__pycache__", "venv", "node_modules", "build", "dist", "cmakefiles",
                   "cmake-build-debug", "cmake-build-release"))
_NATIVE = frozenset((".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".m", ".mm",
                     ".s", ".inc", ".cmake", ".txt", ".in", ".rc", ".ui", ".qrc", ".def"))
_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]")


def _tools():
    """Do not search the current directory, user profiles, PATH or desktop app bundle."""
    if os.name == "nt":
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Windows\CurrentVersion") as key:
            base = Path(winreg.QueryValueEx(key, "ProgramFilesDir")[0])
            try:
                x86 = Path(winreg.QueryValueEx(key, "ProgramFilesDir (x86)")[0])
            except OSError:
                x86 = base
        require(base.is_absolute() and re.fullmatch(r"[a-zA-Z]:", base.drive), "unsupported")
        for minor in range(16, 8, -1):
            # A machine-wide CPython install may use a dedicated drive-root
            # directory. Never use HKCU launchers, store aliases or UNC shares.
            try:
                location = rf"SOFTWARE\Python\PythonCore\3.{minor}\InstallPath"
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, location) as key:
                    prefix = Path(winreg.QueryValue(key, None))
                if (prefix.is_absolute() and re.fullmatch(r"[a-zA-Z]:", prefix.drive)
                        and (prefix.parent == base or (prefix.parent == Path(prefix.anchor)
                             and prefix.name.casefold() == f"python3{minor}"))):
                    yield "python", prefix / "python.exe"
            except OSError:
                pass
            yield "python", base / f"Python3{minor}" / "python.exe"
        for tool in ("cmake", "ctest"):
            yield tool, base / "CMake" / "bin" / (tool + ".exe")
        for programs in dict.fromkeys((base, x86)):
            if not programs.is_absolute() or not re.fullmatch(r"[a-zA-Z]:", programs.drive):
                continue
            for release in ("18", "2022", "2019"):
                for edition in ("Community", "Professional", "Enterprise", "BuildTools"):
                    studio = programs / "Microsoft Visual Studio" / release / edition
                    binaries = studio / "Common7/IDE/CommonExtensions/Microsoft/CMake/CMake/bin"
                    for tool in ("cmake", "ctest"):
                        yield tool, binaries / (tool + ".exe")
    elif sys.platform == "darwin":
        for minor in range(16, 8, -1):
            base = Path(f"/Library/Frameworks/Python.framework/Versions/3.{minor}/bin")
            yield "python", base / f"python3.{minor}"
        for prefix in ("/Library/Developer/CommandLineTools", "/Applications/Xcode.app/Contents/Developer"):
            yield "python", Path(prefix) / "usr/bin/python3"
        for tool in ("cmake", "ctest"):
            yield tool, Path("/Applications/CMake.app/Contents/bin") / tool
    elif sys.platform == "linux":
        yield "python", Path("/usr/bin/python3")
        for tool in ("cmake", "ctest"):
            yield tool, Path("/usr/bin") / tool


def system_tools():
    result = {}
    for name, candidate in _tools():
        if name in result:
            continue
        try:
            if os.name == "nt":
                with directory(candidate.parent) as folder:
                    info = folder.stat(candidate.name)
                    require(kind(info) == "file", "unsupported")
            else:
                candidate = candidate.resolve(strict=True)
                for part in (*candidate.parents, candidate):
                    info = part.lstat()
                    # System application directories on macOS can be writable
                    # by the administrator group.
                    admin = sys.platform == "darwin" and info.st_gid in (0, 80)
                    require(info.st_uid == 0 and not info.st_mode & (0o002 if admin else 0o022),
                            "unsupported")
                require(stat.S_ISREG(info.st_mode) and os.access(candidate, os.X_OK), "unsupported")
                if name == "python" and sys.platform == "linux":
                    require(re.fullmatch(r"python3\.(?:9|[1-9][0-9])", candidate.name), "unsupported")
            result[name] = (str(candidate), version(info))
        except (ResourceError, OSError, RuntimeError):
            continue
    return result


def tools_for(recipe, tools):
    require(recipe in RECIPES)
    wanted = ("python",)
    if recipe.startswith("cmake-"):
        wanted += ("cmake",)
    if recipe == "cmake-test":
        wanted += ("ctest",)
    require(all(name in tools for name in wanted), "unsupported")
    if recipe == "cmake-test":
        require(Path(tools["cmake"][0]).parent == Path(tools["ctest"][0]).parent, "unsupported")
    return tuple(tools[name] for name in wanted)


def project(private, raw):
    require(type(raw) is str and 0 < len(raw) <= 2048 and raw.isprintable() and not _UNSAFE.search(raw))
    access = Access(private.parent)
    path = access.path(raw)
    require(path.name and path != path.parent and not contains(path, access.home)
            and not any(contains(path, item) for item in access.protected), "denied")
    require(all(part.casefold() not in (".git", ".svn", ".hg")
                for part in path.parts[1:]), "denied")
    if os.name == "nt":
        require(path.parts[1].casefold() not in ("windows", "program files", "program files (x86)",
                                                "programdata"), "denied")
    else:
        require(path.parts[1] not in ("bin", "boot", "dev", "etc", "proc", "run",
                                      "sbin", "sys", "usr", "System"), "denied")
    return path


def _local(path):
    if sys.platform == "linux":
        # Reject remote mounts even when they appear as ordinary absolute paths.
        with open("/proc/self/mountinfo", "rb") as stream:
            table = stream.read(2 << 20)
        require(len(table) < 2 << 20, "denied")
        best = 0
        local = False
        for line in table.splitlines():
            before, _, after = line.partition(b" - ")
            parts = before.split()
            if len(parts) < 5 or not after:
                continue
            mount = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), parts[4])
            if len(mount) >= best and contains(Path(os.fsdecode(mount)), path):
                best = len(mount)
                local = after.split()[0] in (b"ext2", b"ext3", b"ext4", b"btrfs", b"xfs", b"zfs",
                                               b"overlay", b"tmpfs", b"f2fs", b"vfat", b"ntfs3")
        require(local, "denied")
    elif os.name == "nt":
        import ctypes
        require(ctypes.WinDLL("kernel32", winmode=0x800).GetDriveTypeW(path.anchor) in (2, 3, 6),
                "denied")


def _ordinary(info):
    # Opening a cloud placeholder can start a download.
    require(not getattr(info, "st_file_attributes", 0) & (0x400 | 0x1000 | 0x40000 | 0x400000),
            "denied")


@dataclass(frozen=True)
class Snapshot:
    identity: str
    digest: str
    files: tuple
    size: int
    omitted: int


def omitted_name(name):
    return name.startswith(".") or is_private_name(name) or name.casefold() in _SKIP


def recipe_file(name, native):
    suffix = Path(name).suffix
    return suffix.lower() in _NATIVE if native else suffix == ".py"


def source_digest(hashes):
    """Bind exact relative names and bytes, independent of where files were read."""
    digest = sha256()
    for relative, fingerprint in sorted(hashes):
        digest.update(relative.encode() + b"\0" + fingerprint)
    return digest.hexdigest()


def _local_folder(folder):
    _ordinary(folder.info)
    if hasattr(os, "ST_LOCAL"):
        require(os.fstatvfs(folder.fd).f_flag & os.ST_LOCAL, "denied")
    elif sys.platform == "darwin":
        # Darwin statfs64 exposes MNT_LOCAL even when statvfs lacks ST_LOCAL.
        import ctypes
        import struct
        libc = ctypes.CDLL(None)
        fstatfs = getattr(libc, "fstatfs$INODE64", libc.fstatfs)
        data = ctypes.create_string_buffer(4096)
        require(fstatfs(folder.fd, data) == 0 and struct.unpack_from("=I", data, 64)[0] & 0x1000,
                "denied")


def project_identity(path):
    """Bind an isolated revision to its project without inspecting the working tree."""
    _local(path)
    with directory(path) as folder:
        _local_folder(folder)
        folder.check()
        return folder.id


def capture(path, recipe, check):
    """Consume only the content later staged. Never execute from the live tree."""
    check()
    _local(path)
    native = recipe.startswith("cmake-")
    included = {}
    seen = size = omitted = 0

    def collect(current, depth, device=None):
        nonlocal seen, size, omitted
        require(depth <= 24, "limit")
        check()
        with directory(current) as folder:
            _local_folder(folder)
            if device is not None:
                require(folder.info.st_dev == device, "denied")
            stamp = version(folder.info)
            with folder.scan() as entries:
                for entry in entries:
                    seen += 1
                    require(seen <= 8192, "limit")
                    check()
                    name = component(entry.name)
                    if omitted_name(name):
                        omitted += 1
                        continue
                    require(name.isprintable() and not _UNSAFE.search(name) and "\\" not in name, "denied")
                    item = current / name
                    relative = item.relative_to(path).as_posix()
                    require(len(relative.encode()) <= 1024, "limit")
                    info = folder.stat(name)
                    _ordinary(info)
                    require(info.st_dev == folder.info.st_dev, "denied")
                    if kind(info) == "dir":
                        collect(item, depth + 1, info.st_dev)
                        continue
                    require(kind(info) == "file", "denied")
                    if not recipe_file(name, native):
                        omitted += 1
                        continue
                    regular(info)
                    size += info.st_size
                    require(len(included) < MAX_FILES and info.st_size <= 8 << 20
                            and size <= MAX_BYTES, "limit")
                    before = version(info)
                    with folder.file(name) as fd:
                        verify(files_native.snapshot(fd), before)
                        data = bytearray()
                        while len(data) < info.st_size:
                            check()
                            piece = os.read(fd, min(1 << 20, info.st_size - len(data)))
                            require(piece, "changed")
                            data.extend(piece)
                        verify(files_native.snapshot(fd), before)
                    verify(folder.stat(name), before)
                    included[relative] = bytes(data)
            verify(files_native.snapshot(folder.fd), stamp)
            folder.check()
            return folder.id

    identity = collect(path, 0)
    require(included and (not native or "CMakeLists.txt" in included), "no_sources")
    if recipe == "python-test":
        require(any(Path(name).name.startswith("test") for name in included), "no_tests")
    files = tuple(sorted(included.items()))
    digest = source_digest((name, sha256(data).digest()) for name, data in files)
    check()
    return Snapshot(identity, digest, files, size, omitted)
