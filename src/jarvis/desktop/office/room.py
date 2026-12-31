"""A fixed pixel-art office and the surrounding canvas seen through the camera."""

from functools import lru_cache
from math import cos, floor, pi, sin
from pathlib import Path

from PySide6.QtCore import QRectF
from PySide6.QtGui import QBrush, QColor, QImage, QPainter, QPen

from . import arches, canopy, climate, horizon, panoramas
from .flooring import paint_floor
from .hardware import _WIDTH
from .scenes import Ambience, DISPLAY_SCENES, valid_display_scene


# Independent fringe seeds keep adjacent rugs unchanged as a zone resizes.
_RUGS = (
    (1820997976, "#646684", "#7997b9", "#abc5d8", "#bbd1de", "#e6e2cd"),
    (158122796, "#586e70", "#66958b", "#a8c9b7", "#b9d2bd", "#efdfb1"),
    (442708544, "#72607b", "#9982af", "#c7b7d5", "#d3c4df", "#fae5cf"),
    (201, "#816851", "#b49469", "#d9c7a2", "#e4d1ae", "#fae9cc"),
    (327, "#586d78", "#769ca7", "#a7cacc", "#b9d5d4", "#f5e4cb"),
    (433, "#825e69", "#b08492", "#d9b9bd", "#e1c7ca", "#fae5cf"),
    (509, "#626c5e", "#889a79", "#b8c9ab", "#c6d4b8", "#f2e6c7"),
    (647, "#656685", "#838fb4", "#b3c1d9", "#c3cfe0", "#eee2cf"),
)


@lru_cache(maxsize=len(_RUGS))
def _weave(theme):
    """Tile the two staggered rows once, regardless of rug area."""
    tone = QColor(_RUGS[theme][-2])
    stars = QImage(16, 22, QImage.Format.Format_ARGB32_Premultiplied)
    stars.fill(0)
    with QPainter(stars) as p:
        for x, y in ((10, 2), (2, 13)):
            p.fillRect(x - 2, y, 5, 1, tone)
            p.fillRect(x, y - 2, 1, 5, tone)
    threads = QImage(1, 2, QImage.Format.Format_ARGB32_Premultiplied)
    threads.fill(0)
    threads.setPixelColor(0, 0, QColor(83, 115, 115, 14))
    return QBrush(stars), QBrush(threads)


