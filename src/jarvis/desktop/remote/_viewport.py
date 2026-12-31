"""Local zoom for the remote desktop. Scroll positions are physical pixels."""

from PySide6.QtCore import QRectF, QSignalBlocker, QSize, Qt
from PySide6.QtWidgets import QScrollBar

from ..i18n import tr


ZOOM_LEVELS = (0, 75, 100, 125, 150, 200)


class Viewport:
    """Keep a single destination rectangle for paint, cursor, IME and clicks.

    The canvas stays the size of the window. Even at 200% we draw the original
    bounded QImage with a clip, never a second full-size, upscaled bitmap.
    """

    def __init__(self, canvas, moved):
        self._canvas = canvas
        self.zoom = 0
        self.horizontal = QScrollBar(Qt.Horizontal, canvas)
        self.vertical = QScrollBar(Qt.Vertical, canvas)
        # A remote desktop always grows to the right, even in an RTL shell.
        self.horizontal.setLayoutDirection(Qt.LeftToRight)
        for bar in (self.horizontal, self.vertical):
            bar.hide()
            bar.setFocusPolicy(Qt.StrongFocus)
            bar.valueChanged.connect(moved)
        self.translate()

    def translate(self):
        self.horizontal.setAccessibleName(tr("水平滚动画面"))
        self.vertical.setAccessibleName(tr("垂直滚动画面"))

    @staticmethod
    def _axis(bar, length, page, step):
        # Preserve the same area on resize or a decoder resolution change.
        # Keep a deliberately scrolled-to edge pinned through the transition.
        old, pos = bar.maximum(), bar.value()
        limit = max(0, length - page)
        if not old:
            offset = limit // 2
        elif pos in (0, old):
            offset = limit if pos else 0
        else:
            center = (pos + bar.pageStep() / 2) / (old + bar.pageStep())
            offset = round(center * length - page / 2)
        with QSignalBlocker(bar):
            bar.setRange(0, limit)
            bar.setPageStep(page)
            bar.setSingleStep(step)
            bar.setValue(offset)
        bar.setVisible(bool(limit))

    def layout(self, image):
        widget = self._canvas
        width, height = widget.width(), widget.height()
        ratio = widget.devicePixelRatioF()
        h, v = self.horizontal, self.vertical
        if not self.zoom or image.isNull() or not width or not height:
            for bar in (h, v):
                with QSignalBlocker(bar):
                    bar.setRange(0, 0)
                bar.hide()
            return
        size = image.size() * (self.zoom / 100)
        # A scrollbar on one axis can make the other one necessary.
        right = min(max(0, width - 1), v.sizeHint().width())
        bottom = min(max(0, height - 1), h.sizeHint().height())
        area = widget.size() * ratio
        across, down = size.width() > area.width(), size.height() > area.height()
        if down or across:
            small = QSize(width - right, height - bottom) * ratio
            across |= size.width() > small.width()
            down |= size.height() > small.height()
        if down:
            width -= right
        if across:
            height -= bottom
        x = right if down and widget.isRightToLeft() else 0
        h.setGeometry(x, height, width, bottom)
        v.setGeometry(0 if x else width, 0, right, height)
        area = QSize(width, height) * ratio
        step = max(1, round(24 * ratio))
        self._axis(h, size.width(), area.width(), step)
        self._axis(v, size.height(), area.height(), step)

    def visible(self):
        area = QRectF(self._canvas.rect())
        if not self.horizontal.isHidden():
            area.setBottom(self.horizontal.y())
        if not self.vertical.isHidden():
            if self._canvas.isRightToLeft():
                area.setLeft(self.vertical.width())
            else:
                area.setRight(self.vertical.x())
        return area

    def destination(self, image):
        area = self.visible()
        if image.isNull() or area.isEmpty():
            return QRectF()
        ratio = self._canvas.devicePixelRatioF()
        available = area.size().toSize() * ratio
        if self.zoom:
            size = image.size() * (self.zoom / 100)
        else:
            size = image.size().scaled(available, Qt.KeepAspectRatio).expandedTo(QSize(1, 1))
        x = max(0, (available.width() - size.width()) // 2) - self.horizontal.value()
        y = max(0, (available.height() - size.height()) // 2) - self.vertical.value()
        return QRectF(area.x() + x / ratio, area.y() + y / ratio, size.width() / ratio, size.height() / ratio)
