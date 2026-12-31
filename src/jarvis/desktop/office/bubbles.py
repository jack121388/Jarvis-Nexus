"""Readable, screen-space speech anchored to the animated office occupants."""

import re
import sys
from dataclasses import dataclass
from math import ceil, cos, floor, tau
from typing import Optional

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QTextLayout, QTextOption

from ..chat.markdown import plain_text


_MARKUP = re.compile(r"(?m)^ {0,3}(?:#{1,6}|[-+*>]|\d{1,9}[.)])\s|\*(?=\S)|(?<!\w)_(?=\S)|~~|`|\]\(")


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
    progress: float = 0.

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
    first: int = 0

    @property
    def overflow(self):
        return self.layout.lineCount() - self.rows

    def page(self, previous):
        """Advance by visible pages without leaving gaps after a rewrap."""
        pages = ceil(self.layout.lineCount() / self.rows)
        first = min(self.overflow, floor(self.speech.progress * pages) * self.rows)
        if first and previous and previous.speech.text == self.speech.text:
            # A popup or the next walker can change both width and height
            # between frames. QTextLine positions use UTF-16 offsets.
            last = previous.layout.lineAt(previous.first + previous.rows - 1)
            end = last.textStart() + last.textLength()
            if self.layout.lineAt(first).textStart() > end:
                first = self.layout.lineForTextPosition(end).lineNumber()
        return first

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
        self._bodies = {}
        self._used = set()
        self._cards = []
        self._faces = []
        self._limited_height = {}
        self._visitors = {}
        self._phone_top = float("inf")
        self._floor_scale = 1.
        self._active = ()
        self._shown = set()
        self._withdrawals = frozenset()
        self._since = 0
        self._reading = ""
        self._blocked = False
        self._turn_id = ""
        self._hold = self._time = 0
        self._scroll = {}
        self._bookmarks = {}

    def sync(self, people, state):
        """Expire stale text and hit targets even when Qt defers painting."""
        documents = {p.key: p.text for p in people if p.text}
        documents["boss"] = "•••" if state.receiving else state.boss
        for _, key, _ in state.withdrawals - self._withdrawals:
            documents.pop(key, None)
        self._withdrawals = state.withdrawals
        self._cards = [c for c in self._cards if documents.get(c.speech.key) == c.speech.text]
        self._used = {k for k in self._used if documents.get(k[0]) == k[1]
                      or k[0] == "boss" and documents["boss"][:4096] == k[1]}
        self._retain_layouts()
        self._keep_bookmarks(documents, state.turn)

    def _retain_layouts(self):
        self._wraps = {k: self._wraps[k] for k in self._used}
        self._bodies = {k[:2]: self._bodies[k[:2]] for k in self._used}

    def hit(self, point):
        return next((c.speech.key for c in self._cards if c.box.contains(point)), "")

    def presented(self):
        """Visit timers count only displayed speech, pausing while it is read."""
        return {(c.speech.key, c.speech.text) for c in self._cards
                if c.speech.speaking and c.speech.key != self._reading}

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
                offset = self._scroll.get(key, card.first) - delta / 120 * max(1, card.rows // 2)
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
                # All speakers share the chat renderer. Keep the source for
                # read receipts and bookmarks, and parse once across widths.
                source = speech.key, text
                if source not in self._bodies:
                    body = plain_text(text) if _MARKUP.search(text) else text
                    if boss:
                        body = re.sub(r"\n(?:[ \t\r]*\n)+", "\n", body).strip("\r\n")
                    # An empty link or image label must not reveal its URL.
                    self._bodies[source] = body or ("…" if "](" in text else text)
                self._wraps[token] = _wrap(self._bodies[source], pixels, limit)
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
            half = _clamp(w * .21, 96, 176)
            left, right = max(left, head.x() - half), min(right, head.x() + half)
        compact = bounds.height() < 190
        pixels = 14 if compact or w < 610 else 15 if w < 870 else 16
        tip = 5 if compact else _clamp(round(w / 86), 6, 12)
        bottom = floor(head.y() - 2 - tip)
        space = floor((bottom - bounds.top() - (12 if pixels == 14 else 14)) / round(pixels * 1.38))
        if right - left < 60 or (space < 1 and speech.face is None and not speech.speaking
                                and not speech.reporting):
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
                    if card.rows > 1 or self._floor_scale < 1:
                        self._fit_aisle(card, *lane)
                    if bounds.contains(card.box) and self._clear_of_staff(card):
                        return card
                    if count == 2 and dense and card.rows == 2 and card.box.top() >= bounds.top():
                        # Someone crossing directly above the speaker can
                        # occupy the entire neck of a centred bubble. Keep
                        # two lines on the free side, with the same tip.
                        if self._beside_face(card, *lane):
                            return card
            # Even with a head directly over the speaker there is often
            # room for the same short scrollable line as a passing walker.
            card = self._card(speech, 12, min(21 * 12, right - left), 1)
            card.box.setHeight(18)
            baseline = max(bounds.top() + 18, min(head.y() - 3.5, self._phone_top))
            place(card, baseline)
            if self._floor_scale < 1:
                self._fit_aisle(card, *lane)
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
        if space < 1:
            # A wide, short panel can leave the top row just shy of a
            # full-size line. Keep seated updates reachable on hover too.
            size = 14 if head.y() - bounds.top() >= 33 else 12
            card = self._card(speech, size, min(21 * size, right - left), 1)
            if size == 12:
                card.box.setHeight(18)
            place(card, max(bounds.top() + card.box.height(), bottom))
            return card if speech.speaking or self._clear_of_staff(card) else None
        card = place(self._card(speech, pixels, min(21 * pixels, right - left), min(space, 4)), bottom)
        if speech.moving and not speech.speaking:
            # A passing update can yield for the few frames where two
            # faces cross. Reports and conversations never use this path.
            self._fit_aisle(card, left, right)
            if self._clear_of_staff(card) and self._clear_tail(card):
                return card
            return card if self._beside_face(card, left, right) else None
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
            return self._fit_row(card, left, right, pixels)
        return card

    def _fit_row(self, card, left, right, pixels):
        """Keep a compact desk update clear of the next row of heads."""
        head = card.speech.head

        def line(size, height, bottom, lo, hi):
            update = self._card(card.speech, size, min(21 * size, hi - lo), 1)
            update.box.setHeight(height or update.line)
            x = _clamp(head.x() - update.box.width() / 2, lo, hi - update.box.width())
            update.box.moveBottomLeft(QPointF(x, bottom))
            update.tip = card.tip
            return update

        # A single device can hold the whole workforce. Try a gap near
        # this desk first. If all aisles are occupied, shrink just this
        # line with the floor and check again against the shorter strip.
        size = pixels
        for compact in (False, True):
            if compact:
                scale = max(.55, self._floor_scale)
                size = round(pixels * scale)
                card = line(size, None, head.y() - 3 * scale, left, right)
                card.tip = QPointF(head.x(), head.y() - scale)
            box = card.box
            # Leave room for pointer rounding and the offset from eyes to centre.
            top, bottom = box.top() - 1.5, box.bottom() + 1.5
            row = [pt.x() for pt in (r.center() for r in self._faces)
                   if top <= pt.y() <= bottom and left < pt.x() < right]
            if not any(box.left() - 1 <= x <= box.right() + 1 for x in row):
                return card
            edges = [left, *sorted(row), right]
            gaps = [(a + 4, b - 4) for a, b in zip(edges, edges[1:])
                    if b - a >= min(84, box.width()) + 8 and a - 96 < head.x() < b + 96]
            if gaps:
                lo, hi = min(gaps, key=lambda gap: (gap[1] - gap[0] < box.width(),
                                                    abs(_clamp(head.x(), *gap) - head.x())))
                return line(size, box.height(), box.bottom(), lo, hi)
        # Suppress the second activity card in a packed row. Reports
        # follow their own placement and presentation clock.
        card.crowded = True
        return card

    def _employees(self, pair, bounds, scale):
        left, right = bounds.left() + 3, bounds.right() - 3
        cards = [self._employee(s, bounds, left, right) for s in pair]
        cards = [c for c in cards if c]
        if len(cards) < 2:
            return cards
        if any(c.crowded for c in cards):
            return cards[:1]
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
            if (first and second and not first.crowded and not second.crowded
                    and not (first.overflow and not a.overflow) and not (second.overflow and not b.overflow)):
                return [first, second]
        return cards[:1]

    def _boss(self, speech, bounds, scale):
        """Reserve the floor to the left of the lead, below the walking lane."""
        # Keep the top right corner and tail fixed. A longer message grows
        # left and down, then scrolls in place. A new visitor or report
        # never changes the wrap width or pushes the text into the aisle.
        head = speech.head
        right = head.x() - 67 * scale
        top = head.y() - 2 * scale
        width = right - bounds.left() - 10
        height = min(80 * scale, bounds.bottom() - top - 6)
        if width < 72 or height < 31 or top < bounds.top():
            return None
        pixels = 18 if width >= 350 and height >= 97 else 16 if width >= 300 and height >= 88 else 14
        padding = 10 if pixels == 14 else 16
        rows = min(6, floor((height - padding) / round(1.5 * pixels)))
        card = self._card(speech, pixels, min(width, 28 * pixels), rows)
        card.box.moveTopRight(QPointF(right, top))
        card.tip = QPointF(right + min(24 * scale, 38), top + 16)
        return card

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
        slide = 96 if card.speech.reporting else 64
        left = max(left, anchor + 18 - box.width(), box.left() - slide)
        right = min(right, anchor - 18 + box.width(), box.right() + slide)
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

    def _clear_tail(self, card):
        tail = card.tail()
        return (not any(tail.intersects(face) for face in self._faces)
                and not any(tail.intersects(face) for key, face in self._visitors.items()
                            if key != card.speech.key))

    def _beside_face(self, card, left, right):
        """Try a short diagonal pointer before reducing a report to one line."""
        box, anchor = card.box, card.tip.x()
        original = box.left()
        for gap in (22, 42):
            for x in (anchor + gap, anchor - gap - box.width()):
                if x < left or x + box.width() > right:
                    continue
                box.moveLeft(x)
                if self._clear_of_staff(card) and self._clear_tail(card):
                    return True
        box.moveLeft(original)
        return False

    def _clear_of_staff(self, card):
        if self._in_aisle(card):
            return False
        return not any(r.adjusted(0, 0, 0, min(25, r.width() * .71) if card.rows > 1 else 0).intersects(card.box)
                       for r in self._faces)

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
        elif t - self._since >= 3.3:
            # A pair can collapse to a single card in a crowded row. Move
            # only workers who actually got a card to the back of the line.
            workers.sort(key=lambda s: s.key in self._shown)
            self._since += 3.3 * floor((t - self._since) / 3.3)
        self._active = tuple(s.key for s in workers)
        workers.sort(key=lambda s: (s.reporting, s.speaking, s.key == selected,
                                   s.key == self._reading, s.moving), reverse=True)
        if bounds.height() < 168:
            return workers[:1]
        if (len(workers) > 2 and not workers[1].moving and not workers[1].speaking
                and workers[1].key not in (selected, self._reading)):
            # Pick a second desk on another row when neighbouring updates
            # would fight for the same space. Layout still checks both tips.
            anchor = workers[0].head
            for candidate in workers[1:]:
                if abs(candidate.head.y() - anchor.y()) > 74 or abs(candidate.head.x() - anchor.x()) > 272:
                    return [workers[0], candidate]
        return workers[:2]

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
        if self._reading not in self._bookmarks:
            self._reading = ""
            self._hold = 0.
        self._turn_id = turn_id

    def draw(self, painter, bounds, items, t, scale=None, obstacle=None, phones=(), turn_id="", selected=""):
        if scale is None:
            scale = min(bounds.width() / 720, bounds.height() / 400)
        boss = None
        self._floor_scale = min(1., scale)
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
            elif item.text and item.head.y() >= bounds.top() + (
                    22 if item.speaking or item.reporting or item.face is not None else 38):
                workers.append(item)
        self._limited_height = {c.speech.key: c.box.height() for c in self._cards
                                if turn_id == self._turn_id and c.overflow
                                and documents.get(c.speech.key) == c.speech.text}
        self._keep_bookmarks(documents, turn_id)
        self._used.clear()
        if bounds.width() < 82 or bounds.height() < 42:
            self._cards.clear()
            self._shown.clear()
            self._wraps.clear()
            self._bodies.clear()
            return
        previous = {c.speech.key: c for c in self._cards if c.speech.speaking}
        pair = self._speakers(workers, bounds, t, obstacle, selected)
        self._cards = self._employees(pair, bounds, scale)
        if boss:
            self._cards = [c for c in self._cards if not c.box.contains(boss.head)]
            lead = self._boss(boss, bounds, scale)
            if lead:
                self._cards.append(lead)
        if self._blocked:
            self._avoid(bounds, obstacle)
        self._shown = {c.speech.key for c in self._cards}
        self._retain_layouts()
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
                first = round(self._scroll.get(key, 0))
                if card.speech.speaking and card.overflow and key not in self._bookmarks:
                    # Use the same visible-time clock as the visit. Manual
                    # scrolling takes over from the page already on screen.
                    first = card.page(previous.get(key))
                card.first = min(card.overflow, first)
                card.paint(painter, card.first, t)
        finally:
            painter.restore()
