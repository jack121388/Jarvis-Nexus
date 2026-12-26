"""Attach desktop sharing to a live, authenticated desktop session."""
from __future__ import annotations

from contextlib import suppress
import re

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QApplication, QDialog

from ... import remote
from ..shell.devices import device_status
from .capture import Capture
from .sharing import Decision, SharingBar, platform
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
        self._binding = self._listening = self._checking = None
        self._dialog = self._stream = self._viewer = self._previous = None
        self._opening_offer = None
        self._bar = self._capture = self._controls = None
        self._poll = QTimer(self)
        self._poll.setSingleShot(True)
        self._poll.timeout.connect(self._listen)
        self._watch = QTimer(self)
        self._watch.setInterval(1700)
        self._watch.timeout.connect(self._check)
        self.s.changed.connect(self._refresh)
        QApplication.instance().aboutToQuit.connect(self.close)
        self._refresh()

    def _identity(self):
        s = self.s
        if (self._closed or self.window._closed or not s.online or s.authorization_lost
                or s._closed or s.api._closed or not s.api.token or s.data.get("remoteDesktop") != 1
                or s.data.get("device") not in _PEERS or not s.data.get("initialProject")):
            return None
        return s.api, s.api.token, s.data["device"], s.data["initialProject"]

    def _valid(self):
        return bool(self._binding and self._binding == self._identity())

    def _refresh(self):
        binding = self._identity()
        if binding != self._binding:
            self._binding = binding
            self._poll.stop()
            self._listening = None
            if self._dialog:
                self._dismiss()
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
        if not (self._closed or self._stream or self._dialog or self._listening):
            self._poll.start(ms)

    def _listen(self):
        if self._listening or self._stream or self._dialog or not self._valid():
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
            if self._dialog or self._stream or QApplication.activeModalWidget():
                self._decline(req)
                self._again()
                return
            self._present(req["from"], req)

        self.s.api.post("desktop", {"action": "listen"}, receive, lambda _: receive(None))

    def _check(self):
        """Withdraw the local prompt if the caller hangs up."""
        dialog = self._dialog
        if self._checking or not dialog or not dialog.offer or not self._valid():
            return
        self._checking = dialog

        def reply(value):
            if self._checking is dialog:
                self._checking = None
                if self._dialog is dialog and (not self._valid() or value != {"pending": True}):
                    self._dismiss()

        self.s.api.post("desktop", {"action": "check", "id": dialog.offer["id"]},
                        reply, lambda _: reply(None))

    def _decline(self, offer):
        if self._valid():
            self.s.api.post("desktop", {"action": "decline", "id": offer["id"]}, None, lambda _: None)

    def open(self, key):
        if self._closed or key not in (*_PEERS, "server") or key == self.s.data.get("device"):
            return
        for widget in (self._dialog, self._viewer, self._bar):
            if widget:
                _activated(widget)
                return
        if self._stream:
            self.window.notify(reason("busy"))
            return
        if not device_status(self.s, key)[0]:
            self.window.notify(reason("offline"))
            return
        self._present(key)

    def _present(self, key, offer=None):
        dialog = self._dialog = Decision(self.window, key, offer)
        dialog.finished.connect(self._decided)
        dialog.show()
        if offer:
            self._watch.start()
            QApplication.alert(dialog, 4000)
            return
        if not self._valid():
            dialog.presentation("unavailable")
            return

        def status(value):
            if dialog is not self._dialog or not self._valid():
                return
            code = ""
            if not isinstance(value, dict) or not isinstance(value.get("active"), list):
                code = "network"
            elif key == "server":
                code = value.get("linux")
                if code not in ("ready", "disabled", "missing"):
                    code = "unready"
                if code == "ready":
                    code = ""
            elif key not in value["active"]:
                code = "offline"
            dialog.presentation(code)

        self.s.api.post("desktop", {"action": "status"}, status, lambda _: status(None))

    def _dismiss(self):
        dialog, self._dialog = self._dialog, None
        self._watch.stop()
        self._checking = None
        dialog.reject()
        self._again()

    def _decided(self, result):
        dialog = self._dialog
        if not dialog or dialog is not self.sender():
            return
        self._dialog = self._checking = None
        self._watch.stop()
        offer, control = dialog.offer, dialog.control
        if (result != QDialog.Accepted or type(control) is not bool or not self._valid()
                or self._stream or (offer and control and not offer["control"])):
            if offer:
                self._decline(offer)
            self._again()
            return
        if offer:
            request = {"role": "host", "id": offer["id"], "control": control}
        else:
            if self._previous:
                previous, self._previous = self._previous, None
                previous.destroyed.disconnect(self._forget)
                previous.close()
            request = {"role": "viewer", "target": dialog.key, "control": control}
            viewer = self._viewer = Viewer(dialog.key, control, self.window)
            viewer.stopped.connect(self._local_end)
            viewer.outgoing.connect(self._outgoing)
            viewer.show()
            _activated(viewer)
        stream = self._stream = Stream(self.s.api.base, self.s.api.token, request, self)
        self._approved = control
        self._peer = dialog.key
        stream.incoming.connect(self._incoming)
        stream.finished.connect(self._finished)
        stream.finished.connect(stream.deleteLater)
        if offer:
            self._opening_offer = offer
            if not QApplication.primaryScreen() or QApplication.activeModalWidget():
                self._end("unready")
                return
            self._bar = SharingBar(self.window, self._peer)
            self._bar.stopped.connect(self._local_end)
            self._bar.show()
            if not self._bar or not self._bar.available():
                self._end("unready")
                return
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

    def _incoming(self, packet):
        if self.sender() is not self._stream:
            return
        if not self._valid():
            self._end("updated")
            return
        try:
            if packet.startswith(b"F") and self._viewer:
                self._viewer.picture(packet)
                return
            event = remote.parse(packet)
            kind = event["type"]
            if kind == "ready":
                if event["control"] and not self._approved:
                    raise ValueError
                self._opening_offer = None
                if self._viewer:
                    self._viewer.ready(event["control"])
                else:
                    self._share(event["control"])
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

    def _share(self, control):
        if self._capture or not self._bar:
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
        capture.start()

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
        stream, self._stream = self._stream, None
        if not stream:
            return
        stream.close(code)
        # Until the host socket joins, the caller is waiting on the offer.
        # Closing an unconnected socket cannot wake that caller.
        if self._opening_offer:
            offer, self._opening_offer = self._opening_offer, None
            self._decline(offer)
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
                viewer.finish(code)
        elif not self._closed and not local:
            self.window.notify(reason(code))
        self._again()

    def _forget(self):
        self._previous = None
