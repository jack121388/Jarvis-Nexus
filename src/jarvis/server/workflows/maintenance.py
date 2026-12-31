"""Opt-in service checks, registration-scoped history and single-use restart consent."""
from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
import threading
import time

from ...resources import protocol
from ..values import require, validate_request_id
from . import _systemd
from ._maintenance_log import BLOCKED, digest
from ._service_monitor import Monitor
from ._service_step import ProbeBusy, ServiceSteps


SERVICES = ("jarvis-server",)
_DESKTOP = ("mac", "windows")
_BUSY = "维护服务正忙，请稍后重试"
_GRANT = "请等待设备连接并授权"
_DISABLED = "请先启用服务检查"
_OPERATIONS = {"status": set(), "check": set(), "configure": {"enabled"}, "background": {"enabled"},
               "approve": {"run", "key"}, "revoke": {"run", "key"}}


def _parse(device, req):
    require(device in _DESKTOP and type(req) is dict and req.get("action") == "maintenance")
    op = req.get("op", "status")
    require(type(op) is str and op in _OPERATIONS, "无效的维护请求")
    if op == "status":
        require(set(req) <= {"action", "op"})
        return op
    extra = {"challenge"} if op == "background" and req.get("enabled") is True else set()
    require(set(req) == {"action", "op", "version", "confirm", "requestId"} | _OPERATIONS[op] | extra
            and req["confirm"] is True, "请确认维护操作")
    for name in ("version", "requestId", "run", "key", "challenge"):
        if name in req:
            validate_request_id(req[name])
    if op in ("configure", "background"):
        require(type(req["enabled"]) is bool)
    return op


