"""Versioned exports of the visible, on-disk project tree."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import unicodedata
import zipfile

from . import catalog
from . import workspace


_MAX_FILES = 4000
_FILE_BYTES = 24 << 20
_TOTAL_BYTES = 128 << 20
_SECONDS = 20
_DEVICE = re.compile(r"(?:con|prn|aux|nul|clock\$|conin\$|conout\$|(?:com|lpt)[0-9])")


class ArchiveConflict(ValueError):
    def __init__(self, reason="项目文件已改变"):
        super().__init__(reason + "，请重新预览后再下载")


def _check(deadline):
    if time.monotonic() >= deadline:
        raise ValueError("项目导出超时，请减少文件数量后重试")


def _component(name):
    # Guard both the spelling written to the ZIP and compatibility spellings
    # that may collapse to a separator, device name or dot on extraction.
    folded = unicodedata.normalize("NFKC", name).casefold()
    for part in (name, folded):
        if (not part or not part.isprintable() or part.startswith(".")
                or part.endswith((" ", ".")) or any(c in '<>:"/\\|?*' for c in part)
                or _DEVICE.fullmatch(part.partition(".")[0].rstrip(" "))):
            raise ValueError("项目包含无法跨平台解压的名称，请检查并重命名")
    if len(name.encode()) > 255:
        raise ValueError("项目中有过长的文件名，请缩短后重试")
    return folded


def _register(tree, name):
    """Reject aliases of any directory, including file/directory collisions."""
    if not workspace._allowed(name, mention=True):
        raise ValueError("项目包含无法导出的路径")
    parts = name.split("/")
    for i, part in enumerate(parts):
        key = _component(part)
        leaf = i == len(parts) - 1
        if key in tree:
            original, children = tree[key]
            if leaf or children is None or original != part:
                raise ValueError("文件或文件夹名称在不同系统上会重名，请重命名后再导出")
        else:
            children = None if leaf else {}
            tree[key] = (part, children)
        tree = children


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _entries(root, deadline):
    files, limited = catalog._catalog(root, deadline)
    _check(deadline)
    if limited:
        raise ValueError("文件清单超出读取上限，无法完整导出")
    if len(files) > _MAX_FILES:
        raise ValueError("一次最多导出 4000 个文件")
    total = 0
    names = {}
    for name, (path, info, base) in files:
        _check(deadline)
        _register(names, name)
        if (base != root or path != root / name or workspace._linked(info)
                or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise ArchiveConflict()
        if info.st_size > _FILE_BYTES:
            raise ValueError("单个导出文件不能超过 24 MiB")
        total += info.st_size
        if total > _TOTAL_BYTES:
            raise ValueError("项目文件总量超过 128 MiB，无法完整导出")
    return files


def _scan(cwd, deadline, archive=None):
    root = workspace._root(cwd)
    if root != Path(cwd).absolute():
        raise ValueError("项目目录不能重定向")
    _component(root.name)
    directory = root.lstat()
    try:
        entries = _entries(root, deadline)
    except ValueError as exc:
        # A newly oversized, colliding or unreadable entry invalidates the
        # confirmed selection just as a regular content change does.
        if archive is None or isinstance(exc, ArchiveConflict):
            raise
        raise ArchiveConflict(str(exc)) from None
    digest = hashlib.sha256(b"jarvis-archive-v1\0" + root.name.encode() + b"\0")
    files, total = [], 0
    for name, file in entries:
        _check(deadline)
        try:
            body = workspace._read(file, _FILE_BYTES)
        except (OSError, workspace._Unavailable):
            raise ArchiveConflict() from None
        private = bool(workspace._KEY.search(body))
        executable = bool(file[1].st_mode & 0o111)
        # NUL is disallowed in names. Fixed-size fields frame each entry.
        digest.update(name.encode() + b"\0" + bytes([private, executable]))
        digest.update(len(body).to_bytes(8, "big"))
        digest.update(hashlib.sha256(body).digest())
        if private:
            continue
        total += len(body)
        files.append(dict(path=name, size=len(body)))
        if archive is not None:
            # Never reopen a source pathname via ZipFile.write. Only package
            # the exact bytes that passed the content check and digest.
            member = zipfile.ZipInfo(root.name + "/" + name)
            member.create_system = 3
            member.external_attr = (stat.S_IFREG | (0o755 if executable else 0o644)) << 16
            archive.writestr(member, body, compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)

    # Catch additions, deletions, new ignore rules and replacements while
    # reading, including changes to an early file during a later compression.
    try:
        after = _entries(root, deadline)
    except ValueError:
        _check(deadline)
        raise ArchiveConflict() from None
    if (not os.path.samestat(directory, root.lstat()) or len(entries) != len(after)
            or any(a != b or _stamp(old[1]) != _stamp(new[1])
                   for (a, old), (b, new) in zip(entries, after))):
        raise ArchiveConflict()
    _check(deadline)
    return dict(version=digest.hexdigest(), files=files, size=total,
                omitted=len(entries) - len(files))


def preview(cwd):
    """Return the sorted export list without building a ZIP or exposing contents."""
    try:
        return _scan(cwd, time.monotonic() + _SECONDS)
    except (OSError, UnicodeError, workspace._Unavailable):
        raise ValueError("无法读取项目文件，请检查目录并重新预览") from None


def download(cwd, version):
    """Return a ZIP only if the on-disk selection still matches the preview."""
    if not isinstance(version, str) or not re.fullmatch("[0-9a-f]{64}", version):
        raise ValueError("导出版本无效，请重新预览")
    deadline = time.monotonic() + _SECONDS
    try:
        with tempfile.TemporaryFile() as output:
            with zipfile.ZipFile(output, mode="w") as archive:
                result = _scan(cwd, deadline, archive)
            if result["version"] != version:
                raise ArchiveConflict()
            if not result["files"]:
                raise ValueError("没有可导出的文件")
            _check(deadline)
            output.seek(0)
            data = output.read()
            _check(deadline)
            return data
    except workspace._Unavailable:
        raise ArchiveConflict() from None
    except (OSError, UnicodeError, zipfile.LargeZipFile):
        raise ValueError("无法打包项目，请检查文件和服务器可用空间") from None
