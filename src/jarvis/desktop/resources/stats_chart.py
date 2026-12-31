"""Native time plots with an accessible, keyboard-driven sample cursor."""

from bisect import bisect_left
import math

from PySide6.QtCore import QDateTime, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QAbstractButton, QSizePolicy, QWidget

from ..design import color
from ..i18n import tr
from .stats_data import METRICS, RANGES, quantity, sensor_hint, summary, tooltip


_INK = {
    "blue": ("#2372c6", "#80bbff"), "teal": ("#008675", "#5ad7bf"),
    "violet": ("#8052bb", "#bf9af9"), "ochre": ("#a46712", "#efb962"),
    "rose": ("#c04b66", "#fa93ad"),
}


def ink(tone):
    return QColor(_INK[tone][QColor(color("bg")).lightness() < 128])


def face(widget, size, strong=False):
    font = QFont(widget.font())
    font.setPixelSize(size)
    font.setWeight(QFont.DemiBold if strong else QFont.Normal)
    return font


def stamp(seconds, pattern="HH:mm:ss"):
    return QDateTime.fromMSecsSinceEpoch(round(seconds * 1000)).toString(pattern)


def _draw(painter, rect, value, align=Qt.AlignLeft, tone="fg"):
    painter.setPen(QColor(color(tone)))
    painter.drawText(rect, align | Qt.AlignVCenter,
                     painter.fontMetrics().elidedText(value, Qt.ElideRight, max(0, int(rect.width()))))


