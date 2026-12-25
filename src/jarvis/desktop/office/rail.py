"""Vertical switch between two views of the same conversation."""

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QAbstractButton, QApplication, QWidget

from ..i18n import bind
from ..design import color, motion_curve, motion_enabled, on_motion_disabled


class _Choice(QAbstractButton):
    """Keep native buttons for keyboard and accessibility, with one shared thumb."""

    def __init__(self, rail, label):
        super().__init__(rail)
        bind(self, "text", label)
        bind(self, "accessibleName", label)
        bind(self, "toolTip", label)
        self.setCheckable(True)
        self.setAutoExclusive(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self._start = None

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Enter, QEvent.Leave):
            self.parentWidget().update(self.geometry())
        elif kind == QEvent.UngrabMouse and self._start is not None:
            self.parentWidget().finish()
        return super().event(event)

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return super().mousePressEvent(event)
        self.setDown(True)
        self._start = self.y() + event.position().y()

    def mouseMoveEvent(self, event):
        if self._start is None:
            return
        rail = self.parentWidget()
        y = self.y() + event.position().y()
        if rail.dragging or abs(y - self._start) >= QApplication.startDragDistance():
            rail.dragging = True
            rail.motion.stop()
            rail.slide(max(0., min(1., y / self.height() - .5)))

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or self._start is None:
            return super().mouseReleaseEvent(event)
        rail = self.parentWidget()
        self._start = None
        self.setDown(False)
        point = self.pos() + event.position().toPoint()
        # Permit a little overshoot past either end of the track when sliding.
        target = rail.rect().adjusted(-14, -24, 14, 24) if rail.dragging else rail.rect()
        rail.dragging = False
        choice = rail.office if point.y() >= rail.office.y() else rail.dialog
        if target.contains(point) and not choice.isChecked():
            choice.click()
            return
        rail.settle()

    def keyPressEvent(self, event):
        if not event.modifiers():
            if event.key() in (Qt.Key_Up, Qt.Key_Down, Qt.Key_Home, Qt.Key_End):
                rail = self.parentWidget()
                button = rail.dialog if event.key() in (Qt.Key_Up, Qt.Key_Home) else rail.office
                button.setFocus(Qt.TabFocusReason)
                button.click()
                return
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                self.click()
                return
        super().keyPressEvent(event)

    def hideEvent(self, event):
        self._start = None
        self.setDown(False)
        super().hideEvent(event)

    def paintEvent(self, event):
        # The track paints both labels, including the portion under the thumb.
        if self.hasFocus() and self.property("focusVisible"):
            with QPainter(self) as painter:
                painter.setRenderHint(QPainter.Antialiasing)
                painter.setPen(QPen(QColor("#ffffff" if self.isChecked() else color("focus")), 1.5))
                painter.drawRoundedRect(self.rect().adjusted(5, 5, -5, -5), 8, 8)


class ViewRail(QWidget):
    requested = Signal(bool)
    gutter = 46

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("viewRail")
        bind(self, 'accessibleName', "会话视图")
        self.setFixedSize(38, 136)
        self.position = 0.
        self.dragging = False
        self.dialog = _Choice(self, "对话框")
        self.office = _Choice(self, "办公室")
        self.dialog.setChecked(True)
        for i, button in enumerate((self.dialog, self.office)):
            button.setGeometry(0, i * 68, self.width(), 68)
            # Assistive technology can toggle a button without clicking it.
            button.toggled.connect(lambda checked, office=bool(i): checked and self.requested.emit(office))
        self.motion = QVariantAnimation(self)
        self.motion.setEasingCurve(motion_curve())
        self.motion.setDuration(165)
        self.motion.valueChanged.connect(self.slide)
        on_motion_disabled(self.finish)

    def select(self, office):
        (self.office if office else self.dialog).setChecked(True)
        self.settle()

    def settle(self):
        self.motion.stop()
        end = float(self.office.isChecked())
        if not self.isVisible() or not motion_enabled() or self.position == end:
            self.slide(end)
            return
        self.motion.setStartValue(self.position)
        self.motion.setEndValue(end)
        self.motion.start()

    def slide(self, value):
        self.position = value
        self.update()

    def finish(self):
        self.motion.stop()
        self.dragging = False
        for button in (self.dialog, self.office):
            button._start = None
            button.setDown(False)
        self.slide(float(self.office.isChecked()))

    def hideEvent(self, event):
        self.finish()
        super().hideEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QColor(color("fieldEdge")))
            painter.setBrush(QColor(color("side")))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 14, 14)
            font = painter.font()
            font.setPixelSize(13)
            font.setWeight(QFont.Weight.Medium)
            painter.setFont(font)
            metrics = painter.fontMetrics()
            baseline = (metrics.ascent() - metrics.descent()) / 2
            labels = []
            for button in (self.dialog, self.office):
                rect = QRectF(button.geometry())
                if button.underMouse() and not button.isChecked() and not self.dragging:
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(QColor(color("hover")))
                    painter.drawRoundedRect(rect.adjusted(3, 3, -3, -3), 11, 11)
                painter.setPen(QColor(color("sideText")))
                text = button.text()
                if len(text) <= 3 and all(0x3000 <= ord(ch) <= 0xD7FF for ch in text):
                    for i, char in enumerate(text):
                        point = QPointF((rect.width() - metrics.horizontalAdvance(char)) / 2,
                                        rect.center().y() + (i - (len(text) - 1) / 2) * 16 + baseline)
                        painter.drawText(point, char)
                        labels.append((point, char))
                else:
                    # Rotate complete shaped words, never separate the letters.
                    self._word(painter, rect, text)
                    labels.append((rect, text))
            handle = QPainterPath()
            handle.addRoundedRect(QRectF(3, 3 + self.position * 68, self.width() - 6, 62), 11, 11)
            painter.fillPath(handle, QColor("#3664ce"))
            painter.setClipPath(handle)
            painter.setPen(Qt.white)
            for position, text in labels:
                if isinstance(position, QPointF):
                    painter.drawText(position, text)
                else:
                    self._word(painter, position, text)

    @staticmethod
    def _word(painter, rect, text):
        painter.save()
        painter.translate(rect.center())
        painter.rotate(-90)
        face = painter.font()
        while face.pixelSize() > 9 and painter.fontMetrics().horizontalAdvance(text) > 61:
            face.setPixelSize(face.pixelSize() - 1)
            painter.setFont(face)
        shown = painter.fontMetrics().elidedText(text, Qt.ElideRight, 62)
        painter.drawText(QRectF(-32, -16, 64, 32), Qt.AlignCenter, shown)
        painter.restore()
