"""Owner-only workflow sharing. Import grants only the normal disabled save."""
import hashlib
import json
import sqlite3
import time
from typing import NamedTuple

from ...resources import protocol
from ...resources.exchange_format import loads_package, safe_name
from ..values import require, uid
from .exchange_templates import bind, portable, template, templates
from .store import INVALID, MISSING, STALE
from .validation import document, identifier, roles


_DENIED = "设备授权已失效"
_MAX_REQUEST = 81920
_REVIEW_SECONDS = 600
_MAX_REVIEWS = 128
_REVIEW = "预览已过期或内容已变化，请重新检查"
_RULES = {
    "list": (), "template": ("id",), "history": ("id",), "export": ("id", "version"),
    "preview": ("package", "bindings"),
    "import": ("package", "bindings", "confirm", "token", "requestId"),
}
_SCHEMA = """
    CREATE TABLE IF NOT EXISTS workflow_exchange_history(
        workflow TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
        version TEXT NOT NULL, updated REAL NOT NULL, trigger TEXT NOT NULL,
        count INTEGER NOT NULL, package TEXT NOT NULL, PRIMARY KEY(workflow,version))
"""


class _Review(NamedTuple):
    expires: float
    digest: bytes
    request: str = ""


def _owned(row, viewer):
    device, current = viewer
    return row["owner"] == device and json.loads(row["pins"]).get(device) == current[device]


def _current(row):
    # Run controls change the engine's optimistic lock. Only definition edits
    # change the generation, which makes it a stable revision for sharing.
    return dict(version=row["generation"], updated=row["updated"], count=row["count"],
                trigger=row["trigger"], current=True)


def _dependencies(store, viewer, definition, issues):
    device, pins = viewer
    required = roles(definition) | {device}
    if any(s["role"] == "auto" for s in definition["steps"]):
        required |= {r for r in pins if protocol.valid_binding(pins[r])}
    result = []
    for role in sorted(required):
        registered = protocol.valid_binding(pins[role])
        available = registered and store.resources.available(role)
        result.append(dict(role=role, registered=registered, available=available))
        if not registered:
            issues.append("请先登记工作流涉及的所有设备")
        elif role == device and not available:
            issues.append("请等待设备连接并授权")
    trigger = definition["trigger"]
    if not issues and trigger["kind"] == "task" and trigger["task"]:
        active = store.db.execute("""
            SELECT 1 FROM task_center WHERE id=? AND kind='turn' AND id=turn AND agent=''
                AND status IN ('queued','running','waiting_device','paused','waiting_user')
        """, (trigger["task"],)).fetchone()
        if not active:
            issues.append("请选择尚未结束的主任务")
    if not issues and trigger["kind"] == "once" and trigger["at"] <= time.time():
        issues.append("请设置未来的运行时间")
    return result


def _digest(req, viewer):
    reviewed = dict(package=req["package"], bindings=req["bindings"],
                    device=viewer[0], pins=viewer[1])
    return hashlib.sha256(document(reviewed, _MAX_REQUEST + 1024).encode()).digest()


