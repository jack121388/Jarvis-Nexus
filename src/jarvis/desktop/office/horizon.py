"""Responsive station windows, aquarium glass and a rainy city roof."""

from functools import lru_cache, wraps
from math import cos, pi, sin
from random import Random

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPolygon


@lru_cache(maxsize=256)
def _ink(value):
    return QColor(value)


class _Band:
    """Solid pixels and stepped outlines, in logical room coordinates."""

    def __init__(self, painter):
        self.p = painter

    def __call__(self, x, y, w, h, value):
        self.p.fillRect(x, y, w, h, _ink(value))

    def sky(self, w, *colors):
        light = QLinearGradient(0, 0, 0, 95)
        for i, tone in enumerate(colors):
            light.setColorAt(i / (len(colors) - 1), _ink(tone))
        self.p.fillRect(0, 0, w, 104, light)

    def poly(self, tone, *points):
        self.p.setBrush(_ink(tone))
        self.p.drawPolygon(QPolygon([QPoint(x, y) for x, y in points]))

    def oval(self, x, y, w, h, tone):
        self.p.setBrush(_ink(tone))
        self.p.drawEllipse(x, y, w, h)

    def rail(self, w, y, *stripes):
        for height, tone in stripes:
            self(0, y, w, height, tone)
            y += height


def _window(draw):
    @wraps(draw)
    def paint(p, w, h, *details):
        p.save()
        try:
            p.setPen(Qt.NoPen)
            # When the viewport collapses vertically the world can span
            # millions of logical units. Bound subpixel detail in that case.
            span = min(w, 3600)
            p.scale(w / span, 1)
            p.setClipRect(0, 0, span, h, Qt.IntersectClip)
            draw(_Band(p), span, h, *details)
        finally:
            p.restore()

    return paint


