"""Per-model reasoning controls in a single native menu."""

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QCheckBox, QHBoxLayout, QLabel, QSlider, QVBoxLayout, QWidget, QWidgetAction,
)

from ..i18n import bind, labeled, labels, tr
from ..design import ComposerMenu, color, icon, motion_curve, motion_enabled, on_motion_disabled


EFFORTS = labels({"none": "无", "minimal": "极低", "low": "低", "medium": "中",
           "high": "高", "xhigh": "超高", "max": "最高", "ultra": "极高", "persistent": "持续"})


class _EffortSlider(QSlider):
    """The track, stops and captions share one continuous drag target."""

    def __init__(self, levels, selected):
        super().__init__(Qt.Orientation.Horizontal)
        self.labels = [EFFORTS[key] for key in levels]
        self.setRange(0, max(0, len(levels) - 1))
        self.setPageStep(1)
        self.setValue(levels.index(selected) if selected in levels else 0)
        self.setEnabled(bool(levels) and (len(levels) > 1 or selected not in levels))
        if not levels:
            self.hide()
        bind(self, 'accessibleName', "推理强度")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def _inset(self):
        return max(16, self.fontMetrics().horizontalAdvance(tr("超高")) / 2 + 2)

    def sizeHint(self):
        metrics = self.fontMetrics()
        width = max((metrics.horizontalAdvance(text) for text in self.labels), default=0)
        return QSize(max(232, (width + 8) * len(self.labels)), 30 + metrics.height())

    def _select(self, event):
        inset = self._inset()
        span = max(1, self.width() - 2 * inset)
        x = event.position().x()
        if self.isRightToLeft():
            x = self.width() - x
        step = (x - inset) / span * self.maximum()
        self.setSliderPosition(int(step + .5))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setSliderDown(True)
            self._select(event)

    def mouseMoveEvent(self, event):
        if self.isSliderDown():
            self._select(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.isSliderDown():
            self._select(event)
            self.setSliderDown(False)

    def wheelEvent(self, event):
        # Ignore trackpad momentum when the popup appears under the pointer.
        event.ignore()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            inset = self._inset()
            step = (self.width() - 2 * inset) / max(1, self.maximum())
            start = inset if self.maximum() else self.width() / 2
            # The custom thumb must move in the same direction as native arrow keys.
            delta = -step if self.isRightToLeft() else step
            if self.isRightToLeft():
                start = self.width() - start
            current = start + self.value() * delta
            if self.maximum():
                for end, ink in ((self.width() - start, "border"), (current, "fg")):
                    painter.setPen(QPen(QColor(color(ink)), 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    painter.drawLine(QPointF(start, 13), QPointF(end, 13))
            for i, label in enumerate(self.labels):
                x = start + i * delta
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(color("bg" if i < self.value() else "subtle")))
                painter.drawEllipse(QPointF(x, 13), 1.5, 1.5)
                painter.setPen(QColor(color("fg" if i == self.value() else "muted")))
                painter.drawText(QRectF(x - step / 2, 25, step, self.height() - 25), Qt.AlignCenter, label)
            painter.setPen(QPen(QColor(color("bg")), 1.5))
            painter.setBrush(QColor(color("fg")))
            painter.drawEllipse(QPointF(current, 13), 8, 8)
            if self.hasFocus() and not self.isSliderDown():
                painter.setPen(QPen(QColor(color("focus")), 1.25))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(QPointF(current, 13), 10, 10)


class _FastSwitch(QCheckBox):
    def __init__(self, supported, active):
        super().__init__(tr("加速"))
        self.setChecked(active)
        self.setEnabled(supported or active)
        self.setAccessibleName(self.text())
        self.setAccessibleDescription(tr("可能消耗更多额度") if supported else
                                      tr("暂不可用，请关闭加速") if active else tr("当前模型不支持加速"))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._slide = QVariantAnimation(self)
        self._slide.setDuration(140)
        self._slide.setEasingCurve(motion_curve())
        self._slide.valueChanged.connect(self.update)
        self.toggled.connect(self._animate)
        on_motion_disabled(self._finish)

    def _finish(self):
        self._slide.stop()
        self.update()

    def _position(self):
        if self._slide.state() == self._slide.State.Running:
            return self._slide.currentValue()
        return float(self.isChecked())

    def _animate(self, on):
        if motion_enabled():
            start = self._position() if self._slide.state() == self._slide.State.Running else float(not on)
            self._slide.stop()
            self._slide.setStartValue(start)
            self._slide.setEndValue(float(on))
            self._slide.start()

    def sizeHint(self):
        return QSize(226, max(48, self.fontMetrics().height() * 2 + 8))

    def hitButton(self, point):
        return self.rect().contains(point)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QColor(color("line")))
            painter.drawLine(8, 0, self.width() - 8, 0)
            painter.setPen(Qt.PenStyle.NoPen)
            if self.isEnabled() and self.underMouse():
                painter.setBrush(QColor(color("pressed" if self.isDown() else "hover")))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(0, 3, 0, 0), 10, 10)
            y = self.height() // 2 + 1
            ink = "fg" if self.isEnabled() else "disabled"
            icon("lightning", 16, ink).paint(painter, 8, y - 17, 16, 16)
            painter.setPen(QColor(color(ink)))
            painter.drawText(30, 3, self.width() - 80, y - 3, Qt.AlignVCenter, self.text())
            font = painter.font()
            font.setPixelSize(12)
            painter.setFont(font)
            painter.setPen(QColor(color("muted")))
            painter.drawText(30, y - 1, self.width() - 80, y - 3, Qt.AlignVCenter, self.accessibleDescription())
            rail = QRectF(self.width() - 40, y - 9, 32, 18)
            if self.hasFocus():
                painter.setPen(QPen(QColor(color("focus")), 1.25))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(rail.adjusted(-2, -2, 2, 2), 11, 11)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(color("fg" if self.isChecked() else "track")))
            painter.drawRoundedRect(rail, 9, 9)
            painter.setBrush(QColor(color("bg")))
            painter.drawEllipse(QPointF(rail.left() + 9 + 14 * self._position(), y), 7, 7)


