"""Versioned saves for existing, visible UTF-8 files in the project browser."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack, suppress
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import threading

from . import workspace


LIMIT = 1 << 20
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_BREAK = re.compile(r"\r\n?|\n")
_LOCKS = [threading.Lock() for _ in range(64)]
_UNAVAILABLE = "无法保存，请检查文件路径、类型和写入权限"
_TEXT_ONLY = "只能编辑不超过 1 MiB 的 UTF-8 文本文件"


class EditConflict(ValueError):
    def __init__(self):
        super().__init__("文件已更改，请对照最新版本后再保存")


def _check_text(text):
    if not isinstance(text, str) or len(text) > LIMIT or _CONTROLS.search(text):
        raise ValueError(_TEXT_ONLY)


def _encode(previous, text):
    try:
        old = previous.decode("utf-8-sig")
        _check_text(old)
        bom = b"\xef\xbb\xbf" if previous.startswith(b"\xef\xbb\xbf") else b""
        # utf-8-sig removes exactly the signature. A further leading U+FEFF
        # was part of the editable text and must survive unrelated edits.
        if bom and not old.startswith("\ufeff"):
            text = text.removeprefix("\ufeff")
        # A browser textarea normalizes all line endings to LF. Reuse the
        # existing separators in order, then the first convention for new lines.
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if "\r" in old:
            default = _BREAK.search(old).group()
            breaks = (m.group() for m in _BREAK.finditer(old))
            text = re.sub("\n", lambda _: next(breaks, default), text)
        data = bom + text.encode()
    except UnicodeError:
        raise ValueError(_TEXT_ONLY) from None
    if len(data) > LIMIT:
        raise ValueError(_TEXT_ONLY)
    if workspace._KEY.search(data):
        raise ValueError(_UNAVAILABLE)
    return data


def _pin_windows(directory, stack):
    """Hold each directory without FILE_SHARE_DELETE until the rename is done."""
    import ctypes
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    acquire = kernel.CreateFileW
    acquire.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
    acquire.restype = w.HANDLE
    close = kernel.CloseHandle
    close.argtypes, close.restype = (w.HANDLE,), w.BOOL
    # FILE_LIST_DIRECTORY, SHARE_READ | SHARE_WRITE, OPEN_EXISTING,
    # FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT.
    for p in (*reversed(directory.parents), directory):
        if not p.name:
            continue
        handle = acquire(str(p), 1, 3, None, 3, 0x02200000, None)
        if handle == w.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        stack.callback(close, handle)
        info = p.lstat()
        if workspace._linked(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(_UNAVAILABLE)


@contextmanager
def _directory(directory):
    if os.name == "nt":
        with ExitStack() as handles:
            _pin_windows(directory, handles)
            yield None
        return
    # Anchor every operation, including cleanup, to the verified parent.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(directory.anchor, flags)
    try:
        for part in directory.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _fingerprint(s):
    return (s.st_dev, s.st_ino, s.st_mode, s.st_nlink, s.st_size, s.st_ctime_ns, s.st_mtime_ns)


def _save(root, path, version, text, directory, fd):
    target = Path(path).name if fd is not None else directory / Path(path).name
    initial = os.stat(target, dir_fd=fd, follow_symlinks=False)
    if (workspace._linked(initial) or not stat.S_ISREG(initial.st_mode)
            or initial.st_nlink != 1 or initial.st_mode & (stat.S_ISUID | stat.S_ISGID)):
        raise ValueError(_UNAVAILABLE)
    if initial.st_size > LIMIT:
        raise ValueError(_TEXT_ONLY)
    original = workspace.read_artifact(root, path)
    if hashlib.sha256(original).hexdigest() != version:
        raise EditConflict()
    payload = _encode(original, text)
    result = dict(version=hashlib.sha256(payload).hexdigest(), size=len(payload))
    if payload == original:
        return result

    name = ".jarvis-" + secrets.token_hex(16) + ".tmp"
    tmp = name if fd is not None else directory / name
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    out = os.open(tmp, flags, 0o600, dir_fd=fd)
    made = None
    try:
        with os.fdopen(out, "wb") as stream:
            made = os.fstat(out)
            stream.write(payload)
            stream.flush()
            if fd is not None:
                os.fchmod(out, initial.st_mode & 0o777)
            os.fsync(out)
        # An external editor need not participate in our lock. Recheck both
        # content and identity immediately before publishing the staged file.
        try:
            if workspace.read_artifact(root, path) != original:
                raise EditConflict()
            if fd is not None and not os.path.samestat(directory.lstat(), os.fstat(fd)):
                raise EditConflict()
            staged = os.stat(tmp, dir_fd=fd, follow_symlinks=False)
            if not os.path.samestat(staged, made) or staged.st_nlink != 1:
                raise EditConflict()
            current = os.stat(target, dir_fd=fd, follow_symlinks=False)
            if _fingerprint(current) != _fingerprint(initial):
                raise EditConflict()
        except (OSError, ValueError):
            raise EditConflict() from None
        os.replace(tmp, target, src_dir_fd=fd, dst_dir_fd=fd)
    except BaseException:
        with suppress(OSError):
            if made and os.path.samestat(made, os.stat(tmp, dir_fd=fd, follow_symlinks=False)):
                os.unlink(tmp, dir_fd=fd)
        raise
    if fd is not None:
        with suppress(OSError):
            os.fsync(fd)
    return result


def save_text(cwd: str, path: str, version: str, text: str) -> dict:
    """Compare the raw byte digest supplied by the reader and publish one edit."""
    if not isinstance(path, str) or not workspace._allowed(path, mention=True):
        raise ValueError(_UNAVAILABLE)
    if not isinstance(version, str) or not re.fullmatch("[0-9a-fA-F]{64}", version):
        raise ValueError("缺少有效的原文件版本")
    _check_text(text)
    root = Path(cwd).absolute()
    directory = (root / path).parent
    try:
        # Serialize requests from Jarvis clients for the same directory. A
        # fixed-size set avoids retaining arbitrary user-supplied path names.
        with _LOCKS[hash(directory) % len(_LOCKS)], _directory(directory) as fd:
            return _save(root, path, version.lower(), text, directory, fd)
    except (OSError, UnicodeError):
        raise ValueError(_UNAVAILABLE) from None
