"""Bind workflow artifacts to a successful step, its executor and the current device grant."""
from __future__ import annotations

from base64 import b64decode, b64encode
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
from threading import Event
import time

from ...resources import _recipe_artifacts as wire
from ...resources.files_paths import absolute, is_private_name
from ..office._delivery_data import CHUNK as WRITE_SIZE, destination
from ..office._delivery_download import Transfer
from ..resources.preview import _save_name
from ._editor_rules import supports_fetch
from ._flow_model import github_revision


_PLATFORM = {"windows": "windows", "mac": "macos", "server": "linux"}
_HEX = re.compile("[0-9a-f]{64}")
_ARCH = re.compile("[a-z0-9_]{1,32}")
_LIBRARY = re.compile(r"\.so(?:\.[0-9]+)+$", re.I)
KINDS = {
    "executable": "可执行文件", "static_library": "静态库", "shared_library": "动态库",
    "module_library": "模块库", "object_library": "对象库", "report": "验证报告",
}
ERRORS = {
    "unsupported": "执行设备不支持交付构建产物，请更新该设备上的 Jarvis。",
    "not_found": "未找到保留的产物。请检查执行设备上的构建授权和保留设置。",
    "expired": "产物已过期，无法下载。",
    "offline": "执行设备已离线，请在设备上线后刷新。",
    "busy": "执行设备正忙，请稍后刷新。",
    "limit": "产物超过保留上限（32 个文件或 128 MiB）。",
    "denied": "无权读取这些产物，请检查设备和构建授权。",
    "changed": "产物或授权已变化，请刷新后重新核对。",
    "io": "执行设备未能读取产物，请稍后刷新。",
    "invalid": "无法核对产物清单，请刷新后重试。",
    "checksum": "下载内容与清单不一致，未保存文件。",
    "connection": "无法读取产物，请检查连接后刷新。",
    "extension": "请保留原文件的扩展名",
    "exists": "同名文件已存在，请选择其他名称或位置。",
    "uncertain": "未能确认保存结果。请先检查目标位置并核对 SHA-256。",
    "save": "无法保存，请选择其他位置",
}


def grant(session):
    """A rotating token or capability change invalidates any pending download."""
    token = session.api.token
    if (all(type(session.data.get(k)) is int and session.data[k] == 1
            for k in ("workflows", "workflowArtifacts"))
            and isinstance(token, str) and token and getattr(session, "_binding", None)
            and callable(getattr(session, "_identity", None)) and session._binding == session._identity(session.data)):
        return sha256(token.encode()).digest()


@dataclass(frozen=True)
class Build:
    workflow: str
    run: str
    version: str
    step: str
    name: str
    role: str
    recipe: str
    checks: int
    commit: str
    github: bool

    @property
    def link(self):
        return f"artifacts/{self.run}/{self.version}/{self.step}"

    def request(self, action="artifacts", **params):
        return dict(action=action, run=self.run, step=self.step, **params)


def builds(run, snapshot):
    """Use the definition frozen into this run, never the current workflow plan."""
    outcomes = {r["id"]: r for r in run["steps"]}
    result = []
    for step in run["definition"]["steps"]:
        row = outcomes[step["id"]]
        count = row.get("report", {}).get("checks")
        if (step["action"] not in ("build", "test") or row["status"] != "completed"
                or row["reason"] != "recipe_ok" or type(count) is not int or not 0 < count <= 1000000
                or row["role"] not in _PLATFORM or not row.get("ended")):
            continue
        commit = ""
        if step["params"].get("fetch") == "github":
            commit = github_revision(run)
            if not commit or not supports_fetch(snapshot):
                continue
        result.append(Build(run["workflow"], run["id"], run["version"], step["id"], step["name"],
                            row["role"], step["params"]["recipe"], count, commit, run["trigger"] == "github"))
    return tuple(result)


def _suffix(name):
    library = _LIBRARY.search(name)
    return (library.group() if library else Path(name).suffix).lower()


def _matches(pattern, value):
    return isinstance(value, str) and bool(pattern.fullmatch(value))


@dataclass(frozen=True)
class Artifact:
    id: str
    name: str
    kind: str
    size: int
    sha256: str
    # The common download-only writer calls the producing operation a turn.
    turn: str
    downloadOnly = True

    def valid(self, run):
        return (self.turn == run and _matches(_HEX, self.id) and _matches(_HEX, self.sha256)
                and wire.valid_name(self.name) and _save_name(self.name) == self.name
                and type(self.size) is int and 0 < self.size <= wire.MAX_BYTES
                and isinstance(self.kind, str) and self.kind in KINDS)


@dataclass(frozen=True)
class Manifest:
    platform: str
    arch: str
    source: str
    tools: str
    created: int
    expires: int
    items: tuple[Artifact, ...]


