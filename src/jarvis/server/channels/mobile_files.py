"""One explicit phone operation against a pinned computer or a verified chat result."""

from contextlib import suppress
import hashlib
from pathlib import PurePosixPath, PureWindowsPath
import re
import secrets
from urllib.parse import unquote

from .media import MAX_MEDIA, require, safe_name, size
from ...resources import protocol
from ...resources.protocol import ResourceError
from ..projects import workspace


_ROLES = {"w": "windows", "windows": "windows", "m": "mac", "mac": "mac",
          "s": "server", "server": "server", "服务器": "server"}
_SHORTCUTS = {"": "downloads", "下载": "downloads", "桌面": "desktop",
              "downloads": "downloads", "desktop": "desktop"}
_CHUNK = 1 << 20


def device(store, args):
    parts = args.split(None, 1)
    role = _ROLES.get(parts[0].casefold()) if parts else None
    require(role, "usage")
    api = store.resources
    binding = api.binding(role)
    require(protocol.valid_binding(binding), "offline")
    if not api.available(role):
        raise ResourceError(api.status(role))
    return dict(role=role, binding=binding, epoch=api.epoch, path=parts[1] if len(parts) > 1 else "")


def _path(role, value):
    require(isinstance(value, str) and 0 < len(value) <= 2048 and value.isprintable(), "usage")
    if role == "windows":
        require(re.match(r"^[A-Za-z]:[\\/]", value), "usage")
        path = PureWindowsPath(value)
    else:
        require(value.startswith("/") and not value.startswith("//"), "usage")
        path = PurePosixPath(value)
    require(path.is_absolute() and path.name and workspace._allowed("/".join(path.parts[1:]), mention=True),
            "denied")
    return str(path)


class Device:
    def __init__(self, store, task, check):
        self.store, self.api = store, store.resources
        self.role, self.binding = task["role"], task["binding"]
        self.epoch = task["epoch"]
        self.path, self.check = task["path"], check

    def _registered(self):
        require(self.store.resources is self.api, "denied")
        require(self.api.binding(self.role) == self.binding, "changed")
        require(self.api.epoch == self.epoch and self.api.available(self.role), "denied")

    def live(self):
        self.check()
        self._registered()
        return True

    def call(self, action, raw=b"", **params):
        self.live()
        # Recheck a cancelled/expired phone request during long RPCs and
        # before an in-process file endpoint publishes its staged file.
        with protocol.pinned({self.role: self.binding}), protocol.guarded(self.live):
            return self.api.call(self.role, "files." + action, params, raw)

    def describe(self, limit=MAX_MEDIA):
        path = _path(self.role, self.path)
        info, _ = self.call("stat", path=path)
        require(info["kind"] == "file" and info["path"] == path, "denied")
        name, length = safe_name(info["name"]), info["size"]
        require(type(length) is int and length >= 0, "invalid")
        require(length <= limit, "too_large" if limit == MAX_MEDIA else "download_size")
        require(name == path.replace("\\", "/").split("/")[-1], "changed")
        return name, length, path, info["version"]

    def blocks(self, description):
        _, length, path, version = description
        args = dict(path=path, version=version)
        actual = hashlib.sha256()
        for offset in range(0, length, _CHUNK):
            limit = min(_CHUNK, length - offset)
            meta, chunk = self.call("read", **args, offset=offset, limit=limit)
            require(meta["offset"] == offset and len(chunk) == limit
                    and meta["eof"] is (offset + limit == length), "changed")
            actual.update(chunk)
            yield chunk
        digest, _ = self.call("digest", **args)
        require(actual.hexdigest() == digest["sha256"], "checksum")
        self.live()

    def read(self):
        info = self.describe()
        return info[0], b"".join(self.blocks(info))

    def save(self, name, data, *, can_abort=None):
        path = self.path
        if path.casefold() in _SHORTCUTS:
            roots, _ = self.call("roots")
            path = roots[_SHORTCUTS[path.casefold()]]
            require(path, "folder")
        parent = _path(self.role, path)
        info, _ = self.call("stat", path=parent)
        require(info["kind"] == "dir" and info["path"] == parent, "folder")
        transfer = secrets.token_hex(16)
        stage, _ = self.call("begin", parent=parent, name=safe_name(name), size=size(len(data)),
                             transfer=transfer, replace="", parentIdentity=info["identity"])
        try:
            require(stage["offset"] == 0, "changed")
            for offset in range(0, len(data), _CHUNK):
                block = data[offset:offset + _CHUNK]
                ack, _ = self.call("write", block, transfer=transfer, offset=offset)
                require(ack["offset"] == offset + len(block), "changed")
            done, _ = self.call("commit", transfer=transfer, sha256=hashlib.sha256(data).hexdigest())
        except Exception:
            # Expiry and /stop must prevent publication, but shouldn't strand
            # private bytes on disk. Only abort this transfer under the same
            # owner and device registration. Installed files are never removed.
            def cleanup_allowed():
                if can_abort is None:
                    self.check()
                else:
                    require(can_abort(), "denied")
                self._registered()
                return True

            with suppress(OSError, ResourceError), protocol.pinned({self.role: self.binding}), \
                    protocol.guarded(cleanup_allowed):
                cleanup_allowed()
                self.api.call(self.role, "files.abort", {"transfer": transfer}, b"")
            raise
        require(done["name"] == name and done["size"] == len(data) and done["kind"] == "file", "uncertain")
        return done["path"]


def _relative(cwd, target):
    path = target.removeprefix("sandbox:")
    if path.startswith(cwd.rstrip("/") + "/"):
        path = path[len(cwd.rstrip("/")) + 1:]
    return path.removeprefix("./")


def _artifacts(cwd, answer):
    # A model-provided link only nominates an item. No network access, file
    # reads or sends take place until the owner explicitly selects one.
    items = []
    for match in re.finditer(r"\]\(([^)\r\n]{1,2048})\)", answer[:200000]):
        path = _relative(cwd, unquote(match[1].strip("<>")))
        if len(path) <= 256 and workspace._allowed(path, mention=True) and path not in items:
            items.append(path)
            if len(items) >= 8:
                break
    return items


def selection(session, peer, task):
    current = session.output(peer)
    require(current and current[:2] == tuple(task["turn"]), "no_result")
    _, _, cwd, answer = current
    candidates = _artifacts(cwd, answer)
    selected = task["path"]
    if not selected:
        if not candidates:
            return "最近的手机任务没有可列出的文件链接。可发送 /交付 文件相对路径，取回回复中提到的文件。"
        return "请核对后发送 /交付 #编号\n" + "\n".join(f"#{i} {path}" for i, path in enumerate(candidates, 1))
    if re.fullmatch(r"#[1-8]", selected):
        index = int(selected[1:]) - 1
        require(index < len(candidates), "no_result")
        path = candidates[index]
    else:
        path = _relative(cwd, selected)
        require(path and workspace._allowed(path, mention=True)
                and (path in candidates or re.search(r"(?<![\w./-])" + re.escape(path) + r"(?![\w./-])", answer)),
                "no_result")
    return cwd, path


def deliver(session, peer, task):
    selected = selection(session, peer, task)
    if isinstance(selected, str):
        return selected
    cwd, path = selected
    try:
        file = workspace.visible_artifact(cwd, path)
        size(file[1].st_size)
        data = workspace._read(file, MAX_MEDIA)
        require(not workspace._KEY.search(data), "denied")
    except (ValueError, OSError, workspace._Unavailable):
        raise ResourceError("artifact") from None
    size(len(data))
    return safe_name(path.split("/")[-1]), data
