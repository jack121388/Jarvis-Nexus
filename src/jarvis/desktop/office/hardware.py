"""Physical devices at the heads of the office rugs."""

from functools import lru_cache
from math import cos, floor, pi, sin

from PySide6.QtCore import QPoint, QRectF, Qt
from PySide6.QtGui import QBitmap, QColor, QFont, QFontMetricsF, QImage, QPainter, QPolygon, QRegion


from ..i18n import labels, tr
_INK = "#292339"
_LEDGE = 100
_FLOOR = 118
_WIDTH = {"windows": 114, "server": 134, "mac": 146, "terminal": 116}


class _Pixels:
    """Stepped forms at the same pixel pitch as the room and its furniture."""

    def __init__(self, painter):
        self.p = painter
        painter.setPen(Qt.NoPen)

    def __call__(self, x, y, w, h, color):
        self.p.fillRect(x, y, w, h, QColor(color))

    def poly(self, color, *points):
        self.p.setBrush(QColor(color))
        self.p.drawPolygon(QPolygon([QPoint(x, y) for x, y in points]))

    def disc(self, x, y, r, color):
        self.p.setBrush(QColor(color))
        self.p.drawEllipse(x - r, y - r, r * 2 + 1, r * 2 + 1)

    def bevel(self, x, y, w, h, color):
        self(x + 2, y, w - 4, h, color)
        self(x + 1, y + 1, w - 2, h - 2, color)
        self(x, y + 2, w, h - 4, color)


def _fan(d, x, y, phase):
    for r, color in ((14, _INK), (13, "#435675"), (12, "#4999ff" if phase >= 0 else "#60687e"),
                     (11, "#6decff" if phase >= 0 else "#6e788a"), (10, "#213049")):
        d.disc(x, y, r, color)
    for i in range(6):
        angle = (i + max(phase, 0) / 8) * pi / 3
        blade = [(x + round(r * cos(angle + a)), y + round(r * sin(angle + a)))
                 for a, r in ((0, 2), (.2, 8), (.65, 9), (.93, 8), (.65, 4), (.45, 2))]
        d.poly("#4691da" if phase >= 0 else "#47566b", *blade)
        d.poly("#a1f9ff" if phase >= 0 else "#707d8f", *blade[1:4], blade[4])
    d.disc(x, y, 4, _INK)
    d.disc(x, y, 2, "#c6faff" if phase >= 0 else "#687485")
    d(x - 1, y - 2, 2, 1, "#ffffff")


def _tower(d, phase):
    on = phase >= 0
    # Raised feet and a three-quarter view through the glazed side panel.
    d(-37, 89, 70, 6, "#63424054")
    for x in (-30, 0, 25):
        d(x, 89 if x < 0 else 92, 10, 5, _INK)
        d(x + 1, 90 if x < 0 else 93, 6, 2, "#63768e")
    d.poly(_INK, (-39, 14), (-37, 12), (-3, 12), (36, 19), (38, 21),
           (38, 92), (36, 94), (-1, 94), (-39, 87))
    d.poly("#ecf7ff", (-37, 14), (-3, 14), (31, 20), (-2, 20))
    d.poly("#7a8ba7", (-29, 15), (-7, 15), (13, 19), (-7, 19))
    for x in range(-25, -6, 5):
        d.poly("#475a76", (x, 15), (x + 2, 15), (x + 17, 18), (x + 15, 18))
    d.poly("#8395af", (-37, 16), (-3, 22), (-3, 91), (-37, 85))
    d.poly("#d4e7f4", (-37, 16), (-3, 22), (-3, 25), (-37, 19))
    d.poly(_INK, (-35, 20), (-5, 25), (-5, 86), (-35, 81))
    d.poly("#243757", (-33, 23), (-7, 27), (-7, 74), (-33, 70))
    for i in range(4):
        d(-31 + i * 4, 28, 2, 39, "#435881")
    d(-13, 28, 4, 28, "#6990b6" if on else "#434c62")
    for i in range(3):
        d(-12, 32 + 8 * i, 3, 3, "#7feaff" if on else "#7a899d")
    d.bevel(-33, 34, 22, 23, "#17243b")
    for x in (-30, -21):
        for y in (37, 46):
            d(x, y, 7, 7, "#69d4ff" if on else "#60778c")
            if on:
                d(x, y, 7, 2, "#d5ffff")
    d(-32, 61, 24, 6, _INK)
    d(-32, 62, 21, 2, "#868aff" if on else "#5d677d")
    for y in (74, 77):
        d(-31, y, 15, 1, "#637086")
    d.poly("#28c0eaff", (-34, 22), (-12, 26), (-34, 56))
    d.poly("#32b2d8fc", (-34, 60), (-7, 26), (-7, 33), (-34, 67))
    d.bevel(-2, 20, 38, 72, "#aabed6")
    d(-1, 22, 2, 67, "#eefaff")
    d(1, 21, 32, 2, "#fbfdff")
    d(34, 24, 2, 65, "#677d9c")
    d(4, 25, 9, 3, "#364158")
    d(15, 25, 4, 3, "#515c72")
    d.bevel(24, 24, 7, 6, _INK)
    d(26, 26, 3, 2, "#79f8ff" if on else "#70798b")
    d.bevel(2, 30, 31, 58, "#354259")
    _fan(d, 17, 45, phase)
    _fan(d, 17, 73, phase)
    d(5, 89, 26, 1, "#e5f6ff")