class Exchange:
    def __init__(self, engine):
        self.engine, self.db = engine, engine.db
        # Only expiring digests are held between preview and approval.
        self.pending = {}
        with engine.store.lock:
            self.db.execute(_SCHEMA)

    def archive(self, flow):
        """Called inside the edit transaction, before replacing a definition."""
        package = portable(json.loads(flow["definition"]))
        self.db.execute("""
            INSERT INTO workflow_exchange_history(workflow,version,updated,trigger,count,package)
            VALUES(?,?,?,?,?,?)
        """, (flow["id"], flow["generation"], flow["updated"], package["trigger"]["kind"],
              len(package["steps"]), document(package)))
        self.db.execute("""
            DELETE FROM workflow_exchange_history WHERE rowid IN (
                SELECT rowid FROM workflow_exchange_history WHERE workflow=?
                ORDER BY rowid DESC LIMIT -1 OFFSET 31)
        """, (flow["id"],))

    def read(self, action, req, viewer):
        if action == "list":
            rows = self.db.execute("""
                SELECT id,owner,pins,name,generation,updated,trigger,count FROM workflows
                WHERE owner=? ORDER BY updated DESC,id
            """, (viewer[0],))
            items = []
            for row in rows:
                if _owned(row, viewer):
                    item = _current(row)
                    item.pop("current")
                    name = row["name"] if safe_name(row["name"]) else "•••"
                    items.append(dict(item, id=row["id"], name=name))
            return dict(workflows=items, templates=templates())
        if action == "template":
            return dict(package=template(req["id"]))
        flow = self.engine.repo.flow(req["id"])
        require(_owned(flow, viewer), MISSING)
        if action == "history":
            history = self.db.execute("""
                SELECT version,updated,count,trigger FROM workflow_exchange_history
                WHERE workflow=? ORDER BY rowid DESC LIMIT 31
            """, (flow["id"],))
            return dict(versionGuard=1, versions=[_current(flow), *(dict(row, current=False) for row in history)])
        # An explicit historical version remains exportable. A version selected
        # as current must not silently turn into a historical one mid-request.
        if "current" in req:
            require(identifier(req["current"]) == flow["generation"], STALE)
        version = identifier(req["version"])
        if version == flow["generation"]:
            return dict(package=portable(json.loads(flow["definition"])))
        archived = self.db.execute("""
            SELECT package FROM workflow_exchange_history WHERE workflow=? AND version=?
        """, (flow["id"], version)).fetchone()
        require(archived is not None, STALE)
        return dict(package=loads_package(archived["package"]))

    def review(self, req, viewer, prepared, authorize):
        definition, variables, issues = prepared
        dependencies = _dependencies(self.engine.store, viewer, definition, issues)
        now = time.monotonic()
        self.pending = {k: item for k, item in self.pending.items() if item.expires > now}
        if req["action"] == "preview":
            # Imports run the ordinary create check. A retry of the last
            # successful creation still needs access to its saved receipt.
            if self.db.execute("SELECT count(*) FROM workflows").fetchone()[0] >= 256:
                issues.append("最多保留 256 个工作流")
            elif self.db.execute("SELECT 1 FROM workflow_requests WHERE creation=1 LIMIT 1 OFFSET 65535").fetchone():
                issues.append("工作流创建记录已达上限")
            require(self.engine._viewer(viewer[0], authorize) == viewer, _DENIED)
            token = ""
            if not issues:
                if len(self.pending) >= _MAX_REVIEWS:
                    del self.pending[next(iter(self.pending))]
                token = uid()
                self.pending[token] = _Review(now + _REVIEW_SECONDS, _digest(req, viewer))
            return dict(variables=variables, trigger=definition["trigger"], steps=definition["steps"],
                        dependencies=dependencies, issues=list(dict.fromkeys(issues)),
                        ready=not issues, token=token)
        require(req["confirm"] is True, "请先核对工作流并确认操作")
        token, request = identifier(req["token"]), identifier(req["requestId"])
        grant = self.pending.get(token)
        require(not issues and grant and grant.digest == _digest(req, viewer)
                and grant.request in ("", request), _REVIEW)
        # The normal creation path revalidates the exact definition, pins all
        # devices, checks authorization before commit and deduplicates retries.
        save = dict(action="save", definition=definition, confirm=True, requestId=request)
        saved = self.engine._mutate(viewer[0], "save", save, viewer, authorize)["workflow"]
        self.pending[token] = grant._replace(request=request)
        require(saved["definition"] == definition and not saved["enabled"], STALE)
        return dict(id=saved["id"], name=saved["name"], enabled=False)


def handle(store, device, req, *, authorize=None):
    """POST /api/exchange. Parsing and time-zone lookup do not hold the writer."""
    try:
        require(device in ("windows", "mac"), _DENIED)
        document(req, _MAX_REQUEST)
        action = req.get("action")
        require(type(action) is str and action in _RULES, INVALID)
        expected = {"action", *_RULES[action]}
        if action == "export" and "current" in req:
            expected.add("current")
        require(req.keys() == expected, INVALID)
        engine = store.workflows
        with store.lock:
            viewer = engine._viewer(device, authorize, action == "import")
            if action not in ("preview", "import"):
                result = engine.exchange.read(action, req, viewer)
                require(engine._viewer(device, authorize) == viewer, _DENIED)
                return result
        prepared = bind(req["package"], req["bindings"])
        with store.lock:
            require(engine._viewer(device, authorize, action == "import") == viewer, _DENIED)
            return engine.exchange.review(req, viewer, prepared, authorize)
    except (PermissionError, protocol.ResourceError):
        raise ValueError(_DENIED) from None
    except sqlite3.Error:
        raise ValueError("工作流存储暂不可用，请稍后重试") from None
    except (KeyError, TypeError, IndexError, OverflowError, RecursionError, UnicodeError,
            json.JSONDecodeError):
        raise ValueError(INVALID) from None