class Maintenance(ServiceSteps):
    def __init__(self, store):
        super().__init__(store)
        self._started = time.time()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._slot = threading.Lock()
        self.monitor = Monitor(self)
        self._thread = threading.Thread(target=self._run, name="Jarvis service checks", daemon=True)

    def start(self):
        if not self._stop.is_set() and self._thread.ident is None:
            self._thread.start()

    def close(self):
        with self.store.lock:
            try:
                self.monitor.refresh()
            except (OSError, RuntimeError, ValueError, sqlite3.Error, protocol.ResourceError):
                pass
        self._stop.set()
        self._wake.set()
        if self._thread.ident is not None:
            self._thread.join(6)

    @contextmanager
    def _probe(self):
        if not self._slot.acquire(blocking=False):
            raise ProbeBusy(_BUSY)
        try:
            yield
        finally:
            self._slot.release()

    def _pins(self, device):
        return {role: self.store.resources.binding(role) for role in (device, "server")}

    def _matches(self, pins):
        return (not self._stop.is_set() and type(pins) is dict and 2 <= len(pins) <= 3
                and all(role in protocol.ROLES and protocol.valid_binding(value)
                        and value == self.store.resources.binding(role) for role, value in pins.items()))

    def _granted(self, pins):
        return self._matches(pins) and all(self.store.resources.available(role) for role in pins)

    def _save(self, row, request=None):
        previous = self.monitor.current()
        super()._save(row, request)
        self.monitor.carry(previous, row)

    def _links(self):
        """Distinguish a missing authenticated link from a disabled resource grant."""
        links, identities = {}, {}
        online = self.store.online()
        for role in ("server", *_DESKTOP):
            identity = self.store.resources.binding(role)
            status = self.store.resources.status(role)
            if not protocol.valid_binding(identity):
                links[role] = "unbound"
                continue
            identities[role] = digest(identity)
            if status == "server":
                links[role] = "connected"
            elif status == "offline" and online.get(role) is True:
                links[role] = "disconnected"
            else:
                links[role] = status if status in ("offline", "denied", "unsupported") else "unavailable"
        return links, identities

    def _pending(self, row, now):
        if not row["enabled"]:
            return []
        pending = []
        active = row["approval"] if self._consent(row, row["approval"], now) else ""
        runs = self.db.execute("""SELECT r.id, r.workflow, r.name, r.pins, r.definition, s.id AS step, s.key
            FROM workflow_runs r JOIN workflow_steps s ON s.run=r.id
            WHERE r.owner=? AND s.action='service' AND r.ended IS NULL AND (
                (r.status='waiting_user' AND s.status='waiting_user'
                 AND s.reason IN ('service_approval','service_busy','service_backoff','service_disabled'))
                OR (s.key=? AND s.ended IS NULL))
            ORDER BY (s.key=?) DESC, r.updated, s.id LIMIT 64""",
                               (row["device"], active, active))
        for item in runs:
            pins = json.loads(item["pins"])
            if (not self._matches(pins) or "server" not in pins or row["device"] not in pins
                    or self._receipt(item["key"])):
                continue
            steps = json.loads(item["definition"])["steps"]
            if not any(step["id"] == item["step"] and step["action"] == "service"
                       and step["role"] == "server" and step["params"] == {
                           "service": "jarvis-server", "operation": "restart"} for step in steps):
                continue
            until = row["granted"] + 600 if self._consent(row, item["key"], now) else None
            pending.append(dict(run=item["id"], workflow=item["workflow"], name=item["name"][:80],
                                key=item["key"], step=item["step"], until=until))
            if len(pending) >= 16:
                break
        return pending

    def _view(self, row, pins):
        now = time.time()
        links, identities = self._links()
        return dict(now=now, version=row["revision"], enabled=bool(row["enabled"]),
                    background=self.monitor.view(row),
                    granted=self._granted(pins), links=links, checked=row["checked"] or None,
                    due=(row["due"] or now) if row["enabled"] else None,
                    cooldown=self._cooldown(pins["server"], now), failures=row["failures"],
                    states=self._states(row), pending=self._pending(row, now),
                    recent=self._history(row, identities, now))

    def handle(self, device, req, *, authorize=None):
        op = _parse(device, req)
        needs_grant = op in ("approve", "check") or req.get("enabled") is True
        try:
            with self.store.lock:
                if authorize is not None:
                    require(authorize() is not False, "设备授权已失效")
                pins = self._pins(device)
                require(self._matches(pins), "设备授权已失效")
                scope = digest(pins)
                host = self.store.resources
                epoch = getattr(host, "epoch", None)
            with protocol.pinned(pins):
                def current():
                    if authorize is not None:
                        require(authorize() is not False, "设备授权已失效")
                    require(self.store.resources is host and getattr(host, "epoch", None) == epoch
                            and self._matches(pins), "设备授权已失效")
                    if needs_grant:
                        require(self._granted(pins), _GRANT)
                    return self._profile(device, scope)

                with self.store.lock:
                    row = current()
                    if op == "status" or self._repeated(row, req):
                        view = self._view(row, pins)
                        current()
                        return view
                    if op in ("configure", "revoke", "background"):
                        if op == "background":
                            if req["enabled"]:
                                require(row["enabled"], _DISABLED)
                                require(not self.monitor.current(), BLOCKED)
                            else:
                                owner = self.monitor.current()
                                require(owner and owner["scope"] == row["scope"], BLOCKED)
                        if req.get("enabled") is False:
                            self.monitor.block(row)
                        with self._write():
                            row = current()
                            self.monitor.prune()
                            if op == "configure":
                                row["enabled"] = int(req["enabled"])
                            elif op == "revoke":
                                require(row["approval"] == req["key"] and any(
                                    p["key"] == req["key"] and p["run"] == req["run"]
                                    for p in self._pending(row, time.time())), BLOCKED)
                            if op != "background":
                                if row["approval"]:
                                    self._event(row, time.time(), "revoked")
                                row.update(approval="", granted=0., instance="")
                            token = None
                            if op == "background" and req["enabled"]:
                                token = self.monitor.grant(row, req["challenge"])
                            self._save(row, req)
                            current()
                            if token:
                                require(self.monitor.active(token), BLOCKED)
                        self._wake.set()
                        return self._view(row, pins)
                    if op == "approve":
                        self._approvable(row, req, pins)
                    else:
                        require(time.time() - row["checked"] >= 10, "刚刚检查过，请稍后再试")
                # Neither the API nor the sampler holds Store.lock across a subprocess.
                def live():
                    with self.store.lock:
                        return not self._stop.is_set() and current()["revision"] == req["version"]

                with self._probe():
                    if op == "check":
                        states = _systemd.inspect(live)
                    else:
                        state, instance = _systemd.wizard(live)
                        require(state == "verified" and instance, "无法核验安装向导创建的服务")
                    with self.store.lock, self._write():
                        row = current()
                        require(row["revision"] == req["version"], BLOCKED)
                        now = time.time()
                        if op == "approve":
                            self._approvable(row, req, pins)
                            row.update(approval=req["key"], granted=now, instance=instance)
                            self._event(row, now, "approved")
                        else:
                            self._record(row, states, *self._links(), now)
                        self._save(row, req)
                        current()
                    with self.store.lock:
                        return self._view(current(), pins)
        except (sqlite3.Error, OSError, protocol.ResourceError):
            raise ValueError("维护操作未确认，请刷新后核对") from None

    def _approvable(self, row, req, pins):
        require(row["enabled"], _DISABLED)
        now = time.time()
        require(not self._cooldown(pins["server"], now), "服务处于冷却期，请稍后再试")
        pending = self._pending(row, now)
        require(any(p["run"] == req["run"] and p["key"] == req["key"] for p in pending), BLOCKED)
        require(not any(p["until"] for p in pending), "已有待用的重启授权")

    def _sample(self, device):
        with self.store.lock:
            if self._stop.is_set():
                return
            self.monitor.refresh()
            if not self.db.execute(
                    "SELECT 1 FROM maintenance_profiles WHERE device=? AND enabled=1", (device,)).fetchone():
                return
            pins = self._pins(device)
            if not self._matches(pins):
                return
            scope = digest(pins)
            row = self._profile(device, scope)
            if not row["enabled"] or row["due"] > time.time():
                return
            monitor = self.monitor.current()
            token = monitor["token"] if monitor and monitor["scope"] == scope else ""
            if not token and not self._granted(pins):
                return
            host = self.store.resources
            epoch = getattr(host, "epoch", None)

        def live():
            with self.store.lock:
                return (self.store.resources is host and getattr(host, "epoch", None) == epoch
                        and (self.monitor.active(token) if token else self._granted(pins))
                        and self._profile(device, scope)["revision"] == row["revision"])

        with protocol.pinned({"server": pins["server"]} if token else pins), self._probe():
            if not live():
                return
            states = _systemd.inspect(live)
            with self.store.lock:
                if not live():
                    return
                now = time.time()
                latest = self._profile(device, scope)
                if latest["due"] <= now:
                    with self._write():
                        # An offline owner grants reads of server units only.
                        links = self._links() if self._granted(pins) else ({}, {})
                        self._record(latest, states, *links, now)
                        self._save(latest)
                        if token:
                            self.monitor.observe(token, states, now)
                        require(live(), BLOCKED)

    def _run(self):
        while not self._stop.is_set():
            self._wake.clear()
            for device in _DESKTOP:
                try:
                    self._sample(device)
                except (OSError, RuntimeError, ValueError, sqlite3.Error, protocol.ResourceError):
                    pass
            if not self._stop.is_set():
                self._wake.wait(10)