def _rack(d, phase):
    on = phase >= 0
    d(-37, 90, 76, 6, "#61322b44")
    for x in (-32, 19):
        d(x, 92, 12, 5, _INK)
        d(x + 2, 94, 7, 1, "#718299")
    d.poly(_INK, (-39, 17), (-30, 10), (36, 10), (39, 13), (39, 87),
           (32, 94), (-37, 94), (-39, 92))
    d.poly("#a2b4c3", (-36, 17), (-29, 12), (36, 12), (31, 17))
    d.poly("#535a73", (33, 19), (37, 15), (37, 85), (33, 90))
    d(-34, 17, 64, 2, "#dcf7f0")
    d(-37, 19, 68, 73, "#405169")
    d(-36, 20, 66, 71, "#263147")
    d(-33, 22, 60, 9, "#475f75")
    for x in range(-30, -6, 4):
        d(x, 24, 2, 5, "#1c2b40")
    d(-4, 23, 28, 7, "#142a3b")
    d(-2, 25, 14, 3, "#46ceb0" if on else "#566475")
    for x in (15, 19):
        d(x, 25, 2, 3, "#bcffbd" if on else "#566475")
    # Metal rails frame each drive tray. Light and dark rows alternate.
    for x in (-37, 26):
        d(x, 20, 5, 71, "#849db1")
        d(x, 20, 1, 71, "#c3d6de")
        for y in range(22, 90, 6):
            d(x + 2, y, 2, 2, _INK)
    for row in range(4):
        y = 33 + 14 * row
        d(-31, y, 56, 12, ("#465672", "#657c8b")[row % 2])
        d(-31, y, 56, 1, "#b1ccce")
        d(-31, y + 10, 56, 2, "#37425a")
        for x in (-30, 21):
            d(x, y + 2, 3, 8, "#a0b7c0")
            d(x, y + 4, 2, 4, "#303448")
        for bay in range(3):
            x = -25 + bay * 11
            d(x, y + 2, 10, 8, "#1b2135")
            d(x + 1, y + 3, 8, 1, "#53637a")
            for dx in (2, 4, 6):
                d(x + dx, y + 5, 1, 4, "#384156")
        d(9, y + 2, 10, 8, "#232a3a")
        d(10, y + 4, 3, 3, "#72ffbe" if on else "#526173")
        hot = on and (phase + row * 3) % 8 < 3
        d(15, y + 4, 3, 3, "#ffd582" if hot else "#665248" if on else "#526173")
        if hot:
            d(16, y + 4, 2, 1, "#fff4c6")
    d(-31, 89, 56, 2, "#63758a")


