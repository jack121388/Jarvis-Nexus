"""Platform file handles and no-replace renames for the file endpoint."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import errno
import hashlib
import os
import stat
import struct
import sys

from .protocol import ResourceError


_statx = getattr(ctypes.CDLL(None), "statx", None) if sys.platform == "linux" else None
if _statx:
    _statx.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_uint, ctypes.c_void_p)
    _statx.restype = ctypes.c_int


class _Info:
    """Expose additional metadata when the underlying filesystem supports it."""
    def __init__(self, original, **fields):
        self._original = original
        self.__dict__.update(fields)

    def __getattr__(self, name):
        return getattr(self._original, name)


def snapshot(fd, name=None):
    info = os.fstat(fd) if name is None else os.stat(name, dir_fd=fd, follow_symlinks=False)
    if os.name == "nt":
        return _Info(info, change_stamp=_windows_stamp(fd, info))
    if not _statx:
        return info
    # An inode may be reused immediately after rmdir/mkdir. Linux's fixed
    # statx ABI adds the birth timestamp missing from Python's stat_result.
    buf = ctypes.create_string_buffer(256)
    flags = 0x100 | 0x800 | (0x1000 if name is None else 0)  # NOFOLLOW, NO_AUTOMOUNT, EMPTY_PATH
    if _statx(fd, os.fsencode(name or ""), flags, 0xfff, buf):
        return info
    if struct.unpack_from("=I", buf, 0)[0] & 0x800:  # STATX_BTIME
        inode = struct.unpack_from("=Q", buf, 32)[0]
        device = os.makedev(*struct.unpack_from("=II", buf, 136))
        # A directory's ctime changes with every child operation, including
        # legitimate concurrent uploads. Its birth time does not.
        if (inode, device) != (info.st_ino, info.st_dev):
            raise ResourceError("changed")
        seconds, nanos = struct.unpack_from("=qI", buf, 80)
        birth = seconds * 1_000_000_000 + nanos
        return _Info(info, st_birthtime_ns=birth, st_birthtime=birth / 1_000_000_000)
    return info


if os.name == "nt":
    import msvcrt
    from ctypes import wintypes as w

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True, winmode=0x800)
    _create = _kernel.CreateFileW
    _create.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
    _create.restype = w.HANDLE
    _set = _kernel.SetFileInformationByHandle
    _set.argtypes = (w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD)
    _set.restype = w.BOOL
    _set_time = _kernel.SetFileTime
    _set_time.argtypes = (w.HANDLE, w.LPVOID, w.LPVOID, w.LPVOID)
    _set_time.restype = w.BOOL
    _close = _kernel.CloseHandle
    _close.argtypes = (w.HANDLE,)
    _close.restype = w.BOOL
    _long_name = _kernel.GetLongPathNameW
    _long_name.argtypes = (w.LPCWSTR, w.LPWSTR, w.DWORD)
    _long_name.restype = w.DWORD
    _control = _kernel.DeviceIoControl
    _control.argtypes = (w.HANDLE, w.DWORD, w.LPVOID, w.DWORD, w.LPVOID, w.DWORD, w.LPVOID, w.LPVOID)
    _control.restype = w.BOOL
    _get = _kernel.GetFileInformationByHandleEx
    _get.argtypes = (w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD)
    _get.restype = w.BOOL

    class _Rename(ctypes.Structure):
        _fields_ = (("replace", w.DWORD), ("root", w.HANDLE),
                    ("length", w.DWORD), ("name", w.WCHAR * 1))


def _windows_stamp(fd, info):
    """NTFS can assign identical timestamps to successive same-size writes."""
    if getattr(info, "st_file_attributes", 0) & 0x400:
        return None
    handle = msvcrt.get_osfhandle(fd)
    data = ctypes.create_string_buffer(4096)
    if stat.S_ISREG(info.st_mode):
        count = w.DWORD()
        # Query this one file's change number. No volume handle or journal
        # access is needed. FAT and other unsupported filesystems use stat.
        if (_control(handle, 0x900eb, None, 0, data, len(data), ctypes.byref(count), None)
                and count.value >= 32 and struct.unpack_from("<H", data, 4)[0] == 2):
            return struct.unpack_from("<q", data, 24)[0]
    elif stat.S_ISDIR(info.st_mode):
        # Child creation does not increment the parent's USN. Include the
        # first bounded page of names as well as directory change time.
        if _get(handle, 15, data, len(data)):  # FileFullDirectoryRestartInfo
            listing = hashlib.sha256()
            pos = 0
            while pos + 68 <= len(data):
                length = struct.unpack_from("<I", data, pos + 60)[0]
                listing.update(data[pos + 60:pos + 64])
                listing.update(data[pos + 68:pos + 68 + length])
                step = struct.unpack_from("<I", data, pos)[0]
                if not step:
                    break
                pos += step
            return listing.digest()
    return None


def require_primary_data(fd, info):
    """A byte-stream copy cannot prove that named streams or xattrs arrived."""
    if os.name == "nt":
        # FileStreamInfo on this exact handle. Never open a secondary stream.
        buf = (ctypes.c_uint64 * 512)()
        ctypes.set_last_error(0)
        if not _get(msvcrt.get_osfhandle(fd), 7, buf, ctypes.sizeof(buf)):
            # Directories normally have no data stream, not even an unnamed one.
            if ctypes.get_last_error() == 38 and stat.S_ISDIR(info.st_mode):  # ERROR_HANDLE_EOF
                return
            raise ResourceError("move_unverified")
        more, length, size = struct.unpack_from("<IIq", buf)
        primary = "::$DATA".encode("utf-16-le")
        if more or length != len(primary) or bytes(buf)[24:24 + length] != primary:
            raise ResourceError("move_extra")
        if not stat.S_ISREG(info.st_mode) or size != info.st_size:
            raise ResourceError("move_unverified")
        return
    # On Darwin the resource fork is an extended attribute. Ask only for
    # the byte count of accessible attribute names, never any values.
    if sys.platform not in ("linux", "darwin"):
        raise ResourceError("move_unverified")
    listing = getattr(ctypes.CDLL(None), "flistxattr", None)
    if listing is None:
        raise ResourceError("move_unverified")
    options = (0,) if sys.platform == "darwin" else ()
    listing.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t) + (ctypes.c_int,) * len(options)
    listing.restype = ctypes.c_ssize_t
    size = listing(fd, None, 0, *options)
    if size:
        raise ResourceError("move_extra" if size > 0 else "move_unverified")


def win_path(path):
    """Only called after validating a local, absolute drive path."""
    return "\\\\?\\" + str(path)


@contextmanager
def win_fd(path, kind):
    # No sharing of delete handles while pinning ancestors. For operations on
    # file data, also exclude writers. Open the reparse point itself.
    if not path.name and _kernel.GetDriveTypeW(str(path)) == 4:  # Mapped UNC share
        raise ResourceError("denied")
    access, share = {
        "pin": (0x81, 3), "stat": (0x80, 7), "read": (0x80000000, 1),
        "append": (0xc0000000, 1), "create": (0xc0000000, 1),
        "move": (0x10080, 1), "move_dir": (0x10081, 1),
        "publish": (0x10180, 1),  # move + FILE_WRITE_ATTRIBUTES
    }[kind]
    value = win_path(path)
    handle = _create(value, access, share, None, 1 if kind == "create" else 3, 0x02200000, None)
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        flags = os.O_RDWR if kind in ("append", "create") else os.O_RDONLY
        fd = msvcrt.open_osfhandle(handle, flags | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        _close(handle)
        raise
    try:
        # A DOS short alias must not bypass component-level protections.
        if "~" in path.name:
            expanded = ctypes.create_unicode_buffer(32768)
            count = _long_name(value, expanded, len(expanded))
            if not 0 < count < len(expanded) or value.casefold() != expanded.value.casefold():
                raise ResourceError("denied")
        yield fd
    finally:
        os.close(fd)


def win_move(fd, target):
    # Rename the exact object we validated, not whatever is at its old path.
    encoded = str(target).encode("utf-16-le")
    buf = ctypes.create_string_buffer(ctypes.sizeof(_Rename) + len(encoded))
    info = _Rename.from_buffer(buf)
    info.length = len(encoded)
    ctypes.memmove(ctypes.addressof(buf) + _Rename.name.offset, encoded, len(encoded))
    if not _set(msvcrt.get_osfhandle(fd), 3, buf, len(buf)):  # FileRenameInfo
        raise ctypes.WinError(ctypes.get_last_error())


def win_restore_creation(fd, birth_ns):
    """Restore only the pinned file's creation time, in 100 ns ticks since 1601."""
    ticks = ctypes.c_uint64(birth_ns // 100 + 116444736000000000)
    if not _set_time(msvcrt.get_osfhandle(fd), ctypes.byref(ticks), None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def win_close_record(fd):
    """Finish this file's pending USN record while the rename handle is pinned."""
    stamp, count = ctypes.c_int64(), w.DWORD()
    if not _control(msvcrt.get_osfhandle(fd), 0x900ef, None, 0, ctypes.byref(stamp),
                    ctypes.sizeof(stamp), ctypes.byref(count), None):  # FSCTL_WRITE_USN_CLOSE_RECORD
        raise ctypes.WinError(ctypes.get_last_error())
    if count.value != ctypes.sizeof(stamp):
        raise ResourceError("uncertain")
    return stamp.value


def win_erase(fd):
    delete = w.BOOL(True)
    if not _set(msvcrt.get_osfhandle(fd), 4, ctypes.byref(delete), ctypes.sizeof(delete)):
        raise ctypes.WinError(ctypes.get_last_error())


def exclusive_move(src_fd, name, dst_fd, target):
    """No test-then-rename fallback. Plain POSIX rename can clobber a rival."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = getattr(libc, "renameatx_np", None)
        flags = 4  # RENAME_EXCL
    else:
        rename = getattr(libc, "renameat2", None)
        flags = 1  # RENAME_NOREPLACE
    if rename is None:
        raise ResourceError("unsupported")
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(src_fd, os.fsencode(name), dst_fd, os.fsencode(target), flags):
        number = ctypes.get_errno()
        if number in (errno.ENOSYS, errno.ENOTSUP):
            raise ResourceError("unsupported")
        raise OSError(number, os.strerror(number))
