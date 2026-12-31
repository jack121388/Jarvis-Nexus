"""Three desktop panoramas drawn at the same pitch as the original office."""

from contextlib import contextmanager
from math import sin
from random import Random

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QLinearGradient

from .horizon import _window


@contextmanager
def _landmark(d, x, baseline, width, bay):
    """Leave the shelf free for the board, file jacket and real devices."""
    d.p.save()
    if bay:
        # The view rail can be on either side. The caller has put the wider
        # end of the window at the origin, independently of the device order.
        scale = min(1., max(.35, (bay - 16) / width))
        d.p.translate((bay + 8) // 2, baseline)
        d.p.scale(scale, scale)
        d.p.translate(-x, -baseline)
    try:
        yield
    finally:
        d.p.restore()


def _ledge(d, w, dark, mid, highlight):
    d.rail(w, 88, (2, dark), (2, highlight), (4, mid), (2, dark), (4, mid), (2, dark))
    for x in range(8, w, 36):
        d(x, 93, 2, 2, dark)
        d(x, 93, 1, 1, highlight)
        d(x + 5, 98, 24, 1, highlight)


def _telescope(d, x, y):
    d.oval(x - 33, y - 7, 70, 14, "#60122345")
    for dx in (-20, 0, 20):
        d.poly("#243454", (x - 4, y - 42), (x + 4, y - 42),
               (x + dx + 3, y), (x + dx - 3, y))
        d(x + dx - 3, y - 3, 6, 3, "#efb877")
    d.oval(x - 8, y - 49, 16, 15, "#643e4c")
    d.oval(x - 5, y - 47, 10, 10, "#f7ce7f")
    d.poly("#1b355c", (x - 30, y - 41), (x + 25, y - 78),
           (x + 36, y - 58), (x - 23, y - 31))
    d.poly("#86a7c1", (x - 19, y - 46), (x + 24, y - 75),
           (x + 32, y - 59), (x - 13, y - 39))
    d.poly("#e1f6ef", (x - 19, y - 46), (x + 24, y - 75),
           (x + 27, y - 70), (x - 17, y - 43))
    d.oval(x + 21, y - 77, 15, 19, "#f3b96c")
    d.oval(x + 25, y - 75, 11, 16, "#305476")
    d.oval(x + 28, y - 72, 5, 8, "#55f4eb")


@_window
def aurora(d, w, h, bay=0):
    rng = Random(735)
    d.sky(w, "#0d1644", "#1c3c78", "#3696b0", "#ffadbd")
    # Each glow has its own undulating, sharply defined lower edge.
    for offset, color in ((0, "#c991ff"), (27, "#54ffe3")):
        for x in range(0, w, 3):
            wave = sin((x + offset) / 42) + .42 * sin((x + offset) / 16)
            low = round(31 + offset / 2 + 13 * wave)
            light = QLinearGradient(0, low - rng.randrange(24, 51), 0, low)
            light.setColorAt(0, Qt.transparent)
            ink = QColor(color)
            ink.setAlpha(rng.randrange(120, 213))
            light.setColorAt(.92, ink)
            light.setColorAt(1, Qt.transparent)
            d.p.fillRect(x, 0, 3, low, light)
    for _ in range(w // 4):
        d(rng.randrange(w), rng.randrange(55), 1, 1, "#ccf5ff")
    for y, tint, snow in ((70, "#3e6794", "#bedff4"), (80, "#213967", "#749fca")):
        for x in range(-30, w + 50, 56):
            top = y - rng.randrange(13, 40)
            d.poly(tint, (x - 62, y), (x, top), (x + 44, y))
            d.poly(snow, (x - 62, y), (x, top), (x - 11, top + 12),
                   (x - 19, top + 11), (x - 26, top + 18))
    d(0, 70, w, 18, "#285888")
    for _ in range(w // 3):
        d(rng.randrange(w), rng.randrange(70, 88), rng.randrange(2, 21), 1,
          rng.choice(("#66afefff", "#722997bc", "#8d6bffda")))
    x = w // 3
    with _landmark(d, x, 78, 94, bay):
        _dome(d, x)
    for side in (0, w - 15):
        d(side, 0, 15, 89, "#1e2b53")
        d(side + 5, 0, 4, 89, "#49b7bb")
    _ledge(d, w, "#1a294c", "#405b79", "#8df9e3")
    _telescope(d, 43, h - 14)


def _dome(d, x):
    d.oval(x - 70, 74, 140, 30, "#13294e")
    d.oval(x - 65, 74, 131, 12, "#bedff4")
    # A split metal observatory dome with a golden slit and a telescope.
    d.oval(x - 30, 24, 60, 60, "#203353")
    d.oval(x - 28, 26, 56, 55, "#547097")
    d.oval(x - 27, 26, 47, 55, "#97c3de")
    d.oval(x - 24, 28, 35, 45, "#e7ffff")
    d.poly("#203353", (x + 2, 25), (x + 15, 28), (x + 24, 56), (x + 9, 56))
    d.poly("#3b567c", (x + 11, 43), (x + 37, 19), (x + 45, 28), (x + 18, 52))
    d.poly("#ffc581", (x + 36, 19), (x + 40, 16), (x + 48, 26), (x + 44, 29))
    d(x - 38, 53, 76, 24, "#223859")
    d(x - 33, 56, 66, 18, "#527097")
    d(x - 37, 53, 74, 2, "#d3ffff")
    for dx in range(-29, 30, 8):
        d(x + dx, 60, 4, 7, "#ffcb79")
        d(x + dx, 60, 4, 2, "#fff9b0")


def _cloud(d, x, y):
    for dx, r in ((-24, 8), (-10, 14), (2, 17), (15, 11), (24, 7)):
        d.oval(x + dx - r, y - r, r * 2, r + 7, "#ffefd3")
    d(x - 31, y + 2, 63, 4, "#ffdbbc")
    d(x - 28, y + 6, 53, 2, "#ffa986")


def _balloon(d, x, y, r):
    d.oval(x - r, y - r, 2 * r, 2 * r, "#af4146")
    d.oval(x - r + 1, y - r + 1, 2 * r - 3, 2 * r - 3, "#fa7151")
    d.oval(x - r // 2, y - r + 1, r, 2 * r - 2, "#fff2bc")
    d(x - 1, y - r + 1, 2, 2 * r - 2, "#fe9b56")
    for dx in (-3, 3):
        d(x + dx, y + r - 1, 1, 7, "#8a5251")
    d(x - 4, y + r + 4, 9, 5, "#7b4440")
    d(x - 3, y + r + 4, 7, 2, "#ffbc61")


@_window
def airship(d, w, h, bay=0):
    rng = Random(452)
    d.sky(w, "#4196bf", "#8cd9d8", "#ffe6bd", "#ed8e78")
    x = w * 2 // 3 if bay else w // 3
    for r, color in ((29, "#38fffcc8"), (23, "#64fff6b8"), (18, "#fffccb")):
        d.oval(x - r, 32 - r, r * 2, r * 2, color)
    for u in range(-12, w, 62):
        _cloud(d, u, rng.randrange(53, 86))
    for u, v, radius in ((w // 3 if bay else 33, 22, 9), (x + 34, 42, 11), (x - 25, 54, 7),
                         (w - 29, 31, 14)):
        _balloon(d, u, v, radius)
    x = w * 2 // 3
    with _landmark(d, x, 56, 146, bay):
        _zeppelin(d, x)
    for u in range(5, w, 91):
        d(u, 75, 6, 13, "#783c3a")
        d(u + 1, 75, 3, 13, "#dd8a48")
        d(u - 1, 73, 8, 3, "#ffe69a")
    d(0, 77, w, 2, "#b65a34")
    _ledge(d, w, "#623144", "#a65439", "#ffd477")
    for u in (14, w - 68):
        y = h - 53
        d.oval(u - 4, y + 27, 61, 17, "#64361443")
        d(u + 18, y - 6, 16, 8, "#65333b")
        d(u, y, 52, 37, "#693843")
        d(u + 2, y + 2, 48, 31, "#b95742")
        d(u + 2, y + 3, 48, 7, "#eb8c45")
        for dx in (8, 38):
            d(u + dx, y, 6, 35, "#ffdb8b")
            d(u + dx + 1, y + 11, 4, 5, "#774741")


def _zeppelin(d, x):
    d.poly("#9f4942", (x + 33, 33), (x + 62, 13), (x + 66, 13),
           (x + 62, 34), (x + 68, 55), (x + 49, 49))
    d(x - 28, 46, 2, 15, "#6b4550")
    d(x + 19, 46, 2, 15, "#6b4550")
    d.poly("#68394a", (x - 35, 57), (x + 30, 57), (x + 22, 69), (x - 25, 69))
    d(x - 29, 59, 53, 5, "#b75c3a")
    for dx in range(-24, 23, 7):
        d(x + dx, 59, 4, 4, "#fff4b3")
    for dx, dy, width, height, ink in ((-57, 10, 114, 44, "#844350"), (-56, 11, 111, 41, "#ca5f41"),
                                         (-56, 11, 110, 35, "#ffad4f"), (-54, 11, 107, 24, "#ffdc80"),
                                         (-45, 12, 81, 12, "#fffbcb")):
        d.oval(x + dx, dy, width, height, ink)
    for dx in (-34, -16, 5, 27, 43):
        cut = dx * dx // 130
        d(x + dx, 11 + cut, 2, 41 - cut * 2, "#a0a45544")
    d(x - 56, 32, 112, 3, "#ae4f39")
    d(x - 56, 32, 112, 1, "#fff9c2")
    d.oval(x - 11, 24, 21, 20, "#8e4e48")
    d.oval(x - 9, 26, 17, 16, "#fff9c2")
    d.poly("#397e94", (x - 7, 34), (x - 1, 27), (x + 5, 34), (x - 1, 40))
    d(x + 53, 32, 13, 3, "#825348")
    d.oval(x + 65, 25, 4, 16, "#fffbcf")


def _lantern(d, x, y):
    d.oval(x - 12, y - 11, 24, 23, "#54ff8c44")
    d.oval(x - 7, y - 7, 14, 15, "#ff5747")
    d.oval(x - 4, y - 7, 8, 14, "#ffad46")
    d(x - 1, y - 5, 2, 10, "#ffef9c")
    for dy in (-8, 7):
        d(x - 4, y + dy, 8, 2, "#643046")
    d(x - 1, y + 9, 2, 6, "#ffba56")


@_window
def canal(d, w, h, bay=0):
    rng = Random(418)
    d.sky(w, "#271947", "#8d4578", "#f17b74", "#ffed9b")
    x = w * 2 // 3
    for r, tint in ((28, "#33ffb66b"), (22, "#67ffb88d"), (16, "#ffdc94"), (15, "#fff5bf")):
        d.oval(x - r, 30 - r, 2 * r, 2 * r, tint)
    for u in range(0, w, 27):
        y = rng.randrange(5, 42)
        d(u, y, rng.randrange(5, 53), 1, "#6effbe9d")
    for u in range(-22, w + 22, 44):
        y = rng.randrange(42, 53)
        d(u - 16, y, 34, 68 - y, "#79354f")
        d.poly("#482347", (u - 29, y - 5), (u - 20, y - 4), (u, y - 14),
               (u + 17, y - 4), (u + 24, y - 5), (u + 20, y + 2), (u - 23, y + 2))
        for dx in (-13, -3, 7):
            d(u + dx, y + 4, 6, 7, "#ff9762")
            d(u + dx, y + 4, 6, 2, "#ffe58b")
    x = (bay + 8) // 2 if bay else w // 3
    with _landmark(d, x, 65, 94, bay):
        _pagoda(d, x)
    d(0, 65, w, 23, "#382b65")
    for _ in range(w):
        u = rng.randrange(w)
        hot = abs(u - x) < 26 or abs(u - w * 2 // 3) < 14
        d(u, rng.randrange(66, 88), rng.randrange(2, 13), 1,
          rng.choice(("#f57f61", "#ffd975") if hot else ("#9c537f", "#5e487e", "#cf625d")))
    x = w * 2 // 3
    d.oval(x - 70, 48, 140, 55, "#452445")
    d.oval(x - 53, 59, 106, 51, "#382b65")
    d(x - 38, 50, 76, 2, "#f59857")
    for dx in (-56, -34, 34, 56):
        y = 41 + dx * dx // 335
        d(x + dx, y, 3, 12, "#572247")
        d(x + dx - 1, y - 3, 5, 4, "#ffe47f")
    d.poly("#2a1837", (x - 31, 71), (x - 13, 75), (x + 16, 75),
           (x + 30, 71), (x + 17, 80), (x - 21, 80))
    d(x - 8, 62, 2, 12, "#37204b")
    d(x - 12, 61, 11, 3, "#ffb55c")
    for side in (4, w - 15):
        d(side, 0, 11, 89, "#431d39")
        d(side + 1, 0, 3, 89, "#a13f48")
    for u in range(20 if bay else 29, w, 95):
        y = rng.randrange(12, 28)
        d(u, 0, 1, y, "#4a2542")
        _lantern(d, u, y)
    _ledge(d, w, "#361b3c", "#853949", "#ed9961")
    for x in (31, w - 33):
        y = h - 62
        d.oval(x - 24, y + 38, 52, 12, "#701f1739")
        d(x - 15, y, 30, 44, "#3b1e37")
        d(x - 11, y + 5, 22, 30, "#ff8051")
        d(x - 8, y + 6, 16, 26, "#ffce70")
        for dx in (-6, 5):
            d(x + dx, y + 3, 2, 32, "#bd5243")
        d.poly("#341c39", (x - 21, y + 3), (x, y - 10), (x + 21, y + 3))
        d(x - 19, y + 38, 38, 6, "#863851")


def _pagoda(d, x):
    d(x - 1, 2, 2, 14, "#ffcf82")
    for i in range(3):
        y, r = 21 + i * 16, 18 + i * 7
        d(x - r + 4, y, r * 2 - 8, 16, "#893550")
        for dx in range(-r + 7, r - 8, 6):
            d(x + dx, y + 3, 4, 9, "#ffca6b")
            d(x + dx, y + 7, 4, 1, "#c45e4b")
        d.poly("#321d42", (x - r - 12, y - 7), (x - r - 3, y - 5), (x - 9, y - 10),
               (x, y - 17), (x + 9, y - 10), (x + r + 3, y - 5), (x + r + 12, y - 7),
               (x + r, y + 2), (x - r, y + 2))
        d(x - r, y + 1, r * 2, 1, "#ffb45d")
