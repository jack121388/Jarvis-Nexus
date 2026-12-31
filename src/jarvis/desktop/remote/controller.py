"""Attach desktop sharing to a live, authenticated desktop session."""
from __future__ import annotations

from collections import deque
from contextlib import suppress
import re
from time import monotonic

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtWidgets import QApplication

from ... import crossdesk, remote
from ..i18n import tr
from ..services.host_directory import DesktopHost
from ..services.session import desktop_target
from ..shell.devices import device_status
from . import access
from .sharing import SharingBar, linux_available, platform
from .stream import Stream
from .viewer import Viewer, reason


_PEERS = ("mac", "windows")


def _activated(widget):
    if widget.isMinimized():
        widget.showNormal()
    widget.raise_()
    widget.activateWindow()


class DesktopSharing(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window, self.s = window, window.s
        self._closed = False
        self._binding = self._listening = None
        self._stream = self._viewer = self._previous = None
        self._view_target = None
        self._opening_offer = self._file_claim = None
        self._bar = self._engine = self._screen = None
        self._screen_links = []
        self._connected = self._painted = False
        self._visible = True
        self._pending = deque()
        self._displays = {}
        self._selected = None
        self._tick = QTimer(self)
        self._tick.setTimerType(Qt.TimerType.PreciseTimer)
        self._tick.setInterval(8)
        self._tick.timeout.connect(self._pump)
        self._enabled = self._server_ready = False
        self._local_grant = None
        self._consent = self._revoked = self._offer_revoked = None
        self._poll = QTimer(self)
        self._poll.setSingleShot(True)
        self._poll.timeout.connect(self._listen)
        self.s.changed.connect(self._refresh)
        if hasattr(self.s, "hosts_changed"):
            self.s.hosts_changed.connect(self._refresh)
        self.s.api.unauthorized.connect(self._refresh)
        QApplication.instance().aboutToQuit.connect(self.close)
        self._refresh()

    def _identity(self):
        s = self.s
        if (self._closed or self.window._closed or s.authorization_lost
                or s._closed or s.api._closed or not s.api.token or s.data.get("remoteDesktop") != 1
                or s.data.get("device") not in _PEERS or not s.data.get("initialProject")):
            return None
        binding = (s.api, s.api.base, s.api.token, s.data["device"], s.data["initialProject"],
                   access.scope_of(s.data))
        # A lost chat poll must not destroy the running Linux applications.
        # Its own authenticated connection, heartbeat and revocation checks
        # remain authoritative. Never initiate or host while disconnected.
        if not s.online and not (s.transient_disconnect and self._server_ready and self._stream
                                 and self._viewer and binding == self._binding):
            return None
        return binding

    def _valid(self):
        return bool(self._binding and self._binding == self._identity())

    @property
    def sharing_supported(self):
        return bool(not self._closed and self._local_grant and self._local_grant[0] == self.s.api.base)

    @property
    def can_enable_sharing(self):
        return bool(self.sharing_supported and not self.revocation_pending and self.s.online and self._valid()
                    and (self._binding[1], self._binding[-1]) == self._local_grant)

    @property
    def sharing_requested(self):
        return self.sharing_supported and (self.revocation_pending
                                           or (self._enabled and not self._revoked.is_set()))

    @property
    def revocation_pending(self):
        return bool(self._consent and self._consent.revoked.is_set())

    @property
    def revocation_recorded(self):
        return self.revocation_pending and self._consent.recorded

    @property
    def sharing_enabled(self):
        return self.can_enable_sharing and self._enabled and not self._revoked.is_set()

    def reload_sharing(self, *, approved=False):
        if not self._binding or not self._binding[-1]:
            return
        # Rechecking the connection cannot clear a failed preference removal.
        grant = (self._binding[1], self._binding[-1])
        self._enabled = False
        try:
            state = access.consent(*grant)
        except (OSError, ValueError):
            if grant != self._local_grant:
                self._local_grant = self._consent = self._revoked = None
            return
        self._local_grant, self._consent = grant, state
        self._revoked = self._consent.revoked
        self._enabled = not self.revocation_pending and access.enabled(*grant, expected=state)

    def set_sharing_enabled(self, enabled):
        if not self.sharing_supported or type(enabled) is not bool:
            return False
        if enabled and not self.can_enable_sharing:
            return False
        grant, state = self._local_grant, self._consent
        # Block background workers before callbacks, teardown or disk I/O.
        if not enabled:
            state.revoked.set()
            self._enabled = False
            if self._bar or self._opening_offer:
                self._end("ended", local=True)
        try:
            access.save(*grant, enabled, expected=state)
        except (ValueError, OSError):
            return False
        if self._consent is not state or self.revocation_pending:
            return False
        self._revoked = state.revoked
        self._enabled = enabled
        return True

    def _refresh(self):
        binding = self._identity()
        if binding != self._binding:
            if self._file_claim is not None:
                self._file_claim.set()
            self._binding = binding
            if binding and not binding[-1]:
                self._local_grant = None
                self._consent = self._revoked = None
                self._enabled = False
            elif binding:
                self.reload_sharing()
            self._poll.stop()
            self._listening = None
            self._end("updated" if binding else "network")
        elif self._bar and not self._host_allowed():
            self._end("updated")
        elif not self._same_target():
            self._end("updated")
        if self._viewer:
            self._viewer.set_resources(self._resource_kinds(self._peer))
        if binding and not self._poll.isActive():
            self._listen()

    def file_available(self, claim=None):
        # A passive long poll is not an incoming call. It must keep declining
        # requests throughout the chooser, review and transfer.
        return bool(self._file_claim is claim and (claim is None or not claim.is_set())
                    and self._valid() and self.s.online and not self.window._locked
                    and self._opening_offer is None and self._stream is None
                    and self._viewer is None and self._bar is None and self._engine is None
                    and self._screen is None and not self._connected and not self._painted)

    def reserve_file(self, claim):
        if claim is None or claim.is_set() or not self.file_available():
            return False
        self._file_claim = claim
        return True

    def release_file(self, claim):
        if claim is not None and self._file_claim is claim:
            claim.set()
            self._file_claim = None

    def can_close(self):
        return not self._viewer or self._viewer.can_disconnect()

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._file_claim is not None:
            self._file_claim.set()
        self._refresh()
        if self._previous:
            self._previous.close()

    def _again(self, ms=350):
        if not (self._closed or self._stream or self._opening_offer or self._listening):
            self._poll.start(ms)

    def _listen(self):
        if self._listening or self._stream or self._opening_offer or not self._valid() or not self.s.online:
            return
        stamp = self._listening = object()
        body = {"action": "listen"}
        if linux_available(self.s):
            body["linuxViewer"] = 1

        def receive(req):
            if stamp is not self._listening:
                return
            self._listening = None
            if not self._valid():
                return
            # Linux is an inbound viewer only. Require the explicit opt-in on
            # this poll as well as the capability in the latest state.
            linux = "linuxViewer" in body and linux_available(self.s)
            if not (isinstance(req, dict) and isinstance(req.get("id"), str)
                    and re.fullmatch("[a-f0-9]{32}", req["id"])
                    and (req.get("from") in _PEERS or (linux and req.get("from") == "linux"))
                    and req["from"] != self.s.data["device"] and type(req.get("control")) is bool
                    and type(req.get("remaining")) is int and 0 < req["remaining"] <= 45):
                self._again(650 if req == {} else 4000)
                return
            if self._file_claim is not None:
                self._decline(req, "unready")
            elif not self.sharing_enabled or not access.enabled(*self._local_grant, expected=self._consent):
                self._enabled = False
                self._decline(req, "declined")
            elif not crossdesk.available():
                self._decline(req, "unsupported")
            elif (self._stream or self._opening_offer or QApplication.activeModalWidget()
                  or not QApplication.primaryScreen()):
                self._decline(req, "unready")
            else:
                self._opening_offer = req
                self._offer_revoked = self._revoked
                self._bar = SharingBar(self.window, req["from"])
                self._bar.stopped.connect(self._local_end)
                self._bar.blocked.connect(self._host_blocked)
                self._bar.show()
                # The local stop button must be visible before checking a
                # minimized application or starting capture on either OS.
                QTimer.singleShot(150, self, lambda: self._receive_call(req))
                return
            self._again()

        self.s.api.post("desktop", body, receive, lambda _: receive(None))

    def _host_allowed(self):
        peer = self._opening_offer["from"] if self._opening_offer else self._peer
        return (self._file_claim is None and self.sharing_enabled
                and self._offer_revoked is not None and not self._offer_revoked.is_set()
                and (peer in _PEERS or (peer == "linux" and linux_available(self.s))))

    def _decline(self, offer, reason_code):
        if self._valid():
            body = {"action": "decline", "id": offer["id"]}
            if self._binding[-1]:
                body["reason"] = reason_code if reason_code in (
                    "locked", "screen", "permission", "unready", "declined", "unsupported") else "declined"
            self.s.api.post("desktop", body, None, lambda _: None)

    def _receive_call(self, offer):
        if self._opening_offer is not offer:
            return
        if not self._host_allowed() or not self._bar or not self._bar.available():
            self._end("unready")
            return
        try:
            host = platform()
            control = offer["control"]
            code = host.availability(control)
            if control and code == "permission":
                control = False
                code = host.availability(False)
        except (OSError, RuntimeError):
            code = "unready"
        if code:
            self._end(code)
            return
        request = {"role": "host", "id": offer["id"], "control": control, "scope": self._binding[-1]}
        if offer["from"] == "linux":
            request["viewer"] = "linux"
        self._start(offer["from"], request)

    def open(self, key):
        if self._closed or key not in (*_PEERS, "server") or key == self.s.data.get("device"):
            return
        self._open(key, desktop_target(self.s, key))

    def open_host(self, host):
        if not self._closed and isinstance(host, DesktopHost):
            self._open(host.ref.device_id, host)

    def _open(self, key, selected):
        companion = isinstance(selected, DesktopHost)
        if self._viewer:
            target = self._view_target
            if self._peer != key or companion != isinstance(target, DesktopHost):
                self.window.notify(reason("busy"))
                return
            # A directory entry may go from listening to connected. Match the
            # registration and its origin, never the display name or state.
            if companion:
                matches = selected.ref == target.ref and selected.origin == target.origin
            else:
                matches = selected is not None and selected == target
            if not matches or not self._valid() or not self._same_target():
                self.window.notify(reason("updated"))
                return
            _activated(self._viewer)
            return
        if self._file_claim is not None or self._bar or self._stream or self._opening_offer:
            self.window.notify(reason("busy"))
            return
        if companion:
            if (self.s.hosts_status != "ready" or selected.origin != self.s.host_origin
                    or not selected.available or selected not in self.s.hosts):
                self.window.notify(tr("设备登记已变化，请刷新后重试"))
                return
        elif not device_status(self.s, key)[0]:
            self.window.notify(reason("offline"))
            return
        if not self._valid() or not self.s.online:
            self.window.notify(reason("unavailable"))
            return
        if selected is None:
            self.window.notify(tr("配对设备已变化，请核对后再连接。"))
            return
        if not crossdesk.available():
            self.window.notify(reason("unsupported"))
            return
        if self._previous:
            previous, self._previous = self._previous, None
            previous.destroyed.disconnect(self._forget)
            previous.close()
        # Closing the previous viewer may dispatch a nested Settings action.
        if self._file_claim is not None:
            return
        if companion:
            viewer = Viewer(selected.platform, False, self.window, companion=selected.label)
        else:
            viewer = Viewer(key, True, self.window)
        self._viewer = viewer
        self._peer, self._view_target = key, selected
        viewer.stopped.connect(self._local_end)
        viewer.outgoing.connect(self._outgoing)
        if not companion:
            viewer.resourceRequested.connect(self._open_resource)
            viewer.set_resources(self._resource_kinds(key))
        viewer.show()
        _activated(viewer)
        # Closing a previous viewer or activating this window can dispatch
        # nested Qt events. Never recapture a replacement target here.
        if self._viewer is not viewer:
            return
        if (not self._valid() or not self._same_target()
                or companion and (self.s.hosts_status != "ready" or selected not in self.s.hosts)):
            self._end("updated")
            return
        if companion:
            request = dict(selected.ref.fields(), role="viewer", control=False)
        else:
            request = {"role": "viewer", "target": key, "control": True}
            if selected.pinned:
                request["targetBinding"] = selected.binding
        self._start(key, request)

    def _same_target(self):
        if isinstance(self._view_target, DesktopHost):
            # Accept the transition from listening to pending and connected,
            # but never a re-enrollment, even under the same display name.
            target = self._view_target
            return (self.s.host_origin == target.origin and
                    any(h.ref == target.ref and h.origin == target.origin for h in self.s.hosts))
        # A managed Linux desktop remains governed by its signaling channel
        # through a transient chat disconnect. It has no opposite desktop pin.
        return (not self._viewer or self._peer == "server" or
                self._view_target is not None and self._view_target == desktop_target(self.s, self._peer))

    def _resource_kinds(self, key):
        # Clipboard and file grants are independent of remote input.
        if (key not in (*_PEERS, "server") or not self.s.online
                or not callable(getattr(self.window, "open_resources", None))):
            return ()
        resources = self.s.data.get("resources")
        kinds = resources.get(key) if isinstance(resources, dict) else None
        if not isinstance(kinds, list):
            return ()
        return tuple(kind for kind in ("clipboard", "files") if kind in kinds)

    def _open_resource(self, kind):
        if (self._viewer and self.sender() is self._viewer and self._live()
                and self._connected and self._painted and kind in self._resource_kinds(self._peer)):
            self.window.open_resources(kind, self._peer)

    def _start(self, key, request):
        if self._file_claim is not None:
            self._end("unready")
            return
        if isinstance(self._view_target, DesktopHost):
            stream = Stream(self.s.api.base, self.s.api.token, request, self, companion=True)
        else:
            stream = Stream(self.s.api.base, self.s.api.token, request, self)
        self._stream = stream
        self._approved = request["control"]
        self._peer = key
        stream.incoming.connect(self._incoming)
        stream.finished.connect(self._finished)
        stream.finished.connect(stream.deleteLater)
        stream.start()

    def _finished(self, code):
        if self.sender() is self._stream:
            self._end(code)

    def _outgoing(self, event):
        if not self._viewer or self.sender() is not self._viewer or not self._live():
            return
        try:
            kind = event["type"]
            if kind == "visible":
                if self._connected:
                    self._set_visible(event["value"])
                return
            if self._pending or not self._visible:
                return
            if kind == "release" and not self._painted:
                # Focus changes while connecting cannot have sent any input.
                return
            if not self._engine or not self._connected:
                raise ValueError
            if kind == "ack":
                # Only Canvas.paintEvent can cause this transition.
                self._painted = True
            elif not self._painted:
                raise ValueError
            elif kind == "quality":
                if len(event) != 2 or event.get("value") not in ("auto", "sharp", "smooth"):
                    raise ValueError
            elif kind == "video" and self._displays:
                remote.validate_video(event)
            elif kind == "display":
                key = remote.validate_display(event, self._displays)
                if key != self._selected:
                    self._change_picture(kind, key)
                return
            elif not self._approved:
                raise ValueError
            else:
                remote.validate_input(event)
            body = dict(event)
            body.pop("type")
            self._engine.send(remote.message(kind, **body))
        except (ValueError, TypeError, KeyError, OverflowError):
            self._end("protocol")
        except (OSError, RuntimeError, MemoryError):
            self._end("failed")

    def _set_visible(self, visible):
        if type(visible) is not bool:
            raise ValueError
        if visible == self._visible:
            return
        self._change_picture("visible", visible)

    def _change_picture(self, kind, value):
        # Disarm first so the final release precedes the native command.
        # A rapid minimize/restore can queue behind a display selection.
        viewer = self._viewer
        viewer.pause_picture(switching=kind == "display")
        if viewer is not self._viewer or not self._connected or not self._live():
            return
        if len(self._pending) >= 32:
            raise ValueError
        self._pending.append((kind, value))
        self._painted = False
        if kind == "visible":
            self._visible = value
            self._engine.send(remote.message("visible", value=value))
        else:
            self._engine.send(remote.message("display", id=value))

    def _picture_ack(self, event):
        if not self._pending or event["type"] != self._pending[0][0]:
            raise ValueError
        kind, value = self._pending[0]
        if kind == "display":
            if remote.validate_display(event, self._displays, receipt=True) != value:
                raise ValueError
        elif len(event) != 3 or event.get("value") is not value:
            raise ValueError
        self._viewer.discard_through(event["seq"])
        if kind == "display":
            self._selected = value
            self._viewer.set_displays(self._displays, value)
        self._pending.popleft()

    def _local_end(self):
        if self.sender() in (self._bar, self._viewer):
            self._end("ended", local=True)

    def _host_blocked(self):
        if self.sender() is self._bar:
            self._end("unready")

    def _live(self):
        # The signalling stream carries revocation throughout the session.
        # Stop using the native peer even if Qt hasn't delivered finished yet.
        if not self._stream or not self._stream.active:
            self._stop_engine()
            return False
        if not self._valid() or not self._same_target():
            self._end("updated")
            return False
        return True

    def _incoming(self, packet):
        if self.sender() is not self._stream or not self._live():
            return
        try:
            if packet.startswith(b"S") and self._engine:
                self._engine.send(packet)
                return
            event = remote.parse(packet)
            if event == {"type": "waiting"} and self._viewer and not self._engine:
                return
            if (self._engine or event["type"] != "ready" or len(event) != 3
                    or type(event.get("control")) is not bool or (event["control"] and not self._approved)):
                raise ValueError
            direct = remote.validate_direct(event["direct"], data_only=False)
            self._opening_offer = None
            self._approved = event["control"]
            if self._viewer:
                self._server_ready = self._peer == "server"
                self._viewer.ready(self._approved)
            elif not self._prepare_share():
                return
            if not self._live():
                return
            self._engine = crossdesk.Engine(direct, viewer=self._viewer is not None, control=self._approved)
            self._next_path_check = 0.
            self._tick.start()
        except (ValueError, TypeError, KeyError, OverflowError):
            self._end("protocol")
        except (OSError, RuntimeError, MemoryError):
            self._end("failed")

    def _prepare_share(self):
        if not self._bar or not self._host_allowed():
            self._end("declined")
            return False
        self._bar.ready(self._approved)
        if not self._bar or not self._stream:
            return False
        screen = self._screen = QApplication.primaryScreen()
        if not screen or screen.geometry().isEmpty():
            self._end("screen")
            return False
        self._bounds, self._scale = screen.geometry(), screen.devicePixelRatio()
        self._next_capture = self._next_grant_check = 0.
        app = QApplication.instance()
        for signal in (app.screenAdded, app.screenRemoved, app.primaryScreenChanged):
            self._screen_links.append(signal.connect(self._screen_changed))
        for display in app.screens():
            for signal in (display.geometryChanged, display.orientationChanged, display.logicalDotsPerInchChanged):
                self._screen_links.append(signal.connect(self._screen_changed))
        return self._host_ready()

    def _screen_changed(self):
        if self._screen:
            self._end("screen")

    def _host_ready(self):
        if not self._bar or not self._host_allowed() or not self._bar.available():
            self._end("unready")
            return False
        screen = QApplication.primaryScreen()
        if (not screen or screen is not self._screen or screen.geometry() != self._bounds
                or screen.devicePixelRatio() != self._scale):
            self._end("screen")
            return False
        now = monotonic()
        if now >= self._next_grant_check:
            # UI revocation is immediate. Also honor deletion by another instance.
            if not access.enabled(*self._local_grant, expected=self._consent):
                self._enabled = False
                self._end("declined")
                return False
            self._next_grant_check = now + .5
        code = platform().availability(self._approved)
        if code:
            self._end(code)
            return False
        return True

    def _apply(self, event):
        # The native peer checks the painted grant and the exact FIFO entry.
        # The local UI separately owns the stop bar and screen permissions.
        if self._file_claim is not None or not self._approved:
            raise ValueError
        event = remote.validate_input(event)
        # The local stop bar stays on the primary screen. The host's own
        # engine reports a switch in FIFO order before any new input.
        primary = not self._displays or self._displays[self._selected]["primary"]
        if primary and event["type"] in ("button", "wheel") and self._bar.covers(event["x"], event["y"]):
            self._end("ended")
            return
        if self._live():
            self._engine.send(remote.message("apply", event=event))

    def _native(self, packet):
        if packet.startswith(b"S"):
            self._stream.send(packet)
            return
        if packet.startswith(b"F"):
            if not self._connected or not self._viewer:
                raise ValueError
            if self._visible and not self._pending:
                self._viewer.picture(packet)
            return
        event = remote.parse(packet)
        kind = event["type"]
        if kind == "end" and isinstance(event.get("code"), str):
            self._end(event["code"])
        elif event == {"type": "connected"} and not self._connected:
            if not self._stream.connected():
                self._stop_engine()
                return
            self._connected = True
            if self._viewer and self._viewer.isMinimized():
                self._set_visible(False)
        elif not self._connected:
            raise ValueError
        elif kind == "displays":
            if self._viewer and self._displays:
                raise ValueError
            displays = remote.validate_displays(event, self._displays, self._selected)
            self._displays, self._selected = displays, event["selected"]
            if self._viewer:
                self._viewer.set_displays(displays, self._selected)
            elif self._host_ready():
                self._bar.set_display(list(displays).index(self._selected) + 1)
        elif self._viewer:
            if kind in ("visible", "display"):
                self._picture_ack(event)
            elif kind == "cursor" and len(event) == 3:
                if self._visible and not self._pending:
                    self._viewer.cursor(event["x"], event["y"])
            else:
                raise ValueError
        elif self._host_ready():
            if kind == "display":
                self._selected = remote.validate_display(event, self._displays)
                self._bar.set_display(list(self._displays).index(self._selected) + 1)
            else:
                self._apply(event)

    def _pump(self):
        engine = self._engine
        if not engine or not self._live():
            return
        try:
            if self._viewer:
                self._viewer.check_picture()
                if self._engine is not engine:
                    return
            # Bound UI work, including rapid pointer changes. Treat an empty
            # queue as idle, never as an acknowledgement of an unseen frame.
            until = monotonic() + .005
            for _ in range(32):
                packet = engine.receive()
                if packet is None:
                    break
                self._native(packet)
                if self._engine is not engine or not self._live():
                    return
                if monotonic() >= until:
                    break
            now = monotonic()
            if self._viewer:
                if self._connected and now >= self._next_path_check:
                    self._next_path_check = now + .25
                    stats = engine.stats
                    self._viewer.set_path(stats.get("path"))
                    self._viewer.set_stats(stats)
            elif now >= self._next_capture:
                if not self._host_ready():
                    return
                if now - self._next_capture >= remote.CAPTURE_INTERVAL:
                    self._next_capture = now
                self._next_capture += remote.CAPTURE_INTERVAL
                if self._connected and self._engine is engine and self._live():
                    engine.capture()
        except (ValueError, TypeError, KeyError, OverflowError):
            self._end("protocol")
        except (OSError, RuntimeError, MemoryError, BufferError):
            self._end("failed")

    def _stop_engine(self):
        self._tick.stop()
        self._connected = self._painted = False
        self._visible = True
        self._pending.clear()
        self._displays = {}
        self._selected = None
        self._screen = None
        engine, self._engine = self._engine, None
        if engine:
            engine.close()
        for link in self._screen_links:
            with suppress(RuntimeError):
                QObject.disconnect(link)
        self._screen_links.clear()

    def _end(self, code, local=False):
        self._server_ready = False
        self._stop_engine()
        stream, self._stream = self._stream, None
        if not stream and not self._opening_offer and not self._viewer:
            return
        self._view_target = None
        # Only the Mac recording preflight can decline an offer with "screen".
        # After ready, display changes and capture failures share that code.
        # Keep the more precise explanation local to each UI.
        display_code = code
        if code == "screen":
            if ((self._viewer and self._peer == "mac" and stream and stream.awaiting_host)
                    or (not stream and self._opening_offer and self.s.data.get("device") == "mac")):
                display_code = "mac_recording"
        if stream:
            stream.close(code)
        # Until the host socket joins, the caller is waiting on the offer.
        # Closing an unconnected socket cannot wake that caller.
        if self._opening_offer:
            offer, self._opening_offer = self._opening_offer, None
            self._decline(offer, code)
        if self._bar:
            bar, self._bar = self._bar, None
            bar.hide()
            bar.deleteLater()
        if self._viewer:
            viewer, self._viewer = self._viewer, None
            if not local:
                self._previous = viewer
                viewer.destroyed.connect(self._forget)
                viewer.finish(display_code)
        elif not self._closed and not local:
            self.window.notify(reason(display_code))
        self._again()

    def _forget(self):
        self._previous = None
