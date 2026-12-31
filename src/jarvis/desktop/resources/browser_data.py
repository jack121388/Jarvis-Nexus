"""Device paths, directory snapshots and version-checked browser operations."""
from __future__ import annotations

import hashlib
import json
import math
import ntpath
import os
import posixpath
import re
import secrets
import tempfile

from ...resources.protocol import MAX_JSON, ROLES, ResourceError, valid_binding


PAGE_SIZE = 512
MIME = "application/x-jarvis-paths+json"
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]")
_WINDOWS = re.compile(r"^[a-zA-Z]:[\\/]")
_SURROGATE = re.compile(r"[\ud800-\udfff]")


def display(text):
    """Keep untrusted names on one line and expose invisible direction overrides."""
    return _CONTROL.sub(lambda m: "\\u%04x" % ord(m.group()), text)


def path_module(path):
    # A server's OS need not be the same as the desktop running this view.
    return ntpath if _WINDOWS.match(path) else posixpath


def absolute(path):
    return (isinstance(path, str) and len(path) <= 32767 and "\0" not in path
            and not _SURROGATE.search(path)
            and (bool(_WINDOWS.match(path)) or (path.startswith("/") and not path.startswith("//"))))


def same_path(a, b):
    module = path_module(a)
    return module.normcase(module.normpath(a)) == module.normcase(module.normpath(b))


def parse_drop(mime, local_role):
    """Decode only absolute paths. Never accept a clipboard cut/move flag in a drag."""
    if mime.hasFormat(MIME):
        data = mime.data(MIME)
        if data.size() > MAX_JSON:
            return None
        try:
            payload = json.loads(bytes(data).decode("utf-8"))
        except (ValueError, RecursionError):
            return None
        if not isinstance(payload, dict):
            return None
        role, paths = payload.get("role"), payload.get("paths")
    elif mime.hasUrls():
        urls = mime.urls()
        if not all(url.isLocalFile() and not url.host() for url in urls):
            return None
        role, paths = local_role, [url.toLocalFile() for url in urls]
    else:
        return None
    if (role not in ROLES or not isinstance(paths, list) or not 1 <= len(paths) <= 4096
            or not all(absolute(path) for path in paths)
            or sum(len(path.encode("utf-8")) for path in paths) > MAX_JSON):
        return None
    return role, list(dict.fromkeys(paths))


def validate_entry(item):
    if (not isinstance(item, dict) or not absolute(item.get("path"))
            or not isinstance(item.get("name"), str) or "\0" in item["name"] or _SURROGATE.search(item["name"])
            or item.get("kind") not in ("dir", "file", "link", "other")
            or not isinstance(item.get("version"), str) or not 1 <= len(item["version"]) <= 1024
            or type(item.get("size")) is not int or not 0 <= item["size"] < 2**63):
        raise ResourceError("invalid")
    for key in ("mtime", "created"):
        value = item.get(key)
        if key == "created" and value is None:
            continue
        if not isinstance(value, (int, float)) or abs(value) >= 1e13 or not math.isfinite(value):
            raise ResourceError("invalid")
    return item


def read_page(call, role, path, cursor=""):
    params = {"path": path, "limit": PAGE_SIZE}
    if cursor:
        params["cursor"] = cursor
    result, _ = call(role, "files.list", params)
    if not isinstance(result, dict):
        raise ResourceError("invalid")
    parent, path, items = result.get("parent"), result.get("path"), result.get("items")
    token = result.get("next", "")
    if (not absolute(path) or not same_path(params["path"], path)
            or (parent != "" and not absolute(parent))
            or not isinstance(items, list) or len(items) > PAGE_SIZE or not isinstance(token, str)
            or (token and (token == cursor or not items))):
        raise ResourceError("invalid")
    module = path_module(path)
    seen = set()
    for item in items:
        validate_entry(item)
        child = item["path"]
        if (not item["name"] or item["name"] in (".", "..") or module.basename(child) != item["name"]
                or not same_path(module.dirname(child), path) or child in seen):
            raise ResourceError("invalid")
        seen.add(child)
    return result


def load(call, role, roots, target, locate):
    """None selects Home. An empty path selects the read-only list of volumes."""
    if not roots:
        roots, _ = call(role, "files.roots", {})
        if not isinstance(roots.get("items"), list):
            raise ResourceError("invalid")
        for item in roots["items"]:
            validate_entry(item)
        for key in ("home", "desktop", "downloads"):
            if roots.get(key) and not absolute(roots[key]):
                raise ResourceError("invalid")
    if target is None:
        target = roots.get("home") or ""
    focus = ""
    if not target:
        result = dict(path="", parent="", items=roots["items"], next="")
    else:
        if not absolute(target):
            raise ResourceError("invalid")
        if locate:
            item = validate_entry(call(role, "files.stat", {"path": target})[0])
            if not same_path(item["path"], target):
                raise ResourceError("invalid")
            target = item["path"]
            if item["kind"] != "dir":
                focus, target = target, path_module(target).dirname(target)
        result = read_page(call, role, target)
    return roots, result, focus


def create_empty(call, role, parent, name, identity=""):
    """Use the same exclusive commit as uploads, including on a remote disk."""
    transfer = secrets.token_hex(16)
    params = dict(parent=parent, name=name, size=0, transfer=transfer, replace="")
    if identity:
        params["parentIdentity"] = identity
    try:
        call(role, "files.begin", params)
        commit = dict(transfer=transfer, sha256=hashlib.sha256(b"").hexdigest())
        return call(role, "files.commit", commit)[0]
    except (ResourceError, OSError):
        try:
            call(role, "files.abort", {"transfer": transfer})
        except (ResourceError, OSError):
            pass
        raise


def remove_many(call, role, entries):
    # Stop at the first failure. A timed-out request may have succeeded.
    for index, item in enumerate(entries):
        params = dict(path=item["path"], version=item["version"], recursive=item["kind"] == "dir")
        if item.get("deleteIntent") is True:
            params["intent"] = "delete"
        try:
            response, _ = call(role, "files.remove", params)
            if response.get("ok") is not True:
                return index, "io"
        except (ResourceError, OSError) as exc:
            return index, getattr(exc, "code", "io")
    return len(entries), ""


def read_places(path):
    try:
        with path.open("rb") as stream:
            data = json.loads(stream.read(4 * MAX_JSON).decode("utf-8"))
        if isinstance(data, dict):
            places = {}
            for key, limit in (("favorites", 32), ("recent", 12)):
                values = data.get(key)
                if isinstance(values, dict):
                    places[key] = {
                        key_id: [item for item in paths[:limit] if absolute(item)]
                        for key_id, paths in values.items()
                        if valid_binding(key_id) and isinstance(paths, list)
                    }
            return places
    except (FileNotFoundError, ValueError, RecursionError):
        pass
    return {}


def save_places(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".browser-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
