"""Native office sprites. Seats and people share a floor anchor."""

from functools import lru_cache
from math import floor, sin
from pathlib import Path

from PySide6.QtCore import QRect, QRectF
from PySide6.QtGui import QColor, QImage, QPainter, QRadialGradient


_HAIR = (0, 5, 2, 0, 1, 0, 4, 3, 0, 3, 3, 0, 4)


@lru_cache(maxsize=2)
def _sheet(name):
    path = Path(__file__).resolve().parents[1] / "assets" / f"office-{name}.png"
    return QImage(str(path)).convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)


def _draw(painter, x, y, scale, mirror, sheet, row, col, width, ox, oy):
    painter.save()
    try:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        painter.translate(x, y)
        painter.scale(-scale if mirror else scale, scale)
        painter.drawImage(QRect(-ox, -oy, width, 64), _sheet(sheet), QRect(col * width, row * 64, width, 64))
    finally:
        painter.restore()


def draw_desk(painter, x, y, scale, direction, style, occupied, busy, t, front=False,
              *, online=True, overloaded=False):
    """Paint the chair first, then the executive desk in front of the seated boss."""
    if not style:
        row, ox = int(front), 66
    elif front:
        return
    else:
        # Left-facing desks have their own artwork to keep monitor content legible.
        row = 2 * (1 + (style - 1) % 4) + (direction < 0)
        ox = 112 if direction < 0 else 24
    col = 1 if occupied and online else 0
    lit = busy and occupied and online
    if lit:
        col = 2 + floor(t * 3) % 9
    _draw(painter, x, y, scale, False, "desks", row, col, 136, ox, 50)
    if not style and not front:
        return
    # The two baked monitor orientations share the same screen centre
    # relative to the chair. Leave the pixel art and hit boxes untouched.
    painter.save()
    try:
        painter.translate(x, y)
        painter.scale(scale * (-1 if direction < 0 else 1), scale)
        painter.translate(44 if style else 0, -35 if style else -12)
        if lit:
            color = QColor("#ffc050" if overloaded else "#58eaff")
            glow = QRadialGradient(0, 0, 31 if style else 23)
            color.setAlpha(round(74 + 14 * sin(3.2 * t + style)))
            glow.setColorAt(0, color)
            color.setAlpha(0)
            glow.setColorAt(1, color)
            painter.fillRect(QRectF(-32, -32, 64, 64), glow)
            painter.fillRect(QRectF(-7, 11 if style else 4, 14, 2),
                             QColor("#ffbd5e" if overloaded else "#7ff9ff"))
        elif style:
            # An empty or disconnected monitor must not resemble typing.
            shade = QColor("#eb161829" if not online else "#75182136" if occupied else "#cd182136")
            painter.fillRect(QRectF(-18, -11, 36, 22), shade)
            painter.fillRect(QRectF(-14, -8, 6, 1), QColor("#78809a"))
            painter.fillRect(QRectF(-6, -8, 2, 1), QColor("#78809a"))
    finally:
        painter.restore()


def _person_frame(style, pose, t):
    # Each row contains 4 idle, 48 typing, 12 speaking and 3 x 8 walking
    # frames. Compute the head anchor from the very same animation tick.
    row = 1 + (style - 1) % 12 if style else 0
    clock = t + .72 * row
    beat = floor(clock * 8)
    hair = _HAIR[row]
    height = 54 + (0 if row else 2)
    if pose == "stand":
        return row, 64, 0, -height - hair
    if pose == "walk":
        step = floor(clock * 14) % 8
        if row == 1:
            hair = (4, 5, 6, 5)[step % 4]
        return row, 64 + step, 0, -height - hair - (step % 4 >= 2)
    if pose == "talk":
        return row, 52 + beat % 12, int(bool(row)), -height - hair

    breath = sin(clock * 2.5) > .4
    blink = t > 0 and (clock * 1.07) % (3.35 + .23 * row) < .12
    band = 2 * breath + blink
    top = 5 - height - hair - breath
    if pose == "work":
        gaze = 0 if beat % 17 < 4 else 1 if beat % 17 < 10 else 2
        col = 4 + 12 * band + 4 * gaze + beat % 4
        return row, col, 2 if row else 0, top + (gaze == 0)
    return row, band, 0, top


def head_offset(style, pose, t):
    """Unscaled speech anchor, facing right. Mirror x for the left-facing profile."""
    return _person_frame(style, pose, t)[2:]


def draw_person(painter, x, y, scale, direction, style, pose, t):
    row, col, _, _ = _person_frame(style, pose, t)
    if pose == "walk":
        if direction == 0:  # toward the viewer
            col += 8
        elif direction == 2:  # away from the viewer
            col += 16
    _draw(painter, x, y, scale, direction < 0 and row != 0, "people", row, col, 44, 18, 62)
