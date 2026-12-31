"""Calendar and duration phrases for the offline draft editor."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import re

from ..values import require
from ._trigger_time import _zone as resolve_zone

_TIME = "请给出一个明确的时间，例如早上九点或 21:30"
_ZONE = "请核对时区，使用 UTC 偏移量或有效的 IANA 时区名"
_DATES = "一次性触发请使用有效的未来日期和时间"
_ONE = "每个工作流只能有一个触发条件，请拆开描述"
ZONE_NAME = re.compile(r"(?<![a-zA-Z/])(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|"
                       r"Europe|Indian|Pacific|Etc)(?:/[A-Za-z][A-Za-z0-9_+-]{0,31}){1,2}(?![a-zA-Z/])")
_NUM = r"[0-9零〇一二两三四五六七八九十]+"
_INTERVAL = re.compile(
    rf"(?:每(?:隔)?|every)\s*({_NUM}|半)?\s*个?\s*"
    r"(分钟|分(?!钟)|小时|钟头|秒钟?|hours?|minutes?|mins?|seconds?)", re.I)
_CLOCK = re.compile(
    rf"(?P<period>早上|早晨|清晨|上午|凌晨|中午|下午|傍晚|晚上|晚间|夜里|早|晚)?\s*"
    rf"(?P<h>{_NUM})\s*(?:(?:点|时(?!间))\s*(?P<m>半|一刻|三刻|{_NUM})?\s*分?"
    r"|:(?P<colon>[0-9]+)|(?=\s*[ap]m))\s*(?P<ampm>[ap]m)?", re.I)
_DATE = re.compile(r"今天|明天|后天|today|tomorrow|([0-9]{4})[-年]([0-9]{1,2})[-月]([0-9]{1,2})日?", re.I)
_DAYS = re.compile(r"(?:每周|每星期|每礼拜|星期|周)([一二三四五六日天1-7](?:(?:、|和|及|,|至|到|-)"
                   r"(?:(?:每)?(?:周|星期))?[一二三四五六日天1-7])*)")
_WEEKDAY = "monday tuesday wednesday thursday friday saturday sunday".split()
_DAY_EN = re.compile(r"(?<![a-z])(" + "|".join(_WEEKDAY) + r")s?(?![a-z])", re.I)


def _number(s):
    if s.isascii():
        return int(s)
    s = s.replace("两", "二").replace("〇", "零")
    require(re.fullmatch(r"[一二三四五六七八九]?十[一二三四五六七八九]?|[零一二三四五六七八九]{1,2}", s), _TIME)
    value = "零一二三四五六七八九".index
    if "十" in s:
        tens, ones = s.split("十")
        return value(tens or "一") * 10 + value(ones or "零")
    return int("".join(str(value(d)) for d in s))


def _clock(text):
    text = _DAYS.sub(" ", _DATE.sub(" ", text))
    require(not re.search(r"[0-9]:[0-9]+:|[0-9.]\.[0-9]+(?:点|时)|[0-9]+秒", text), _TIME)
    matches = list(_CLOCK.finditer(text))
    if not matches:
        return ""
    require(len(matches) == 1, _TIME)
    match = matches[0]
    period, hour, minute, colon, ampm = match.groups()
    require(not (period and ampm) and (not colon or len(colon) == 2), _TIME)
    hour = _number(hour)
    fractions = {"半": 30, "一刻": 15, "三刻": 45}
    minute = fractions[minute] if minute in fractions else _number(minute or colon or "0")
    if period or ampm:
        require(1 <= hour <= 12, _TIME)
        if period == "中午":
            require(hour in (11, 12, 1), _TIME)
            hour = 13 if hour == 1 else hour
        elif period in ("下午", "傍晚", "晚上", "晚间", "夜里", "晚") or (ampm or "").lower() == "pm":
            require(hour != 12 or ampm, _TIME)
            hour = hour % 12 + 12
        else:
            require(hour != 12 or ampm or period == "凌晨", _TIME)
            hour %= 12
    require(0 <= hour < 24 and 0 <= minute < 60, _TIME)
    return f"{hour:02d}:{minute:02d}"


def _weekdays(text):
    weekdays = re.search(r"工作日|weekdays?", text, re.I)
    weekend = re.search(r"周末|weekends?", text, re.I)
    numbers = set()
    for found in _DAYS.finditer(re.sub(r"\s+", "", text)):
        days = found[1].translate(str.maketrans("一二三四五六日天", "12345677"))
        first = int(days[0]) - 1
        numbers.add(first)
        for delimiter, day in re.findall(r"([^1-7]+)([1-7])", days):
            last = int(day) - 1
            if re.match("至|到|-", delimiter):
                require(last >= first, _ONE)
                numbers.update(range(first, last + 1))
            numbers.add(last)
            first = last
    previous = None
    for m in _DAY_EN.finditer(text):
        current = _WEEKDAY.index(m[1].lower())
        if previous and text[previous.end():m.start()].strip().lower() in ("to", "through", "-"):
            first = _WEEKDAY.index(previous[1].lower())
            require(current >= first, _ONE)
            numbers.update(range(first, current))
        numbers.add(current)
        previous = m
    require(sum(bool(item) for item in (weekdays, weekend, numbers)) <= 1, _ONE)
    return list(range(5)) if weekdays else [5, 6] if weekend else sorted(numbers)


def _zone(text, offset, zone, warnings):
    named = ZONE_NAME.findall(text)
    text = ZONE_NAME.sub(" ", text)
    matches = list(re.finditer(r"北京时间|中国标准时间|(?:utc|gmt)(?:\s*([+-])\s*([0-9]{1,2})(?::?([0-9]{2}))?)?"
                               r"(?![a-z0-9:+-]|\s*[+-])", text, re.I))
    require(len(matches) + len(named) <= 1 and not re.search(
        r"(?<![a-z])(?:[ecmp][ds]t|[bj]st)(?![a-z])|(?:纽约|伦敦|东京|当地|美国)时间", text, re.I), _ZONE)
    if matches:
        found = matches[0]
        text = text[:found.start()] + " " + text[found.end():]
        sign, hour, minute = found.groups()
        require(int(minute or 0) < 60, _ZONE)
        offset = 480 if found[0] in ("北京时间", "中国标准时间") else (
            (int(hour or 0) * 60 + int(minute or 0)) * (-1 if sign == "-" else 1))
        zone = ""
    require(-720 <= offset <= 840 and not re.search("utc|gmt", text, re.I), _ZONE)
    if named:
        zone = named[0]
        tz = resolve_zone(zone, offset)
        offset = int(datetime.now(tz).utcoffset().total_seconds() // 60)
        return text, offset, zone, tz
    if zone:
        try:
            return text, offset, zone, resolve_zone(zone, offset)
        except ValueError:
            warnings.append("服务器没有该时区数据。请确认当前 UTC 偏移量，夏令时变化后需手动调整。")
    elif not matches:
        warnings.append("当前使用固定 UTC 偏移量，夏令时变化后需手动调整。")
    return text, offset, "", resolve_zone("", offset)


def _once(day, clock, tz):
    require(clock, _TIME)
    now = datetime.now(tz)
    try:
        if day[1]:
            target = date(*map(int, day.groups()))
        else:
            delta = {"后天": 2, "明天": 1, "tomorrow": 1}.get(day[0].lower(), 0)
            target = now.date() + timedelta(days=delta)
        wall = datetime.combine(target, datetime.strptime(clock, "%H:%M").time(), tz)
        at = int(wall.timestamp())
        valid = wall.utcoffset() == wall.replace(fold=1).utcoffset() and datetime.fromtimestamp(at, tz) == wall
    except (ValueError, OverflowError, OSError):
        raise ValueError(_DATES) from None
    require(valid, "该本地时间因夏令时调整而重复或不存在，请换一个时间")
    require(now.timestamp() < at <= 253402300799, _DATES)
    return {"kind": "once", "at": at}


def schedule(text, offset, zone, warnings, questions):
    """Return a single schedule, or None for a non-calendar trigger."""
    require(not re.search(r"每月|每年|每隔[0-9一二两三四五六七八九十]+(?:天|周)|monthly|yearly|"
                          r"(?<![a-z])every\s*[0-9]+\s*(?:days?|weeks?)", text, re.I), _ONE)
    days = _weekdays(text)
    daily = re.search(r"每天|每日|daily|every day", text, re.I)
    weekly = days or re.search(r"每周|每星期|每礼拜|weekly|every week", text, re.I)
    dates = list(_DATE.finditer(text))
    intervals = list(_INTERVAL.finditer(text))
    count = bool(daily) + bool(weekly) + len(dates) + len(intervals)
    if not count:
        return None
    require(count == 1, _ONE)
    if intervals:
        require(not _CLOCK.search(text[:intervals[0].start()] + text[intervals[0].end():]), _ONE)
        number, unit = intervals[0].groups()
        unit = unit.lower()
        scale = 3600 if unit.startswith(("小时", "钟头", "hour")) else 60 if unit.startswith(("分", "min")) else 1
        seconds = scale // 2 if number == "半" else scale * _number(number or "1")
        require(60 <= seconds <= 31536000, "请设置 1 分钟至 365 天之间的执行间隔")
        return {"kind": "interval", "seconds": seconds}
    text, offset, zone, tz = _zone(text, offset, zone, warnings)
    clock = _clock(text)
    if dates:
        return _once(dates[0], clock, tz)
    if not clock:
        questions.append(_TIME)
    trigger = {"kind": "weekly" if weekly else "daily", "time": clock, "offset": offset}
    if zone:
        trigger["zone"] = zone
    if weekly:
        trigger["days"] = days
        if not days:
            questions.append("请选择每周执行的星期几")
        if "工作日" in text:
            warnings.append("工作日按周一至周五计算，不自动识别节假日和调休。")
    return trigger
