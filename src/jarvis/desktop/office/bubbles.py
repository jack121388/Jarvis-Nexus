"""Readable, screen-space speech anchored to the animated office occupants."""

import re
import sys
from dataclasses import dataclass
from math import ceil, cos, floor, tau

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QTextLayout, QTextOption

from ..chat.markdown import plain_text


_MARKUP = re.compile(r"(?m)^ {0,3}(?:#{1,6}|[-+*>]|\d+[.)])\s|\*\*|__|~~|`|\]\(")


@dataclass(frozen=True)
class Speech:
    key: str
    text: str
    head: QPointF
    updated: float
    moving: bool = False
    dots: bool = False
    speaking: bool = False
    reporting: bool = False


def _clamp(value, lo, hi):
    return max(lo, min(hi, value))


def _wrap(text, pixels, limit):
    font = QFont("PingFang SC" if sys.platform == "darwin" else "Microsoft YaHei UI")
    font.setPixelSize(pixels)
    font.setWeight(QFont.Weight.Medium)
    # QTextLayout lays out a single paragraph. A line separator inside it
    # preserves explicit breaks without interpreting markup or loading URLs.
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\u2028")
    layout = QTextLayout(text, font)
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    option.setTabStopDistance(pixels * 2)
    layout.setTextOption(option)
    layout.setCacheEnabled(True)
    layout.beginLayout()
    width = 0
    while (line := layout.createLine()).isValid():
        line.setLineWidth(limit)
        width = max(width, line.naturalTextWidth())
    layout.endLayout()
    return layout, min(limit, ceil(width))


@dataclass
class _Card:
    speech: Speech
    box: QRectF
    tip: QPointF
    layout: QTextLayout
    rows: int
    line: int

    @property
    def overflow(self):
        return self.layout.lineCount() - self.rows

    def path(self):
        r, tip = self.box, self.tip
        paper = QPainterPath()
        radius = 16 if self.speech.key == "boss" else 13
        paper.addRoundedRect(r, radius, radius)
        tail = QPainterPath(tip)
        if tip.y() > r.bottom() or tip.y() < r.top():
            neck = _clamp(tip.x(), r.left() + 18, r.right() - 18)
            y = r.bottom() - 1 if tip.y() > r.bottom() else r.top() + 1
            tail.lineTo(neck - 8, y)
            tail.lineTo(neck + 8, y)
        else:
            x = r.right() - 1 if tip.x() > r.right() else r.left() + 1
            tail.lineTo(x, tip.y() - 9)
            tail.lineTo(x, tip.y() + 9)
        tail.closeSubpath()
        return paper.united(tail)

    def paint(self, painter, first, t):
        boss = self.speech.key == "boss"
        path = self.path()
        painter.save()
        try:
            painter.setPen(Qt.NoPen)
            for radius, alpha in ((6, 10), (2, 20)):
                shade = QColor(67, 49, 65, alpha)
                painter.setPen(QPen(shade, radius))
                painter.setBrush(shade)
                painter.drawPath(path.translated(0, 2))
            painter.setBrush(QColor("#fffdf6" if boss else "#fffefa"))
            painter.setPen(QPen(QColor("#878e612b" if boss else "#7065513c"), 1))
            painter.drawPath(path)

            r = self.box
            if self.speech.dots:
                painter.setPen(Qt.NoPen)
                for i in range(3):
                    pulse = .5 + .5 * cos(tau * (t - i * .17))
                    painter.setBrush(QColor(84, 66, 46, round(72 + 180 * pulse)))
                    point = r.center() + QPointF((i - 1) * 10, 1 - 3 * pulse)
                    painter.drawEllipse(point, 3, 3)
                return
            top = r.center().y() - self.rows * self.line / 2
            left = r.left() + (14 if boss else 11)
            painter.setPen(QColor("#1d2028"))
            painter.setClipRect(r.adjusted(6, 2, -6, -2), Qt.IntersectClip)
            for row in range(self.rows):
                line = self.layout.lineAt(first + row)
                y = top + row * self.line + (self.line - line.height()) / 2
                line.draw(painter, QPointF(round(left), round(y)))
            if self.overflow:
                height = self.rows * self.line
                thumb = max(7, height * self.rows / self.layout.lineCount())
                y = top + (height - thumb) * first / self.overflow
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor("#997d6c61"))
                painter.drawRoundedRect(QRectF(r.right() - 9, y, 3, thumb), 1.5, 1.5)
        finally:
            painter.restore()


