"""Authenticated workflow edits, run controls, and service lifetime."""

import hashlib
import json
import sqlite3
import time

from ...resources import protocol
from ..values import require, uid
from . import _workflow_state as state, triggers
from .store import INVALID, STALE, Repository, bindings, flow_actions, run_actions
from .validation import document, draft, identifier, roles, validate


_DENIED = "设备授权已失效"
_FLOW = ("save", "enable", "disable", "delete", "run")
_RUN = ("pause", "resume", "cancel", "retry", "review")
_COMMON = {"action", "requestId", "confirm"}


def _authorize(callback):
    if callback is not None:
        require(callback() is not False, _DENIED)


class Workflows:
    def __init__(self, store):
        from ._source_review import Reviews
        from .dispatch import Dispatch
        from .exchange import Exchange
        from .maintenance import Maintenance
        from .scheduler import Scheduler

        self.store, self.db = store, store.db
        self._artifact_scope = uid()
        self.repo = Repository(store)
        self.exchange = Exchange(self)
        self.dispatch = Dispatch(store)
        self.maintenance = Maintenance(store)
        self.scheduler = Scheduler(self.repo, self.dispatch)
        self.reviews = Reviews(self)

    def start(self):
        self.dispatch.start()
        self.maintenance.start()
        self.scheduler.start()

    def close(self):
        self.reviews.close()
        self.scheduler.close()
        self.maintenance.close()
        self.dispatch.close()

    def _viewer(self, device, authorize, writing=False):
        _authorize(authorize)
        current = bindings(self.store)
        require(not self.scheduler.stopped.is_set() and protocol.valid_binding(current[device]), _DENIED)
        if writing:
            require(self.store.resources.available(device), "请等待设备连接并授权")
        return device, current

    def handle(self, device, req, *, authorize=None):
        require(device in ("mac", "windows"), _DENIED)
        try:
            document(req, 81920)
            action = req.get("action")
            require(type(action) is str, INVALID)
            if action in ("source", "source_read", "source_confirm", "source_cancel"):
                require(callable(authorize), _DENIED)
                return self.reviews.handle(device, req, authorize)
            if action in ("artifacts", "artifact_read"):
                from . import _artifacts

                require(callable(authorize), _DENIED)
                return _artifacts.handle(self, device, req, authorize)
            if action in ("maintenance", "placement"):
                service = self.maintenance if action == "maintenance" else self.dispatch
                return service.handle(device, req, authorize=lambda: _authorize(authorize))
            if action in ("draft", "validate"):
                # Parsing may need time zone data. Keep it outside the shared writer.
                with self.store.lock:
                    original = self._viewer(device, authorize)[1][device]
                if action == "validate":
                    require(req.keys() == {"action", "definition"}, INVALID)
                    result = dict(definition=validate(req["definition"]))
                else:
                    result = draft(req)
                with self.store.lock:
                    require(self._viewer(device, authorize)[1][device] == original, _DENIED)
                return dict(result, now=time.time())
            with self.store.lock:
                writing = action in _FLOW or action in _RUN
                viewer = self._viewer(device, authorize, writing)
                if not writing:
                    result = self.repo.read(action, req, viewer, time.time())
                    require(self._viewer(device, authorize)[1][device] == viewer[1][device], _DENIED)
                    return result
                return self._mutate(device, action, req, viewer, authorize)
        except (PermissionError, protocol.ResourceError):
            raise ValueError(_DENIED) from None
        except sqlite3.Error:
            raise ValueError("工作流存储暂不可用，请稍后重试") from None
        except (KeyError, TypeError, IndexError, OverflowError, RecursionError, UnicodeError):
            raise ValueError(INVALID) from None

    def _mutate(self, device, action, req, viewer, authorize):
        creation = action == "save" and "id" not in req
        expected = set(_COMMON)
        if not creation:
            expected.update(("version", "id" if action in _FLOW else "run"))
        if action == "save":
            expected.add("definition")
        require(req.keys() == expected, INVALID)
        require(req["confirm"] is True, "请先核对工作流并确认操作")
        request, identity = identifier(req["requestId"]), viewer[1][device]
        digest = hashlib.sha256(document(req, 81920).encode()).digest()
        now = time.time()
        with protocol.pinned({device: identity}), self.repo.write():
            previous = self.db.execute("""
                SELECT * FROM workflow_requests WHERE owner=? AND request=?
            """, (identity, request)).fetchone()
            if previous:
                require(previous["digest"] == digest, "请求编号已用于其他工作流操作")
                result = previous["kind"], previous["resource"]
            else:
                if action in _FLOW:
                    result = self._change(action, req, viewer, now, creation)
                else:
                    run = self.repo.run(req["run"])
                    flow = self.repo.flow(run["workflow"])
                    require(identifier(req["version"]) == run["version"] and
                            action in run_actions(flow, run, viewer), STALE)
                    state.control(self.repo, run, action, now)
                    result = "run", run["id"]
                self.repo.receipt(identity, request, digest, result, creation)
            response = self.repo.response(*result, viewer, now)
            require(self._viewer(device, authorize, True)[1] == viewer[1], _DENIED)
        if not previous:
            # Revocation must follow a successful commit, never a rejected request.
            if action in _RUN:
                self.reviews.invalidate(run["id"], run["version"])
            if action in _FLOW and not creation:
                self.scheduler.invalidate(req["id"])
            if action == "cancel":
                self.scheduler.invalidate(flow["id"], rid=run["id"])
            self.scheduler.wake.set()
        return response

    def _change(self, action, req, viewer, now, creation):
        device, current = viewer
        if not creation:
            flow = self.repo.flow(req["id"])
            require(identifier(req["version"]) == flow["version"] and
                    action in flow_actions(flow, self.repo.latest(flow), viewer), STALE)
            fid = flow["id"]
        else:
            require(self.db.execute("SELECT count(*) FROM workflows").fetchone()[0] < 256,
                    "最多保留 256 个工作流")
            fid = uid()
        if action == "save":
            value = validate(req["definition"])
            required = roles(value) | {device}
            if any(s["role"] == "auto" for s in value["steps"]):
                required |= {r for r, pin in current.items() if protocol.valid_binding(pin)}
            pins = {role: current[role] for role in required}
            require(all(protocol.valid_binding(pin) for pin in pins.values()),
                    "请先登记工作流涉及的所有设备")
            fields = (device, document(pins), uid(), uid(), value["name"], document(value),
                      value["trigger"]["kind"], len(value["steps"]), now)
            if creation:
                self.db.execute("""
                    INSERT INTO workflows(owner,pins,generation,version,name,definition,
                                          trigger,count,updated,created,id)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """, (*fields, now, fid))
            else:
                self.exchange.archive(flow)
                self.db.execute("""
                    UPDATE workflows SET owner=?,pins=?,generation=?,version=?,name=?,
                        definition=?,trigger=?,count=?,updated=?,enabled=0,state='{}',
                        reason='',next=NULL WHERE id=?
                """, (*fields, fid))
                self.db.execute("DELETE FROM workflow_events WHERE workflow=?", (fid,))
        elif action == "delete":
            self.db.execute("DELETE FROM workflows WHERE id=?", (fid,))
            return "deleted", fid
        elif action == "run":
            return "run", self.repo.enqueue(flow, "manual", now)
        elif action == "enable":
            trigger = json.loads(flow["definition"])["trigger"]
            seed = triggers.seed(self.store, trigger, now, json.loads(flow["state"]))
            due = seed.get("due", trigger.get("at", now))
            self.db.execute("""
                UPDATE workflows SET enabled=1,version=?,updated=?,reason='',state=?,next=?
                WHERE id=?
            """, (uid(), now, document(seed, 8192), due, fid))
        else:
            self.db.execute("""
                UPDATE workflows SET enabled=0,version=?,updated=?,next=NULL WHERE id=?
            """, (uid(), now, fid))
        return "workflow", fid
