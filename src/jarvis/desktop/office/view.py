"""Paint a single conversation's live office behind the floating composer."""

from time import monotonic

from PySide6.QtCore import QEvent, QMetaMethod, QPoint, QPointF, QRectF, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QKeySequence, QPainter, QPen, QPolygonF, QTransform
from PySide6.QtWidgets import QApplication, QSizePolicy, QWidget

from ..i18n import bind, tr
from ..design import motion_curve, motion_enabled, on_motion_disabled
from ..services.channels import status_kind, status_text
from ..services.session import desktop_target
from ..shell.devices import DevicePopup, device_status
from .bubbles import Bubbles, Speech
from .camera import Camera
from .engine import Arrivals, Engine
from .hardware import PHONES, draw_devices, draw_phones
from .host_shelf import HostShelf
from .interactions import REMOTE, Objects, active_worker, context, draw_objects, draw_recipient, objects, shelf
from .load import LoadMonitor, draw_warnings
from .model import snapshot
from .room import Room
from .scenes import Ambience, valid_display_scene
from .sprites import draw_desk, draw_person, head_offset


_ACCENTS = ("#fb927d", "#82b8ff", "#d7a0ff", "#6cddba", "#ffca60", "#8ce4ef")
_BOSS = "boss"


def _font(painter, size):
    font = painter.font()
    font.setFamilies(["Microsoft YaHei UI", "PingFang SC"])
    font.setPixelSize(round(size))
    font.setWeight(QFont.Weight.Bold)
    painter.setFont(font)
    return QFontMetrics(font)


def _plate(painter, box, fill, stroke, radius):
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(62, 35, 44, 55))
    painter.drawRoundedRect(box.translated(0, 2), radius, radius)
    painter.setPen(QPen(QColor(stroke), 1))
    painter.setBrush(QColor(fill))
    painter.drawRoundedRect(box, radius, radius)


def _fit_tag(box, person, foot, scale, area, right, occupied, walkers):
    """Keep the name near the chair and off neighbouring faces and speech."""
    # After two walkers pass, facing direction alone puts both names on
    # the wrong side. Keep each label centre nearer its own feet along the
    # row. A third walker can bound the available space on the other side.
    lo, hi = area.left(), area.right()
    if person.key in walkers:
        anchor, _ = walkers[person.key]
        for other, other_scale in walkers.values():
            if abs(other.y() - anchor.y()) > max(14, 21 * min(scale, other_scale)):
                continue
            middle = (anchor.x() + other.x()) / 2
            if other.x() < anchor.x():
                lo = max(lo, middle)
            elif other.x() > anchor.x():
                hi = min(hi, middle)

    def clear(rect):
        return (area.contains(rect) and lo <= rect.center().x() <= hi
                and not any(rect.intersects(other) for other in occupied))

    if clear(box):
        return box
    if person.key != _BOSS:
        # Tuck the plate up to the feet before using the compact type.
        box.moveTop(round(foot.y() - 5 * scale))
        if person.reporting:
            box.moveLeft(min(box.left(), right - box.width()))
        if clear(box):
            return box
        box.setHeight(14)
        if clear(box):
            return box
        # A longer answer can reach the desk. Prefer the empty aisle.
        for side in ((-1, 1) if person.direction == 1 else (1, -1)):
            edge = foot.x() + side * (19 * scale + 3)
            box.moveTopLeft(QPointF(edge - (box.width() if side < 0 else 0), foot.y() - 21 * scale))
            if clear(box):
                return box
    return None


