"""Evaluate one authorized workflow observation without modifying the workflow database."""
from __future__ import annotations

import hashlib
import operator
import re
import sqlite3
import time

from ...resources import protocol
from ..values import require, uid
from . import _trigger_github as github, _trigger_time as schedule
from ._step_paths import path


_INVALID = "触发条件无效"
_FIELDS = {
    "manual": (), "once": ("at",), "interval": ("seconds",),
    "daily": ("time", "offset", "zone"), "weekly": ("time", "offset", "zone", "days"),
    "file": ("role", "path", "mode"), "device": ("role", "state"), "task": ("task",),
    "metric": ("role", "metric", "op", "percent"), "github": ("repo", "branch", "large_archive"),
}
_TIMED = ("once", "interval", "daily", "weekly")
_DELAY = {"file": 30, "device": 10, "metric": 60, "github": 600}
_OP = {"gte": operator.ge, "lte": operator.le, "gt": operator.gt, "lt": operator.lt}
_ID = re.compile("[0-9a-f]{32}")
_BOOT = uid()
_PRESENCE_READY = time.monotonic() + 45


def poll_bound(kind, reason):
    """Longest normal wait for an observation, including the GitHub request budget."""
    if kind == "github" and reason == "trigger_rate_limit":
        return 3601
    if reason:
        return max(_DELAY.get(kind, 5), 60)
    return _DELAY.get(kind, 5)


def validate(trigger):
    """Accept only known options. This function never polls or starts work."""
    require(type(trigger) is dict and type(trigger.get("kind")) is str, _INVALID)
    kind = trigger["kind"]
    require(kind in _FIELDS and trigger.keys() <= {"kind", *_FIELDS[kind]}, _INVALID)
    if kind in _TIMED:
        return schedule.validate(trigger)
    if kind == "github":
        item = github.validate(trigger)
        if "large_archive" in trigger:
            require(trigger["large_archive"] is True, _INVALID)
            item["large_archive"] = True
        return item
    item = trigger.copy()
    if kind in ("device", "metric", "file"):
        require(item.get("role") in protocol.ROLES, _INVALID)
    if kind == "device":
        require(item["role"] != "server" and item.get("state") in ("online", "offline"), _INVALID)
    elif kind == "metric":
        require(item.get("metric") in ("cpu", "memory", "disk", "gpu", "battery")
                and type(item.get("percent")) is int and 1 <= item["percent"] <= 100
                and type(item.setdefault("op", "gte")) is str and item["op"] in _OP, _INVALID)
    elif kind == "file":
        require(item.setdefault("mode", "change") in ("change", "settled"), _INVALID)
        try:
            item["path"] = path(item["role"], item.get("path"))
        except ValueError:
            raise ValueError("请选择明确的文件路径") from None
    elif kind == "task":
        require(type(item.get("task")) is str and (not item["task"] or _ID.fullmatch(item["task"])),
                "请选择有效的任务编号")
    return item


def roles(trigger):
    return {trigger["role"]} if trigger["kind"] in ("device", "file", "metric") else set()


def _watermark(db):
    return db.execute("SELECT COALESCE(MAX(seq),0) FROM task_events").fetchone()[0]


