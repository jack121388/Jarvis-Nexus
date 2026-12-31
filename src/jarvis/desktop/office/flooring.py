"""Floor materials and reflected light beneath the office rugs."""

from random import Random

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QBrush, QColor, QLinearGradient, QPolygon, QRadialGradient


# Tile size, near the windows, at the front, joint and reflected light.
_FLOORS = {
    "sakura": (84, 16, "#f7ce9d", "#d99272", "#774343", "#fff2cd"),
    "forest": (104, 22, "#dba45e", "#ae683d", "#503827", "#ffef99"),
    "snow": (92, 19, "#a47a72", "#744742", "#392532", "#daefff"),
    "coast": (22, 96, "#f7eed1", "#aacec5", "#477885", "#ffffdf"),
    "library": (36, 36, "#685078", "#413255", "#201738", "#c8c5ff"),
    "oasis": (40, 32, "#f3c486", "#d38759", "#8b432e", "#fff5bd"),
    "orbit": (88, 44, "#435d81", "#23304d", "#101632", "#67f5ff"),
    "reef": (54, 36, "#4ca2bc", "#246488", "#103d69", "#acffec"),
    "neon": (64, 28, "#563e75", "#2e2956", "#150d30", "#ee75ff"),
    "aurora": (52, 34, "#377994", "#243559", "#16234b", "#71ffe1"),
    "airship": (98, 20, "#f2c682", "#b9664e", "#70394a", "#fff3b1"),
    "canal": (36, 36, "#914655", "#4d2749", "#311936", "#ffae74"),
}


def _surface(p, key, w, h, tw, th, joint, light):
    seam = QColor(joint)
    seam.setAlpha(87)
    highlight = QColor(light)
    highlight.setAlpha(76)
    grain = QColor(255, 246, 198, 45)
    shade = QColor(43, 20, 48, 30)
    woods = key in ("sakura", "forest", "snow", "coast", "airship")
    tint = (QColor(255, 238, 182, 15), QColor(62, 29, 68, 14))
    for row, y in enumerate(range(0, h, th)):
        # Seeding by row keeps the same joints and grain during a resize.
        rng = Random(189 + 73 * row)
        shift = (row * 37) % tw if woods and key != "coast" else 0
        for col, x in enumerate(range(-shift, w, tw)):
            if rng.randrange(3):
                p.fillRect(x, y, tw, th, tint[rng.randrange(2)])
            p.fillRect(x, y, tw, 1, seam)
            p.fillRect(x, y + 1, tw, 1, highlight)
            p.fillRect(x, y + 1, 1, th - 1, seam)
            if woods:
                for i in range(3):
                    length = rng.randint(6, 28)
                    u, v = rng.randint(3, max(tw, th) - length - 2), rng.randint(3, min(tw, th) - 2)
                    if key == "coast":
                        p.fillRect(x + v, y + u, 1, length, grain if i else shade)
                    else:
                        p.fillRect(x + u, y + v, length, 1, grain if i else shade)
                p.fillRect(x + 3, y + 4, 1, 2, seam)
            elif key in ("library", "canal"):
                for offset in (9, 18, 27):
                    if (row + col) % 2:
                        p.fillRect(x + offset, y + 1, 1, 35, seam)
                    else:
                        p.fillRect(x + 1, y + offset, 35, 1, seam)
                p.fillRect(x - 1, y - 1, 3, 3, QColor("#b6f2be70"))
            elif key == "aurora":
                p.fillRect(x + 3, y + 4, tw - 6, 1, highlight)
                p.fillRect(x + 3, y + 5, 1, th - 9, highlight)
                p.fillRect(x + tw - 5, y + 4, 2, th - 8, shade)
                p.fillRect(x - 2, y - 2, 5, 5, seam)
                p.fillRect(x - 1, y - 1, 3, 3, highlight)
            elif key == "orbit":
                p.fillRect(x + 2, y + 3, tw - 3, 2, shade)
                p.fillRect(x + 5, y + 6, 2, 2, seam)
                p.fillRect(x + tw - 7, y + 6, 2, 2, seam)
                p.fillRect(x + 25, y, 39, 4, seam)
                p.fillRect(x + 28, y + 1, 33, 1, QColor("#a660f6ff"))
                for i in range(3):
                    p.fillRect(x + 7 + i * 4, y + th - 9, 2, 5, seam)
            elif key == "oasis" and (row + col) % 2:
                for r, ink in ((10, seam), (8, highlight), (5, QColor("#622a8a85"))):
                    p.setBrush(ink)
                    p.drawPolygon(QPolygon([QPoint(x + 20 + u, y + 16 + v)
                                            for u, v in ((0, -r), (r, 0), (0, r), (-r, 0))]))
            elif key == "reef":
                p.fillRect(x + 1, y + 2, 2, th - 2, highlight)
                p.fillRect(x + 5, y + 4, 13, 2, grain)
                p.fillRect(x + 5, y + 6, 2, 7, grain)