def failure(reply):
    if isinstance(reply, dict) and "unavailable" in reply:
        code = reply["unavailable"]
        known = ("unsupported", "not_found", "expired", "offline", "busy", "limit", "denied", "changed", "io")
        return code if code in known else "invalid"


def manifest(build, reply):
    keys = {"version", "context", "recipe", "checks", "source", "tools", "platform", "arch",
            "created", "expires", "items"}
    if (not isinstance(reply, dict) or reply.keys() != keys
            or type(reply["version"]) is not int or reply["version"] != wire.VERSION
            or reply["context"] != dict(workflow=build.workflow, run=build.run, step=build.step)
            or reply["recipe"] != build.recipe or reply["platform"] != _PLATFORM[build.role]
            or type(reply["checks"]) is not int or reply["checks"] != build.checks
            or not _matches(_ARCH, reply["arch"]) or not _matches(_HEX, reply["source"])
            or not _matches(_HEX, reply["tools"]) or type(reply["created"]) is not int
            or type(reply["expires"]) is not int or not 0 < reply["created"] <= time.time() + 300
            or reply["expires"] - reply["created"] != wire.LIFETIME
            or not isinstance(reply["items"], list) or not 1 <= len(reply["items"]) <= wire.MAX_ITEMS):
        raise ValueError
    items = []
    reports = build.recipe != "cmake-build"
    for raw in reply["items"]:
        if not isinstance(raw, dict) or raw.keys() != {"id", "name", "kind", "size", "sha256"}:
            raise ValueError
        item = Artifact(**raw, turn=build.run)
        if (not item.valid(build.run) or (item.kind == "report") != reports
                or reports and (items or item.name != build.recipe + "-report.json")
                or not reports and not wire.binary_name(item.name)):
            raise ValueError
        items.append(item)
    if (len({a.id for a in items}) != len(items) or len({a.name.casefold() for a in items}) != len(items)
            or not reports and len(items) < build.checks or sum(a.size for a in items) > wire.MAX_BYTES):
        raise ValueError
    return Manifest(reply["platform"], reply["arch"], reply["source"], reply["tools"],
                    reply["created"], reply["expires"], tuple(items))


def _decode(reply, item, offset):
    length = min(wire.CHUNK, item.size - offset)
    if (not isinstance(reply, dict) or reply.keys() != {"version", "id", "offset", "size", "sha256", "data"}
            or type(reply["version"]) is not int or reply["version"] != wire.VERSION or reply["id"] != item.id
            or type(reply["offset"]) is not int or reply["offset"] != offset
            or type(reply["size"]) is not int or reply["size"] != item.size or reply["sha256"] != item.sha256
            or not isinstance(reply["data"], str) or length <= 0 or len(reply["data"]) != 4 * ((length + 2) // 3)):
        raise ValueError
    data = b64decode(reply["data"], validate=True)
    if len(data) != length or b64encode(data).decode("ascii") != reply["data"]:
        raise ValueError
    return data


class Download:
    """One wire chunk in flight. Only the GUI publishes after rechecking the manifest."""

    def __init__(self, item, path, expires):
        target = absolute(path)
        if (not target.name.isprintable() or any(is_private_name(p) for p in target.parts[1:])
                or target.name.startswith((".", "$", "~"))):
            raise ValueError("save")
        if _suffix(target.name) != _suffix(item.name):
            raise ValueError("extension")
        expected = destination(path)
        if expected[1] is not None:
            raise FileExistsError
        self.item, self.expires = item, expires
        self.offset, self.buffer = 0, bytearray()
        self.path, self.stop = target, Event()
        self._writer = Transfer(item, path, expected, self.stop)

    def cancel(self):
        self._writer.cancel()

    def append(self, offset, reply):
        """Coalesce the 1 MiB protocol blocks into the pinned writer's 4 MiB writes."""
        if self.stop.is_set() or offset != self.offset:
            return "changed"
        try:
            block = _decode(reply, self.item, offset)
        except ValueError:
            return "checksum"
        self.buffer.extend(block)
        if len(self.buffer) >= WRITE_SIZE or self.offset + len(block) == self.item.size:
            if not self._writer.append(self._writer.offset, bytes(self.buffer)):
                return "checksum"
            self.buffer.clear()
        self.offset += len(block)
        return ""

    def commit(self):
        if self.buffer or self.offset != self.item.size or self.expires <= time.time():
            raise ValueError
        # Report a late collision distinctly. The writer also rechecks the
        # pinned directory and uses an exclusive rename even after this check.
        if destination(str(self.path))[1] is not None:
            raise FileExistsError
        self._writer.commit()