def _tags(painter, area, projection, people, selected, hits, obstacles=(), items=()):
    scale = projection.m11()
    size = 13
    metrics = _font(painter, size)
    height = metrics.height() + 5
    dense = len(people) > 19
    visitor = ""
    walkers = {}
    for p in people:
        if p.pose not in ("walk", "talk", "stand"):
            continue
        anchor = projection.map(QPointF(p.x, p.y))
        if area.contains(anchor):
            walkers[p.key] = anchor, p.scale * scale
            if not visitor and p.pose != "stand":
                visitor = p.key
    occupied = list(obstacles)
    if selected or visitor or len(people) <= 25:
        occupied.extend(item.portrait for item in items)
    # The current report takes precedence over a departing colleague.
    for person in sorted(people, key=lambda p: (p.key != _BOSS, not p.reporting,
                                                p.key != selected, p.key != visitor)):
        boss = person.key == _BOSS
        focus = person.key == selected
        full = boss or focus or person.reporting or person.key == visitor
        if not full and len(people) > 25:
            break
        foot = projection.map(QPointF(round(person.x), round(person.y)))
        if not area.contains(foot):
            continue
        cx = foot.x()
        near = 6 if person.pose in ("walk", "talk") else 10
        cy = foot.y() + near * person.scale * scale
        y = min(area.bottom() - height - 2, cy)
        tone = "#ffd575" if boss else _ACCENTS[(person.style - 1) % len(_ACCENTS)]
        limit = min(area.width() - size * 3, 390 if full else 156 * person.scale)
        label_size, measure = size, metrics
        padding = size * (3 if boss else 2.1)
        name = person.name + person.marker
        left, right = area.left() + 1, area.right() - 1
        if person.reporting:
            # Fit long names into the space between the boss and phone.
            row = QRectF(left, y - 1, right - left, height + 2)
            for rect in occupied:
                if rect.intersects(row):
                    if rect.right() < cx:
                        left = max(left, rect.right() + 3)
                    elif rect.left() > cx:
                        right = min(right, rect.left() - 3)
            # Fit a whole short name between the desk and phone before
            # abbreviating it. Keep the same hit height as staff at desks.
            gap = right - left
            if metrics.horizontalAdvance(name) + padding > gap:
                font = painter.font()
                for label_size in range(size, 10, -1):
                    font.setPixelSize(label_size)
                    measure = QFontMetrics(font)
                    padding = 1.9 * label_size
                    if measure.horizontalAdvance(name) + padding <= gap:
                        break
            limit = min(limit, max(0, gap - padding))
        # Role names often share a prefix and end in a distinguishing ID.
        elide = Qt.ElideRight if boss else Qt.ElideMiddle
        label = ""
        if full or not dense:
            # Reserve the entire temporary marker. Never parse the real name
            # for trailing digits or render just one digit of a longer number.
            room = int(limit) - measure.horizontalAdvance(person.marker)
            if room >= 0:
                label = measure.elidedText(person.name, elide, room) + person.marker
        width = measure.horizontalAdvance(label) + padding
        x = max(left, min(cx - width / 2, right - width))
        box = None
        if label:
            box = _fit_tag(QRectF(round(x), round(y), width, height), person, foot,
                           person.scale * scale, area, right, occupied, walkers)
        if box is None:
            box = QRectF(max(area.left(), min(cx - 5, area.right() - 10)), y + 1, 10, 10)
            if not area.contains(box) or any(rect.intersects(box) for rect in occupied):
                continue
            label = ""
        occupied.append(box.adjusted(-2, -1, 2, 1))
        hits.append((painter.transform().mapRect(box), person.key))
        _plate(painter, box, "#f1271e30" if focus else "#e8493130" if boss else "#e8332739",
               tone if focus else "#45fff4e0", box.height() / 2)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(tone))
        center = box.center().y()
        left = box.left() + label_size * .65
        if boss and label:
            painter.drawPolygon(QPolygonF([QPointF(left + u * size, center + v * size)
                                           for u, v in ((0, -.28), (.29, -.04), (.5, -.42),
                                                        (.72, -.04), (1, -.28), (.86, .34), (.14, .34))]))
        else:
            dot = QPointF(left + label_size * .25, center) if label else box.center()
            r = label_size * .25 if label else 2.5
            painter.drawEllipse(dot, r, r)
        if label:
            painter.setPen(QColor("#fff0b0" if boss else "#fffdf6"))
            pixels = 11 if box.height() < height else label_size
            if pixels != size:
                _font(painter, pixels)
            painter.drawText(box.adjusted(label_size * (1.35 if boss else .8), 0, 0, 0), Qt.AlignCenter, label)
            if pixels != size:
                _font(painter, size)


