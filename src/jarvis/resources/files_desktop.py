"""Trusted platform file managers and recoverable trash operations."""
from __future__ import annotations

from contextlib import suppress
import ctypes
from datetime import datetime
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from urllib.parse import quote_from_bytes

from .files_native import snapshot
from .files_paths import authorize, contains, directory, require, verify, version, write_all
from .protocol import ResourceError


if os.name == "nt":
    from . import files_windows


def roots():
    if os.name == "nt":
        return files_windows.drives()
    result = [Path("/")]
    if sys.platform == "darwin":
        volumes = Path("/Volumes")
        with suppress(OSError, ResourceError):
            with directory(volumes) as folder, folder.scan() as scan:
                for child in scan:
                    if not child.name.startswith(".") and len(result) < 64:
                        result.append(volumes / child.name)
    return result


def shortcuts(home):
    locations = {"home": home, "desktop": home / "Desktop", "downloads": home / "Downloads"}
    if os.name == "nt":
        locations.update(files_windows.shortcuts())
    elif sys.platform == "linux":
        # Only parse literal XDG user-dir entries. Never source the file or
        # expand shell expressions from it.
        config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
        with suppress(OSError, ResourceError, UnicodeError):
            require(config.is_absolute() and ".." not in config.parts)
            with directory(config) as folder, folder.file("user-dirs.dirs") as fd:
                text = os.read(fd, 65537)
                require(len(text) <= 65536)
                for line in text.decode().splitlines():
                    match = re.fullmatch(r'XDG_(DESKTOP|DOWNLOAD)_DIR="([^"\\\x00]*)"', line)
                    if not match:
                        continue
                    value = match[2]
                    if value.startswith("$HOME/"):
                        value = str(home / value[6:])
                    path = Path(value)
                    if path.is_absolute() and ".." not in path.parts:
                        locations["desktop" if match[1] == "DESKTOP" else "downloads"] = path
    return locations


def show(path, reveal, expected):
    """Directory browsing only. Never pass a selected file to a default opener."""
    with directory(path.parent if reveal else path) as folder:
        verify(folder.stat(path.name) if reveal and path.name else folder.info, expected)
        authorize()
        if os.name == "nt":
            return files_windows.show(path, reveal)
        if sys.platform == "darwin":
            if reveal:
                command = ["/usr/bin/open", "-R", str(path)]
            else:
                require(path.suffix.lower() not in (".app", ".bundle", ".pkg", ".workflow"), "denied")
                command = ["/usr/bin/open", "-a", "Finder", str(path)]
        else:
            require(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"), "unsupported")
            folder = path.parent if reveal else path
            manager = next((p for p in ("/usr/bin/nautilus", "/usr/bin/pcmanfm",
                                       "/usr/bin/thunar", "/usr/bin/dolphin")
                            if os.access(p, os.X_OK)), None)
            require(manager, "unsupported")
            command = [manager, folder.as_uri()]
        authorize()
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            require(process.wait(timeout=1) == 0, "unsupported")
        except subprocess.TimeoutExpired:
            # A newly started file manager can own the window until it closes.
            pass


def trash(src, path, expected):
    verify(src.stat(path.name), expected)
    if os.name == "nt":
        files_windows.recycle(path, lambda: verify(src.stat(path.name), expected))
    elif sys.platform == "darwin":
        _mac_trash(src, path, expected)
    elif sys.platform == "linux":
        _linux_trash(src, path, expected)
    else:
        raise ResourceError("unsupported")
    require(src.maybe(path.name) is None, "uncertain")


def _mac_trash(src, path, expected):
    """NSFileManager chooses the correct Trash for the item's volume."""
    ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    ptr = ctypes.c_void_p
    objc.objc_getClass.argtypes = objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.objc_getClass.restype = objc.sel_registerName.restype = ptr

    def send(receiver, selector, types=(), args=(), restype=ptr):
        function = ctypes.CFUNCTYPE(restype, ptr, ptr, *types)(("objc_msgSend", objc))
        return function(receiver, objc.sel_registerName(selector), *args)

    pool = send(objc.objc_getClass(b"NSAutoreleasePool"), b"new")
    try:
        name = send(objc.objc_getClass(b"NSString"), b"stringWithUTF8String:",
                    (ctypes.c_char_p,), (os.fsencode(path),))
        url = send(objc.objc_getClass(b"NSURL"), b"fileURLWithPath:", (ptr,), (name,))
        manager = send(objc.objc_getClass(b"NSFileManager"), b"defaultManager")
        require(url and manager, "unsupported")
        authorize()
        verify(src.stat(path.name), expected)
        ok = send(manager, b"trashItemAtURL:resultingItemURL:error:",
                  (ptr, ptr, ptr), (url, None, None), ctypes.c_bool)
        require(ok, "io")
    finally:
        send(pool, b"drain", restype=None)


def _trash_home(src, path):
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    require(data.is_absolute() and ".." not in data.parts, "denied")
    if contains(path, data / "Trash") or contains(data / "Trash", path):
        raise ResourceError("denied")
    with directory(data, create=True) as base:
        if base.info.st_dev == src.info.st_dev:
            return data / "Trash", path
    # The freedesktop per-volume fallback keeps the original on its own
    # filesystem. Do not use a shared, unverified .Trash directory.
    top = src.path
    while top.parent != top and not os.path.ismount(top):
        top = top.parent
    trash_dir = top / f".Trash-{os.geteuid()}"
    require(not contains(trash_dir, path), "denied")
    return trash_dir, path.relative_to(top)


def _private(folder, *, inside=False):
    mask = 0o022 if inside else 0o077
    require(folder.info.st_uid == os.geteuid() and not folder.info.st_mode & mask, "denied")


def _linux_trash(src, path, expected):
    base, relative = _trash_home(src, path)
    with directory(base, create=True) as trash_root:
        _private(trash_root)
        with directory(base / "files", create=True) as files, directory(base / "info", create=True) as info:
            _private(files, inside=True)
            _private(info, inside=True)
            name = path.name
            if len(os.fsencode(name)) > 240 or files.maybe(name) or info.maybe(name + ".trashinfo"):
                name = name[:48] + "." + secrets.token_hex(12)
            record = name + ".trashinfo"
            original = quote_from_bytes(os.fsencode(relative))
            when = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
            contents = f"[Trash Info]\nPath={original}\nDeletionDate={when}\n".encode()
            authorize()
            with info.file(record, "create") as fd:
                write_all(fd, contents)
                stamp = version(snapshot(fd))
            try:
                info.sync()
                authorize()
                src.move(path.name, files, name, expected)
            except BaseException:
                # Keep the recovery record if the move itself succeeded but
                # the following directory flush failed.
                if files.maybe(name) is None:
                    with suppress(OSError, ResourceError):
                        info.discard(record, stamp)
                raise
