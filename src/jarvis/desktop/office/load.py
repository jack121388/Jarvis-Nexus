"""Current, consent-scoped pressure indicators for visible office devices."""

from math import cos, tau
from threading import Event
from time import monotonic, time

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from shiboken6 import isValid

from ...resources.protocol import ROLES, pinned, valid_binding
from ..i18n import tr
from ..remote.access import scope_of
from ..resources.stats_data import number, quantity


_POLL = 5.
_LIFETIME = 12.
_HIGH = 90
_STOP = ("denied", "unauthorized", "access", "unsupported", "invalid", "protocol")


def _read(raw):
    # Keep only current ratios. Processes, history and host names never
    # enter the scene, even if an older host includes them in its response.
    if not isinstance(raw, dict):
        return ()
    stamp = number(raw.get("ts"), 0, 1e11)
    if not stamp or abs(time() - stamp) > _LIFETIME:
        return ()
    total, used = number(raw.get("mem_total")), number(raw.get("mem_used"))
    ram = 100 * (used / total) if total and used is not None and used <= total else None
    counters = (("CPU", number(raw.get("cpu_pct"), 0, 100)),
                ("GPU", number(raw.get("gpu_pct"), 0, 100)), ("内存", ram))
    return tuple((name, value) for name, value in counters if value is not None)


def overloaded(load):
    return any(value >= _HIGH for _, value in load)


class LoadMonitor(QObject):
    """Share the authenticated Hub's job queue. Never poll from paintEvent."""

    def __init__(self, view):
        super().__init__(view)
        self.view = view
        self._hub = self._origin = None
        self._pins, self._samples, self._jobs, self._due = {}, {}, {}, {}
        self._timer = QTimer(self, interval=1000, timerType=Qt.PreciseTimer)
        self._timer.timeout.connect(self._tick)

    def _forget(self, role):
        self._pins.pop(role, None)
        self._samples.pop(role, None)
        self._due.pop(role, None)
        if job := self._jobs.pop(role, None):
            job.set()

    def _reset(self):
        self._timer.stop()
        for role in tuple(self._pins):
            self._forget(role)
        self._origin = None

    def clear(self):
        self._reset()
        if self._hub is not None and isValid(self._hub):
            self._hub.changed.disconnect(self.view.refresh)
        self._hub = None

    def _context(self):
        window, s = self.view.window(), self.view.s
        hub = getattr(window, "resource_hub", None)
        remote = getattr(window, "remote", None)
        if (not hub or hub._closed or window._closed or window._locked or hub.window is not window
                or not self.view.isVisible() or window.isMinimized() or window.s is not s
                or not s.online or s.loading or s.switching_editor or s.authorization_lost or s.missing_project
                or s._closed or s.api._closed or not s.api.token or not s._binding or s._binding != s._identity(s.data)
                or hub.transport is not getattr(getattr(s.api, "link", None), "resources", None)
                or not remote or not remote.sharing_enabled or remote.revocation_pending
                or not hub.host.enabled or not hub.scope or hub.scope != scope_of(s.data)
                or hub.role != s.data.get("device")):
            return None, {}
        context = (hub, hub.host.epoch, s.api, s._binding, s.connection_epoch, s.navigation, s.pid, s.cid)
        online = s.data.get("online")
        grants = s.data.get("resources")
        roles = hub.roles()
        pins = {}
        for role in ROLES:
            if role != "server" and (not isinstance(online, dict) or online.get(role) is not True):
                continue
            if role not in ("server", hub.role):
                pair = s.data.get("pairedDevice")
                if (not isinstance(pair, dict) or pair.get("id") != role
                        or not hub._paired or pair.get("binding") != hub._paired):
                    continue
            features = grants.get(role) if isinstance(grants, dict) else None
            if (roles.get(role) and isinstance(features, (list, tuple)) and "stats" in features
                    and "stats" in hub.features(role) and valid_binding(pin := hub.binding(role))):
                pins[role] = pin
        return context, pins

    def sync(self):
        # Keep listening for a new grant after a revocation. The signal
        # connection itself carries no data and never authorizes a job.
        hub = getattr(self.view.window(), "resource_hub", None)
        if not self.view.isVisible() or self.view.window().isMinimized() or not hub or hub._closed:
            self.clear()
            return {}
        if hub is not self._hub:
            self.clear()
            self._hub = hub
            hub.changed.connect(self.view.refresh)
        context, pins = self._context()
        if context != self._origin:
            self._reset()
            self._origin = context
        if context is None:
            return {}
        for role, identity in tuple(self._pins.items()):
            if pins.get(role) != identity:
                self._forget(role)
        self._pins = pins
        now = monotonic()
        for role in pins:
            if role in self._samples and now - self._samples[role][0] > _LIFETIME:
                self._samples.pop(role)
            if role not in self._jobs and now >= self._due.get(role, 0):
                self._start(role, pins[role], now)
        if pins and not self._timer.isActive():
            self._timer.start()
        elif not pins:
            self._timer.stop()
        return {role: item[1] for role, item in self._samples.items()}

    def _tick(self):
        previous = dict(self._samples)
        self.sync()
        if previous != self._samples:
            self.view.refresh()

    def _start(self, role, pin, started):
        hub = self._hub
        cancel = self._jobs[role] = Event()
        self._due[role] = started + _POLL

        def work():
            if cancel.is_set():
                return ()
            with pinned({role: pin}):
                raw, _ = hub.call(role, "stats.snapshot", {"processes": False, "history": 0})
                readings = _read(raw)
                if not readings:
                    return ()
                # Include time spent in the Hub queue and any age the
                # attached host sample already had when received.
                return min(started, monotonic() - max(0., time() - raw["ts"])), readings

        def finish(sample, error=""):
            if cancel.is_set() or self._jobs.get(role) is not cancel:
                return
            self._jobs.pop(role)
            origin, pins = self._context()
            if error in _STOP:
                # Wait for a new grant or route before asking this host again.
                self._due[role] = float("inf")
            if (origin == self._origin and pins.get(role) == pin
                    and sample and monotonic() - sample[0] <= _LIFETIME):
                self._samples[role] = sample
            else:
                self._samples.pop(role, None)
            self.view.refresh()

        hub.submit(self, work, finish, lambda code: finish((), code))

    def description(self, role):
        sample = self._samples.get(role)
        if not sample or monotonic() - sample[0] > _LIFETIME:
            return ""
        readings = [tr(name) + " " + quantity(value, "%") for name, value in sample[1]]
        if overloaded(sample[1]):
            readings.insert(0, tr("负载较高"))
        return "\n" + " · ".join(readings)