def _screen(d, phase):
    if phase < 0:
        d(-49, 22, 98, 53, "#232539")
        d.poly("#34364e", (-49, 22), (-15, 22), (-49, 63))
        d.poly("#303145", (-49, 68), (-10, 22), (-3, 22), (-47, 75), (-49, 75))
        return
    # A tiny sunset landscape on the display, behind the camera notch.
    for i, tint in enumerate(("#515cd0", "#796aea", "#9376ef", "#b181de",
                              "#d688c5", "#f19bc2", "#ffb897", "#ffd59b")):
        d(-49, 22 + i * 4, 98, 4, tint)
    d.disc(20, 44, 10, "#45fffac4")
    d.disc(20, 44, 7, "#fff3bd")
    for x, y, w in ((-38, 35, 20), (-16, 32, 9), (25, 40, 17), (7, 46, 9)):
        d(x, y, w, 1, "#ffd4d3")
        d(x + 3, y - 1, w // 2, 1, "#ffd4d3")
    d.poly("#9061bc", (-49, 43), (-29, 35), (-10, 50), (-4, 46), (6, 52),
           (28, 48), (42, 40), (49, 42), (49, 57), (-49, 57))
    d.poly("#ffcfdf", (-36, 38), (-29, 35), (-19, 43), (-26, 40), (-29, 38))
    d(-49, 54, 98, 21, "#8873db")
    for i in range(5):
        d(12 + (i * 7 + phase // 2) % 5, 55 + 3 * i, 14 - i * 2, 1, "#ffc7b6")
    d.poly("#604aa4", (-49, 44), (-39, 41), (-11, 55), (0, 57), (-49, 57))
    d.poly("#4a3c96", (49, 45), (29, 56), (6, 60), (49, 60))
    d.poly("#332961", (-49, 50), (-33, 54), (-20, 66), (0, 70), (9, 75), (-49, 75))
    d.poly("#3e306f", (49, 56), (39, 62), (14, 69), (-9, 75), (49, 75))
    for x, y in ((-44, 44), (-40, 49), (-29, 53), (43, 52), (38, 56)):
        d.poly("#302656", (x, y), (x + 4, y + 12), (x - 4, y + 12))


def _notebook(d, phase):
    d(-65, 94, 130, 4, "#63342a4d")
    d.bevel(-55, 16, 110, 66, _INK)
    d.bevel(-53, 18, 106, 62, "#ebf3ff")
    d.bevel(-52, 19, 104, 61, "#29283e")
    _screen(d, phase)
    d.bevel(-8, 20, 16, 6, "#29283e")
    d(-1, 22, 2, 2, "#596888")
    d(-52, 77, 104, 2, "#514e66")
    d.poly(_INK, (-55, 78), (55, 78), (68, 92), (68, 96),
           (65, 98), (-65, 98), (-68, 96), (-68, 92))
    d.poly("#d5deed", (-54, 80), (54, 80), (65, 92), (-65, 92))
    d(-49, 80, 98, 1, "#8e94ae")
    for row in range(3):
        for i in range(-7, 7):
            x = i * 6 + round(i * row / 5)
            d(x, 82 + row * 2, 5, 2, "#4c4e67")
            d(x + 1, 82 + row * 2, 4, 1, "#23263c")
    for x in (-51, 47):
        for i in range(3):
            d(x, 82 + 2 * i, 5, 1, "#8c92a6")
    d(-12, 86, 24, 2, "#272941")
    d(-16, 89, 32, 3, "#9fa5b9")
    d(-15, 90, 30, 2, "#c3cfe6")
    d(-66, 92, 132, 2, "#f4faff")
    d(-65, 94, 130, 2, "#9fa9c5")
    d(-10, 93, 20, 2, "#727b96")


def _terminal(d, phase):
    d.bevel(-10, 68, 20, 26, _INK)
    d(-8, 79, 16, 14, "#9193a4")
    d.bevel(-25, 92, 50, 5, _INK)
    d(-22, 93, 44, 2, "#d1d2d8")
    d.bevel(-52, 18, 104, 63, _INK)
    d.bevel(-50, 20, 100, 59, "#9eabbf")
    _screen(d, phase)
    d(-2, 77, 4, 1, "#f7fdf9")


_PAINT = {"windows": _tower, "server": _rack, "mac": _notebook, "terminal": _terminal}


@lru_cache(maxsize=36)
def _hardware(kind, phase):
    """Cache eight powered phases and one sleeping pose per chassis."""
    width = _WIDTH[kind]
    half = width // 2
    frame = QImage(width, 120, QImage.Format_ARGB32_Premultiplied)
    frame.fill(0)
    with QPainter(frame) as painter:
        painter.translate(half, 0)
        d = _Pixels(painter)
        d.bevel(2 - half, 114, width - 4, 6, "#632d243a")
        d.poly(_INK, (7 - half, 91), (half - 7, 91), (half, 99), (half, 115),
               (half - 3, 118), (3 - half, 118), (-half, 115), (-half, 99))
        d.poly("#8c8297", (8 - half, 93), (half - 8, 93),
               (half - 3, 99), (3 - half, 99))
        d(3 - half, 98, width - 6, 2, "#e5d9cf")
        d(2 - half, 100, width - 4, 16, "#464056")
        d(3 - half, 101, width - 6, 13, "#28283e")
        d(3 - half, 115, width - 6, 1, "#757084")
        for y in (104, 107, 110):
            d(7 - half, y, 7, 1, "#716d83")
        _PAINT[kind](d, phase)
    return frame


@lru_cache(maxsize=4)
def _silhouette(kind):
    # All frames have the same outline. Shadows and sky are not controls.
    mask = _hardware(kind, -1).createAlphaMask(Qt.ThresholdDither)
    return QRegion(QBitmap.fromImage(mask))


class _Surface(QRectF):
    """The popup uses the visible bounds. A pointer needs to hit solid pixels."""

    def __init__(self, visible, mask, point):
        super().__init__(visible)
        self._mask = mask
        self._map = point

    def contains(self, point, *args):
        if args or isinstance(point, QRectF):
            return super().contains(point, *args)
        if not super().contains(point):
            return False
        x, y = self._map(point)
        return self._mask.contains(QPoint(floor(x), floor(y)))


def _nameplate(p, zone, box, active):
    device = zone.device
    d = box.height() * .42
    light = QPoint(int(box.right() - d * 1.5), round(box.center().y() - 1))
    radius = round(.72 * d)
    p.setPen(Qt.NoPen)
    if active:
        p.fillRect(QRectF(box.x() + 2, box.top() - 2, box.width() - 4, 2), QColor("#ffe598"))
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor("#181827"))
    p.drawEllipse(light, radius, radius)
    p.setBrush(QColor("#57ef9e" if device.online else "#ff6866"))
    p.drawEllipse(light, round(.5 * d), round(.5 * d))
    # Center the label between the grille and the actual rounded lamp rim.
    # Neither the painted device nor its hit mask depends on the text width.
    gap = max(1., box.height() * .18)
    slot = box.translated(0, -1)
    slot.setLeft(box.left() + 14 * box.height() / (_FLOOR - _LEDGE) + gap)
    slot.setRight(light.x() - radius - gap)
    if slot.isEmpty():
        return
    size = max(1, round(box.height() * .62))
    small = max(1, round(size * .88))
    font = p.font()
    font.setFamilies(["Microsoft YaHei UI", "PingFang SC"])
    font.setWeight(QFont.Weight.Bold)
    short = {"windows": "Win", "server": tr("服务器")}.get(device.key, device.name)
    suffix = f" · {zone.count}"
    for name, pixels in ((device.name, size), (device.name, small), (short, size), (short, small)):
        font.setPixelSize(pixels)
        metrics = QFontMetricsF(font, p.device())
        text = name + suffix
        if metrics.horizontalAdvance(text) <= slot.width():
            break
    else:
        room = slot.width() - metrics.horizontalAdvance(suffix)
        name = metrics.elidedText(short, Qt.ElideRight, max(0., room))
        text = name + suffix if name else str(zone.count)
    p.save()
    p.setClipRect(slot, Qt.IntersectClip)
    p.setFont(font)
    p.setPen(QColor("#ffe598" if active else "#fcfaff"))
    p.drawText(slot, Qt.AlignCenter, text)
    p.restore()


def _draw(p, area, zone, kind, phase, center, unit, active):
    width = _WIDTH[kind]
    scale = unit * min(1., max(.1, zone.rug_width - 6) / width)
    w = width * scale
    if w < 2:
        return None
    h = (_FLOOR - _LEDGE) * scale
    left, top = center.x() - w / 2, center.y() - h
    front = QRectF(left, top, w, h)
    body = QRectF(left, top - _LEDGE * scale, w, _LEDGE * scale)
    if not body.united(front).intersects(area):
        return None

    def source(point):
        return (point.x() - left) / scale, _LEDGE + (point.y() - top) / scale

    visible = area.intersected(body.united(front))
    x, y = source(visible.topLeft())
    u, v = source(visible.bottomRight())
    mask = _silhouette(kind)
    cropped = mask.intersected(QRectF(x, y, u - x, v - y).toAlignedRect()).boundingRect()
    if cropped.isEmpty():
        return None
    machine = _hardware(kind, phase)
    p.setRenderHint(QPainter.Antialiasing, False)
    p.drawImage(body, machine, QRectF(0, 0, width, _LEDGE))
    p.drawImage(front.adjusted(0, 0, 0, h / 9), machine, QRectF(0, _LEDGE, width, 20))
    _nameplate(p, zone, front, active)
    first = top + (cropped.y() - _LEDGE) * scale
    bounds = QRectF(left + cropped.x() * scale, first, cropped.width() * scale, center.y() - first)
    return _Surface(visible.intersected(bounds), mask, source)


def draw_devices(painter, area, projection, zones, rects, selected, t):
    """Paint in room coordinates, publishing visible widget-space hit targets."""
    bottom = area.top()
    phase = floor(t * 8) % 8
    painter.save()
    try:
        painter.setClipRect(area, Qt.IntersectClip)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, False)
        for zone in zones:
            key = zone.device.key
            kind = key if key in _PAINT else "terminal"
            center = projection.map(QRectF(zone.cx, _FLOOR, 0, 0).center())
            box = _draw(painter, area, zone, kind, phase if zone.device.online else -1,
                        center, projection.m11(), selected == key)
            if box is not None:
                rects[key] = box
                bottom = max(bottom, box.bottom())
    finally:
        painter.restore()
    return bottom


PHONES = labels({"dingtalk": "钉钉", "weixin": "微信"})
_LAMPS = {"online": "#57ef9e", "offline": "#ff8182", "pending": "#ffcd65",
          "idle": "#c0c4d5", "unknown": "#bdc3d5"}


@lru_cache(maxsize=4)
def _phone(key, lit):
    """A handset and charging dock, drawn at the floor's pixel pitch."""
    frame = QImage(84, 84, QImage.Format_ARGB32_Premultiplied)
    frame.fill(0)
    with QPainter(frame) as p:
        p.translate(42, 0)
        d = _Pixels(p)
        # Brushed metal dock and a raised lip holding the handset.
        d.bevel(-40, 64, 80, 20, "#632d243a")
        d.poly(_INK, (-35, 55), (35, 55), (42, 63), (42, 80),
               (40, 82), (-40, 82), (-42, 80), (-42, 63))
        d.poly("#948b9d", (-34, 57), (34, 57), (39, 63), (-39, 63))
        d(-40, 63, 80, 17, "#655f76")
        d(-39, 64, 78, 15, "#28283e")
        d(-39, 62, 78, 1, "#e9dfd4")
        d.bevel(-24, 57, 48, 5, _INK)
        d(-20, 12, 40, 6, _INK)
        d(-20, 21, 40, 9, _INK)
        d.bevel(-19, 0, 38, 60, _INK)
        d.bevel(-18, 1, 36, 58, "#9dacc9")
        d(-17, 2, 1, 54, "#eff7ff")
        d.bevel(-16, 2, 33, 56, "#141d36")
        blue = key == "dingtalk"
        tint = ("#197ced" if blue else "#04b970") if lit else "#43536b"
        d.bevel(-15, 3, 31, 54, tint)
        d.poly("#28ffffff", (-15, 5), (-13, 3), (14, 3), (-15, 36))
        d.bevel(-6, 3, 13, 4, "#141d36")
        d(2, 4, 2, 2, "#51678c")
        d(-5, 53, 11, 1, "#b5ffffff")
        white = "#ffffff" if lit else "#d9dee8"
        if blue:
            d.poly(white, (-12, 17), (10, 22), (12, 24), (5, 34), (9, 34),
                   (-3, 45), (-1, 37), (-5, 37), (-1, 31), (-7, 30),
                   (-9, 27), (1, 27), (-9, 23))
        else:
            d.disc(-3, 26, 9, white)
            d.poly(white, (-9, 30), (-10, 36), (-3, 33))
            for x in (-7, 0):
                d(x, 23, 2, 2, tint)
            d.disc(5, 33, 8, tint)
            d.disc(5, 33, 7, white)
            d.poly(white, (5, 38), (11, 41), (10, 36))
            for x in (1, 7):
                d(x, 31, 2, 2, tint)
    return frame, QRegion(QBitmap.fromImage(frame.createAlphaMask(Qt.ThresholdDither)))


def _phone_plate(p, plate, key, state, active):
    kind, label = state
    if active:
        p.fillRect(plate.adjusted(0, -2, 0, 0), QColor("#ffe598"))
        p.fillRect(plate, QColor("#28283e"))
    lamp = QColor(_LAMPS[kind])
    side = plate.height()
    dot = plate.left() + side * .66, plate.center().y()
    p.setPen(Qt.NoPen)
    p.setBrush(lamp)
    p.setRenderHint(QPainter.Antialiasing)
    p.drawEllipse(QRectF(dot[0] - side * .22, dot[1] - side * .22, side * .44, side * .44))
    font = p.font()
    font.setFamilies(["Microsoft YaHei UI", "PingFang SC"])
    font.setWeight(QFont.Weight.Bold)
    font.setPixelSize(max(1, round(side * .59)))
    p.setFont(font)
    text = plate.adjusted(side, 0, -side * .25, 0)
    metrics = QFontMetricsF(font)
    for title in (f"{PHONES[key]} {label}", PHONES[key]):
        if metrics.horizontalAdvance(title) <= text.width():
            p.setPen(QColor("#ffe598" if active else "#fcfaff"))
            p.drawText(text, Qt.AlignCenter, title)
            break


def draw_phones(p, area, projection, boss, states, rects, selected, width):
    """Group both phones between the reporting position and the right wall."""
    p.save()
    try:
        p.setRenderHint(QPainter.SmoothPixmapTransform, False)
        # The last column can expand on a wide display. Keep the two
        # individual status plates one pair, separated by 12 room units.
        center = (boss.lane + width) / 2
        for key, offset in (("dingtalk", -48), ("weixin", 48)):
            frame, mask = _phone(key, states[key][0] == "online")
            box = projection.mapRect(QRectF(center + offset - 42, boss.y - 60, 84, 84))
            visible = box.intersected(area)
            if visible.isEmpty():
                continue
            scale = projection.m11()

            def source(point, origin=box.topLeft()):
                return (point.x() - origin.x()) / scale, (point.y() - origin.y()) / scale

            p.setRenderHint(QPainter.Antialiasing, False)
            p.drawImage(box, frame)
            _phone_plate(p, box.adjusted(3 * scale, 64 * scale, -3 * scale, -5 * scale),
                         key, states[key], key == selected)
            rects[key] = _Surface(visible, mask, source)
    finally:
        p.restore()