class _Plot:
    """Geometry cache. Gaps in sampling break the trace even when times are irregular."""

    def __init__(self, key, rows, duration):
        self.key, self.rows, self.duration = key, rows, duration
        self.times = [r["ts"] for r in rows]
        self.end = self.times[-1] if self.times else 0
        self.gap = 7 if duration == 60 else 100
        _, self.unit, self.series = METRICS[key]
        samples = [r[name] for name, _, _ in self.series for r in rows if name in r]
        self.has_data = bool(samples)
        self.low, self.high = 0, 100
        if self.unit == "°C" and samples:
            self.low = min(0, 20 * math.floor(min(samples) / 20))
            self.high = max(100, 20 * math.ceil(max(samples) / 20))
        elif self.unit == "B/s":
            peak = max(samples, default=0)
            self.high = 2 ** math.ceil(math.log2(max(1024, peak)))
        elif self.unit == "MHz":
            peak = max(samples, default=0)
            step = 100 if peak <= 1000 else 500
            self.high = max(step, step * math.ceil(peak / step))
        self.rect = QRectF()
        self.paths = []

    def x(self, time):
        return self.rect.right() - self.rect.width() * (self.end - time) / self.duration

    def y(self, value):
        return self.rect.bottom() - self.rect.height() * (value - self.low) / (self.high - self.low)

    def _build(self, rect):
        self.rect = rect
        self.paths.clear()
        for name, _, tone in self.series:
            line, area = QPainterPath(), QPainterPath()
            dots, previous, last = [], 0, None
            for row in self.rows:
                if name not in row:
                    previous = 0
                    continue
                stamp = row["ts"]
                point = QPointF(self.x(stamp), self.y(row[name]))
                if not previous or stamp - previous > self.gap:
                    if last is not None:
                        area.lineTo(last.x(), rect.bottom())
                        area.closeSubpath()
                    line.moveTo(point)
                    area.moveTo(point.x(), rect.bottom())
                    dots.append(point)
                else:
                    line.lineTo(point)
                area.lineTo(point)
                previous, last = stamp, point
            if last is not None:
                area.lineTo(last.x(), rect.bottom())
                area.closeSubpath()
                if last != dots[-1]:
                    dots.append(last)
                self.paths.append((tone, line, area, dots))

    def prepare(self, rect):
        if rect != self.rect:
            self._build(rect)

    def paint(self, painter, mini=False):
        for tone, line, area, dots in self.paths:
            shade = ink(tone)
            wash = QLinearGradient(self.rect.topLeft(), self.rect.bottomLeft())
            shade.setAlpha(46 if len(self.series) == 1 else 25)
            wash.setColorAt(0, shade)
            shade.setAlpha(6)
            wash.setColorAt(1, shade)
            painter.fillPath(area, wash)
            shade.setAlpha(255)
            painter.strokePath(line, QPen(shade, 1.35 if mini else 1.85,
                                          Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.setPen(Qt.NoPen)
            painter.setBrush(shade)
            for point in dots:
                radius = 1.4 if mini else 2.8 if point == dots[-1] else 1.6
                painter.drawEllipse(point, radius, radius)


class MetricButton(QAbstractButton):
    """Resource selector and one-minute sparkline."""

    def __init__(self, key):
        super().__init__()
        self.key = key
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMaximumHeight(96)
        self.display([])

    def sizeHint(self):
        return QSize(220, 78)

    def display(self, rows):
        self.plot = _Plot(self.key, rows, 60)
        row = rows[-1] if rows else {}
        self.title = tr(METRICS[self.key][0])
        self.value, self.note = summary(self.key, row)
        self.short = quantity(row.get("disk_pct"), "%") if self.key == "disk" else self.value
        self.warning = self.key == "disk" and row.get("disk_health") in ("warning", "critical")
        caption = "  ".join((self.title, self.value, self.note))
        hint = sensor_hint(self.key, row)
        self.setAccessibleName(caption)
        self.setAccessibleDescription(hint)
        self.setToolTip(tooltip(caption + "\n" + hint if hint else caption))
        self.update()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.click()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            rtl, w, h = self.isRightToLeft(), self.width(), self.height()
            leading = Qt.AlignRight if rtl else Qt.AlignLeft
            accent = ink(self.plot.series[0][2])
            bg = QColor(color("pressed" if self.isDown() else "hover"))
            if self.isChecked():
                bg = QColor(accent)
                bg.setAlpha(26)
            elif not self.underMouse():
                bg = Qt.transparent
            p.setBrush(bg)
            p.setPen(QPen(QColor(color("focus")), 1.5) if self.hasFocus() else Qt.NoPen)
            p.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 9, 9)
            if self.isChecked():
                x = w - 3 if rtl else 3
                p.setPen(QPen(accent, 3, Qt.SolidLine, Qt.RoundCap))
                p.drawLine(QPointF(x, h * .29), QPointF(x, h * .71))
            note_tone = "error" if self.warning else "muted"
            if h >= 70:
                mini = max(36, min(w - 165, 73))
                chart = QRectF(w - mini - 13 if rtl else 13, h * .25, mini, h * .5)
                p.setPen(QColor(color("border")))
                p.drawLine(chart.bottomLeft(), chart.bottomRight())
                self.plot.prepare(chart)
                self.plot.paint(p, mini=True)
                width, x = w - mini - 34, 10 if rtl else mini + 24
                p.setFont(face(self, 13, True))
                _draw(p, QRectF(x, h / 2 - 30, width, 18), self.title, leading)
                p.setFont(face(self, 16, True))
                primary = self.short if p.fontMetrics().horizontalAdvance(self.value) > width else self.value
                if p.fontMetrics().horizontalAdvance(primary) > width:
                    p.setFont(face(self, 13, True))
                _draw(p, QRectF(x, h / 2 - 12, width, 23), primary, leading)
                p.setFont(face(self, 12))
                _draw(p, QRectF(x, h / 2 + 12, width, 18), self.note, leading, note_tone)
            else:
                p.setFont(face(self, 13, True))
                limit = min(w - 64, p.fontMetrics().horizontalAdvance(self.short) + 2)
                y = h / 2 - (19 if h >= 40 else 9.5)
                _draw(p, QRectF(12 if rtl else w - limit - 12, y, limit, 19), self.short, leading)
                _draw(p, QRectF(limit + 19 if rtl else 12, y, w - limit - 31, 19), self.title, leading)
                if h >= 40:
                    p.setFont(face(self, 12))
                    _draw(p, QRectF(12, y + 20, w - 24, 18), self.note, leading, note_tone)


class Timeline(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(92)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.cursor_time = None
        self.display("cpu", [], 60)

    def display(self, key, rows, duration):
        if not rows or not self.cursor_time or self.cursor_time < rows[0]["ts"]:
            self.cursor_time = None
        self.plot = _Plot(key, rows, duration)
        if not self.plot.has_data:
            self.cursor_time = None
        self.setAccessibleName(tr("{}，最近 {}", tr(METRICS[key][0]), tr(RANGES[duration])))
        self._describe()
        self.update()

    def _index(self):
        times = self.plot.times
        if not times or self.cursor_time is None:
            return -1
        i = min(bisect_left(times, self.cursor_time), len(times) - 1)
        if i and self.cursor_time - times[i - 1] < times[i] - self.cursor_time:
            i -= 1
        return i

    def _values(self, row):
        return "    ".join(tr(label) + " " + quantity(row.get(key), self.plot.unit)
                           for key, label, _ in self.plot.series)

    def _describe(self):
        if not self.plot.has_data:
            self.setAccessibleDescription(tr("设备未提供此项数据") if self.plot.times else "")
            return
        instruction = tr("用左右方向键查看采样值，按 Esc 返回最新数据。")
        if self.plot.rows:
            row = self.plot.rows[self._index()]
            instruction = stamp(row["ts"], "MM-dd HH:mm:ss") + "  " + self._values(row) + "\n" + instruction
        self.setAccessibleDescription(instruction)

    def clear_cursor(self):
        self.cursor_time = None
        self._describe()
        self.update()

    def mouseMoveEvent(self, event):
        rect = self.plot.rect
        if self.plot.has_data and rect.contains(event.position()) and rect.width() > 0:
            previous = self._index()
            target = self.plot.end - self.plot.duration * (rect.right() - event.position().x()) / rect.width()
            self.cursor_time = target
            if abs(target - self.plot.times[self._index()]) > max(self.plot.gap, self.plot.duration / rect.width() * 6):
                self.cursor_time = None
            if self._index() != previous:
                self._describe()
            self.update()
        elif self.cursor_time is not None:
            self.clear_cursor()

    def leaveEvent(self, event):
        self.clear_cursor()
        super().leaveEvent(event)

    def focusOutEvent(self, event):
        self.clear_cursor()
        super().focusOutEvent(event)

    def keyPressEvent(self, event):
        times = self.plot.times
        if event.key() == Qt.Key_Escape and self.cursor_time is not None:
            self.clear_cursor()
            return
        i = self._index()
        if i < 0:
            i = len(times) - 1
        target = {Qt.Key_Left: i - 1, Qt.Key_Right: i + 1,
                  Qt.Key_Home: 0, Qt.Key_End: len(times) - 1}.get(event.key())
        if target is None or not self.plot.has_data:
            return super().keyPressEvent(event)
        self.cursor_time = times[max(0, min(target, len(times) - 1))]
        self._describe()
        self.update()

    def _cursor(self, p, row):
        rect = self.plot.rect
        x = self.plot.x(row["ts"])
        p.setPen(QPen(QColor(color("muted")), 1, Qt.DashLine))
        p.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
        for name, _, tone in self.plot.series:
            if name in row:
                p.setPen(QPen(QColor(color("bg")), 1.5))
                p.setBrush(ink(tone))
                p.drawEllipse(QPointF(x, self.plot.y(row[name])), 4, 4)
        p.setFont(face(self, 12))
        date, values = stamp(row["ts"], "MM-dd HH:mm:ss"), self._values(row)
        width = min(rect.width(), max(p.fontMetrics().horizontalAdvance(v) for v in (date, values)) + 20)
        left = x + 10 if x + width + 10 < rect.right() else max(rect.left(), x - width - 10)
        box = QRectF(left, rect.top() + 3, width, 48)
        p.setPen(QColor(color("border")))
        p.setBrush(QColor(color("bg")))
        p.drawRoundedRect(box, 6, 6)
        _draw(p, box.adjusted(9, 2, -9, -23), date, tone="muted")
        _draw(p, box.adjusted(9, 21, -9, -3), values)

    def paintEvent(self, event):
        plot = self.plot
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            p.setFont(face(self, 11 if self.width() < 520 else 12))
            fm = p.fontMetrics()
            ticks = 4 if self.height() >= 156 else 2
            marks = [plot.low + (plot.high - plot.low) * i / ticks for i in range(ticks + 1)]
            labels = [quantity(value, plot.unit, 0) for value in marks]
            gap = max(fm.horizontalAdvance(t) for t in labels) + 12
            rect = QRectF(6, 11, max(1, self.width() - gap - 12), self.height() - 38)
            plot.prepare(rect)
            for tick, label in zip(marks, labels):
                y = plot.y(tick)
                p.setPen(QColor(color("border" if tick == plot.low else "line")))
                p.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
                _draw(p, QRectF(rect.right() + 9, y - 10, gap - 7, 20), label, tone="muted")
            if plot.times:
                pattern = "HH:mm:ss" if plot.duration == 60 else "HH:mm"
                count = 4 if rect.width() >= 6 * (fm.horizontalAdvance(stamp(plot.end, pattern)) + 6) else 2
                for i in range(count + 1):
                    t = plot.end - plot.duration * (1 - i / count)
                    x = plot.x(t)
                    label = stamp(t, pattern)
                    width = fm.horizontalAdvance(label) + 4
                    start = max(rect.left(), min(x - width / 2, rect.right() - width))
                    _draw(p, QRectF(start, rect.bottom() + 5, width, 18), label, Qt.AlignCenter, "muted")
                    if i not in (0, count):
                        p.setPen(QPen(QColor(color("line")), 1, Qt.DotLine))
                        p.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
            plot.paint(p)
            if not plot.has_data or len(plot.times) == 1:
                warming_up = len(plot.times) == 1 and (plot.duration == 60 or plot.has_data)
                msg = tr("等待更多采样") if warming_up else tr("设备未提供此项数据")
                p.setFont(face(self, 13))
                _draw(p, rect.adjusted(8, 0, -8, 0), msg, Qt.AlignCenter, "muted")
            i = self._index()
            if i >= 0:
                self._cursor(p, plot.rows[i])
            if self.hasFocus():
                p.setPen(QPen(QColor(color("focus")), 1.2))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 6, 6)