def _rug(p, center, width, theme, empty, h):
    theme %= len(_RUGS)
    seed, *palette = _RUGS[theme]
    edge, band, field, tone, trim = map(QColor, palette)
    x, y = center - width // 2, 109
    if width < 24 or p.transform().m11() < .7:
        p.fillRect(x, y, width, h, field)
        return

    def chamfer(left, top, w, height, r, color):
        p.fillRect(left + r, top, w - 2 * r, height, color)
        for i in range(r):
            p.fillRect(left + i, top + r - i, 1, height - 2 * (r - i), color)
            p.fillRect(left + w - 1 - i, top + r - i, 1, height - 2 * (r - i), color)

    def fringe():
        nonlocal seed
        seed = (seed * 1664525 + 1013904223) & 0xffffffff
        return (seed >> 8) % 3

    chamfer(x - 1, y + 3, width + 3, h, 4, QColor(164, 97, 85, 72))
    for u in range(x + 4, x + width - 4, 2):
        p.fillRect(u, y - 2 - fringe(), 1, 6, trim)
        p.fillRect(u, y + h - 1, 1, 3 + fringe(), trim)
    for pad, color in ((0, edge), (1, band), (3, trim), (4, band), (8, trim), (9, field)):
        chamfer(x + pad, y + pad, width - pad * 2, h - pad * 2, 2 if pad else 4, color)
    for v in range(y + 15, y + h - 10, 11):
        for u in (x + 6, x + width - 7):
            p.fillRect(u - 1, v, 3, 1, trim)
            p.fillRect(u, v - 1, 1, 3, trim)
    stars, threads = _weave(theme)
    if width >= 29:
        # Stop on whole five-pixel motifs rather than cutting one at the border.
        p.setBrushOrigin(x + 13, y + 12)
        p.fillRect(x + 13, y + 12, (width - 29) // 8 * 8 + 5, (h - 27) // 11 * 11 + 5, stars)
    p.setBrushOrigin(x + 10, y + 10)
    p.fillRect(x + 10, y + 10, width - 20, h - 20, threads)
    p.setBrushOrigin(0, 0)
    if empty and width >= 52:
        for r, color in ((15, tone), (11, field), (7, tone), (3, trim)):
            for v in range(1 - r, r):
                span = r - abs(v)
                p.fillRect(center - span, y + h // 2 + v, span * 2, 1, color)


def _window_bays(furniture):
    # Reuse the side skylines so the radio tower appears only once. Keep
    # the projected sunlight continuous even when the view is mirrored.
    bays = QImage(4 * 131, 300, QImage.Format.Format_ARGB32_Premultiplied)
    bays.fill(0)
    with QPainter(bays) as p:
        for i, source in enumerate((357, 95, 357, 95)):
            x = i * 131
            p.drawImage(x, 102, furniture, 357, 102, 131, 198)
            if i < 2:
                p.drawImage(x, 0, furniture, source, 0, 131, 102)
            else:
                p.drawImage(x, 0, furniture, source, 0, 7, 102)
                p.save()
                p.translate(x + 131, 0)
                p.scale(-1, 1)
                p.drawImage(0, 0, furniture, source + 7, 0, 124, 102)
                p.restore()
    return QBrush(bays)


@lru_cache(maxsize=1)
def _studio():
    # Share the read-only atlas slices between live offices and menu previews.
    path = Path(__file__).resolve().parents[1] / "assets" / "office-room.png"
    atlas = QImage(str(path)).convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    sky = QBrush(atlas.copy(0, 0, 720, 95))
    clouds = QBrush(atlas.copy(0, 95, 720, 92))
    tiles = QBrush(atlas.copy(0, 187, 720, 428))
    boards = QBrush(atlas.copy(0, 187 + 107, 720, 321))
    furniture = atlas.copy(0, 615, 720, 428)
    cat = tuple(atlas.copy(i * 32, 1043, 32, 16) for i in range(2))
    return sky, clouds, tiles, boards, furniture, _window_bays(furniture), cat


def _mat(p, accent, center, width, top, height, device=None):
    # Leave the texture and lighting of the floor visible through the mat.
    boss = device is None
    trim = QColor("#ffe5a6" if boss else _RUGS[device % len(_RUGS)][4])
    tone = QColor(accent)
    tint = [(2 * a + 3 * b) // 5 for a, b in zip(tone.getRgb()[:3], trim.getRgb()[:3])]
    field = QColor(*tint, 105 if boss else 65)
    box = QRectF(center - width // 2, top, width, height)
    if width < 24 or p.transform().m11() < .7:
        p.fillRect(box, field)
        return
    p.setBrush(field)
    p.setPen(QPen(QColor(44, 33, 56, 96), 2))
    p.drawRoundedRect(box, 6, 6)
    p.setBrush(QBrush())
    trim.setAlpha(232 if boss else 164)
    p.setPen(QPen(trim, 2 if boss else 1))
    p.drawRoundedRect(box.adjusted(2, 2, -2, -2), 4, 4)
    for x in (center - width // 2 + 7, center + width // 2 - 8):
        for y in (top + 7, top + height - 8):
            p.fillRect(x - 2, y, 5, 1, trim)
            p.fillRect(x, y - 2, 1, 5, trim)


# Window painter, accent light and drift in world pixels per second.
# These details share the office clock and need no separate timer.
_THEMES = {
    "sakura": (canopy.sakura, "#ffacc8", 5, 11),
    "orbit": (horizon.orbit, "#fff5d9", 0, 0),
    "reef": (horizon.reef, "#d2fff8", 0, -9),
    "forest": (canopy.forest, "#fcff93", 1, 0),
    "neon": (horizon.neon, "#a5eeff", -12, 44),
    "snow": (canopy.snow, "#ffffff", 2, 8),
    "oasis": (arches.oasis, "#fff4c5", 14, 0),
    "library": (arches.library, "#ffdf99", 0, -3),
    "coast": (arches.coast, "#fffce6", 2, 0),
    "aurora": (panoramas.aurora, "#ccfff6", 2, 2),
    "airship": (panoramas.airship, "#fff3c0", 16, -2),
    "canal": (panoramas.canal, "#ffce74", 3, -6),
}


def _ambience(p, key, w, t):
    _, color, vx, vy = _THEMES[key]
    ink, glow = QColor(color), QColor(color)
    for i in range(min(32, w // 38)):
        speed = .7 + .16 * (i % 4)
        phase = i * 2.4 + t * speed
        sway = 0 if key in ("orbit", "neon", "oasis", "coast") else 5 * sin(phase)
        x = floor((w * ((.37 + .618034 * i) % 1) + t * vx * speed + sway) % w)
        y = 2 + floor((i * 41 + 17 + t * vy * speed) % 96)
        light = .65 + .35 * sin(phase * 1.6)
        ink.setAlpha(round(202 * light * min(1., y / 10, (100 - y) / 10)))
        if key == "reef":
            size = 2 + i % 3
            p.setPen(ink)
            p.drawEllipse(x, y, size, size)
            p.fillRect(x + 1, y + 1, 1, 1, ink)
        elif key == "sakura":
            p.fillRect(x, y, 3, 2, ink)
            p.fillRect(x + round(2 * sin(phase)), y + 2, 2, 1, ink)
        elif key == "neon":
            p.fillRect(x, y, 1, 2, ink)
            p.fillRect(x - 1, y + 2, 1, 3, ink)
        elif key in ("coast", "oasis"):
            y = (68 if key == "coast" else 39) + y // 4
            p.fillRect(x, y, 1 + round(light * 4), 1, ink)
        elif key in ("forest", "library", "canal"):
            y += round(2 * cos(phase))
            glow.setAlpha(ink.alpha() // 4)
            p.fillRect(x - 2, y - 2, 5, 5, glow)
            p.fillRect(x, y, 1 + i % 2, 1 + i % 2, ink)
        elif i % 3 == 0 and light > .65:
            p.fillRect(x - 1, y, 3, 1, ink)
            p.fillRect(x, y - 1, 1, 3, ink)
        else:
            p.fillRect(x, y, 1, 1, ink)


@lru_cache(maxsize=len(DISPLAY_SCENES))
def _canvas(rgb):
    # A small repeat in world coordinates, independent of the size of the view.
    tile = QImage(32, 32, QImage.Format.Format_RGB32)
    tile.fill(QColor.fromRgb(rgb).darker(123))
    with QPainter(tile) as p:
        p.fillRect(tile.rect(), QColor(47, 33, 57, 42))
        p.fillRect(0, 0, 32, 1, QColor(32, 25, 50, 20))
        p.fillRect(0, 1, 1, 31, QColor(32, 25, 50, 20))
        p.fillRect(0, 0, 2, 2, QColor(255, 236, 207, 59))
    return QBrush(tile)


class Room:
    def __init__(self):
        (self._sky, self._clouds, self._floor, self._boards,
         self._furniture, self._windows, self._cat) = _studio()
        self._index = 0
        self._options = Ambience()
        self._theme = None
        self._layout = self._tick = None

    def set_scene(self, index, ambience=Ambience()):
        index = index if valid_display_scene(index) else 0
        if index != self._index or ambience != self._options:
            self._index = index
            self._options = ambience
            self._layout = self._tick = None

    def _build(self, w, h, boss, rugs, work_height):
        # Bound both image caches even for a window just a few pixels tall.
        scale = min(1, 4096 / max(w, h), (1_600_000 / (w * h)) ** .5)
        size = max(1, round(w * scale)), max(1, round(h * scale))
        self._shell = QImage(*size, QImage.Format.Format_ARGB32_Premultiplied)
        self._shell.fill(0)
        self._frame = QImage(*size, QImage.Format.Format_RGB32)
        self._frame.fill(QColor("#edc8a6"))
        with QPainter(self._shell) as p:
            p.scale(size[0] / w, size[1] / h)
            scene = DISPLAY_SCENES[self._index]
            self._theme = scene.key if self._index else None
            if self._theme:
                paint_floor(p, scene.key, w, h)
                paint_window = _THEMES[scene.key][0]
                # A nearly collapsed panel can span hundreds of thousands
                # of room units. Bound decorative work as well as image size.
                span = min(w, 3600)
                p.save()
                p.scale(w / span, 1)
                if rugs and scene.key in ("aurora", "airship", "canal"):
                    # The two inter-device gaps can hold the task board and
                    # delivery jacket. Keep the landmark clear on either edge.
                    left, right = rugs[0][0], w - rugs[-1][0]
                    if right > left:
                        p.translate(span, 0)
                        p.scale(-1, 1)
                    bay = max(24, round((max(left, right) - max(_WIDTH.values()) / 2) * span / w))
                    paint_window(p, span, h, bay)
                else:
                    paint_window(p, span, h)
                p.restore()
                for center, width, device, _ in rugs:
                    _mat(p, scene.accent, center, width, 109, work_height - 232, device)
                _mat(p, scene.accent, boss, 168, work_height - 93, 86)
                return
            p.fillRect(0, 0, w, 428, self._floor)
            p.setBrushOrigin(0, 428)
            p.fillRect(0, 428, w, h - 428, self._boards)
            p.setBrushOrigin(0, 0)
            for rug in rugs:
                _rug(p, *rug, work_height - 232)

            # Repeat complete window bays, including the rays of light. Keep
            # the bookcase, clock, lounge and coffee station at their corners.
            p.drawImage(0, 0, self._furniture, 0, 0, 226, 300)
            p.drawImage(w - 232, 0, self._furniture, 488, 0, 232, 300)
            span = w - 226 - 232
            bays = round(span / 131) * 131
            p.save()
            p.translate(226, 0)
            p.scale(span / bays, 1)
            p.drawImage(0, 0, self._furniture, 226, 0, 131, 300)
            p.setBrushOrigin(131, 0)
            p.fillRect(131, 0, bays - 131, 300, self._windows)
            p.restore()
            p.drawImage(0, h - 100, self._furniture, 0, 328, 100, 100)
            p.drawImage(boss - 90, work_height - 100, self._furniture, 270, 328, 180, 100)
            p.drawImage(w - 140, h - 100, self._furniture, 580, 328, 140, 100)

    def _animate(self, p, t, w, h):
        weather = self._options.weather
        if self._theme:
            p.drawImage(0, 0, self._shell)
            p.scale(self._frame.width() / w, self._frame.height() / h)
            if weather == "scene":
                _ambience(p, self._theme, w, t)
            else:
                climate.weather(p, w, t, weather)
            return
        p.scale(self._frame.width() / w, self._frame.height() / h)
        p.fillRect(0, 0, w, 95, self._sky)
        p.setBrushOrigin(floor(t * 1.7) % 720, 0)
        p.fillRect(0, 0, w, 92, self._clouds)
        climate.weather(p, w, t, weather)
        p.resetTransform()
        p.drawImage(0, 0, self._shell)
        p.scale(self._frame.width() / w, self._frame.height() / h)
        p.drawImage(w - 56, h - 55, self._cat[sin(t * 2.5) > 0])
        for x in (40, 54):
            for i in range(8):
                rise = (i + t * 4 + x / 2) % 10
                u = x + sin(rise * .85 + t * 1.5 + x)
                p.fillRect(floor(u + .5), floor(h - 74.5 - rise), 1, 1,
                           QColor(255, 241, 213, 153 if rise < 6 else 82))
        angle = floor(t) % 60 * pi / 30
        dx, dy = round(10 * sin(angle)), -round(10 * cos(angle))
        length = max(abs(dx), abs(dy))
        p.setPen(QColor("#d55e47"))
        for i in range(1, length + 1):
            p.drawPoint(w - 33 + floor(dx * i / length + .5), 28 + floor(dy * i / length + .5))
        p.fillRect(w - 34, 27, 3, 3, QColor("#604456"))

    def _render(self, layout, t, statuses=()):
        light, season = climate.phases(self._options)
        key = layout, statuses, light, season
        if key != self._layout:
            self._build(*layout)
            with QPainter(self._shell) as p:
                p.scale(self._shell.width() / layout[0], self._shell.height() / layout[1])
                climate.finish_room(p, *layout, statuses, light, season, self._options.decor)
            self._layout, self._tick = key, None

        # Static furnishings and rugs stay cached between animation ticks.
        tick = floor(t * 12)
        if tick != self._tick:
            with QPainter(self._frame) as p:
                self._animate(p, t, *layout[:2])
            self._tick = tick
        return self._frame

    def draw(self, painter, zones, t, world_width=720, world_height=428, extra_floor=0.):
        work_height = max(428, round(world_height))
        world_height += extra_floor
        w, h = max(720, round(world_width)), max(428, round(world_height))
        # The view switch can sit on either edge. Centre the boss's rug
        # between the outer desks, independent of which edge has the gutter.
        left = zones[0].cx - zones[0].w / 2 if zones else 0
        right = zones[-1].cx + zones[-1].w / 2 if zones else world_width
        rugs = tuple((round(z.cx), min(round(z.w), max(1, 2 * floor(z.rug_width / 2 + .5))),
                      z.theme, getattr(z, "count", None) == 0) for z in zones)
        statuses = tuple("offline" if not getattr(getattr(z, "device", None), "online", True)
                         else "overloaded" if getattr(getattr(z, "device", None), "overloaded", False)
                         else "" for z in zones)
        frame = self._render((w, h, round((left + right) / 2), rugs, work_height), t, statuses)
        painter.save()
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            room = QRectF(0, 0, world_width, world_height)
            visible = painter.transform().inverted()[0].mapRect(QRectF(painter.viewport()))
            if not room.contains(visible):
                # Sample clear floor left of the boss's rug, never moving objects.
                rgb = frame.pixel(frame.width() // 4, max(0, frame.height() - 16))
                painter.fillRect(visible, _canvas(rgb))
                painter.fillRect(room.adjusted(-4, 0, 4, 9), QColor(28, 19, 43, 72))
                painter.fillRect(room.adjusted(-3, -3, 3, 6), QColor(41, 27, 49, 164))
                painter.fillRect(room.adjusted(-2, -2, 2, 2), QColor.fromRgb(rgb))
            # Preserve exact half-pixel outer edges after fractional DPI and zoom.
            painter.drawImage(room.adjusted(0, 0, 1e-6, 1e-6), frame)
        finally:
            painter.restore()


@lru_cache(maxsize=len(DISPLAY_SCENES))
def scene_preview(index):
    """A still window onto the same room, with no conversation content."""
    room = Room()
    room.set_scene(index)
    frame = room._render((720, 428, 360, (), 428), 0)
    # Centre the thumbnail on the landmark, even when it sits off the aisle.
    center = {"orbit": 240, "reef": 432, "forest": 462, "neon": 480, "coast": 537,
              "aurora": 240, "airship": 480, "canal": 240}.get(room._theme, 360)
    return frame.copy(center - 104, 0, 208, 112)