def _light(p, key, w, h, light):
    rng = Random(514)
    if key == "neon":
        for i, x in enumerate(range(40, w, 147)):
            neon = QColor("#c955dfff" if i % 2 else "#b5ff47b5")
            beam = QLinearGradient(x - 44, 0, x + 44, 0)
            beam.setColorAt(0, Qt.transparent)
            beam.setColorAt(.5, neon)
            beam.setColorAt(1, Qt.transparent)
            p.setOpacity(.35)
            p.fillRect(x - 44, 0, 88, h, QBrush(beam))
            p.setOpacity(.68)
            for y in range(0, h, 9):
                p.fillRect(x + rng.randint(-40, 12), y + rng.randrange(6), rng.randint(3, 32), 1, neon)
        p.setOpacity(1)
    elif key in ("aurora", "canal"):
        for x in range(0, w + 80, 122):
            reflected = QRadialGradient(x, 0, 146)
            ink = QColor(light)
            ink.setAlpha(93 if key == "canal" else 65)
            reflected.setColorAt(0, ink)
            reflected.setColorAt(1, Qt.transparent)
            p.fillRect(x - 146, 0, 292, 146, QBrush(reflected))
    elif key == "snow":
        fire = QRadialGradient(50, 12, 230)
        fire.setColorAt(0, QColor("#c0ff9843"))
        fire.setColorAt(1, Qt.transparent)
        p.fillRect(0, 0, 280, 242, QBrush(fire))
    if key not in ("orbit", "neon"):
        shaft = QLinearGradient(0, 0, 0, min(320, h))
        ink = QColor(light)
        ink.setAlpha(68 if key in ("reef", "coast", "snow") else 50)
        shaft.setColorAt(0, ink)
        shaft.setColorAt(1, Qt.transparent)
        p.setBrush(QBrush(shaft))
        for x in range(-80, w, 182):
            for a, b in ((x, x + 14), (x + 19, x + 87)):
                p.drawPolygon(QPolygon([QPoint(a, 0), QPoint(b, 0), QPoint(b + 132, 320), QPoint(a + 132, 320)]))
    if key in ("forest", "sakura", "reef"):
        for y in range(7, h, 29):
            for x in range(3, w, 64):
                u, v = x + rng.randrange(51), y + rng.randrange(26)
                if key == "forest":
                    for _ in range(4):
                        p.fillRect(u + rng.randrange(21), v + rng.randrange(10),
                                   rng.randint(5, 17), rng.randint(3, 7), QColor("#33fff283"))
                elif key == "sakura":
                    p.fillRect(u, v + 2, 5, 2, QColor("#759d4c46"))
                    p.fillRect(u, v, 4, 3, QColor("#f89ab0"))
                    p.fillRect(u + 2, v - 1, 3, 2, QColor("#fff0ef"))
                else:
                    for i, width in enumerate((8, 12, 7, 4)):
                        p.fillRect(u + i * 6, v + abs(1 - i) * 2, width, 2, QColor("#45bbfff6"))


def paint_floor(p, key, w, h):
    """Paint in logical room coordinates, keeping the wall boundary at y=103."""
    tw, th, back, front, joint, light = _FLOORS[key]
    p.save()
    try:
        ground = QLinearGradient(0, 103, 0, h)
        ground.setColorAt(0, QColor(back))
        ground.setColorAt(1, QColor(front))
        p.fillRect(0, 0, w, h, QBrush(ground))
        p.translate(0, 103)
        p.setPen(Qt.NoPen)
        # At very low scale the seams would be narrower than a device pixel.
        scale = min(1., max(.001, p.transform().m11()))
        p.scale(1 / scale, 1 / scale)
        width, height = round(w * scale), round((h - 103) * scale)
        _surface(p, key, width, height, tw, th, joint, light)
        _light(p, key, width, height, light)
        for y, alpha in ((0, 82), (3, 48), (7, 21)):
            p.fillRect(0, y, width, 4, QColor(24, 18, 47, alpha))
    finally:
        p.restore()
