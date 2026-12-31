"""One explicit phone operation against a pinned computer or a verified chat result."""

from contextlib import suppress
import hashlib
from pathlib import PurePosixPath, PureWindowsPath
import re
import secrets
from urllib.parse import unquote

from .media import MAX_MEDIA, require, safe_name, size
from ...resources import protocol
from ...resources.files_paths import version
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
    return dict(role=role, binding=binding, origin=api.binding("server"),
                epoch=api.epoch, path=parts[1] if len(parts) > 1 else "")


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
        self.epoch, self.origin = task["epoch"], task.get("origin")
        self.path, self.check = task["path"], check
        self.retries = 2  # Shared by the whole transfer, including a final digest.

    def _registered(self):
        require(self.store.resources is self.api, "denied")
        require(self.api.binding(self.role) == self.binding, "changed")
        if self.origin is not None:
            require(self.api.binding("server") == self.origin, "changed")
        require(self.api.epoch == self.epoch, "denied")
        if not self.api.available(self.role):
            raise ResourceError(self.api.status(self.role))

    def live(self):
        require(self.check(), "cancelled")
        self._registered()
        return True

    def call(self, action, raw=b"", **params):
        # Reads are version-pinned. Staging RPCs are idempotent only with
        # the exact same transfer, byte offset, payload and commit digest.
        replayable = action in ("roots", "stat", "read", "digest") or (
            action in ("begin", "write", "commit") and "transfer" in params)
        while True:
            self.live()
            try:
                with protocol.pinned({self.role: self.binding}), protocol.guarded(self.live):
                    return self.api.call(self.role, "files." + action, params, raw)
            except ResourceError as exc:
                if not replayable or not self.retries or exc.code not in ("offline", "uncertain"):
                    raise
                self.retries -= 1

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
            require(type(meta.get("offset")) is int and meta["offset"] == offset
                    and isinstance(chunk, bytes) and len(chunk) == limit
                    and meta["eof"] is (offset + limit == length), "changed")
            actual.update(chunk)
            yield chunk
        digest, _ = self.call("digest", **args)
        require(actual.hexdigest() == digest["sha256"], "checksum")
        self.live()

    def read(self):
        info = self.describe()
        return info[0], b"".join(self.blocks(info))

    def _destination(self):
        path = self.path
        if path.casefold() in _SHORTCUTS:
            roots, _ = self.call("roots")
            path = roots[_SHORTCUTS[path.casefold()]]
            require(path, "folder")
        parent = _path(self.role, path)
        info, _ = self.call("stat", path=parent)
        require(info["kind"] == "dir" and info["path"] == parent, "folder")
        require(isinstance(info.get("identity"), str) and 0 < len(info["identity"]) <= 128, "folder")
        return parent, info["identity"]

    def save(self, name, data, *, can_abort=None, checkpoint=None, resume=None, recover=None):
        """Persist an immutable target before begin, and intent before commit.

        Only the private file endpoint has replayable receipts. No provider
        send, URL or attachment bytes are included in either checkpoint.
        """
        name = safe_name(name)
        parent, directory = self._destination()
        if resume is None:
            state = dict(transfer=secrets.token_hex(16), parent=parent, parentIdentity=directory,
                         name=name, size=size(len(data)), sha256=hashlib.sha256(data).hexdigest(), ready=False)
            if checkpoint:
                checkpoint(state)
        else:
            state = resume
            require(protocol.valid_binding(self.origin) and state.get("parent") == parent
                    and state.get("parentIdentity") == directory and state.get("name") == name, "changed")
            require(isinstance(state.get("transfer"), str) and re.fullmatch("[0-9a-f]{32}", state["transfer"])
                    and isinstance(state.get("sha256"), str) and re.fullmatch("[0-9a-f]{64}", state["sha256"])
                    and type(state.get("ready")) is bool and type(state.get("size")) is int, "uncertain")
        transfer, length = state["transfer"], size(state["size"])
        expected = str((PureWindowsPath if self.role == "windows" else PurePosixPath)(parent) / name)
        try:
            if not state["ready"]:
                stage, _ = self.call("begin", parent=parent, name=name, size=length, transfer=transfer,
                                     replace="", parentIdentity=directory)
                start = stage.get("offset")
                require(type(start) is int and 0 <= start <= length and (resume is not None or start == 0), "changed")
                if resume is not None and start < length:
                    # A crash can land between the final write and checkpoint.
                    # Ask for the original attachment only if bytes are missing.
                    if recover:
                        data = recover()
                    require(data is not None and len(data) == length
                            and hashlib.sha256(data).hexdigest() == state["sha256"], "changed")
                for offset in range(start, length, _CHUNK):
                    block = data[offset:offset + _CHUNK]
                    ack, _ = self.call("write", block, transfer=transfer, offset=offset)
                    require(type(ack.get("offset")) is int and ack["offset"] == offset + len(block), "changed")
                if checkpoint:
                    checkpoint(dict(state, ready=True))
            done, _ = self.call("commit", transfer=transfer, sha256=state["sha256"])
            require(isinstance(done, dict) and done.get("name") == name and done.get("path") == expected
                    and done.get("kind") == "file" and type(done.get("size")) is int
                    and done["size"] == length, "uncertain")
        except Exception:
            # Expiry and /stop must prevent publication, but shouldn't strand
            # private bytes on disk. Only abort this transfer under the same
            # owner and device registration. Installed files are never removed.
            def cleanup_allowed():
                if can_abort is None:
                    require(self.check(), "cancelled")
                else:
                    require(can_abort(), "denied")
                self._registered()
                return True

            with suppress(OSError, ResourceError, KeyError), protocol.pinned({self.role: self.binding}), \
                    protocol.guarded(cleanup_allowed):
                cleanup_allowed()
                self.api.call(self.role, "files.abort", {"transfer": transfer}, b"")
            raise
        return expected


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
        require(version(workspace.visible_artifact(cwd, path)[1]) == version(file[1]), "changed")
        require(not workspace._KEY.search(data), "denied")
    except (ValueError, OSError, workspace._Unavailable):
        raise ResourceError("artifact") from None
    size(len(data))
    return safe_name(path.split("/")[-1]), data
