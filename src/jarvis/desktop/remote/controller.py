"""Attach desktop sharing to a live, authenticated desktop session."""
from __future__ import annotations

from contextlib import suppress
import re

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QApplication

from ... import remote
from ..shell.devices import device_status
from .capture import Capture
from . import access
from .sharing import SharingBar, platform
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
        self._opening_offer = None
        self._bar = self._capture = self._controls = None
        self._enabled = self._server_ready = False
        self._local_grant = None
        self._revocation_pending = False
        self._poll = QTimer(self)
        self._poll.setSingleShot(True)
        self._poll.timeout.connect(self._listen)
        self.s.changed.connect(self._refresh)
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
        return bool(self.sharing_supported and self.s.online and self._valid()
                    and (self._binding[1], self._binding[-1]) == self._local_grant)

    @property
    def sharing_requested(self):
        return self.sharing_supported and (self._enabled or self._revocation_pending)

    @property
    def revocation_pending(self):
        return self._revocation_pending

    @property
    def sharing_enabled(self):
        return self.can_enable_sharing and self._enabled

    def reload_sharing(self, *, approved=False):
        if not self._binding or not self._binding[-1]:
            return
        grant = (self._binding[1], self._binding[-1])
        if grant != self._local_grant or approved:
            self._local_grant = grant
            self._revocation_pending = False
        self._enabled = not self._revocation_pending and access.enabled(*grant)

    def set_sharing_enabled(self, enabled):
        if not self.sharing_supported or type(enabled) is not bool:
            return False
        if enabled and (not self.can_enable_sharing or self._revocation_pending):
            return False
        # Stop first, including when saving a local preference is not possible.
        if not enabled:
            self._enabled = False
            if self._bar or self._opening_offer:
                self._end("ended", local=True)
        try:
            access.save(*self._local_grant, enabled)
        except (ValueError, OSError):
            self._revocation_pending = not enabled
            return False
        self._revocation_pending = False
        self._enabled = enabled
        return True

    def _refresh(self):
        binding = self._identity()
        if binding != self._binding:
            self._binding = binding
            if binding and not binding[-1]:
                self._local_grant = None
                self._enabled = self._revocation_pending = False
            elif binding:
                self.reload_sharing()
            self._poll.stop()
            self._listening = None
            self._end("updated" if binding else "network")
        if binding and not self._poll.isActive():
            self._listen()

    def can_close(self):
        return not self._viewer or self._viewer.can_disconnect()

    def close(self):
        if self._closed:
            return
        self._closed = True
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

        def receive(req):
            if stamp is not self._listening:
                return
            self._listening = None
            if not self._valid():
                return
            if not (isinstance(req, dict) and isinstance(req.get("id"), str)
                    and re.fullmatch("[a-f0-9]{32}", req["id"]) and req.get("from") in _PEERS
                    and req["from"] != self.s.data["device"] and type(req.get("control")) is bool
                    and type(req.get("remaining")) is int and 0 < req["remaining"] <= 45):
                self._again(650 if req == {} else 4000)
                return
            if (not self.sharing_enabled or not access.enabled(self.s.api.base, self._binding[-1])):
                self._enabled = False
                self._decline(req, "declined")
            elif (self._stream or self._opening_offer or QApplication.activeModalWidget()
                  or not QApplication.primaryScreen()):
                self._decline(req, "unready")
            else:
                self._opening_offer = req
                self._bar = SharingBar(self.window, req["from"])
                self._bar.stopped.connect(self._local_end)
                self._bar.blocked.connect(self._host_blocked)
                self._bar.show()
                # The local stop button must be visible before checking a
                # minimized application or starting capture on either OS.
                QTimer.singleShot(150, self, lambda: self._receive_call(req))
                return
            self._again()

        self.s.api.post("desktop", {"action": "listen"}, receive, lambda _: receive(None))

    def _decline(self, offer, reason_code):
        if self._valid():
            body = {"action": "decline", "id": offer["id"]}
            if self._binding[-1]:
                body["reason"] = reason_code if reason_code in (
                    "locked", "screen", "permission", "unready", "declined") else "declined"
            self.s.api.post("desktop", body, None, lambda _: None)

    def _receive_call(self, offer):
        if self._opening_offer is not offer:
            return
        if not self.sharing_enabled or not self._bar or not self._bar.available():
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
        self._start(offer["from"], request)

    def open(self, key):
        if self._closed or key not in (*_PEERS, "server") or key == self.s.data.get("device"):
            return
        for widget in (self._viewer, self._bar):
            if widget:
                _activated(widget)
                return
        if self._stream or self._opening_offer:
            self.window.notify(reason("busy"))
            return
        if not device_status(self.s, key)[0]:
            self.window.notify(reason("offline"))
            return
        if not self._valid() or not self.s.online:
            self.window.notify(reason("unavailable"))
            return
        if self._previous:
            previous, self._previous = self._previous, None
            previous.destroyed.disconnect(self._forget)
            previous.close()
        viewer = self._viewer = Viewer(key, True, self.window)
        viewer.stopped.connect(self._local_end)
        viewer.outgoing.connect(self._outgoing)
        viewer.show()
        _activated(viewer)
        self._start(key, {"role": "viewer", "target": key, "control": True})

    def _start(self, key, request):
        stream = self._stream = Stream(self.s.api.base, self.s.api.token, request, self)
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
        if not self._stream or self.sender() is not self._viewer or not self._valid():
            return
        body = dict(event)
        kind = body.pop("type")
        self._stream.send(remote.message(kind, **body))

    def _local_end(self):
        if self.sender() in (self._bar, self._viewer):
            self._end("ended", local=True)

    def _host_blocked(self):
        if self.sender() is self._bar:
            self._end("unready")

    def _incoming(self, packet):
        if self.sender() is not self._stream:
            return
        if not self._valid():
            self._end("updated")
            return
        try:
            if packet.startswith((b"F", b"V")) and self._viewer:
                self._viewer.picture(packet)
                return
            event = remote.parse(packet)
            kind = event["type"]
            if kind == "ready":
                if event["control"] and not self._approved:
                    raise ValueError
                self._opening_offer = None
                video = event.get("video") == "av1"
                if self._viewer:
                    self._server_ready = self._peer == "server"
                    self._viewer.ready(event["control"], video=video)
                else:
                    self._share(event["control"], video=video)
            elif self._viewer:
                if kind == "cursor":
                    self._viewer.cursor(event["x"], event["y"])
                elif kind == "notice":
                    self._end(event["code"])
                elif kind != "waiting":
                    raise ValueError
            elif not self._capture or not self._bar or not self._bar.available():
                self._end("unready")
            elif kind == "ack":
                self._capture.ack(event["seq"])
            elif kind == "discard":
                self._capture.discard(event["seq"])
            elif kind == "quality":
                self._capture.quality(event["value"])
            elif self._controls:
                self._controls.apply(remote.validate_input(event))
            else:
                raise ValueError
        except (ValueError, TypeError, KeyError, OverflowError):
            self._end("protocol")
        except OSError as exc:
            code = str(exc)
            self._end(code if code in ("denied", "locked", "unsupported", "screen") else "permission")
        except RuntimeError:
            self._end("failed")

    def _share(self, control, *, video=False):
        if self._capture or not self._bar or not self.sharing_enabled:
            raise ValueError
        host = platform()
        code = host.availability(control)
        if code:
            self._end(code)
            return
        self._bar.ready(control)
        if not self._bar or not self._bar.available():
            self._end("unready")
            return
        if control:
            self._controls = host.Controls()
        capture = self._capture = Capture(self)
        capture.failed.connect(self._capture_failed)
        capture.packet.connect(self._sending)
        capture.start(video=video)

    def _capture_failed(self, code):
        if self.sender() is self._capture:
            self._end(code)

    def _sending(self, packet):
        if self._stream and self.sender() is self._capture:
            if self._bar and self._bar.available() and self._valid():
                self._stream.send(packet)
            else:
                self._end("ended")

    def _end(self, code, local=False):
        self._server_ready = False
        stream, self._stream = self._stream, None
        if not stream and not self._opening_offer:
            return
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
        if self._controls:
            with suppress(OSError):
                self._controls.close()
            self._controls = None
        if self._capture:
            self._capture.stop()
            self._capture.deleteLater()
            self._capture = None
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