def _rings(d, x, y, front):
    # Occlude the far arc behind the planet. A shared tilt joins both ends.
    def arc(radius):
        points = []
        for i in range(41):
            a = i * pi / 40
            dx = round(radius * cos(a))
            dy = round(radius * .24 * sin(a)) * (1 if front else -1)
            points.append((x + dx, y + dy - dx // 4))
        return points
    for outer, inner, tint in ((73, 72, "#ffd9ab"), (70, 66, "#ffac94"),
                               (66, 63, "#fff1bd"), (61, 58, "#ea80a2")):
        d.poly(tint, *arc(outer), *reversed(arc(inner)))


@_window
def orbit(d, w, h):
    rng = Random(315)
    d.sky(w, "#101633", "#262865", "#38368b", "#8051a3")
    for x in range(0, w, 19):
        y = round(44 + 18 * sin(x / 91)) + rng.randrange(-5, 6)
        d.oval(x - 55, y - 16, 117, 33, "#114aafff")
        d.oval(x - 42, y - 5, 61, 14, "#1451dafe")
    for i in range(w // 3):
        x, y = rng.randrange(w), rng.randrange(88)
        if i % 17 == 0:
            d.oval(x - 4, y - 4, 9, 9, "#22e3fcff")
            d(x - 2, y, 5, 1, "#8ab8ff")
            d(x, y - 3, 1, 7, "#abefff")
        d(x, y, 1 + (i % 7 == 0), 1, rng.choice(("#7581bd", "#f2f6ff", "#95daff")))

    x = w // 3
    d.oval(x - 39, 7, 78, 78, "#26fd81a4")
    _rings(d, x, 46, False)
    d.oval(x - 35, 11, 70, 70, "#ffcaaf")
    d.oval(x - 33, 13, 68, 68, "#f58695")
    d.oval(x - 29, 17, 64, 64, "#c35ca2")
    d.oval(x - 22, 24, 56, 56, "#874c9d")
    # Broken latitudes catch the light on the gas giant's day side.
    for dx, y, length in ((-21, 20, 32), (-29, 29, 48), (-30, 32, 19), (-29, 57, 45), (-20, 67, 27)):
        d.poly("#77ffd097", (x + dx, y), (x + dx + length, y - 4),
               (x + dx + length - 4, y - 1), (x + dx + 2, y + 2))
    d.oval(x - 15, 28, 10, 4, "#ffb5a3")
    _rings(d, x, 46, True)

    # A small communications satellite and a receding moon.
    x = 2 * w // 3
    d.oval(x + 52, 15, 23, 23, "#c1e9ff")
    d.oval(x + 56, 16, 19, 22, "#757bc9")
    d.oval(x + 61, 27, 6, 4, "#5a61af")
    d(x - 24, 55, 48, 2, "#ffcf87")
    for dx in (-27, 9):
        d(x + dx, 49, 19, 14, "#b0c1fa")
        for u in range(3):
            for v in range(2):
                d(x + dx + 1 + u * 6, 50 + v * 6, 5, 5, "#4b64b8")
    d(x - 5, 48, 10, 16, "#583f78")
    d(x - 5, 48, 8, 13, "#fcc56c")
    d(x - 3, 50, 4, 5, "#fff5d8")
    d.poly("#d3ecff", (x - 8, 41), (x, 48), (x + 8, 41))
    d(x - 1, 39, 2, 5, "#ff9c95")

    # The hull follows the glass around both corners.
    d.rail(w, 86, (4, "#111b3e"), (2, "#98ccdc"), (3, "#6583a4"),
           (6, "#3b5379"), (3, "#182843"))
    for side in (1, -1):
        def rim(inset, color):
            top = [(0, 0), (78, 0), (52, 5), (38, 13), (27, 27), (23, 39)]
            profile = top + [(u, 88 - v) for u, v in reversed(top)]
            d.poly(color, *((side * (u - inset) + (w if side < 0 else 0), v) for u, v in profile))
        for inset, tone in ((0, "#151c40"), (3, "#62e7ff"), (5, "#36749a"), (9, "#243560")):
            rim(inset, tone)
        x = 4 if side == 1 else w - 11
        for y in (8, 21, 60, 73):
            d(x, y, 7, 9, "#417495")
            d(x + 1, y + 1, 5, 6, "#bbfcff")
    for x in range(28, w - 40, 82):
        d(x, 96, 42, 4, "#15264c")
        d(x + 1, 97, 40, 2, "#7cf9ff")
        for i in range(3):
            d(x + 51 + 4 * i, 96, 2, 4, "#8ca6c7")

    # Service robot on a charging puck.
    y = h - 76
    d.oval(7, y + 55, 63, 12, "#7211294e")
    d.oval(10, y + 51, 56, 12, "#26344d")
    d.oval(11, y + 49, 54, 10, "#68e3ef")
    d(23, y + 30, 30, 25, "#273a65")
    d(25, y + 31, 26, 18, "#d6ecfb")
    d(33, y + 40, 11, 4, "#3897a6")
    d(34, y + 41, 8, 2, "#8bffff")
    for x in (15, 53):
        d(x, y + 35, 8, 13, "#708aac")
        d(x, y + 35, 7, 9, "#effcff")
    d(38, y, 2, 12, "#587491")
    d.oval(36, y, 6, 6, "#ffb16a")
    d.oval(15, y + 8, 46, 29, "#7198b6")
    d.oval(16, y + 7, 44, 27, "#ecfaff")
    d.oval(22, y + 13, 35, 18, "#202e56")
    for x in (32, 45):
        d(x, y + 18, 3, 8, "#6cfcff")
    x = w - 68
    d.oval(x - 6, h - 21, 65, 12, "#6e162551")
    d(x, h - 59, 53, 45, "#202d50")
    for i in range(3):
        u = x + i * 16 + 4
        d(u, h - 65, 12, 48, "#577495")
        d(u + 1, h - 54, 10, 29, "#0099af")
        d(u + 2, h - 51, 7, 24, "#77fff0")
        d(u + 3, h - 50, 2, 20, "#edfffd")
        d(u + 2, h - 66, 8, 4, "#b9dcef")
    for y in (h - 59, h - 22):
        d(x - 1, y, 55, 6, "#718aaa")
        d(x - 1, y, 53, 2, "#bad3ea")


def _coral(d, x, y, stalk, tips):
    for offset, length, side in ((-8, 15, -1), (0, 25, -1), (5, 17, 1), (11, 11, 1)):
        a = x + offset
        d(min(a, x), y - 5, abs(offset) + 3, 4, stalk)
        d(a, y - length, 4, length - 2, stalk)
        d(a, y - length, 2, length - 5, tips)
        d(a - 1, y - length - 1, 5, 3, tips)
        b = a + side * 5
        d(min(a, b), y - length + 5, 8, 3, stalk)
        d(b, y - length + 1, 3, 6, tips)
    d.oval(x - 14, y - 6, 32, 9, "#26476e")
    d.oval(x - 10, y - 7, 13, 5, "#508a9c")


def _shark(d, x):
    # A broad, spotted body with the tail bent up into a shaft of light.
    d.poly("#135077", (x + 60, 56), (x + 80, 40), (x + 85, 32), (x + 87, 37),
           (x + 78, 56), (x + 80, 68), (x + 88, 77), (x + 78, 74), (x + 61, 64))
    d.poly("#10476c", (x - 43, 65), (x - 29, 78), (x - 13, 79), (x - 25, 65))
    d.poly("#1a5a80", (x - 24, 44), (x - 4, 28), (x + 1, 26), (x + 3, 36),
           (x + 10, 46), (x + 37, 51), (x + 43, 44), (x + 46, 53), (x + 65, 57),
           (x + 70, 62), (x + 33, 65), (x + 7, 71), (x - 27, 75), (x - 59, 71),
           (x - 74, 66), (x - 77, 60), (x - 75, 54), (x - 64, 48), (x - 42, 44))
    d.poly("#3186a5", (x - 75, 55), (x - 64, 48), (x - 42, 44), (x - 23, 43),
           (x - 4, 28), (x - 12, 43), (x + 40, 53), (x + 65, 57), (x + 20, 55),
           (x - 22, 51), (x - 57, 52))
    d.poly("#a0ddd8", (x - 74, 64), (x - 55, 66), (x - 29, 69), (x + 26, 66),
           (x - 27, 75), (x - 59, 71), (x - 74, 66))
    d.poly("#11426a", (x - 29, 62), (x - 8, 80), (x + 5, 84), (x + 10, 83), (x - 7, 64))
    d(x - 75, 60, 14, 2, "#09294d")
    d(x - 63, 57, 4, 4, "#0b2b4d")
    d(x - 63, 57, 2, 2, "#c3fff7")
    for u in range(-58, 40, 6):
        y = 46 + (u + 24) ** 2 // 520
        for row in range(3 if u < 24 else 1):
            d(x + u + row % 2 * 2, y + row * 5, 2, 2, "#78d3cc")
    for i in range(4):
        d(x - 46 + i * 3, 58, 1, 7, "#0c4263")


@_window
def reef(d, w, h):
    rng = Random(214)
    d.sky(w, "#7cfaeb", "#25b7cf", "#137eb4", "#13396c")
    for x in range(-43, w, 108):
        inset = rng.randrange(24)
        for u, length in ((x + inset, 25), (x + inset + 30, 7)):
            d.poly("#33ecfff6", (u, 0), (u + length, 0), (u + length - 29, 90), (u - 43, 90))
    for i in range(w // 7):
        d(rng.randrange(w), rng.randrange(3, 18), rng.randrange(4, 32), 1, "#6dd2fff8")
    for x in range(12, w, 19):
        peak = rng.randrange(53, 84)
        d.poly("#70295497", (x - 28, 92), (x - 7, peak), (x + 4, peak - 3), (x + 18, 85),
               (x + 37, 92))
        for stem in (0, 6, 12):
            d(x + stem, peak, 3, 90 - peak, "#81396ba1")
            d.oval(x + stem - 4, peak - 4, 11, 6, "#623975a1")
    # Sweeping schools of striped butterflyfish.
    for x in range(56, w - 20, 27):
        y = round(46 + 14 * sin(x / 35)) + rng.randrange(-6, 7)
        size = rng.randrange(3, 7)
        d.poly("#ffb54b", (x, y), (x - size, y - size), (x - size, y + size))
        d.oval(x - 1, y - size, 3 * size, 2 * size, "#ff973f")
        d(x + size // 2, y - size + 1, 2, 2 * size - 2, "#ffffd7")
        d(x + size + 1, y - size, 2, 2 * size, "#ffedbc")
        d(x + size * 2, y - 2, 2, 2, "#10365d")
    _shark(d, w * 3 // 5)
    for x in range(22, w, 36):
        if abs(x - w * 3 // 5) < 98:
            continue
        d.oval(x - 30, 72, 63, 29, "#1e4776")
        for n in range(9):
            a = x + rng.randrange(-19, 20)
            y = rng.randrange(55, 78)
            d.poly(rng.choice(("#136777", "#18a79c", "#4ad6bc")),
                   (a - 4, 86), (a + n - 6, y + 2), (a + 3, y), (a + 3, 86))
        if x % 72 == 22:
            _coral(d, x, 86, "#b24a7b", "#ff9079")
    d.rail(w, 87, (3, "#173757"), (2, "#61dbe1"), (4, "#2b788e"),
           (5, "#1a4d70"), (3, "#162f55"))
    for x in range(22, w, 80):
        d(x, 96, 47, 2, "#83ecf0")
        d(x + 55, 95, 4, 4, "#82a7b8")
    for x in (0, w - 23):
        d(x, 0, 23, 93, "#162e56")
        d(x + 2, 0, 19, 91, "#296486")
        d(x + 5, 0, 13, 86, "#4d9eae")
        for y in range(4, 86, 21):
            d(x + 6, y, 11, 16, "#126181")
            d(x + 8, y + 2, 7, 12, "#73fff1")
    # Brass diving helmet and a coral garden in a specimen tank.
    y = h - 73
    d.oval(8, y + 48, 64, 16, "#790e345b")
    d(16, y + 39, 49, 16, "#764843")
    d(18, y + 40, 45, 10, "#d08245")
    d(10, y + 20, 59, 16, "#73354b")
    d.oval(13, y, 53, 53, "#74424a")
    d.oval(15, y + 1, 49, 47, "#da8d4f")
    d.oval(18, y + 2, 42, 35, "#ffe393")
    for margin, tint in ((0, "#9e5b45"), (3, "#ffbb60"), (6, "#0f2a50"), (8, "#22678a")):
        d.oval(24 + margin, y + 8 + margin, 38 - 2 * margin, 38 - 2 * margin, tint)
    for u in (0, 8, 16):
        d(34 + u, y + 17, 2, 21, "#de9853")
        d(32, y + 18 + u, 22, 2, "#de9853")
    x = w - 74
    d.oval(x, y + 49, 68, 14, "#6012234a")
    d(x + 4, y - 4, 60, 57, "#162b57")
    d(x + 6, y - 2, 56, 49, "#227a96")
    for u, v in ((12, 9), (34, 7), (38, 19), (47, 11), (25, 3)):
        d(x + u, y + v, 2, 2, "#b9f5ff")
    _coral(d, x + 23, y + 41, "#b45070", "#ffae87")
    _coral(d, x + 43, y + 42, "#7347b2", "#efa9ff")
    d(x + 9, y, 4, 44, "#85befff8")
    for v in (y - 6, y + 45):
        d(x + 2, v, 64, 8, "#244463")
        d(x + 2, v, 64, 2, "#72ccde")


@_window
def neon(d, w, h):
    d.sky(w, "#211248", "#71318e", "#d95098", "#ffa39b")
    rng = Random(802)
    x = w // 3
    for r, light in ((32, "#2aff7dc4"), (26, "#44ff86b3"), (21, "#ffb6bd"), (20, "#ffdfa3")):
        d.oval(x - r, 36 - r, 2 * r, 2 * r, light)
    for i in range(w // 16):
        d(rng.randrange(w), rng.randrange(6, 49), rng.randrange(10, 76), 1 + i % 3, "#46e589ca")

    # Mist softens the distant roofs. Each block has its own lit facade.
    for depth, wall, face in ((0, "#844098", "#a452a1"), (1, "#4c347d", "#6a3d90"),
                              (2, "#252453", "#393170")):
        x = -5
        while x < w:
            width = rng.randrange(13, 31) + depth * 6
            y = rng.randrange(26, 60) + depth * 6
            if abs(x + width // 2 - w // 3) < 50:
                y = max(y, 53 + depth * 7)
            d(x, y, width, 89 - y, wall)
            d(x + 1, y, width // 3, 89 - y, face)
            d(x + 3, y - 4, width // 2, 5, wall)
            d(x + 5, y - 9, 1, 8, wall)
            if not depth:
                d(x, y + 4, width - 1, 2, "#c362af")
            else:
                accent = rng.choice(("#a68afc", "#4de4ff", "#ff77c4", "#ffd985"))
                d(x + 5, y - 10, 2, 2, "#ff6db0")
                d(x, y, width - 1, 1, accent)
                for row in range(y + 4, 84, 5):
                    for col in range(x + 3, x + width - 3, 7):
                        if rng.randrange(4) == 0:
                            d(col, row, 4, 2, accent)
                if depth == 2:
                    dx = x + width - 7
                    d(dx, y + 3, 5, 81 - y, "#563478")
                    d(dx + 2, y + 4, 2, 78 - y, accent)
            x += width + rng.randrange(2, 7)

    # A single observation tower above the commuter viaduct.
    x = w * 2 // 3
    d(x - 2, 7, 4, 31, "#382567")
    d.oval(x - 6, 1, 12, 12, "#69ff5bc7")
    d(x - 1, 5, 3, 4, "#fff6d6")
    d.poly("#2c2056", (x - 24, 80), (x - 8, 38), (x + 8, 38), (x + 24, 80))
    for side in (-1, 1):
        u = x + side * 5
        d.poly("#ff4eaf", (u, 40), (u + 2, 40), (u + 17 * side + 2, 80), (u + 17 * side, 80))
        d(u, 39, 1, 41, "#70cdff")
    for y, r in ((22, 10), (32, 22), (49, 15)):
        d.oval(x - r, y, r * 2, 10, "#241846")
        d.oval(x - r, y, r * 2, 6, "#f563bc")
        d(x - r + 2, y + 3, r * 2 - 4, 2, "#ffe8e1")
        d(x - r + 3, y + 7, r * 2 - 6, 1, "#88eaff")
    d.rail(w, 82, (1, "#ff7cc4"), (2, "#942e87"), (5, "#312662"),
           (2, "#5091ce"), (5, "#191736"), (2, "#5c4d86"), (5, "#302652"))
    for x in range(7, w, 25):
        d(x, 84, 15, 2, "#ffb67e" if x % 2 else "#79f5ff")
    d(0, 74, w, 3, "#191634")
    d(0, 74, w, 1, "#c582ed")
    for x in range(12, w, 60):
        d(x, 74, 4, 20, "#191833")
        d(x + 1, 74, 1, 17, "#726497")
        d(x - 3, 94, 10, 4, "#252148")

    # Weathered condenser and illuminated drink dispenser.
    y = h - 62
    d.oval(3, y + 38, 76, 14, "#79151937")
    d(9, y, 63, 45, "#251841")
    d(10, y + 1, 60, 5, "#cb83bb")
    d(10, y + 6, 60, 36, "#736295")
    for r, tone in ((17, "#433862"), (15, "#8f79ac"), (13, "#2b2454")):
        d.oval(31 - r, y + 24 - r, 2 * r, 2 * r, tone)
    for i in range(5):
        a = i * 2 * pi / 5
        d.oval(27 + round(8 * cos(a)), y + 20 + round(8 * sin(a)), 8, 8, "#555089")
        d(51, y + 22 + i * 3, 14, 2, "#41375d")
    d.oval(27, y + 20, 8, 8, "#9980b8")
    d(51, y + 12, 13, 6, "#281a49")
    d(53, y + 14, 8, 2, "#f899f3")
    x, y = w - 64, h - 89
    d.oval(x - 10, y + 69, 71, 14, "#74221c3d")
    d(x, y, 53, 76, "#291d51")
    d(x + 2, y + 2, 48, 70, "#b63982")
    d(x + 2, y + 1, 46, 4, "#ff9dca")
    d(x + 3, y + 4, 39, 65, "#ef4b97")
    d(x + 5, y + 6, 35, 37, "#331f58")
    for v in (y + 8, y + 19, y + 30):
        d(x + 6, v, 33, 10, "#5faee4")
        d(x + 6, v, 33, 2, "#b2ffff")
        for u in range(x + 8, x + 37, 6):
            d(u, v + 3, 4, 7, rng.choice(("#ffcb66", "#f56086", "#7fffff", "#fff4d7")))
            d(u + 1, v + 4, 1, 3, "#fff6d5")
    d(x + 8, y + 58, 29, 8, "#592563")
    d(x + 9, y + 59, 27, 3, "#281e49")
    d(x + 28, y + 45, 11, 8, "#461c53")
    d(x + 30, y + 47, 7, 2, "#7fffd6")
