"""One explicit phone operation against a pinned computer or a verified chat result."""

from contextlib import suppress
import hashlib
import json
from pathlib import PurePosixPath, PureWindowsPath
import re
import secrets

from .media import MAX_MEDIA, require, safe_name, size
from ...resources import protocol
from ...resources.protocol import ResourceError
from ..projects import workspace
from ..tasks import _delivery_files as files, deliveries


_ROLES = {"w": "windows", "windows": "windows", "m": "mac", "mac": "mac",
          "s": "server", "server": "server", "服务器": "server"}
_SHORTCUTS = {"": "downloads", "下载": "downloads", "桌面": "desktop",
              "downloads": "downloads", "desktop": "desktop"}
_CHUNK = 1 << 20
MAX_DOWNLOAD = 128 << 20
INSTALLER = "安装包需在桌面端核对来源后下载，无法通过手机交付。"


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
        unconfirmed = False
        while True:
            try:
                self.live()
                with protocol.pinned({self.role: self.binding}), protocol.guarded(self.live):
                    return self.api.call(self.role, "files." + action, params, raw)
            except ResourceError as exc:
                # Only a matching receipt can resolve a lost commit reply.
                # A later disconnect, re-pair or missing transfer cannot.
                if action == "commit" and exc.code == "uncertain":
                    unconfirmed = True
                if not replayable or not self.retries or exc.code not in ("offline", "uncertain"):
                    if unconfirmed:
                        raise ResourceError("uncertain") from None
                    raise
                self.retries -= 1

    def describe(self, limit=MAX_MEDIA):
        path = _path(self.role, self.path)
        info, _ = self.call("stat", path=path)
        require(info["kind"] == "file" and info["path"] == path, "denied")
        name, length = safe_name(info["name"]), info["size"]
        require(type(length) is int and length >= 0, "invalid")
        require(length <= MAX_DOWNLOAD, "download_size")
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
            try:
                done, _ = self.call("commit", transfer=transfer, sha256=state["sha256"])
            except (OSError, KeyError, TypeError, ValueError):
                raise ResourceError("uncertain") from None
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


def _receipts(session, peer):
    """The successful turn owns the list. Never infer a file from its prose."""
    store = session.store
    with store.lock:
        current = session.output(peer)
        require(current, "no_result")
        cid, tid, cwd, _ = current
        require(store._head_id(cid) == tid, "changed")
        row = store.db.execute(deliveries._SELECT + " AND id=?", (cid, tid)).fetchone()
        items = deliveries._items(row)
        require(items and len({it["path"] for it in items}) == len(items), "unverified_result")
        # Bind the order as well as every private file identity and digest.
        # The private queue only needs the fingerprint and one opaque ID.
        scope = (session._channel, peer, session.handoff.generation, session.handoff.route(peer),
                 cid, tid, store._chat(cid)["project"], cwd, store.resources.binding("server"),
                 store.resources.epoch, items)
        fingerprint = hashlib.sha256(json.dumps(scope, sort_keys=True, separators=(",", ":")).encode())
        return (cid, tid), fingerprint.hexdigest(), cwd, items


def plan_delivery(session, peer, selected, offered):
    """Resolve the owner's selector at receipt, before a queued file operation."""
    turn, manifest, cwd, items = _receipts(session, peer)
    # Even a list must not let an older server reparse the original answer.
    path = "receipt:list"
    if selected:
        if selected.startswith("#"):
            require(offered == manifest, "select_result")
            require(re.fullmatch(r"#[1-9][0-9]?", selected), "no_result")
            index = int(selected[1:]) - 1
            require(index < len(items), "no_result")
            item = items[index]
        else:
            requested = _relative(cwd, selected)
            item = next((it for it in items if it["path"] == requested), None)
            require(item, "unverified_result")
        require(item.get("kind") != "installer", "installer")
        # An older server cannot interpret this as a relative file path if
        # the installation is downgraded with a delivery still pending.
        path = "receipt:" + item["id"]
    return dict(turn=turn, manifest=manifest, path=path)


def selection(session, peer, task):
    # A pre-upgrade queue has only a mutable path or index. The user must
    # select again even if the same names happen to exist today.
    require(task.get("manifest"), "select_result")
    turn, manifest, cwd, items = _receipts(session, peer)
    require(tuple(task["turn"]) == turn and task["manifest"] == manifest, "changed")
    if task["path"] == "receipt:list":
        lines = [f"#{i} {it['path']}" for i, it in enumerate(items, 1) if it.get("kind") != "installer"]
        if not lines:
            return INSTALLER
        if len(lines) < len(items):
            lines.append(INSTALLER)
        return "请核对后发送 /交付 #编号\n" + "\n".join(lines)
    item = next((it for it in items if "receipt:" + it["id"] == task["path"]), None)
    require(item, "select_result")
    require(item.get("kind") != "installer", "installer")
    return cwd, item


def deliver(session, peer, task):
    selected = selection(session, peer, task)
    if isinstance(selected, str):
        return selected
    cwd, item = selected
    require(item["size"] <= MAX_DOWNLOAD, "download_size")
    size(item["size"])
    try:
        _, data = files.read(cwd, item["path"], expected=item, budget=MAX_MEDIA)
    except ValueError:
        raise ResourceError("artifact") from None
    return safe_name(item["path"].rsplit("/", 1)[-1]), data
