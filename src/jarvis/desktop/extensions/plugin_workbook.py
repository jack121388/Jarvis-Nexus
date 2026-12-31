"""Host-only publication of an explicitly selected, new .xlsx file."""
from __future__ import annotations

from contextlib import suppress
import os
from pathlib import Path

from ...resources import files_paths as files
from . import manifest as spec


_TARGET = "请在本机选择一个新的 .xlsx 文件，不能使用链接或受保护的路径。"
_EXISTS = "工作簿已存在，请另选文件名。"
_WRITE = "无法保存工作簿，请检查目标文件夹权限和可用空间。"


def prepare(name, source, settings):
    """Capture the selected directory identity before starting the worker."""
    try:
        access = files.Access(settings)
        access.protect(Path.home() / ".jarvis")
        access.path(source)
        path = access.path(name)
        spec.require(path.suffix.lower() == ".xlsx" and not path.name.startswith("."), _TARGET)
        with files.directory(path.parent) as folder:
            spec.require(folder.maybe(path.name) is None, _EXISTS)
            folder.check()
            return path, folder.id
    except (files.ResourceError, OSError, ValueError):
        raise spec.PluginError(_TARGET) from None


def _publish(folder, temporary, name, stamp):
    try:
        folder.move(temporary, folder, name, stamp)
    except FileExistsError:
        raise spec.PluginError(_EXISTS) from None
    except (files.ResourceError, OSError):
        raise spec.PluginError(_WRITE) from None


def save(target, payload, check, commit):
    """Stage in the chosen folder and publish without replacing any entry."""
    spec.require(type(payload) is bytes and 0 < len(payload) <= spec.MAX_WORKBOOK
                 and payload.startswith(b"PK\x03\x04"), spec.FAILED)
    path, parent = target
    temporary = ".jarvis-xfer-" + os.urandom(16).hex() + ".part"
    try:
        with files.directory(path.parent) as folder:
            folder.check(parent)
            check()
            owned = None
            try:
                with folder.file(temporary, "create") as fd:
                    owned = files.identity(files.native.snapshot(fd))
                    files.write_all(fd, payload)
                check()
                # On Windows the final change stamp is assigned at close.
                info = folder.stat(temporary)
                files.require(files.identity(info) == owned and info.st_size == len(payload))
                stamp = files.version(info)
                with folder.file(temporary) as fd:
                    files.verify(files.native.snapshot(fd), stamp)
                    with os.fdopen(fd, "rb", closefd=False) as stream:
                        files.require(stream.read(len(payload) + 1) == payload)
                    files.verify(files.native.snapshot(fd), stamp)
                with files.MUTATION:
                    folder.check(parent)
                    spec.require(folder.maybe(path.name) is None, _EXISTS)
                    commit(lambda: _publish(folder, temporary, path.name, stamp))
                owned = None
            finally:
                if owned is not None:
                    with suppress(files.ResourceError, OSError):
                        info = folder.stat(temporary)
                        if files.identity(info) == owned:
                            folder.discard(temporary, files.version(info))
    except (files.ResourceError, OSError, ValueError):
        raise spec.PluginError(_WRITE) from None
