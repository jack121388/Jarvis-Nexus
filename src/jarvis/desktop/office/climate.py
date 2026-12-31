"""Optional, local visual effects for the office. No weather or location service."""

from datetime import datetime
from math import floor, sin

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QLinearGradient, QRadialGradient

from .horizon import _Band


def phases(options, now=None):
    """Clock modes use local civil time and northern calendar seasons."""
    light, season = options.lighting, options.season
    if "auto" in (light, season):
        now = now or datetime.now()
        if light == "auto":
            light = ("dawn" if 5 <= now.hour < 8 else "day" if 8 <= now.hour < 17
                     else "dusk" if 17 <= now.hour < 20 else "night")
        if season == "auto":
            season = ("winter", "spring", "summer", "autumn")[(now.month % 12) // 3]
    return light, season


_LIGHT = {
    "dawn": ("#73ffb5ac", "#42ffe5b3", "#326d6ec1"),
    "day": ("#4eedffff", "#37ffffda", "#20ffd387"),
    "dusk": ("#82924f90", "#7aff9551", "#54543158"),
    "night": ("#b209153f", "#8012234d", "#a01b1e4b"),
}
_SEASON = {
    "spring": ("#23ffb2c4", "#e7628a", "#ffd4e0"),
    "summer": ("#2baad95c", "#23864e", "#b7ea73"),
    "autumn": ("#39ff963f", "#bc482c", "#ffbc3e"),
    "winter": ("#40b8e7ff", "#78bbeb", "#ffffff"),
}


def _glow(p, x, y, r, tint):
    glow = QRadialGradient(x, y, r)
    glow.setColorAt(0, QColor(tint))
    glow.setColorAt(1, Qt.transparent)
    p.fillRect(x - r, y - r, 2 * r, 2 * r, glow)


def _leaves(d, w, season):
    _, base, tip = _SEASON[season]
    # Sprigs frame the window. Match them with a few scattered floor details.
    for i in range(w // 36):
        x = 5 + (i * 73) % w
        y = (i * 31) % 9
        d(x, y, 7, 3, base)
        d(x + 2, y + 2, 5, 3, tip)
        d(x + 7, y + 5, 2, 2, base)
        y = 105 + (i * 97) % 34
        d(x, y, 4, 2, base)
        d(x + 1, y - 1, 4, 2, tip)
    if season == "winter":
        for x in range(0, w, 7):
            d(x, 86, 7, 2 + x % 3, "#caefff")
            d(x, 86, 7, 2, tip)
            d(x + 1, 89, 2, x % 8, tip)


def _decor(d, w, kind, season):
    if kind == "plants":
        _, shade, tip = _SEASON.get(season, _SEASON["summer"])
        for left in (0, w - 55):
            for n in range(4):
                x = left + n * 13 + 7
                length = 25 + (n * 31 + left) % 41
                d(x, 0, 2, length, "#365948")
                for k in range(6, length, 7):
                    u = x + (1 if k % 2 else -5)
                    d(u, k - 1, 6, 6, "#5131214a")
                    d(u, k - 2, 6, 5, shade)
                    d(u + 1, k - 3, 4, 3, tip)
                    d(u + 2, k + 3, 2, 2, shade)
    elif kind in ("lights", "pennants"):
        for x in range(0, w, 3):
            y = 3 + round(11 * abs(sin(x / 51)))
            d(x, y, 3, 2, "#502c40")
            if x % 18:
                continue
            if kind == "lights":
                d(x, y + 1, 2, 4, "#563246")
                _glow(d.p, x + 1, y + 7, 15, "#caffb93c")
                d(x - 2, y + 4, 6, 6, "#ffb240")
                d(x - 1, y + 4, 4, 5, "#fff5a9")
                d(x, y + 5, 2, 2, "#ffffff")
            else:
                ink = ("#e56758", "#ffd56f", "#56c9bb", "#658acb")[x // 18 % 4]
                d.poly("#81492246", (x - 6, y + 3), (x + 6, y + 3), (x, y + 17))
                d.poly(ink, (x - 6, y + 1), (x + 6, y + 1), (x, y + 15))
                d(x - 4, y + 3, 8, 2, "#83ffffdd")


def finish_room(p, w, h, boss, rugs, work_height, statuses, light, season, decor):
    """Paint the cached layer only. No effects tint text, people or devices."""
    if season in _SEASON:
        p.fillRect(0, 0, w, h, QColor(_SEASON[season][0]))
    if light in _LIGHT:
        cast = QLinearGradient(0, 0, 0, work_height)
        for stop, tone in zip((0, .3, 1), _LIGHT[light]):
            cast.setColorAt(stop, QColor(tone))
        p.fillRect(0, 0, w, h, cast)
        if light in ("dusk", "night"):
            _glow(p, boss, work_height - 53, 155, "#98ffad62")
            for center, width, *_ in rugs:
                _glow(p, center, 120, min(184, width), "#74ffb657")
    if season != "scene" or decor != "scene":
        p.save()
        p.setPen(Qt.NoPen)
        span = min(w, 3600)
        p.scale(w / span, 1)
        if season in _SEASON:
            _leaves(_Band(p), span, season)
        _decor(_Band(p), span, decor, season)
        p.restore()
    for (center, width, *_), status in zip(rugs, statuses):
        if status == "offline":
            p.fillRect(center - width // 2, 109, width, work_height - 232, QColor("#541c2846"))
        elif status == "overloaded":
            p.fillRect(center - width // 2, 109, width, 3, QColor("#ffbd58"))
            p.fillRect(center - width // 2, work_height - 126, width, 3, QColor("#ffbd58"))


def weather(p, w, t, kind):
    """A selected effect in the window band, driven by the existing room clock."""
    if kind == "mist":
        for i in range(min(24, w // 76)):
            x = floor((i * 109 + 7 * t) % (w + 246)) - 123
            y = 32 + round(14 * sin(i * 1.2 + t * .32))
            p.save()
            p.scale(1, .22)
            _glow(p, x, round(y / .22), 114, "#95e9f8ff")
            p.restore()
    elif kind in ("rain", "snow"):
        rain = kind == "rain"
        p.fillRect(0, 0, w, 88, QColor("#342c496a" if rain else "#24e1efff"))
        bright, dim = QColor("#dcffffef"), QColor("#89d2faff")
        for i in range(min(180, w // 8)):
            speed = .7 + (i % 5) * .14
            x = floor((i * 101 + (-19 * t if rain else 5 * t + 4 * sin(t + i)) * speed) % w)
            y = floor((i * 41 + (74 if rain else 14) * speed * t) % 82)
            if rain:
                p.fillRect(x, y, 1, 3, dim)
                p.fillRect(x - 1, y + 3, 1, 3, dim)
            elif i % 5:
                p.fillRect(x, y, 2, 2, bright if i % 2 else dim)
            else:
                p.fillRect(x, y + 1, 3, 1, bright)
                p.fillRect(x + 1, y, 1, 3, bright)