def draw_warnings(painter, zones, rects, t):
    """A high-contrast alert inside the device, with a static reduced-motion pose."""
    painter.save()
    try:
        painter.setRenderHint(QPainter.Antialiasing)
        for zone in zones:
            box = rects.get(zone.device.key)
            if not zone.device.overloaded or not box or min(box.width(), box.height()) < 16:
                continue
            radius = min(16., max(6., min(box.width(), box.height()) * .15))
            x, y = box.right() - radius - 2, box.top() + radius + 2
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(255, 164, 61, round(72 + 32 * cos(tau * t / 2))))
            painter.drawEllipse(QPointF(x, y), radius + 1, radius + 1)
            painter.setPen(QPen(QColor("#482538"), max(1., radius * .15), Qt.SolidLine,
                                Qt.RoundCap, Qt.RoundJoin))
            painter.setBrush(QColor("#ffce58"))
            painter.drawPolygon(QPolygonF([QPointF(x, y - radius), QPointF(x - radius, y + .76 * radius),
                                           QPointF(x + radius, y + .76 * radius)]))
            painter.fillRect(QRectF(x - .095 * radius, y - .36 * radius, .19 * radius, .53 * radius),
                             QColor("#482538"))
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#482538"))
            painter.drawEllipse(QPointF(x, y + .43 * radius), .12 * radius, .12 * radius)
    finally:
        painter.restore()
