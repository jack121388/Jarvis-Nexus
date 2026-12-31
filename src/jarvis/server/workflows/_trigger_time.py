"""Wall-clock schedules with a persisted next slot and no replay after a clock rollback."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_ERROR = "请使用有效的时间和日期"
_ZONE_ERROR = "当前服务器不支持所选时区"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_NAME = re.compile(r"(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|Europe|Indian|Pacific|Etc)"
                   r"(?:/[A-Za-z][A-Za-z0-9_+-]{0,31}){1,2}")


def _zone(name, offset):
    if not name:
        return timezone(timedelta(minutes=offset))
    if name in ("UTC", "Etc/UTC"):
        return timezone.utc
    if not _NAME.fullmatch(name):
        raise ValueError(_ZONE_ERROR)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError(_ZONE_ERROR) from None


def validate(value):
    item = value.copy()
    kind = item["kind"]
    if kind in ("once", "interval"):
        key, low, high = ("at", 1, 253402300799) if kind == "once" else ("seconds", 60, 31536000)
        if type(item.get(key)) is not int or not low <= item[key] <= high:
            raise ValueError(_ERROR)
        return item
    at, offset = item.get("time"), item.get("offset")
    if (type(at) is not str or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at)
            or type(offset) is not int or not -720 <= offset <= 840):
        raise ValueError(_ERROR)
    name = item.setdefault("zone", "")
    if type(name) is not str or len(name) > 80:
        raise ValueError(_ZONE_ERROR)
    _zone(name, offset)
    if kind == "weekly":
        days = item.get("days")
        if (type(days) is not list or not 1 <= len(days) <= 7
                or not all(type(day) is int and 0 <= day <= 6 for day in days)
                or len(set(days)) != len(days)):
            raise ValueError(_ERROR)
        item["days"] = sorted(days)
    return item


def _next(value, start):
    """Return the first valid wall-clock slot at or after the integer Unix second."""
    zone = _zone(value.get("zone"), value["offset"])
    day = (_EPOCH + timedelta(seconds=start)).astimezone(zone).date()
    hour, minute = map(int, value["time"].split(":"))
    for delta in range(15):
        candidate = day + timedelta(days=delta)
        if value["kind"] == "weekly" and candidate.weekday() not in value["days"]:
            continue
        # Pick the first fold of a repeated hour. A gap fails the round-trip.
        local = datetime(candidate.year, candidate.month, candidate.day, hour, minute, tzinfo=zone)
        utc = local.astimezone(timezone.utc)
        when = int((utc - _EPOCH).total_seconds())
        if when >= start and utc.astimezone(zone).replace(tzinfo=None) == local.replace(tzinfo=None):
            return when
    raise ValueError(_ERROR)


def seed(value, now, previous):
    kind = value["kind"]
    if kind == "once":
        return {"done": previous.get("done", False)}
    last = previous.get("last", 0)
    if kind == "interval":
        due = max(math.ceil(now), last) + value["seconds"]
    else:
        due = _next(value, max(math.ceil(now), last + 1))
    return {"due": due, "last": last}


def poll(value, state, now):
    kind = value["kind"]
    if kind == "once":
        at = value["at"]
        if state["done"]:
            return state, None, ""
        if now < at:
            return state, at, ""
        return {"done": True}, None, "once_" + str(at)
    due = state["due"]
    if now < due:
        return state, due, ""
    # Coalesce missed slots. Keep interval cadence anchored to the first due time.
    if kind == "interval":
        step = value["seconds"]
        upcoming = due + (int((now - due) // step) + 1) * step
    else:
        upcoming = _next(value, math.floor(now) + 1)
    return {"due": upcoming, "last": math.floor(now)}, upcoming, kind + "_" + str(due)