class ReasoningMenu(ComposerMenu):
    changed = Signal(str, object)

    def __init__(self, parent, choices, options):
        super().__init__(parent)
        self.choices = choices
        _, levels, default, supported = choices
        bind(self, 'accessibleName', "推理强度与加速")
        panel = QWidget()
        rows = QVBoxLayout(panel)
        rows.setContentsMargins(0, 6, 0, 0)
        rows.setSpacing(6)
        title = QHBoxLayout()
        title.setContentsMargins(8, 0, 8, 0)
        title.addWidget(labeled(QLabel, "推理强度"), 1)
        self.current = QLabel()
        self.current.setProperty("muted", True)
        title.addWidget(self.current)
        rows.addLayout(title)
        self.slider = _EffortSlider(levels, options["effort"] or default)
        self.fast = _FastSwitch(supported, options.get("fast") is True)
        for control in (self.slider, self.fast):
            # The native macOS focus ring follows the stock handle geometry.
            control.setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect, False)
            rows.addWidget(control)
            control.installEventFilter(self)
        action = QWidgetAction(self)
        action.setDefaultWidget(panel)
        self.addAction(action)
        selected = options["effort"]
        self._label(selected if not levels or selected in levels else "")
        self.slider.valueChanged.connect(self._select)
        self.slider.sliderReleased.connect(self._confirm)
        self.fast.toggled.connect(lambda on: self.changed.emit("fast", on))

    def _label(self, effort):
        self._selection = effort
        label = EFFORTS.get(effort, tr("默认"))
        self.current.setText(label)
        self.slider.setAccessibleDescription(label)

    def _select(self, index):
        effort = self.choices[1][index]
        self._label(effort)
        self.changed.emit("effort", effort)

    def _confirm(self):
        # The first stop can already be under the thumb after a capability
        # change, so clicking it may not have emitted valueChanged.
        if not self._selection and self.slider.isEnabled():
            self._select(self.slider.value())

    def focusNextPrevChild(self, forward):
        target = self.fast if self.slider.hasFocus() else self.slider
        if target.isEnabled():
            target.setFocus(Qt.FocusReason.TabFocusReason)
        return True

    def eventFilter(self, control, event):
        if event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if control is self.fast:
                if not event.isAutoRepeat():
                    self.fast.click()
            else:
                self._confirm()
                self.close()
            return True
        return super().eventFilter(control, event)
