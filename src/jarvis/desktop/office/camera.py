"""Fit the whole office to its panel, then zoom relative to that view."""

from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QTransform

from .engine import Engine


def _zoom_factor(value):
    # The viewport is already filled at 1x, regardless of the room's pixel scale.
    return 1. if value < 1. + 1e-9 else min(6., value)


class Camera:
    def __init__(self):
        self._viewport = QRectF()
        self._fit = self._factor = 1.
        self._offset = QPointF()
        self.room = (Engine.WIDTH, Engine.HEIGHT, Engine.GUTTER)
        self._last = None
        self._target = None

    def reset(self):
        changed = self._factor != 1. or self._target is not None
        self.cancel_zoom()
        self._factor = 1.
        self._offset = QPointF()
        self.end()
        return changed

    @property
    def zoom(self):
        return self._fit * self._factor

    @property
    def dragging(self):
        return self._last is not None

    def frame(self, viewport, inset=0.):
        if self._viewport != viewport:
            self.end()
            self._viewport = QRectF(viewport)
        v = self._viewport
        if v.isEmpty():
            return QRectF()
        # Extra space becomes floor, so the room reaches all four edges
        # while the people and hardware keep square pixels.
        inset = min(max(0., inset), v.width() / 2)
        self._fit = min(v.width() / Engine.WIDTH, v.height() / Engine.HEIGHT,
                        (v.width() - inset) / (Engine.WIDTH - Engine.GUTTER))
        self.room = (v.width() / self._fit, v.height() / self._fit,
                     max(Engine.GUTTER, inset / self._fit))
        return QRectF(self._origin(), v.size() * self._factor)

    def _origin(self):
        v = self._viewport
        return v.topLeft() + QPointF(self._offset.x() * v.width(), self._offset.y() * v.height())

    def transform(self):
        shift = self._origin()
        return QTransform(self.zoom, 0, 0, self.zoom, shift.x(), shift.y())

    def map(self, point):
        return self.transform().map(QPointF(point))

    def unmap(self, point):
        return self.transform().inverted()[0].map(QPointF(point))

    def _fraction(self, delta):
        v = self._viewport
        return QPointF(delta.x() / v.width(), delta.y() / v.height())

    def _place(self, offset):
        edge = 1. - self._factor
        self._offset = QPointF(max(edge, min(0., offset.x())),
                               max(edge, min(0., offset.y())))

    def wheel(self, point, angle, pixels=0, *, smooth=False):
        # Pixel deltas preserve fine trackpad motion. A wheel detent is 120.
        steps = pixels / 80 if pixels else angle / 120
        return self.zoom_by(point, 1.2 ** max(-8., min(8., steps)), smooth=smooth)

    def zoom_by(self, point, ratio, *, smooth=False):
        if self._viewport.isEmpty() or ratio == 1.:
            return False
        # Accumulate wheel detents, but apply direct gestures to the visible frame.
        base = self._target if smooth and self._target is not None else self._factor
        # A reversal must not keep moving towards an old, distant target.
        if (base * ratio - self._factor) * (ratio - 1.) < 0.:
            base = self._factor
        factor = _zoom_factor(base * ratio)
        if factor == self._factor:
            # A reversal at a limit can cancel a pending move before its first frame.
            self.cancel_zoom()
            return False
        if factor == base:
            return False
        # Both the cursor and its point in the room use fractional coordinates.
        # A resize can change the room's aspect ratio even mid-gesture.
        self._cursor = self._fraction(QPointF(point) - self._viewport.topLeft())
        self._anchor = (self._cursor - self._offset) / self._factor
        self._start, self._target = self._factor, factor
        if self.dragging:
            self._last = QPointF(point)
        if not smooth or self.dragging:
            self.advance_zoom(1.)
        return True

    def advance_zoom(self, progress):
        if self._target is None:
            return False
        if progress >= 1.:
            self._factor, self._target = self._target, None
        else:
            self._factor = _zoom_factor(self._start * (self._target / self._start) ** max(0., progress))
        if self._factor == 1.:
            self.end()
        # Derive every frame from the original anchor. A clamped frame at
        # the edge must not introduce drift into the remaining frames.
        self._place(self._cursor - self._anchor * self._factor)
        return True

    def cancel_zoom(self):
        self._target = None

    def begin(self, point):
        if self._factor > 1. and not self._viewport.isEmpty():
            self.cancel_zoom()
            self._last = QPointF(point)

    def drag(self, point):
        if not self.dragging:
            return False
        point = QPointF(point)
        delta = point - self._last
        self._last = point
        old = self._offset
        self._place(old + self._fraction(delta))
        return old != self._offset

    def end(self):
        self._last = None
