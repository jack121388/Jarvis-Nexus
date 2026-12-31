"""Native, version-checked file RPCs. The transport supplies the caller identity."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import re
import sys

from . import files_desktop, files_staging, protocol
from .files_native import snapshot
from .files_paths import (
    Access, CHUNK, MUTATION, authorize, contains, digest, directory, entry,
    identity, kind, metadata, number, regular, require, token, verify, version,
)
from .protocol import ResourceError


_ACTIONS = {
    "roots": (), "list": ("path", "cursor", "limit"), "stat": ("path",),
    "mkdir": ("parent", "name", "parentIdentity"),
    "rename": ("path", "version", "parent", "name", "parentIdentity"),
    "remove": ("path", "version", "recursive", "intent"),
    "check_move": ("path",),
    "read": ("path", "version", "offset", "limit"), "digest": ("path", "version"),
    "open": ("path", "version"), "reveal": ("path", "version"),
    "begin": ("parent", "name", "size", "transfer", "replace", "parentIdentity"),
    "write": ("transfer", "offset"), "commit": ("transfer", "sha256"), "abort": ("transfer",),
}


def _error(exc):
    win = getattr(exc, "winerror", None)
    # ERROR_HANDLE_DISK_FULL and ERROR_DISK_QUOTA_EXCEEDED can arrive
    # as EINVAL on Windows. Check their native codes before errno.
    if win in (39, 112, 1295) or exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
        return "no_space"
    if win == 17 or exc.errno == errno.EXDEV:
        return "cross_device"
    if isinstance(exc, FileExistsError) or exc.errno == errno.ENOTEMPTY:
        return "exists"
    if isinstance(exc, FileNotFoundError):
        return "not_found"
    if isinstance(exc, (PermissionError, NotADirectoryError, IsADirectoryError)) or (
            exc.errno in (errno.ELOOP, errno.EROFS, errno.EPERM)):
        return "denied"
    if exc.errno in (errno.ENAMETOOLONG, errno.EINVAL):
        return "invalid"
    return "io"


class Service:
    def __init__(self, root: Path, role: str):
        self.access = Access(Path(root))
        self.incoming = files_staging.Incoming(Path(root), self.access)

    def set_enabled(self, enabled):
        # The host supplies one sibling directory per private service.
        self.access.protect(self.incoming.root.parent)
        self.incoming.set_enabled(enabled)

    def close(self):
        self.incoming.close()

    def dispatch(self, source, action, params, data=b""):
        require(source in protocol.ROLES, "denied")
        require(self.incoming.enabled, "denied")
        require(isinstance(action, str) and action in _ACTIONS, "unsupported")
        require(isinstance(params, dict) and params.keys() <= set(_ACTIONS[action])
                and isinstance(data, bytes) and (action == "write" or not data))
        if "parentIdentity" in params:
            token(params["parentIdentity"])
        authorize()
        try:
            if action in ("begin", "write", "commit", "abort"):
                return self.incoming.dispatch(source, action, params, data), b""
            if action == "roots":
                return self._roots(), b""
            if action == "mkdir":
                return self._mkdir(params), b""
            path = self.access.path(params.get("path"))
            if action == "list":
                return self._list(path, params), b""
            if action == "stat":
                return entry(path, metadata(path)), b""
            if action == "check_move":
                self.access.movable(path)
                with directory(path.parent) as src:
                    result = entry(path, src.stat(path.name))
                    try:
                        files_desktop.check_move(src, path, result["version"])
                    except ResourceError as exc:
                        if exc.code not in ("move_extra", "move_unverified"):
                            raise
                        result["retire"] = exc.code
                    else:
                        result["retire"] = "safe"
                    authorize()
                    return result, b""
            if action in ("read", "digest"):
                return self._read(action, path, params)
            if action in ("open", "reveal"):
                info = verify(metadata(path), params.get("version"))
                require(kind(info) == "dir" or (kind(info) == "file" and action == "reveal"), "denied")
                authorize()
                files_desktop.show(path, action == "reveal", params["version"])
                return {"ok": True}, b""
            self.access.movable(path)
            with MUTATION, directory(path.parent) as src:
                info = verify(src.stat(path.name), params.get("version"))
                if kind(info) != "dir":
                    regular(info)
                if action == "rename":
                    return self._rename(src, path, params), b""
                recursive = params.get("recursive", False)
                intent = params.get("intent", "")
                require(type(recursive) is bool and intent in ("", "move", "delete"))
                require(not recursive or (kind(info) == "dir" and intent != "move"))
                if kind(info) == "dir" and not recursive:
                    with directory(path) as sub, sub.scan() as scan:
                        verify(sub.info, params["version"])
                        require(next(scan, None) is None, "changed")
                authorize()
                # Previous clients send the same nonrecursive request for
                # deliberate deletes and move cleanup. Protect either case.
                moving = intent != "delete" and not recursive
                files_desktop.trash(src, path, params["version"], moving=moving)
                return {"ok": True}, b""
        except OSError as exc:
            raise ResourceError(_error(exc)) from None
        except (ValueError, OverflowError):
            raise ResourceError("invalid") from None

    def _location(self, path):
        path = self.access.path(str(path))
        if sys.platform == "darwin":
            # Opening a shortcut can trigger a macOS privacy prompt. Use
            # only the parent handle and non-following metadata here.
            info = metadata(path)
            require(kind(info) == "dir", "denied")
            return path, info
        with directory(path) as folder:
            return folder.path, folder.info

    def _roots(self):
        home = self.access.home
        result = {"items": [], "home": "", "desktop": "", "downloads": ""}
        for path in files_desktop.roots():
            try:
                location, info = self._location(path)
                result["items"].append(entry(location, info))
            except (OSError, ResourceError):
                continue
        for name, path in files_desktop.shortcuts(home).items():
            try:
                location, _ = self._location(path)
                result[name] = str(location)
            except (OSError, ResourceError):
                continue
        return result

    def _list(self, path, params):
        limit = number(params.get("limit", 256), 1, 1000)
        cursor = params.get("cursor", "")
        require(isinstance(cursor, str))
        start = 0
        items = []
        result = dict(path=str(path), parent=str(path.parent) if path.name else "",
                      items=items, next="", omitted=False)
        # Reserve room for the RPC envelope, path and cursor. Long Unicode
        # filenames can exhaust a byte budget well before the item count.
        budget = protocol.MAX_JSON - 4096 - len(json.dumps(result))
        with directory(path) as folder, folder.scan() as scan:
            stamp = version(folder.info)
            result["identity"] = folder.id
            if cursor:
                match = re.fullmatch(r"([0-9a-f]{64})\.([0-9]{1,16})", cursor)
                require(match)
                require(match[1] == stamp, "changed")
                start = int(match[2])
            for i, child in enumerate(scan):
                if not i % 1024:
                    authorize()
                if i < start:
                    continue
                if len(items) == limit:
                    result["next"] = f"{stamp}.{i}"
                    break
                try:
                    child_path = self.access.child(path, child.name)
                    item = entry(child_path, folder.stat(child.name))
                    item["deleteIntent"] = True
                except (OSError, UnicodeError, ResourceError):
                    # An unreadable, protected or concurrently removed entry
                    # must not hide the remaining contents of the directory.
                    result["omitted"] = True
                    continue
                length = len(json.dumps(item)) + 2
                if items and length > budget:
                    result["next"] = f"{stamp}.{i}"
                    break
                budget -= length
                items.append(item)
            verify(snapshot(folder.fd), stamp)
            folder.check()
        return result

    def _mkdir(self, params):
        parent = self.access.path(params.get("parent"))
        path = self.access.child(parent, params.get("name"))
        with MUTATION, directory(parent) as folder:
            folder.check(params.get("parentIdentity"))
            authorize()
            folder.mkdir(path.name)
            try:
                created = folder.stat(path.name)
                require(kind(created) == "dir", "uncertain")
                folder.sync()
                folder.check()
                info = verify(folder.stat(path.name), version(created))
            except (OSError, ResourceError):
                # mkdir succeeded. Replaying it as a failed copy can merge
                # into a directory that now belongs to somebody else.
                raise ResourceError("uncertain") from None
            return entry(path, info)

    def _rename(self, src, path, params):
        parent = self.access.path(params.get("parent"))
        target = self.access.child(parent, params.get("name"))
        require(not contains(path, parent))
        with directory(parent) as dest:
            dest.check(params.get("parentIdentity"))
            existing = dest.maybe(target.name)
            if existing is not None:
                # A case-only change on a case-insensitive volume can name
                # the source itself. The kernel still enforces no-replace.
                require(src.id == dest.id and path.name != target.name
                        and path.name.casefold() == target.name.casefold()
                        and identity(existing) == identity(src.stat(path.name)), "exists")
            authorize()
            info = src.move(path.name, dest, target.name, params["version"])
            return entry(target, info)

    @staticmethod
    def _read(action, path, params):
        expected = params.get("version")
        require(path.name, "denied")
        with directory(path.parent) as folder:
            regular(verify(folder.stat(path.name), expected))
            with folder.file(path.name) as fd:
                info = verify(snapshot(fd), expected)
                if action == "read":
                    offset = number(params.get("offset"), 0, info.st_size)
                    amount = min(number(params.get("limit"), 1, CHUNK), info.st_size - offset)
                    os.lseek(fd, offset, os.SEEK_SET)
                    data = os.read(fd, amount)
                    require(len(data) == amount, "changed")
                    value = {"offset": offset, "eof": offset + len(data) == info.st_size}
                else:
                    value, data = {"sha256": digest(fd)}, b""
                verify(snapshot(fd), expected)
                verify(folder.stat(path.name), expected)
                folder.check()
                authorize()
                return value, data