class Bubbles:
    def __init__(self):
        self.clear()

    def clear(self):
        self._wraps = {}
        self._used = set()
        self._cards = []
        self._active = ()
        self._since = 0
        self._reading = ""
        self._blocked = False
        self._visible = {}
        self._turn_id = ""
        self._hold = self._time = 0
        self._scroll = {}

    def hit(self, point):
        return next((c.speech.key for c in self._cards if c.box.contains(point)), "")

    def wheel(self, point, delta):
        for card in self._cards:
            if card.box.contains(point) and card.overflow:
                key = card.speech.key
                offset = self._scroll.get(key, 0) - delta / 120 * max(1, card.rows // 2)
                self._scroll[key] = _clamp(offset, 0, card.overflow)
                if key != "boss":
                    self._reading, self._hold = key, self._time + 4
                return True
        return False

    def _card(self, speech, pixels, max_width, max_rows):
        boss = speech.key == "boss"
        line = round(pixels * (1.5 if boss else 1.38))
        pad = 30 if boss else 24
        limit = floor(max_width) - pad
        if boss:
            # A one-pixel camera movement should not rewrap a long reply.
            limit -= limit % pixels
        # A long streaming answer can append several times per second. Keep
        # the preview stable until the user scrolls, then lay out all of it.
        text = speech.text
        if boss and speech.key not in self._scroll:
            text = text[:4096]
        while True:
            token = speech.key, text, pixels, limit
            if token not in self._wraps:
                body = plain_text(text) if boss and _MARKUP.search(text) else text
                self._wraps[token] = _wrap(body or text, pixels, limit)
            self._used.add(token)
            layout, width = self._wraps[token]
            if len(text) == len(speech.text) or layout.lineCount() > max_rows:
                break
            text = speech.text
        rows = min(max_rows, layout.lineCount())
        padding = 16 if boss else 12
        if pixels == 14:
            padding = 10
        height = rows * line + padding
        box = QRectF(0, 0, max(46, width + pad), height)
        return _Card(speech, box, QPointF(), layout, rows, line)

    def _employee(self, speech, bounds, left, right):
        w, head = bounds.width(), speech.head
        if speech.reporting:
            # Leave room to the left for the answer and to the right for
            # the first person waiting. The tip stays over the speaker.
            half = _clamp(w * .11, 68, 136)
            left, right = max(left, head.x() - half), min(right, head.x() + half)
        compact = bounds.height() < 190
        pixels = 14 if compact or w < 610 else 15 if w < 870 else 16
        tip = 5 if compact else _clamp(round(w / 86), 6, 12)
        bottom = floor(head.y() - 2 - tip)
        space = floor((bottom - bounds.top() - (12 if pixels == 14 else 14)) / round(pixels * 1.38))
        if space < 1 or right - left < 60:
            return None
        card = self._card(speech, pixels, min(21 * pixels, right - left), min(space, 4))
        width = card.box.width()
        x = _clamp(round(head.x() - width / 2), left, right - width)
        card.box.moveBottomLeft(QPointF(x, bottom))
        card.tip = QPointF(head.x(), head.y() - 2.5)
        return card

    def _employees(self, pair, bounds, turn, scale):
        left, right = bounds.left() + 3, bounds.right() - 3
        cards = [self._employee(s, bounds, left, right) for s in pair]
        cards = [c for c in cards if c]
        if len(cards) < 2:
            return cards
        a, b = sorted(cards, key=lambda c: c.tip.x())
        face = 26 * scale
        if (not a.box.adjusted(-6, -12, 6, 12).intersects(b.box)
                and not a.box.adjusted(-face / 2, -face, face / 2, 0).contains(b.speech.head)
                and not b.box.adjusted(-face / 2, -face, face / 2, 0).contains(a.speech.head)):
            return cards
        # Shift the bodies apart or rewrap them. The two tips never detach
        # from the speakers, even when one of them is entering at the edge.
        margin = max(10, face / 2)
        lo = max(left + 72, a.tip.x() + margin)
        hi = min(right - 72, b.tip.x() - margin)
        if lo <= hi:
            split = _clamp((a.box.right() + b.box.left()) / 2, lo, hi)
            first = self._employee(a.speech, bounds, left, split - 3)
            second = self._employee(b.speech, bounds, split + 3, right)
            if first and second and not ((first.overflow and not a.overflow) or (second.overflow and not b.overflow)):
                return [first, second]
        return [cards[0 if cards[0].speech.moving or self._reading else turn % 2]]

    def _boss(self, speech, bounds, employees, scale, *, move_staff=False, phones=()):
        w, head = bounds.width(), speech.head
        pixels = 18 if w >= 940 else 17 if w >= 720 else 15
        if w < 450 or bounds.height() < 140:
            pixels = 14
        line = round(pixels * 1.5)
        padding = 10 if pixels == 14 else 16
        rows = _clamp(floor((bounds.height() * .34 - 16) / line), 1, 6)
        area = bounds.adjusted(4, 2, -4, -3)
        # The desk need not be centred after a pan. Reserve its actual head
        # width and the nameplate, then use the wider half of the viewport.
        gap = max(19 * scale + 9, 23 if bounds.height() < 140 else min(w * .16, 60))
        left, right = head.x() - area.left() - gap, area.right() - head.x() - gap
        sides = [(-1, left), (1, right)]
        if right > left + 20:
            sides.reverse()
        below = head.y() + max(90 * scale + 10, 64 * scale + 32)
        above = min(head.y() - 12, min((phone.top() - 6 for phone in phones), default=head.y()))
        # The speaker reports on the right. Rewrap the upper reply in the
        # space to their left instead of covering their whole report.
        upper_right = min((c.box.left() - 5 for c in employees if c.speech.reporting),
                          default=area.right())
        for count in range(rows, 0, -1):
            for side, space in sides:
                if space < 30 + 2 * pixels:
                    continue
                card = self._card(speech, pixels, min(space, pixels * 27), count)
                y = head.y() + 14 * scale
                top = max(y - card.box.height() / 2, head.y() - 54 * scale + 22)
                top = _clamp(top, area.top(), area.bottom() - card.box.height())
                x = head.x() + side * gap
                card.box.moveTopLeft(QPointF(x - (card.box.width() if side < 0 else 0), top))
                card.tip = QPointF(x - side * 9, _clamp(y, top + 15, card.box.bottom() - 15))
                if self._clear_of_staff(card, employees, scale, move_staff, phones):
                    return card
            # At very high magnification, the face can occupy almost the
            # whole width. Pin the tip above the hair or below the nameplate.
            for low, height in ((True, area.bottom() - below), (False, above - area.top())):
                edge = area.right() if low else upper_right
                width = edge - area.left()
                if height < count * line + padding or width < 30 + 2 * pixels:
                    continue
                card = self._card(speech, pixels, min(width, pixels * 27), count)
                card.tip = QPointF(head.x(), below - 9 if low else head.y() - 2.5)
                # A visitor can be reporting in the aisle beside a phone.
                # Keep the tail on the boss while shifting the reply aside.
                for fraction in (.5, 1., 0.) if employees and phones else (.5,):
                    x = _clamp(head.x() - card.box.width() * fraction, area.left(), edge - card.box.width())
                    card.box.moveTopLeft(QPointF(x, below if low else above - card.box.height()))
                    if self._clear_of_staff(card, employees, scale, move_staff, phones):
                        return card
        return None

    @staticmethod
    def _clear_of_staff(card, employees, scale, move_staff, phones):
        if any(phone.intersects(card.box.adjusted(-4, -4, 4, 4)) for phone in phones):
            return False
        face = 13 * scale
        return all((move_staff or not c.box.adjusted(-4, -4, 4, 4).intersects(card.box))
                   and not card.box.adjusted(-face, -2 * face, face, 0).contains(c.speech.head)
                   for c in employees)

    def _avoid(self, bounds, obstacle):
        # Keep an unaffected message still. Reflow only the covered one on
        # the same side as its speaker, or suppress it until the popup closes.
        blocked = obstacle.adjusted(-4, -4, 4, 4)
        kept = []
        for card in self._cards:
            if not blocked.intersects(card.box) and not blocked.contains(card.tip):
                kept.append(card)
                continue
            if card.speech.key == "boss" or blocked.contains(card.tip):
                continue
            left, right = bounds.left() + 3, bounds.right() - 3
            if card.tip.x() < blocked.left() - 7:
                right = blocked.left()
            elif card.tip.x() > blocked.right() + 7:
                left = blocked.right()
            else:
                continue
            shifted = self._employee(card.speech, bounds, left, right)
            if shifted and all(not shifted.box.intersects(c.box.adjusted(-4, -4, 4, 10))
                               for c in (*self._cards, *kept) if c is not card):
                kept.append(shifted)
        self._cards = kept

    def draw(self, painter, bounds, items, t, scale=None, obstacle=None, phones=(), turn_id=""):
        if bounds.width() < 82 or bounds.height() < 42:
            self.clear()
            return
        if scale is None:
            scale = min(bounds.width() / 720, bounds.height() / 400)
        boss = None
        workers = []
        for item in items:
            if not item.text or not bounds.contains(item.head):
                continue
            if item.key == "boss":
                boss = item
            elif item.head.y() >= bounds.top() + 38:
                workers.append(item)
        # Hold the rotation while inspecting a device so closing its popup
        # brings back the very same speakers, unless their activity changed.
        if self._blocked:
            self._since += t - self._time
            self._hold += t - self._time
        self._blocked = obstacle is not None and not obstacle.isEmpty()
        self._time = t
        if t > self._hold:
            self._reading = ""
        workers.sort(key=lambda s: (s.reporting, s.speaking, s.key == self._reading, s.moving, s.updated),
                     reverse=True)
        active = tuple((s.key, s.updated, s.moving) for s in workers)
        if active != self._active:
            self._active, self._since = active, t
        turn = max(0, floor((t - self._since) / 3.3))
        if len(workers) > 2:
            fixed = int(workers[0].moving or bool(self._reading))
            index = fixed + turn % (len(workers) - fixed)
            workers = workers[:fixed] + workers[index:] + workers[fixed:index]
            turn = 0
        pair = workers[:2]
        if bounds.height() < 168 and len(pair) == 2:
            pair = [pair[0 if pair[0].moving or self._reading else turn % 2]]

        # Keep only measurements and scroll positions for current speech.
        visible = {s.key: s.text for s in pair}
        if boss:
            visible[boss.key] = boss.text
        self._used.clear()
        # An appended reply is still the same document. A new turn can
        # begin with the same text, so compare its identity as well.
        self._scroll = {
            key: offset for key, offset in self._scroll.items()
            if key in visible and key in self._visible
            and (turn_id == self._turn_id and visible[key].startswith(self._visible[key])
                 if key == "boss" else visible[key] == self._visible[key])
        }
        self._turn_id = turn_id
        self._visible = visible
        self._cards = self._employees(pair, bounds, turn, scale)
        if boss:
            self._cards = [c for c in self._cards if not c.box.contains(boss.head)]
            lead = self._boss(boss, bounds, self._cards, scale, phones=phones)
            reporting = [c for c in self._cards if c.speech.reporting]
            if not lead and reporting:
                # Passing staff should never displace the current report.
                self._cards = reporting
                lead = self._boss(boss, bounds, reporting, scale, phones=phones)
            if not lead and self._cards and not reporting:
                lead = self._boss(boss, bounds, self._cards, scale, move_staff=True, phones=phones)
                if lead:
                    self._avoid(bounds, lead.box)
            if lead:
                self._cards.append(lead)
        if self._blocked:
            self._avoid(bounds, obstacle)
        self._wraps = {k: self._wraps[k] for k in self._used}
        painter.save()
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setClipRect(bounds, Qt.IntersectClip)
            for card in self._cards:
                first = min(card.overflow, round(self._scroll.get(card.speech.key, 0)))
                card.paint(painter, first, t)
        finally:
            painter.restore()
