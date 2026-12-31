"""Read one explicit local selection. No project references are followed."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil

from ...resources import files_paths as files
from .adapters import AdapterError
from .integrations_assets import blender, bookmarks, office, photoshop
from .integrations_json import inspect_json


_LIMITS = {
    "blender": 16 << 30, "photoshop": 16 << 30, "office": 512 << 20,
    "workbook": 2 << 20,
    "home": 4 << 20, "bookmarks": 4 << 20, "chrome": 1 << 20, "unity": 1 << 20, "unreal": 1 << 20,
}


def _volume(path, gib):
    planned = 0
    if gib is not None:
        if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,3})?", gib) or not gib.strip("0."):
            raise AdapterError("请输入正数，最多七位整数和三位小数。")
        whole, _, fraction = gib.partition(".")
        units = int(whole) * 1000 + int(fraction.ljust(3, "0"))
        planned = (units * (1 << 30) + 999) // 1000
    # The Windows selection identifies a drive, never a UNC path. Do not
    # traverse folders on a share or connect to an address supplied by a plugin.
    if os.name == "nt":
        usage = shutil.disk_usage(path.anchor)
        total, free = usage.total, usage.free
    else:
        with files.directory(path) as folder:
            info = os.fstatvfs(folder.fd)
            total, free = info.f_blocks * info.f_frsize, info.f_bavail * info.f_frsize
    if not 0 <= free <= total or not total:
        raise ValueError
    result = {"容量": f"{total / (1 << 30):.2f} GiB",
              "可用空间": f"{free / (1 << 30):.2f} GiB ({free / total:.1%})"}
    if os.name == "nt":
        result["盘符"] = path.drive
    if planned:
        delta = abs(free - planned)
        label = "预计剩余空间" if free >= planned else "预计缺少空间"
        result[label] = f"{delta / (1 << 30):.3f} GiB" if delta >= 1 << 20 else f"{delta:,} B"
    return result


def _file(key, path):
    reader = {"blender": blender, "photoshop": photoshop, "office": office, "bookmarks": bookmarks}.get(key)
    if key == "workbook":
        from .integrations_workbook import workbook
        reader = workbook
    with files.directory(path.parent) as folder:
        original = folder.stat(path.name)
        files.regular(original)
        if original.st_size > _LIMITS[key]:
            raise AdapterError("文件超过本次读取上限")
        stamp = files.version(original)
        with folder.file(path.name) as fd:
            files.verify(files.native.snapshot(fd), stamp)
            with os.fdopen(fd, "rb", buffering=4096 if key == "blender" else 0, closefd=False) as stream:
                if reader:
                    result = reader(stream, original.st_size, path.suffix.lower())
                else:
                    data = stream.read(original.st_size + 1)
                    if len(data) != original.st_size:
                        raise ValueError
                    result = inspect_json(key, path.suffix.lower(), data)
            files.verify(files.native.snapshot(fd), stamp)
        files.verify(folder.stat(path.name), stamp)
        folder.check()
    if key == "workbook":
        return result
    return {**result, "大小": f"{original.st_size:,} B"}


def read_local(key, action, values):
    try:
        field = action["fields"][0]
        path = files.Access(Path.home() / ".jarvis").path(values[field["id"]])
        if key == "nas":
            return _volume(path, values.get("gib"))
        if action["id"] == "bookmarks":
            key = "bookmarks"
        elif key == "office" and action["id"] == "workbook":
            key = "workbook"
        if path.suffix.lower() not in field["filter"].split() or key not in _LIMITS:
            raise ValueError
        return _file(key, path)
    except (files.ResourceError, OSError):
        raise AdapterError("文件不可读或已重定向") from None
    except (ValueError, EOFError, OverflowError, RecursionError):
        raise AdapterError("文件格式不符、已损坏或超出解析限制") from None