class OfficeView(QWidget):
    agentRequested = Signal(str, str)
    conversationRequested = Signal()
    channelRequested = Signal(str)
    phoneRequested = Signal(str)
    remoteRequested = Signal(str)
    hostRequested = Signal(object)
    taskRequested = Signal(str)
    deliveryRequested = Signal(str)
    dropRequested = Signal(str, object)
    replyVisibilityChanged = Signal()

    def __init__(self, session, feed, parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.TabFocus)
        bind(self, 'accessibleName', "办公室")
        self.s, self.feed = session, feed
        self.state = self._room = None
        self._scene_index = 0
        self._ambience = Ambience()
        self.engine = Engine()
        self.camera = Camera()
        self.bubbles = Bubbles()
        self.visible_reply = None
        self._label_scale = None
        self.device_rects = {}
        self.host_shelf = HostShelf(self)
        self.device_popup = DevicePopup(self, session)
        self._device_targets = {key: desktop_target(session, key) for key in REMOTE}
        self._device_double_after = {}
        self.phone_rects = {}
        self.object_rects = {}
        self._objects = Objects()
        self._context = None
        self._phones = {}
        self._hits = []
        self._receiving = False
        self._pressed = None
        self._hover = self._focus = ""
        self._device_hover = self._device_focus = ""
        self._phone_hover = self._phone_focus = ""
        self._object_hover = self._object_focus = ""
        self._drop_validator = self._drag = None
        self._recipient = ""
        self._pending = None
        self._ignore_double_until = 0.
        self._single = QTimer(self)
        self._single.setSingleShot(True)
        self._single.setTimerType(Qt.PreciseTimer)
        self._single.timeout.connect(self._show_device)
        self._ready = self._live = False
        self._sent = self._retry = None
        self._suspended = False
        self._origin = monotonic()
        self._time = 0.
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        # Wheel movement runs on Qt's animation clock only during a gesture.
        # It must never advance the staff or change their idle timer.
        self._zoom = QVariantAnimation(self)
        self._zoom.setStartValue(0.)
        self._zoom.setEndValue(1.)
        self._zoom.setDuration(150)
        self._zoom.setEasingCurve(motion_curve("ease"))
        self._zoom.valueChanged.connect(self._zoom_frame)
        self._load = LoadMonitor(self)
        on_motion_disabled(self._finish_zoom)
        on_motion_disabled(self.refresh)
        feed.changed.connect(self.refresh)
        if hasattr(session, "hosts_changed"):
            session.hosts_changed.connect(self._sync_hosts)

    def set_scene(self, index, ambience=Ambience()):
        # Changing the room does not restart an arrival, report or camera move.
        index = index if valid_display_scene(index) else 0
        if index != self._scene_index or ambience != self._ambience:
            moved = ambience.order != self._ambience.order
            self._scene_index = index
            self._ambience = ambience
            if self._room is not None:
                self._room.set_scene(index, ambience)
            if moved:
                self._cancel_input()
                self._moved()
                if self.isVisible():
                    self.refresh()
            self.update()

    def _show_reply(self, reply=None):
        if reply != self.visible_reply:
            self.visible_reply = reply
            self.replyVisibilityChanged.emit()

    def _clear(self, *, transition=False):
        if not transition:
            self._sent = self._retry = None
        self._show_reply()
        self._cancel_input()
        self.host_shelf.sync(())
        self._load.clear()
        self._objects = Objects()
        self._context = None
        self.timer.stop()
        self._zoom.stop()
        self.device_popup.dismiss()
        self.device_rects.clear()
        self.phone_rects.clear()
        self.object_rects.clear()
        self._phones.clear()
        self.camera.reset()
        self._hits.clear()
        self._pressed = self.state = None
        self._focus = self._hover = ""
        self._device_hover = self._device_focus = ""
        self._phone_hover = self._phone_focus = ""
        self._object_hover = self._object_focus = ""
        self.unsetCursor()
        self.setToolTip("")
        self.setAccessibleDescription("")
        self._ready = self._live = False
        self.engine = Engine()
        self.bubbles.clear()

    def _animate(self):
        return (not self._suspended and self.isVisible() and self.isEnabled() and not self.size().isEmpty()
                and not self.window().isMinimized() and self.isActiveWindow() and motion_enabled())

    def set_receiving(self, receiving):
        if self._receiving != receiving:
            self._receiving = receiving
            self.refresh()

    def expect_chat(self, chat):
        """Only a confirmed send from the visible blank composer can opt in."""
        s = self.s
        scope = context(s)
        if self.isVisible() and not s.cid and scope and motion_enabled():
            # Preserve exactly the current authority and the next navigation.
            self._sent = scope._replace(navigation=s.navigation + 1, chat=chat, turn=None)

    def _arrivals(self, state, scope):
        s, feed = self.s, self.feed
        if not self._sent and not self._retry and not feed.error:
            return
        if not motion_enabled() or not s.online or not feed.available:
            self._sent = self._retry = None
            return
        ready = bool(scope and state.chat and feed.ready and not feed.error
                     and (not hasattr(feed, "current") or feed.current(s)))
        if self._sent:
            if (s.loading or s.switching_editor) and s.navigation == self._sent.navigation:
                return
            if (not scope or scope._replace(turn=None) != self._sent or state.chat != s.cid
                    or s.opened_chat_navigation != s.navigation):
                self._sent = None
            elif ready:
                self._sent = None
                if state.turn and s.data.get("turnIds") == [state.turn]:
                    return Arrivals()
        # A failed detail read invalidates the displayed rows immediately.
        # Keep no names, activity or results, even while retrying that read.
        # A change of editor, grant, feed generation or turn drops the ticket.
        if not scope or not state.chat:
            self._retry = None
            return
        generation = getattr(feed, "generation", 0)
        if self._retry:
            source, queued = self._retry
            if source != (scope, generation):
                self._retry = None
            elif ready:
                self._retry = None
                return queued
        if (feed.error and self._ready and self._context == scope and self.state
                and self.state.chat == state.chat and self.state.origin[:-1] == state.origin[:-1]):
            self._retry = (scope, generation), self.engine.arrivals()

    def refresh(self):
        # A Cocoa overlay disables the main window's controls. Keep the
        # scene and queue in sync underneath it, with the clock stopped.
        covered = getattr(self.window(), "_active_overlay", None) is not None
        if (not self.isVisible() or getattr(self.s, "authorization_lost", False)
                or getattr(self.window(), "_locked", False)
                or (not self.isEnabled() and not covered)):
            if self.state is not None:
                self._clear()
            return
        state = snapshot(self.s, self.feed, self._receiving, order=self._ambience.order,
                         loads=self._load.sync(), previous=self.state)
        scope = context(self.s)
        arrivals = self._arrivals(state, scope)
        if self.state and (self.state.chat != state.chat or self.state.origin != state.origin):
            self._clear(transition=True)
            self._load.sync()
        elif self.state and self.state.devices != state.devices:
            keys = [d.key for d in state.devices]
            if keys != [d.key for d in self.state.devices]:
                # Mouse events can precede the repaint of the new columns.
                self.device_rects.clear()
                self.object_rects.clear()
                self._cancel_input()
                self._highlight("")
                if self.device_popup.current not in keys:
                    self.device_popup.dismiss()
        self._refresh_device_targets()
        if scope != self._context:
            self._cancel_single()
            self.host_shelf.cancel()
            self._end_drop()
            self._pressed = None
            self.object_rects.clear()
            self.device_popup.dismiss()
            self._context = scope
            self.update()
        self._sync_hosts()
        current = objects(self.s, state) if scope else Objects()
        if current != self._objects:
            if current.delivery != self._objects.delivery:
                self.object_rects.pop("delivery", None)
            if current.task != self._objects.task:
                self.object_rects.pop("task", None)
            self._objects = current
            self.update()
        if self._device_focus or self._object_focus:
            self.setAccessibleDescription(self._description("", self._device_focus, "", self._object_focus))
        if self._device_hover or self._object_hover:
            self.setToolTip(self._description("", self._device_hover, "", self._object_hover))
        self.device_popup.refresh()
        phones = {key: (status_kind(self.s, key), status_text(self.s, key)) for key in PHONES}
        if phones != self._phones:
            self._phones = phones
            if self._phone_focus:
                self.setAccessibleDescription(self._description("", "", self._phone_focus))
            if self._phone_hover:
                self.setToolTip(self._description("", "", self._phone_hover))
            self.update()
        # A plain open or reconnect establishes a baseline. Only a verified
        # dispatch or same-editor feed retry can animate its first read.
        connected = self.s.online and self.feed.available and not self.feed.error
        animate = self._animate()
        # A paused office still retains its queue. Settle it if motion is
        # disabled while the window is inactive and the clock already stopped.
        live = motion_enabled() and connected and (self._ready or arrivals is not None)
        if arrivals is not None or state != self.state or self.timer.isActive() != animate or self._live != live:
            self._time = monotonic() - self._origin
            self._scene()
            self.engine.sync(state, self._time, animate=live, arrivals=arrivals)
            self.bubbles.sync(self.engine.people, state)
            self._live = live
            self.state = state
            self._refresh_names()
            self.update()
        self._ready = connected and (self._ready or self.feed.ready)
        if animate:
            interval = self._interval()
            if not self.timer.isActive() or self.timer.interval() != interval:
                self.timer.start(interval)
        else:
            self.timer.stop()
            self._finish_zoom()

    def _interval(self):
        # Only travelling workers need a fast clock. Stationary sprites
        # have eight frames per second, with a slower idle room behind.
        if self.state.receiving or any(p.pose == "walk" for p in self.engine.people):
            return 40
        return 100 if len(self.engine.people) > 1 or self.state.busy else 160

    def _tick(self):
        if not self._animate():
            self.refresh()
            return
        self._time = monotonic() - self._origin
        previous_count = len(self.engine.people)
        self.engine.step(self._time)
        if len(self.engine.people) != previous_count:
            self._refresh_names()
        interval = self._interval()
        if self.timer.interval() != interval:
            self.timer.setInterval(interval)
        self.update()

    def refresh_theme(self):
        self._refresh_names()
        self._sync_hosts(force=True)
        self.update()

    def _sync_hosts(self, *, force=False):
        hosts = ()
        status = getattr(self.s, "hosts_status", None)
        if (status in ("ready", "loading") and self._context
                and self.isVisible() and not getattr(self.window(), "_locked", False)
                and self._context == context(self.s)):
            origin = self.s.host_origin
            if origin:
                hosts = tuple(host for host in self.s.hosts if host.origin == origin)
        if self.host_shelf.sync(hosts, updating=status == "loading", force=force):
            # Opening or closing the row moves all the floor's hit targets.
            self._ignore_double_until = monotonic() + QApplication.doubleClickInterval() / 1000
            self._cancel_input()
            self._moved()

    def showEvent(self, event):
        super().showEvent(event)
        self._suspended = False
        self.refresh()
        if hasattr(self.s, "refresh_hosts"):
            self.s.refresh_hosts()

    def hideEvent(self, event):
        # A window-manager minimize hides the widget spontaneously without
        # leaving the conversation. Pause the scene, including any pending
        # reports. Explicit navigation and logout still discard its state.
        self._suspended = event.spontaneous()
        self._show_reply()
        if self._suspended:
            self._load.clear()
            self.timer.stop()
            self._finish_zoom()
            self._cancel_input()
            self._moved()
        else:
            self._clear()
        super().hideEvent(event)

    def event(self, event):
        if (event.type() == QEvent.NativeGesture and event.gestureType() == Qt.ZoomNativeGesture
                and self.isEnabled() and self.state is not None):
            # macOS sends pinch deltas as a fractional change in scale.
            if self.camera.zoom_by(event.position(), 1. + event.value()):
                self._zoom.stop()
                self._moved()
            event.accept()
            return True
        result = super().event(event)
        if event.type() in (QEvent.WindowDeactivate, QEvent.UngrabMouse, QEvent.EnabledChange):
            self._cancel_input()
        if event.type() in (QEvent.EnabledChange, QEvent.WindowActivate, QEvent.WindowDeactivate):
            self.refresh()
        return result

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._cancel_input()
        self._show_reply()
        self._hits.clear()
        self._label_scale = None
        self.device_rects.clear()
        self.phone_rects.clear()
        self.object_rects.clear()
        self._highlight("")
        self._sync_hosts()
        self._scene()
        if event.oldSize().isEmpty() != event.size().isEmpty():
            self.refresh()

    def _floor(self):
        return QRectF(self.contentsRect()).adjusted(0, self.host_shelf.depth, 0, 0)

    def _scene(self):
        # The room extends behind the floating switch. Reserve only the
        # overlap for occupants, leaving the rest of the floor full bleed.
        viewport = self._floor()
        rail = getattr(self.window(), "view_rail", None)
        inset = 0.
        on_right = False
        if rail and rail.isVisible():
            origin = self.mapFromGlobal(rail.mapToGlobal(QPoint()))
            overlap = QRectF(rail.rect().translated(origin)).adjusted(-4, -4, 4, 4).intersected(viewport)
            if not overlap.isEmpty():
                on_right = overlap.center().x() > viewport.center().x()
                edge = viewport.right() - overlap.left() if on_right else overlap.right() - viewport.left()
                inset = min(edge, max(0., viewport.width() - 80))
        available = viewport.adjusted(0, 0, -inset, 0) if on_right else viewport.adjusted(inset, 0, 0, 0)
        self.camera.frame(viewport, inset)
        width, height, gutter = self.camera.room
        # In right-to-left layouts the free strip belongs after the desks.
        # Move the furnishings without mirroring text or the camera controls.
        self.engine.fit((width - gutter, height, 0.) if on_right else self.camera.room)
        # Fit the occupants to the clear area, then extend the same floor in
        # world coordinates. The editor stays fixed during camera gestures.
        floor = self.contentsMargins().bottom() * height / max(1., viewport.height())
        return available, self.camera.transform(), width, height, floor

    def paintEvent(self, event):
        self._hits.clear()
        self.device_rects.clear()
        self.phone_rects.clear()
        self.object_rects.clear()
        if not self.state:
            self.bubbles.clear()
            self.device_popup.dismiss()
            return
        if self._room is None:
            self._room = Room()
            self._room.set_scene(self._scene_index, self._ambience)
        area, projection, width, height, floor = self._scene()
        t = self._time if self.timer.isActive() else 0.
        with QPainter(self) as painter:
            painter.setClipRect(QRectF(self.rect()).adjusted(0, self.host_shelf.depth, 0, 0))
            painter.save()
            painter.setTransform(projection)
            self._room.draw(painter, self.engine.zones, t, width, height, floor)
            painter.restore()
            # Only the floor extends beneath the editor. After a pan, keep
            # the painted objects and pointer targets inside the same area
            # as the bubbles and keyboard navigation.
            canvas = self._floor()
            painter.setClipRect(canvas, Qt.IntersectClip)
            # The hardware belongs behind the staff. Its hit shapes and the
            # status popover share the same projection as the moving camera.
            selected = self.device_popup.current or self._device_hover or self._device_focus
            zones = shelf(self.engine.zones)
            top = draw_devices(painter, canvas, projection, zones, self.device_rects, selected, t)
            draw_warnings(painter, self.engine.zones, self.device_rects, t)
            if self._context is not None:
                draw_objects(painter, area, projection, zones, self._objects, self.object_rects,
                             self._object_hover or self._object_focus)
                top = max(top, max((box.bottom() for box in self.object_rects.values()), default=0.))
            right = self.engine.zones[-1].x + self.engine.zones[-1].w if self.engine.zones else width
            draw_phones(painter, canvas, projection, self.engine.desks[0], self._phones,
                        self.phone_rects, self._phone_hover or self._phone_focus, right)
            painter.save()
            painter.setTransform(projection)
            self._draw_staff(painter)
            painter.restore()
            painter.setRenderHint(QPainter.Antialiasing)
            self.device_popup.sync(self.device_rects)
            if self._hover and not any(p.key == self._hover for p in self.engine.people):
                self._highlight("")
            if self._object_hover and self._object_hover not in self.object_rects:
                self._highlight("")
            if self.hasFocus() or self._focus or self._device_focus or self._phone_focus or self._object_focus:
                self._select(0)
            popup = QRectF(self.device_popup.geometry()) if self.device_popup.isVisible() else None
            # Keep text at UI size while a narrow panel can still fit a
            # line above the back row. Below that, scale the label space
            # independently of the floor, including its pointer targets.
            self._label_scale = k = min(1., 1.8 * projection.m11())
            painter.scale(k, k)
            labels = QTransform.fromScale(1 / k, 1 / k)
            projection = projection * labels
            area = labels.mapRect(area)
            area.setTop(top / k + 3)
            phones = [labels.mapRect(box) for box in self.phone_rects.values()]
            if popup is not None:
                popup = labels.mapRect(popup)
            items = self._speech(projection, area)
            selected = self._recipient or self._hover or self._focus
            self.bubbles.draw(painter, area, items, self._time, scale=projection.m11(), obstacle=popup,
                              phones=phones, turn_id=self.state.turn, selected=selected)
            self.engine.presented(self.bubbles.presented())
            if area.height() >= 24:
                obstacles = phones + self.bubbles.tag_obstacles()
                _tags(painter, area, projection, self.engine.people, selected, self._hits, obstacles, items)
        # Report only changes in what made it onto the floor. The reader's
        # dwell timer also works when animation is disabled or suspended.
        text = self.bubbles.visible_reply(area) if not self.state.busy and not self.state.receiving else ""
        self._show_reply((self.state.chat, self.state.turn, text) if text else None)

    def _draw_staff(self, painter):
        t = self._time
        projection = painter.transform()
        viewport = self._floor()
        world = projection.inverted()[0].mapRect(viewport.adjusted(-1, -1, 1, 1))
        left_edge, top_edge, right_edge, bottom_edge = world.getCoords()
        # Sort by feet so a visitor walking down an aisle passes in front
        # of the row behind them. The boss's desktop covers the lap.
        layers = [(d.y, d, None) for d in self.engine.desks]
        layers.extend((p.y + 1, None, p) for p in self.engine.people)
        for _, desk, person in sorted(layers, key=lambda layer: layer[0]):
            item = desk or person
            x, y, scale = round(item.x), round(item.y), item.scale
            # At high zoom most of a large team is outside the viewport.
            # Include both desk orientations, the monitor glow and every
            # walking frame. The simulation and speech bookmarks stay live.
            if (x + 112 * scale < left_edge or x - 112 * scale > right_edge
                    or y + 16 * scale < top_edge or y - 68 * scale > bottom_edge):
                continue
            base = painter, x, y, scale, item.direction, item.style
            if desk:
                draw_desk(*base, desk.occupied, desk.busy, t, online=desk.online, overloaded=desk.overloaded)
                if not desk.occupied:
                    continue
                left = -63 if not desk.style else -18 if desk.direction > 0 else -89
                box = QRectF(left, -48, 126 if not desk.style else 107, 57)
            else:
                draw_person(*base, person.pose, t)
                if person.key == _BOSS:
                    draw_desk(*base, True, person.pose == "work", t, front=True)
                box = QRectF(-19, -58, 38, 61)
            hit = QRectF(x + box.x() * scale, y + box.y() * scale, box.width() * scale, box.height() * scale)
            visible = projection.mapRect(hit)
            if person and visible.width() < 2:
                # In a crowded room a head can be narrower than a mouse
                # pixel. Allow for rounding without stealing the next seat.
                visible.adjust(-.25, -.25, .25, .25)
            visible = visible.intersected(viewport)
            if not visible.isEmpty():
                self._hits.append((visible, item.key))
                if person and self._recipient == item.key:
                    painter.save()
                    painter.resetTransform()
                    painter.setClipRect(self.contentsRect(), Qt.IntersectClip)
                    draw_recipient(painter, visible)
                    painter.restore()

    def _speech(self, projection, area):
        items = []
        for p in self.engine.people:
            dots = p.key == _BOSS and self.state.receiving
            if p.key == _BOSS:
                text, updated = "•••" if dots else p.text or self.state.boss, 0.
            else:
                text, updated = p.text, p.updated
            seated = p.pose in ("work", "idle") and p.key != _BOSS
            if text or seated or p.pose in ("walk", "stand"):
                if p.key == _BOSS:
                    # Keep replies anchored to the desk through typing and breathing.
                    dx, dy = 0, -51
                else:
                    dx, dy = head_offset(p.style, p.pose, self._time)
                    dx *= p.direction if p.direction in (-1, 1) else 0
                head = projection.map(QPointF(round(p.x) + dx * p.scale, round(p.y) + dy * p.scale))
                # Include offscreen text so zooming or panning away from a
                # desk does not discard the reader's place in its update.
                visible = area.contains(head)
                if text or visible:
                    # Reserve the full seated head independently of the
                    # breathing/typing frame so nearby text doesn't bounce.
                    face = None
                    if seated and visible:
                        face = projection.mapRect(QRectF(round(p.x) - 18 * p.scale, round(p.y) - 56 * p.scale,
                                                         36 * p.scale, 40 * p.scale))
                    items.append(Speech(p.key, text, head, updated, p.pose in ("walk", "talk", "stand"),
                                        dots, p.pose == "talk", p.reporting, face, p.scale * projection.m11(),
                                        p.progress))
        return items

    def _device_at(self, point):
        return next((key for key, box in self.device_rects.items() if box.contains(point)), "")

    def _phone_at(self, point):
        return next((key for key, box in self.phone_rects.items() if box.contains(point)), "")

    def _object_at(self, point):
        return next((key for key, box in self.object_rects.items() if box.contains(point)), "")

    def _hit(self, point):
        if (self.state is None or not self._label_scale or not self._floor().contains(point)
                or self._device_at(point) or self._phone_at(point) or self._object_at(point)):
            return ""
        return self.bubbles.hit(point / self._label_scale) or next(
            (key for box, key in reversed(self._hits) if box.contains(point)), "")

    def _current(self):
        return (self._context is not None and self.isVisible() and self.isEnabled()
                and self.state is not None and self._context == context(self.s))

    def _open(self, key):
        if not self._current() or not any(p.key == key for p in self.engine.people):
            return
        if key == _BOSS:
            self.conversationRequested.emit()
        else:
            self.agentRequested.emit(self.state.chat, key)

    def _open_object(self, key):
        if not self._current() or key not in self.object_rects:
            return
        current = objects(self.s, self.state)
        if key == "task" and current.task == self._objects.task:
            self.taskRequested.emit(current.task)
        elif key == "delivery" and current.delivery and current.delivery == self._objects.delivery:
            self.deliveryRequested.emit(current.delivery)

    def _open_phone(self, key):
        if self._current() and key in self.phone_rects:
            if self.isSignalConnected(QMetaMethod.fromSignal(self.phoneRequested)):
                self.phoneRequested.emit(key)
            else:
                self.channelRequested.emit(key)

    def _refresh_device_targets(self):
        # Re-pairing can leave the same label, online flag, hit box and chat
        # revision. Invalidate only gestures aimed at the replaced machine.
        for key, previous in self._device_targets.items():
            current = desktop_target(self.s, key)
            if previous == current:
                continue
            self._device_targets[key] = current
            # Qt can still deliver a double click after the single-click
            # timer fired. Accept a fresh first release, never a late second.
            self._device_double_after[key] = monotonic() + QApplication.doubleClickInterval() / 1000
            if self._pending and self._pending[0] == key:
                self._cancel_single()
            if self._pressed and self._pressed[0] == key:
                self._pressed = None
            if self._device_focus == key:
                self._device_focus = ""
                self.setAccessibleDescription("")
                self.update()
            if self.device_popup.current == key:
                self.device_popup.dismiss()

    def _same_device(self, device):
        return self._device_targets.get(device) == desktop_target(self.s, device)

    def _open_remote(self, device):
        if self._current() and device in REMOTE and device in self.device_rects and self._same_device(device):
            selected = self._device_targets[device]
            self.device_popup.dismiss()
            if self._current() and selected == desktop_target(self.s, device):
                self.remoteRequested.emit(device)

    def _show_device(self):
        pending, self._pending = self._pending, None
        if pending is None or not self.isVisible() or not self.isEnabled():
            return
        device, point, scope = pending
        if ((scope is not None or not self.s.online) and scope == self._context == context(self.s)
                and self._device_at(point) == device and self._same_device(device)
                and not getattr(self.s, "authorization_lost", False)):
            self.device_popup.toggle(device, self.device_rects[device])
            self.update()

    def _cancel_single(self):
        if self._pending:
            # A layout or connection change between two presses must not
            # redirect the double click to the newly exposed machine.
            self._ignore_double_until = monotonic() + QApplication.doubleClickInterval() / 1000
        self._single.stop()
        self._pending = None

    def _cancel_input(self):
        self._cancel_single()
        self.host_shelf.cancel()
        self._end_drop()
        self._pressed = None
        if self.camera.dragging:
            self.camera.end()
            self.unsetCursor()

    def _moved(self, *, keep_hits=False):
        self._cancel_single()
        self._end_drop()
        self.device_popup.dismiss()
        # A wheel or pinch can reach fit while the right button is still down.
        if not self.camera.dragging:
            self.unsetCursor()
        if not keep_hits:
            self._hits.clear()
            self._label_scale = None
            self.device_rects.clear()
            self.phone_rects.clear()
            self.object_rects.clear()
        self._pressed = None
        self._highlight("")
        self.update()

    def _zoom_frame(self, progress):
        if self.camera.advance_zoom(progress):
            # Keep the hit map of the frame still on screen until paintEvent
            # replaces it. A press can interrupt the animation at any time.
            self.update()

    def _finish_zoom(self):
        self._zoom.stop()
        self._zoom_frame(1.)

    def mousePressEvent(self, event):
        point = event.position()
        self._cancel_single()
        self._zoom.stop()
        self.camera.cancel_zoom()
        if event.button() == Qt.RightButton:
            self.device_popup.dismiss()
            self._pressed = None
            self._highlight("")
            self.camera.begin(point)
            if self.camera.dragging:
                self.setCursor(Qt.ClosedHandCursor)
            event.accept()
        elif event.button() == Qt.LeftButton and not self.camera.dragging:
            self._pressed = (self._device_at(point), self._phone_at(point), self._hit(point),
                             self._object_at(point), self._objects, point)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        point = event.position()
        if event.button() not in (Qt.LeftButton, Qt.RightButton):
            return super().mouseDoubleClickEvent(event)
        device = self._device_at(point)
        pending, self._pending = self._pending, None
        self._cancel_input()
        self._zoom.stop()
        self.camera.cancel_zoom()
        event.accept()
        if event.button() == Qt.RightButton or not (
                device or self._phone_at(point) or self._object_at(point) or self._hit(point)):
            self.camera.reset()
            self._moved()
        elif device in REMOTE and (pending[0] == device if pending else monotonic() >= max(
                self._ignore_double_until, self._device_double_after.get(device, 0.))):
            self._open_remote(device)
        # Staff, phones and shelf actions already fired on the first release.

    def mouseReleaseEvent(self, event):
        point = event.position()
        if event.button() == Qt.RightButton and self.camera.dragging:
            if self.camera.drag(point):
                self._moved()
            self._cancel_input()
            self._highlight_at(point)
            event.accept()
        elif event.button() == Qt.LeftButton and self._pressed:
            device, phone, key, obj, original, origin = self._pressed
            self._pressed = None
            event.accept()
            if (origin - point).manhattanLength() > QApplication.startDragDistance():
                return
            if phone and phone == self._phone_at(point):
                self._open_phone(phone)
            elif device and device == self._device_at(point):
                if not self._same_device(device):
                    self._ignore_double_until = monotonic() + QApplication.doubleClickInterval() / 1000
                    return
                self._pending = device, QPointF(point), self._context
                if device in REMOTE:
                    # Wait for Qt's own double-click decision before placing
                    # a popup that could otherwise steal the second press.
                    self._single.start(QApplication.doubleClickInterval())
                else:
                    self._show_device()
            elif obj and obj == self._object_at(point):
                # A live status can change while the same item stays under
                # the pointer. Only a change of destination cancels it.
                if getattr(original, obj) == getattr(self._objects, obj):
                    self._open_object(obj)
            elif key:
                # A visitor may have stepped out from under the pointer.
                self._open(key)
        else:
            super().mouseReleaseEvent(event)

    def wheelEvent(self, event):
        angle, pixels = event.angleDelta().y(), event.pixelDelta().y()
        event.accept()
        if not (angle or pixels):
            return
        point = event.position()
        force = event.modifiers() & (Qt.ControlModifier | Qt.MetaModifier)
        if (not force and not self.camera.dragging and self._label_scale
                and self.bubbles.wheel(point / self._label_scale, angle or pixels)):
            self.update()
            return
        # Touchpads already deliver a smooth stream (including momentum).
        # Likewise, keep a right-button drag directly attached to its pointer.
        smooth = (not pixels and angle % 120 == 0 and event.phase() == Qt.NoScrollPhase
                  and not self.camera.dragging and self._animate())
        if self.camera.wheel(point, angle, pixels, smooth=smooth):
            self._zoom.stop()
            if smooth:
                self._zoom.start()
                # Give the first detent immediate feedback.
                self._zoom.setCurrentTime(16)
            self._moved(keep_hits=smooth)

    def _refresh_names(self):
        # A name can arrive late, or lose its temporary number when a visitor leaves.
        if self._focus:
            self.setAccessibleDescription(self._description(self._focus, "", ""))
        if self._hover:
            self.setToolTip(self._description(self._hover, "", ""))

    def _description(self, key, device, phone, obj=""):
        if obj:
            return self._objects.description(obj)
        if phone:
            return tr("{}消息和设置，{}", PHONES[phone], self._phones[phone][1])
        if device:
            label = self.device_popup.description(device) + self._load.description(device)
            if device in REMOTE and self.s.data.get("device") != device and device_status(self.s, device)[0]:
                shortcut = QKeySequence("Ctrl+Return").toString(QKeySequence.NativeText)
                label += "\n" + tr("双击或按 {} 打开远程桌面", shortcut)
            return label
        if key == _BOSS:
            label = tr("打开主对话并查看进度")
            return label + "\n" + tr("拖入文件可加入草稿") if self._drop_validator else label
        label = next((p.name + p.marker for p in self.engine.people if p.key == key), "")
        if (label and self._drop_validator and self.state
                and active_worker(self.s, self.state, self.feed, key)):
            label += "\n" + tr("拖入文件，为这名员工准备草稿")
        return label

    def _highlight(self, key, device="", phone="", obj=""):
        if (key, device, phone, obj) != (self._hover, self._device_hover, self._phone_hover, self._object_hover):
            self._hover, self._device_hover, self._phone_hover, self._object_hover = key, device, phone, obj
            self.setToolTip(self._description(key, device, phone, obj))
            if not self.camera.dragging:
                self.setCursor(Qt.PointingHandCursor if key or device or phone or obj else Qt.ArrowCursor)
            self.update()

    def _highlight_at(self, point):
        self._highlight(self._hit(point), self._device_at(point), self._phone_at(point), self._object_at(point))

    def mouseMoveEvent(self, event):
        if self.camera.dragging and not event.buttons() & Qt.RightButton:
            self._cancel_input()
        if self.camera.dragging:
            if self.camera.drag(event.position()):
                self._moved()
            event.accept()
        else:
            self._highlight_at(event.position())

    def leaveEvent(self, event):
        self._highlight("")
        super().leaveEvent(event)

    def set_drop_validator(self, validator):
        self._end_drop()
        self._drop_validator = validator
        self.setAcceptDrops(validator is not None)

    def _end_drop(self):
        self._drag = None
        if self._recipient:
            self._recipient = ""
            self.update()

    def _target(self, event):
        point = event.position()
        if (not self._current() or not self._drag or self._drag[0] != self._context
                or not event.possibleActions() & Qt.CopyAction or not self._floor().contains(point)):
            return ""
        key = self._hit(point)
        if key == _BOSS:
            return key
        if key and active_worker(self.s, self.state, self.feed, key):
            return key
        return ""

    def dragEnterEvent(self, event):
        self._cancel_input()
        if not self._current() or not self._drop_validator or not event.possibleActions() & Qt.CopyAction:
            return event.ignore()
        scope = self._context
        payload = self._drop_validator(event)
        if payload is None or scope != self._context or not self._current():
            return event.ignore()
        self._zoom.stop()
        self.camera.cancel_zoom()
        self.device_popup.dismiss()
        self._highlight("")
        self._drag = scope, payload
        self._recipient = self._target(event)
        self.update()
        # Entering over empty floor must still permit a move onto a person.
        event.setDropAction(Qt.CopyAction)
        event.accept()

    def dragMoveEvent(self, event):
        target = self._target(event)
        if self._recipient != target:
            self._recipient = target
            self.update()
        if not target:
            return event.ignore()
        event.setDropAction(Qt.CopyAction)
        event.accept()

    def dragLeaveEvent(self, event):
        self._end_drop()
        event.accept()

    def dropEvent(self, event):
        event.ignore()
        target = self._recipient
        try:
            if not target or self._target(event) != target or not self._drop_validator:
                return
            # Never substitute a new file selection or the employee that
            # happened to move underneath the pointer on the last frame.
            payload = self._drop_validator(event)
            if not self._drag or payload != self._drag[1] or self._target(event) != target:
                return
        finally:
            self._end_drop()
        event.setDropAction(Qt.CopyAction)
        event.accept()
        self.dropRequested.emit("" if target == _BOSS else target, payload)

    def _select(self, delta):
        # After zooming, skip offscreen targets and the floor under the
        # editor. Preserve staff order, followed by the visible devices.
        area = self._floor()
        visible = {key for rect, key in self._hits if area.contains(rect.center())}
        choices = [(p.key, "", "", "") for p in self.engine.people if p.key in visible]
        choices.extend(("", key, "", "") for key, rect in self.device_rects.items() if area.intersects(rect))
        choices.extend(("", "", key, "") for key, rect in self.phone_rects.items() if area.intersects(rect))
        choices.extend(("", "", "", key) for key in self.object_rects)
        current = self._focus, self._device_focus, self._phone_focus, self._object_focus
        index = choices.index(current) if current in choices else 0
        target = choices[(index + delta) % len(choices)] if choices else ("", "", "", "")
        if target == current:
            return
        self._focus, self._device_focus, self._phone_focus, self._object_focus = target
        self.setAccessibleDescription(self._description(*target))
        self.update()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self._select(0)

    def focusOutEvent(self, event):
        self._focus = self._device_focus = self._phone_focus = self._object_focus = ""
        self.setAccessibleDescription("")
        self.update()
        super().focusOutEvent(event)

    def keyPressEvent(self, event):
        self._cancel_single()
        key = event.key()
        if key in (Qt.Key_Right, Qt.Key_Left, Qt.Key_Down, Qt.Key_Up):
            self.device_popup.dismiss()
            self._highlight("")
            self._select(1 if key in (Qt.Key_Right, Qt.Key_Down) else -1)
        elif key not in (Qt.Key_Space, Qt.Key_Enter, Qt.Key_Return):
            super().keyPressEvent(event)
        elif event.isAutoRepeat():
            event.accept()
        elif (self._device_focus in REMOTE and key != Qt.Key_Space
              and event.modifiers() in (Qt.ControlModifier, Qt.ControlModifier | Qt.KeypadModifier)):
            self._open_remote(self._device_focus)
        elif (self._device_focus in self.device_rects and self._same_device(self._device_focus)
              and (self._current() or not self.s.online)):
            self.device_popup.toggle(self._device_focus, self.device_rects[self._device_focus])
            self.update()
        elif self._phone_focus in self.phone_rects:
            self._open_phone(self._phone_focus)
        elif self._object_focus in self.object_rects:
            self._open_object(self._object_focus)
        elif self._focus:
            self._open(self._focus)
        else:
            super().keyPressEvent(event)
