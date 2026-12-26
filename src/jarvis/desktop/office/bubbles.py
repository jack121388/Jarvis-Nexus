"""Readable, screen-space speech anchored to the animated office occupants."""

import re
import sys
from dataclasses import dataclass
from math import ceil, cos, floor, tau
from typing import Optional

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
    face: Optional[QRectF] = None
    scale: float = 1.

    @property
    def portrait(self):
        # Walkers grow from their seat scale as they enter the aisle.
        return self.face or QRectF(self.head.x() - 14 * self.scale, self.head.y(),
                                   28 * self.scale, 32 * self.scale)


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
    crowded: bool = False

    @property
    def overflow(self):
        return self.layout.lineCount() - self.rows

    def tail(self):
        r, tip = self.box, self.tip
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
        return tail

    def path(self):
        paper = QPainterPath()
        radius = 16 if self.speech.key == "boss" else 13
        paper.addRoundedRect(self.box, radius, radius)
        return paper.united(self.tail())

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
            inset = 0 if r.height() < self.line + 2 else 1
            painter.setClipRect(r.adjusted(6, inset, -6, -inset), Qt.IntersectClip)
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
        self._answer = ("", "")
        self._used = set()
        self._cards = []
        self._faces = []
        self._limited_height = {}
        self._visitors = {}
        self._phone_top = float("inf")
        self._active = ()
        self._since = 0
        self._reading = ""
        self._blocked = False
        self._turn_id = ""
        self._hold = self._time = 0
        self._scroll = {}
        self._bookmarks = {}

    def hit(self, point):
        return next((c.speech.key for c in self._cards if c.box.contains(point)), "")

    def visible_reply(self, bounds):
        # Only the cards left after clipping, staff placement and popover
        # avoidance count. A scrolled preview never exposes the whole reply.
        return next((c.speech.text for c in self._cards
                     if c.speech.key == "boss" and not c.speech.dots
                     and not c.overflow and bounds.contains(c.box)), "")

    def tag_obstacles(self):
        # Reserve the tail separately so a name can still sit beside it.
        obstacles = []
        for card in self._cards:
            obstacles.append(card.box.adjusted(-3, -3, 3, 3))
            obstacles.append(card.tail().boundingRect().adjusted(-2, -2, 2, 2))
        return obstacles

    def wheel(self, point, delta):
        for card in self._cards:
            if card.box.contains(point) and card.overflow:
                key = card.speech.key
                offset = self._scroll.get(key, 0) - delta / 120 * max(1, card.rows // 2)
                self._scroll[key] = _clamp(offset, 0, card.overflow)
                # Save a character position and the fractional wheel delta.
                # Rewrapping can change every line number.
                first = round(self._scroll[key])
                char = card.layout.lineAt(first).textStart()
                self._bookmarks[key] = card.speech.text, char, self._scroll[key] - first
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
                body = text
                if boss:
                    # Candidate widths share one Markdown parse. Preserve
                    # paragraph breaks without a whole blank scroll page.
                    if self._answer[0] != text:
                        plain = plain_text(text) if _MARKUP.search(text) else text
                        self._answer = text, re.sub(r"\n(?:[ \t\r]*\n)+", "\n", plain).strip("\r\n")
                    body = self._answer[1]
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
        lane = left, right
        if speech.reporting:
            # Allow a short recommendation to fit on two lines. The lane
            # limits still apply if the next person stands near the text.
            half = _clamp(w * .13, 68, 136)
            left, right = max(left, head.x() - half), min(right, head.x() + half)
        compact = bounds.height() < 190
        pixels = 14 if compact or w < 610 else 15 if w < 870 else 16
        tip = 5 if compact else _clamp(round(w / 86), 6, 12)
        bottom = floor(head.y() - 2 - tip)
        space = floor((bottom - bounds.top() - (12 if pixels == 14 else 14)) / round(pixels * 1.38))
        if (space < 1 and not speech.reporting) or right - left < 60:
            return None

        def place(card, bottom):
            width = card.box.width()
            x = _clamp(round(head.x() - width / 2), left, right - width)
            card.box.moveBottomLeft(QPointF(x, bottom))
            card.tip = QPointF(head.x(), head.y() - 2.5)
            return card

        if speech.reporting:
            # Grow up from the speaker. A colleague across the room has
            # no effect on how much of this report is actually visible.
            for count in range(min(space, 4), 0, -1):
                for dense in (False, True):
                    size = 14 if dense else pixels
                    card = self._card(speech, size, min(21 * size, right - left), count)
                    if dense:
                        # Reduce padding before taking away a line of text.
                        card.box.setHeight(card.line * card.rows + 4)
                    place(card, min(head.y() - 5 if dense else bottom, self._phone_top))
                    if card.rows > 1:
                        self._fit_aisle(card, *lane)
                    if bounds.contains(card.box) and self._clear_of_staff(card):
                        return card
            # Even with a head directly over the speaker there is often
            # room for the same short scrollable line as a passing walker.
            card = self._card(speech, 12, min(21 * 12, right - left), 1)
            card.box.setHeight(18)
            baseline = max(bounds.top() + 18, min(head.y() - 3.5, self._phone_top))
            place(card, baseline)
            if self._clear_of_staff(card):
                return card
            # Never discard the only report while someone crosses its tip.
            # In a packed aisle, prefer the clearest side of the speaker.
            line = self._card(speech, 12, min(96, right - left), 1)
            line.box.setHeight(18)
            place(line, baseline)
            faces = [*self._faces, *(r for key, r in self._visitors.items() if key != speech.key)]

            def overlap(box):
                patches = (box.intersected(r) for r in faces)
                return (sum(box.contains(r.center()) for r in faces),
                        sum(r.width() * r.height() for r in patches),
                        abs(box.center().x() - head.x()))

            line.box = min((line.box, line.box.translated(left - line.box.left(), 0),
                            line.box.translated(right - line.box.right(), 0)), key=overlap)
            return min((card, line), key=lambda c: overlap(c.box))
        card = place(self._card(speech, pixels, min(21 * pixels, right - left), min(space, 4)), bottom)
        # Make a long update scroll within its own row before it obscures
        # the employee at the desk above. Keep its tip on the same head.
        extra = 28 if card.rows > 1 else 0
        zone = card.box.adjusted(0, -extra, 0, 0)
        floor_y = max((r.bottom() + extra for r in self._faces if r.intersects(zone)), default=card.box.top())
        if speech.moving and (floor_y > card.box.top() or self._in_aisle(card)):
            # Reserve the centre of each face. Treating every chair as a
            # solid obstacle makes the text jump across several rows.
            card = self._card(speech, 12, min(21 * 12, right - left), 1)
            heads = [*self._faces, *(r for key, r in self._visitors.items() if key != speech.key)]
            card.box.setHeight(16 if len(heads) > 12 else 18)
            place(card, head.y() - 3.5)
            limit = max(bounds.top() + card.box.height(), head.y() - 48)
            for _ in range(4):
                cover = card.box.adjusted(-1, -.5, 1, .5)
                edge = min((r.center().y() - max(1., r.height() * .13)
                            for r in heads if cover.contains(r.center())), default=card.box.bottom())
                if edge < limit or edge >= card.box.bottom():
                    break
                card.box.moveBottom(edge)
            return card
        if card.rows > 1:
            trim = min(card.rows - 1, ceil((floor_y - card.box.top()) / card.line))
            if trim:
                card.rows -= trim
                card.box.adjust(0, trim * card.line, 0, 0)
        if speech.face is not None and floor_y > card.box.top():
            # In a dense grid even one normal line can span two rows. Size
            # this compact line from the seat, independent of idle motion.
            pixels = _clamp(round(speech.face.width()), 12, pixels)
            card = self._card(speech, pixels, min(21 * pixels, right - left), 1)
            card.box.setHeight(round(pixels * 1.5))
            place(card, head.y() - 4)
            # A single device can hold the entire workforce. Let the body
            # extend toward an empty aisle, keeping the tip above the head.
            if speech.face.width() < 12:
                width = card.box.width()
                span = card.box.adjusted(-width, 0, width, 0)
                row = [r.center() for r in self._faces if span.intersects(r)]
                candidates = [card.box]
                for x in (head.x() + 18 - width, head.x() - 18):
                    x = _clamp(x, left, right - width)
                    candidates.append(card.box.translated(x - card.box.left(), 0))
                card.box = min(candidates, key=lambda box: sum(box.contains(pt) for pt in row))
                card.crowded = any(card.box.contains(pt) for pt in row)
        return card

    def _employees(self, pair, bounds, turn, scale):
        left, right = bounds.left() + 3, bounds.right() - 3
        cards = [self._employee(s, bounds, left, right) for s in pair]
        cards = [c for c in cards if c]
        if len(cards) < 2:
            return cards
        if any(c.crowded for c in cards):
            return [cards[turn % 2]]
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
        return [cards[turn % 2]]

    def _boss(self, speech, bounds, employees, scale, *, move_staff=False, phones=()):
        w, head = bounds.width(), speech.head
        above = min(head.y() - 12, min((phone.top() - 6 for phone in phones), default=head.y()))
        pixels = 18 if w >= 940 else 17 if w >= 720 else 15
        if w < 450 or bounds.height() < 140:
            pixels = 14
        elif self._faces and len(speech.text) > 24:
            # Prefer two readable lines over a single oversized line when
            # the last occupied row is close to the desk.
            span = pixels * 13.5
            bottom = max((r.bottom() + min(20, r.width() * .55) for r in self._faces
                          if r.left() < head.x() + span and r.right() > head.x() - span), default=bounds.top())
            if 52 <= above - bottom < 2 * round(pixels * 1.5) + 16:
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
        # The speaker reports on the right. Rewrap the upper reply in the
        # space to their left instead of covering their whole report.
        upper_right = min((c.box.left() - 5 for c in employees if c.speech.reporting),
                          default=area.right())
        width = upper_right - area.left()

        def above_desk(card, bottom):
            card.tip = QPointF(head.x(), head.y() - 2.5)
            x = _clamp(head.x() - card.box.width() / 2, area.left(), upper_right - card.box.width())
            card.box.moveBottomLeft(QPointF(x, bottom))
            if card.rows > 1:
                self._fit_aisle(card, area.left(), upper_right)
            return area.contains(card.box) and self._clear_of_staff(card, employees, move_staff, phones)

        for count in range(rows, 0, -1):
            # Always try above the desk first. Keep the tip over the hair
            # and shift the text left to make room for the current report.
            if width >= 30 + 2 * pixels:
                card = self._card(speech, pixels, min(width, pixels * 27), count)
                if above_desk(card, above):
                    return card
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
                if area.contains(card.box) and self._clear_of_staff(card, employees, move_staff, phones):
                    return card
            # A close-up can leave only the space below the nameplate.
            if area.bottom() - below >= count * line + padding and area.width() >= 30 + 2 * pixels:
                card = self._card(speech, pixels, min(area.width(), pixels * 27), count)
                card.tip = QPointF(head.x(), below - 9)
                x = _clamp(head.x() - card.box.width() / 2, area.left(), area.right() - card.box.width())
                card.box.moveTopLeft(QPointF(x, below))
                if self._clear_of_staff(card, employees, move_staff, phones):
                    return card
            # A passing face may only clip the edge of a wide update. Try
            # to fit the whole message before resorting to a scrolling line.
            if count == 2 and width >= 120 and len(speech.text) <= 120:
                for size, columns in ((pixels, 19), (14, 21), (14, 15), (14, 13)):
                    card = self._card(speech, size, min(width, size * columns + 30), min(rows, 3))
                    if card.overflow:
                        continue
                    card.box.setHeight(card.rows * card.line + (6 if size == 14 else 10))
                    if above_desk(card, min(head.y() - 6, self._phone_top)):
                        return card
                # A report on the right and a walker above can leave just
                # the space between the left phone and the lead's shoulder.
                # Measure that gap directly. Never scroll a narrow column.
                edge = head.x() - max(24, 19 * scale + 8)
                inner = max((r.right() + 6 for r in phones if r.center().x() < head.x()),
                            default=edge)
                if edge - inner >= 100:
                    card = self._card(speech, 14, min(edge - inner, 14 * 21), rows)
                    if not card.overflow:
                        y = head.y() + 14 * scale
                        bottom = min(area.bottom(), head.y() + 48 * scale, y + card.box.height() / 2)
                        card.box.moveBottomRight(QPointF(edge, bottom))
                        card.tip = QPointF(edge + 9, y)
                        if (card.box.bottom() >= y + 12 and area.contains(card.box)
                                and self._clear_of_staff(card, employees, move_staff, phones)):
                            return card
        if phones:
            # A walker directly above the desk can leave just a thin strip
            # between the phones. Use the compact line only as a fallback.
            edge = min(upper_right, head.x() + 42 * scale)
            inner = max((r.right() + 6 for r in phones if r.center().x() < head.x()), default=area.left())
            if edge - inner >= 80:
                card = self._card(speech, 14, min(edge - inner, 27 * 14), 1)
                card.box.setHeight(card.line + 4)
                x = _clamp(head.x() - card.box.width() / 2, inner, edge - card.box.width())
                card.tip = QPointF(head.x(), head.y() - 2.5)
                card.box.moveBottomLeft(QPointF(x, min(head.y() - 5, self._phone_top + 6)))
                if area.contains(card.box) and self._clear_of_staff(card, employees, move_staff, phones):
                    return card
        return None

    def _aisle_margin(self, card):
        # A little extra clearance before expanding keeps the card steady
        # as the edge of a walking portrait bobs past an available line.
        return 10 if card.box.height() > self._limited_height.get(card.speech.key, float("inf")) else 3

    def _fit_aisle(self, card, left, right):
        """Slide the paper beside the queue before giving up a line."""
        box, anchor = card.box, card.tip.x()
        margin = self._aisle_margin(card)
        # Leave the tail anchored to the same head. A card already tucked
        # to one side of the desk must not slide past the other speaker.
        left = max(left, anchor + 18 - box.width(), box.left() - 64)
        right = min(right, anchor - 18 + box.width(), box.right() + 64)
        for key, face in self._visitors.items():
            if (key == card.speech.key or face.bottom() <= box.top() - margin
                    or face.top() >= box.bottom() + 2):
                continue
            if face.right() <= anchor:
                left = max(left, ceil(face.right() + margin))
            elif face.left() >= anchor:
                right = min(right, floor(face.left() - margin))
            else:
                return
        if right - left >= box.width():
            box.moveLeft(_clamp(box.left(), left, right - box.width()))

    def _in_aisle(self, card):
        margin = self._aisle_margin(card)
        box = card.box.adjusted(-margin, -margin, margin, 2)
        return any(key != card.speech.key and portrait.intersects(box)
                   for key, portrait in self._visitors.items())

    def _clear_of_staff(self, card, employees=(), move_staff=False, phones=()):
        if self._in_aisle(card) or any(phone.intersects(card.box.adjusted(-4, -4, 4, 4)) for phone in phones):
            return False
        if any(r.adjusted(0, 0, 0, min(25, r.width() * .71) if card.rows > 1 else 0).intersects(card.box)
               for r in self._faces):
            return False
        return all((move_staff or not c.box.adjusted(-4, -4, 4, 4).intersects(card.box))
                   and (c.speech.face is not None or not card.box.intersects(c.speech.portrait))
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

    def _speakers(self, workers, bounds, t, obstacle, selected):
        # Hold the rotation while inspecting a device so closing its popup
        # brings back the very same speakers, unless their activity changed.
        if self._blocked:
            self._since += t - self._time
            self._hold += t - self._time
        self._blocked = obstacle is not None and not obstacle.isEmpty()
        self._time = t
        if t > self._hold or self._reading not in self._bookmarks:
            self._reading = ""
        # Preserve the order of existing speakers. Re-sorting and restarting
        # on every timestamp starves quiet workers during frequent updates.
        order = {key: i for i, key in enumerate(self._active)}
        workers.sort(key=lambda s: (order.get(s.key, len(order)), -s.updated))
        if not workers or workers[0].key not in order:
            self._since = t
        self._active = tuple(s.key for s in workers)
        workers.sort(key=lambda s: (s.reporting, s.speaking, s.key == selected,
                                   s.key == self._reading, s.moving), reverse=True)
        pinned = bool(workers and (workers[0].moving or workers[0].key in (selected, self._reading)))
        turn = max(0, floor((t - self._since) / 3.3))
        if len(workers) > 2:
            fixed = int(pinned)
            index = fixed + turn % (len(workers) - fixed)
            workers = workers[:fixed] + workers[index:] + workers[fixed:index]
            turn = 0
        pair = workers[:2]
        if bounds.height() < 168 and len(pair) == 2:
            pair = [pair[0 if pinned else turn % 2]]
        return pair, 0 if pinned else turn

    def _keep_bookmarks(self, documents, turn_id):
        # Rotation and panning only change visibility. A replacement, a new
        # turn or the departure of an employee invalidates the saved place.
        for key, (old, char, delta) in tuple(self._bookmarks.items()):
            text = documents.get(key, "")
            if turn_id == self._turn_id and (text == old or key == "boss" and text.startswith(old)):
                self._bookmarks[key] = text, char, delta
            else:
                del self._bookmarks[key]
                self._scroll.pop(key, None)
        self._turn_id = turn_id

    def draw(self, painter, bounds, items, t, scale=None, obstacle=None, phones=(), turn_id="", selected=""):
        if scale is None:
            scale = min(bounds.width() / 720, bounds.height() / 400)
        boss = None
        workers, documents = [], {}
        self._faces = []
        self._visitors = {}
        self._phone_top = min((phone.top() - 4 for phone in phones), default=float("inf"))
        for item in items:
            if item.text:
                documents[item.key] = item.text
            if not bounds.contains(item.head):
                continue
            if item.face is not None:
                self._faces.append(item.face)
            if item.moving or item.key == "boss":
                self._visitors[item.key] = item.portrait
            if item.key == "boss" and item.text:
                boss = item
            elif item.text and item.head.y() >= bounds.top() + (22 if item.reporting else 38):
                workers.append(item)
        self._limited_height = {c.speech.key: c.box.height() for c in self._cards
                                if turn_id == self._turn_id and c.overflow
                                and documents.get(c.speech.key) == c.speech.text}
        if "boss" not in documents:
            self._answer = ("", "")
        self._keep_bookmarks(documents, turn_id)
        self._used.clear()
        if bounds.width() < 82 or bounds.height() < 42:
            self._cards.clear()
            self._wraps.clear()
            return
        pair, turn = self._speakers(workers, bounds, t, obstacle, selected)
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
                key = card.speech.key
                if key in self._bookmarks:
                    _, char, delta = self._bookmarks[key]
                    line = card.layout.lineForTextPosition(char)
                    if line.isValid():
                        self._scroll[key] = _clamp(line.lineNumber() + delta, 0, card.overflow)
                first = min(card.overflow, round(self._scroll.get(key, 0)))
                card.paint(painter, first, t)
        finally:
            painter.restore()