def _check_cursor(kind, state):
    # A damaged cursor is never evidence of a new transition.
    require(type(state) is dict, _INVALID)
    if not state:
        return
    if kind in ("once", "task"):
        require(type(state.get("done")) is bool, _INVALID)
        if kind == "task":
            require(type(state.get("seq")) is int and 0 <= state["seq"] < 2**63, _INVALID)
            if "selected" in state:
                require(type(state["selected"]) is str and _ID.fullmatch(state["selected"]), _INVALID)
    elif kind in _TIMED:
        require(type(state.get("last")) is int and type(state.get("due")) is int
                and 0 <= state["last"] < state["due"] <= 253402300799, _INVALID)
    elif kind in _DELAY:
        require(type(state.get("count")) is int and 0 <= state["count"] < 2**63, _INVALID)
        if "value" not in state:
            require(state.keys() == {"count"}, _INVALID)
            return
        value, after = state["value"], state.get("after")
        require(type(after) in (int, float) and 0 <= after < 253402300800, _INVALID)
        if kind == "file":
            require((value == "" or protocol.valid_binding(value))
                    and ("pending" not in state or protocol.valid_binding(state["pending"])), _INVALID)
        elif kind == "github":
            require(type(value) is str and re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", value), _INVALID)
        else:
            require(type(value) is bool, _INVALID)


def seed(store, trigger, now, previous=None):
    """Called under Store.lock in the enable transaction. No device or Internet calls."""
    value = validate(trigger)
    kind, old = value["kind"], {} if previous is None else previous
    _check_cursor(kind, old)
    if kind in _TIMED:
        return schedule.seed(value, now, old)
    if kind == "task":
        cursor = {"seq": _watermark(store.db), "done": old.get("done", False)}
        if value["task"] and not cursor["done"]:
            # An explicitly selected task can finish while its draft is open.
            # Only a fresh enable grants this level check. Existing subscriptions
            # and the wildcard trigger keep their original event boundary.
            cursor["selected"] = value["task"]
        return cursor
    if kind == "manual":
        return {}
    result = {"count": old.get("count", 0)}
    if kind == "metric" and "value" in old:
        result.update(value=old["value"], after=now)
    return result


def _result(state, upcoming, event="", code=""):
    result = {"state": state, "next": upcoming, "fire": bool(event)}
    if event:
        result["event"] = event
    if code:
        result["code"] = code
    return result


def interrupted(state):
    """Two successful, consecutive observations are required to confirm a settled file."""
    if type(state) is dict and "pending" in state:
        state = state.copy()
        state.pop("pending")
        state.pop("boot", None)
    return state


def github_event(revision):
    require(type(revision) is str and re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", revision),
            _INVALID)
    return hashlib.sha256(("github/" + revision).encode("ascii")).hexdigest()


def selected_complete(db, task):
    # The primary projection survives bounded event retention. An erased chat,
    # forwarded queue item, or subordinate task must never qualify.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_center'").fetchone():
        return db.execute("""
            SELECT 1 FROM task_center WHERE id=? AND turn=id AND kind='turn'
                AND agent='' AND status='completed'
        """, (task,)).fetchone() is not None
    # Journal-only stores may not have materialized the projection yet.
    return db.execute("""
        SELECT 1 FROM task_events WHERE task=? AND task=turn AND agent=''
            AND kind='status' AND status='completed' LIMIT 1
    """, (task,)).fetchone() is not None


def _task(store, trigger, state, now):
    # The primary task ID equals its owning turn. Exclude forwarded queue items,
    # child agents, tools and repeated terminal projections of the same turn.
    if state["done"]:
        return _result(state, None)
    seq, task = state["seq"], trigger["task"]
    with store.lock:
        db = store.db
        latest = _watermark(db)
        if "selected" in state:
            require(task and task == state["selected"], _INVALID)
            if selected_complete(db, task):
                return _result({"seq": latest, "done": True}, None, "task_" + task)
            return _result(dict(state, seq=latest), now + 5)
        if latest <= seq:
            return _result(state, now + 5)
        if latest - seq > 20000:
            # The journal prunes in batches. Keep every row still present.
            first = db.execute("SELECT MIN(seq) FROM task_events").fetchone()[0]
            if first > seq + 1:
                return _result(dict(state, seq=first - 1), now + 5, code="trigger_expired")
        end = min(latest, seq + 1024)
        row = db.execute("""
            SELECT e.seq,e.task FROM task_events e
            WHERE e.seq>? AND e.seq<=? AND e.kind='status' AND e.status='completed'
              AND e.task=e.turn AND e.agent='' AND (?='' OR e.task=?)
              AND NOT EXISTS (SELECT 1 FROM task_events first
                              WHERE first.task=e.task AND first.seq<e.seq
                                AND first.kind='status' AND first.status='completed'
                                AND first.task=first.turn AND first.agent='')
            ORDER BY e.seq LIMIT 1""", (seq, end, task, task)).fetchone()
    if not row:
        return _result(dict(state, seq=end), now + (1 if end < latest else 5))
    position, source = row
    if type(source) is not str or not _ID.fullmatch(source):
        return _result(dict(state, seq=position), now + 1, code="trigger_invalid")
    return _result({"seq": position, "done": bool(task)}, None if task else now + 1, "task_" + source)


def _threshold(trigger, snapshot):
    metric, percent = trigger["metric"], trigger["percent"]
    compare = _OP[trigger["op"]]
    if metric in ("cpu", "gpu", "battery"):
        value = snapshot.get(metric + "_pct")
        if type(value) not in (int, float) or not 0 <= value <= 100:
            raise protocol.ResourceError("unsupported")
        return compare(value, percent)
    key = "mem" if metric == "memory" else "disk"
    used, total = snapshot.get(key + "_used"), snapshot.get(key + "_total")
    if (type(used) is not int or type(total) is not int or not 0 < total < 2**64
            or not 0 <= used <= total):
        raise protocol.ResourceError("unsupported")
    return compare(100 * used, percent * total)


def _read(store, item, pinned, allowed):
    role, kind = item["role"], item["kind"]
    resources = store.resources
    if not protocol.valid_binding(pinned) or resources.binding(role) != pinned:
        raise protocol.ResourceError("changed")
    with protocol.pinned({role: pinned}):
        if not allowed():
            raise protocol.ResourceError("denied")
        if kind == "device":
            value = store.online().get(role)
            if type(value) is not bool:
                raise protocol.ResourceError("unsupported")
        else:
            if not resources.available(role):
                raise protocol.ResourceError("offline" if resources.status(role) == "offline" else "denied")
            if kind == "metric":
                data, _ = resources.call(role, "stats.snapshot", {"history": 0, "processes": False})
                value = _threshold(item, data)
            else:
                try:
                    info, _ = resources.call(role, "files.stat", {"path": item["path"]})
                except protocol.ResourceError as exc:
                    if exc.code != "not_found":
                        raise
                    value = ""
                else:
                    if (info.get("kind") not in ("file", "dir")
                            or item["mode"] == "settled" and info["kind"] != "file"):
                        raise protocol.ResourceError("denied")
                    value = info.get("version")
                    if info.get("path") != item["path"] or not protocol.valid_binding(value):
                        raise protocol.ResourceError("invalid")
            if not resources.available(role):
                raise protocol.ResourceError("offline")
    if resources.binding(role) != pinned:
        raise protocol.ResourceError("changed")
    return value


def _observation(store, item, state, pins, now, allowed):
    kind = item["kind"]
    if state.get("after", 0) > now:
        return _result(state, state["after"])
    if kind == "github":
        value = github.head(item, allowed)
    else:
        value = _read(store, item, pins.get(item["role"]), allowed)
    after = now + _DELAY[kind]
    old = state.get("value")
    cursor = {"count": state["count"], "value": value, "after": after}
    fire = old is not None and old != value
    if kind == "metric":
        fire = value and old is not True
    elif kind == "device":
        # Gate's in-memory presence window starts empty after a server restart.
        # Give a previously connected peer one window to authenticate again.
        if (old is True and not value and state.get("boot") != _BOOT
                and time.monotonic() < _PRESENCE_READY):
            return _result(state, after)
        cursor["boot"] = _BOOT
        fire = fire and value == (item["state"] == "online")
    elif kind == "file" and item["mode"] == "settled":
        fire = fire and bool(value)
        # A pending stat from a different process or a missed sampling window
        # does not establish continuous observation. Allow one cadence of jitter.
        fresh = state.get("boot") == _BOOT and now <= state.get("after", 0) + _DELAY[kind]
        if fire and (state.get("pending") != value or not fresh):
            cursor.update(value=old, pending=value, boot=_BOOT)
            fire = False
    if not fire:
        return _result(cursor, after)
    cursor["count"] += 1
    if kind == "github":
        event = github_event(value)
    else:
        event = kind + "_" + str(cursor["count"])
    return _result(cursor, after, event)


def poll(store, trigger, state, pins, now, allowed):
    """Return a cursor proposal. Core atomically admits a unique event and its cursor."""
    if not allowed():
        return _result(interrupted(state), now + 60, code="trigger_denied")
    try:
        item = validate(trigger)
        kind = item["kind"]
        if kind == "manual":
            return _result({}, None)
        _check_cursor(kind, state)
        if not state:
            with store.lock:
                state = seed(store, item, now)
        if kind in _TIMED:
            result = _result(*schedule.poll(item, state, now))
        elif kind == "task":
            result = _task(store, item, state, now)
        else:
            result = _observation(store, item, state, pins, now, allowed)
    except github.Unavailable as exc:
        result = _result(state, now + exc.delay, code=exc.code)
    except protocol.ResourceError as exc:
        code = {"offline": "trigger_offline", "denied": "trigger_denied",
                "changed": "trigger_changed"}.get(exc.code, "trigger_unavailable")
        result = _result(interrupted(state), now + 30, code=code)
    except (sqlite3.Error, OSError, RuntimeError):
        result = _result(interrupted(state), now + 60, code="trigger_unavailable")
    except (TypeError, ValueError, KeyError, OverflowError, AttributeError):
        result = _result(interrupted(state), now + 60, code="trigger_invalid")
    return result if allowed() else _result(interrupted(state), now + 60, code="trigger_denied")
