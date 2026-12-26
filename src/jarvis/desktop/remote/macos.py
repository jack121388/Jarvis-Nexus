"""Quartz input for one explicitly approved, visible sharing session (GUI thread)."""
from __future__ import annotations

from ctypes import (
    CDLL, CFUNCTYPE, POINTER, Structure, c_bool, c_char_p, c_double, c_int32,
    c_int64, c_uint16, c_uint32, c_uint64, c_ulong, c_void_p,
)
from functools import lru_cache
from math import isfinite
import os
import sys
from time import monotonic

from jarvis.remote import validate_input


# These remain protected even when Jarvis opened the permission pane itself.
_PERMISSION_UI = {
    b"com.apple.systempreferences", b"com.apple.systemsettings", b"com.apple.securityagent",
    b"com.apple.coreauthui", b"com.apple.coreservicesuiagent", b"com.apple.usernotificationcenter",
    b"com.apple.authorizationhost", b"com.apple.authenticationservicesagent",
}


class _Point(Structure):
    _fields_ = (("x", c_double), ("y", c_double))


class _Bounds(Structure):
    _fields_ = (("origin", _Point), ("width", c_double), ("height", c_double))


def _framework(name):
    return CDLL(f"/System/Library/Frameworks/{name}.framework/{name}")


def _bind(library, name, result, *args):
    function = getattr(library, name)
    function.argtypes = args
    function.restype = result
    return function


class _Quartz:
    def __init__(self):
        cg = _framework("CoreGraphics")
        cf = _framework("CoreFoundation")
        ax = _framework("ApplicationServices")
        ptr = c_void_p
        self.free = _bind(cf, "CFRelease", None, ptr)
        self.session = _bind(cg, "CGSessionCopyCurrentDictionary", ptr)
        self.value = _bind(cf, "CFDictionaryGetValue", ptr, ptr, ptr)
        self.true = ptr.in_dll(cf, "kCFBooleanTrue").value
        # CGSession.h spells these keys differently: only OnConsole has
        # the additional S. Both must be true for the active user session.
        string = _bind(cf, "CFStringCreateWithCString", ptr, ptr, c_char_p, c_uint32)
        self.on_console = string(None, b"kCGSSessionOnConsoleKey", 0x08000100)
        self.logged_in = string(None, b"kCGSessionLoginDoneKey", 0x08000100)
        if not (self.true and self.on_console and self.logged_in):
            raise OSError("unsupported")

        self.display = _bind(cg, "CGMainDisplayID", c_uint32)
        self.active = _bind(cg, "CGDisplayIsActive", c_uint32, c_uint32)
        self.asleep = _bind(cg, "CGDisplayIsAsleep", c_uint32, c_uint32)
        self.bounds = _bind(cg, "CGDisplayBounds", _Bounds, c_uint32)
        self.secure = _bind(_framework("Carbon"), "IsSecureEventInputEnabled", c_bool)
        self.screen = _bind(cg, "CGPreflightScreenCaptureAccess", c_bool)
        self.trusted = _bind(ax, "AXIsProcessTrustedWithOptions", c_bool, ptr)
        self.can_post = _bind(cg, "CGPreflightPostEventAccess", c_bool)
        self.ask_screen = _bind(cg, "CGRequestScreenCaptureAccess", c_bool)
        self.ask_post = _bind(cg, "CGRequestPostEventAccess", c_bool)

        objc = CDLL("/usr/lib/libobjc.A.dylib")
        lookup = _bind(objc, "objc_getClass", ptr, c_char_p)
        selector = _bind(objc, "sel_registerName", ptr, c_char_p)
        self.send = CFUNCTYPE(ptr, ptr, ptr)(("objc_msgSend", objc))
        self.state = CFUNCTYPE(c_ulong, ptr, ptr)(("objc_msgSend", objc))
        self.utf8 = CFUNCTYPE(c_char_p, ptr, ptr)(("objc_msgSend", objc))
        self.app = ptr.in_dll(_framework("AppKit"), "NSApp").value
        self.workspace = self.send(lookup(b"NSWorkspace"), selector(b"sharedWorkspace"))
        self.occlusion = selector(b"occlusionState")
        self.foreground = selector(b"frontmostApplication")
        self.identifier = selector(b"bundleIdentifier")
        self.as_string = selector(b"UTF8String")
        if not self.app or not self.workspace:
            raise OSError("unsupported")

        self.source = _bind(cg, "CGEventSourceCreate", ptr, c_int32)
        self.suppression = _bind(cg, "CGEventSourceSetLocalEventsSuppressionInterval",
                                 None, ptr, c_double)
        self.mouse = _bind(cg, "CGEventCreateMouseEvent", ptr, ptr, c_uint32, _Point, c_uint32)
        self.wheel = _bind(cg, "CGEventCreateScrollWheelEvent2", ptr, ptr, c_uint32,
                           c_uint32, c_int32, c_int32, c_int32)
        self.keyboard = _bind(cg, "CGEventCreateKeyboardEvent", ptr, ptr, c_uint16, c_bool)
        self.unicode = _bind(cg, "CGEventKeyboardSetUnicodeString", None, ptr, c_ulong,
                             POINTER(c_uint16))
        self.location = _bind(cg, "CGEventSetLocation", None, ptr, _Point)
        self.integer = _bind(cg, "CGEventSetIntegerValueField", None, ptr, c_uint32, c_int64)
        self.flags = _bind(cg, "CGEventSetFlags", None, ptr, c_uint64)
        self.post = _bind(cg, "CGEventPost", None, c_uint32, ptr)

    def foreground_id(self) -> bytes:
        app = self.send(self.workspace, self.foreground)
        bundle = self.utf8(self.send(app, self.identifier), self.as_string)
        return bundle.lower() if bundle else b""

    def visible_session(self) -> bool:
        # Console membership alone doesn't distinguish a user from the lock screen.
        # Require an awake display, a visible app and an ordinary foreground target.
        display = self.display()
        visible = self.state(self.app, self.occlusion) & 2  # NSApplicationOcclusionStateVisible
        if (not visible or not display or not self.active(display) or self.asleep(display)
                or self.secure()):
            return False
        session = self.session()
        if not session:
            return False
        try:
            if (self.value(session, self.on_console) != self.true
                    or self.value(session, self.logged_in) != self.true):
                return False
        finally:
            self.free(session)
        bundle = self.foreground_id()
        return bool(bundle) and bundle not in _PERMISSION_UI and bundle not in {
            b"com.apple.loginwindow", b"com.apple.screensaver.engine", b"com.apple.screensaver",
            b"com.apple.passwords",
        }


@lru_cache(maxsize=1)
def _api():
    # An elevated copy of Jarvis is never a desktop sharing host.
    if sys.platform == "darwin" and os.geteuid() != 0 and os.geteuid() == os.getuid():
        try:
            return _Quartz()
        except (AttributeError, OSError, ValueError):
            pass
    return None


def availability(control: bool) -> str:
    """Non-prompting checks only, including when called by the frame timer."""
    api = _api()
    if api is None:
        return "unsupported"
    if not api.visible_session():
        return "locked"
    return _missing_permission(api, control)


def _missing_permission(api, control: bool) -> str:
    if not api.screen():
        return "screen"
    if control and not (api.trusted(None) and api.can_post()):
        return "permission"
    return ""


def permission_guidance(control: bool) -> str | None:
    """Local settings guidance only. A permission pane never authorizes sharing."""
    api = _api()
    if api is None or api.foreground_id() not in _PERMISSION_UI:
        return None
    return _missing_permission(api, control)


def request_permission(code: str) -> None:
    """Only a local action can open the system's permission UI."""
    api = _api()
    if api is None or code not in ("screen", "permission"):
        return
    if code == "screen":
        if api.screen() or api.ask_screen():
            return
        pane = "Privacy_ScreenCapture"
    else:
        if api.trusted(None) and api.can_post():
            return
        if api.ask_post() and api.trusted(None):
            return
        pane = "Privacy_Accessibility"
    # A previously denied request can return without showing another dialog.
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QDesktopServices

    QDesktopServices.openUrl(QUrl("x-apple.systempreferences:com.apple.preference.security?" + pane))


# Carbon virtual key codes. Printable text takes the separate Unicode path.
_KEYS = {
    **dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", (
        0, 11, 8, 2, 14, 3, 5, 4, 34, 38, 40, 37, 46, 45, 31, 35, 12, 15, 1, 17, 32,
        9, 13, 7, 16, 6,
    ))),
    **dict(zip("0123456789", (29, 18, 19, 20, 21, 23, 22, 26, 28, 25))),
    **{f"F{i}": code for i, code in enumerate(
        (122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111), 1)},
    "Shift": 56, "Ctrl": 59, "Alt": 58, "Meta": 55, "Space": 49, "Backspace": 51,
    "Tab": 48, "Return": 36, "Esc": 53, "Delete": 117, "Home": 115, "End": 119,
    "PageUp": 116, "PageDown": 121, "Left": 123, "Right": 124, "Up": 126, "Down": 125,
    "Insert": 114, "Minus": 27, "Equal": 24, "BracketLeft": 33, "BracketRight": 30,
    "Backslash": 42, "Semicolon": 41, "Apostrophe": 39, "Comma": 43, "Period": 47,
    "Slash": 44, "Grave": 50,
}
_MODIFIERS = {"Shift": 1 << 17, "Ctrl": 1 << 18, "Alt": 1 << 19, "Meta": 1 << 20}
_BLOCKED = (
    {"Ctrl", "Alt", "Delete"}, {"Ctrl", "Alt", "Backspace"},
    {"Ctrl", "Meta", "Q"}, {"Shift", "Meta", "Q"}, {"Alt", "Meta", "Esc"},
    {"Alt", "Meta", "F5"}, *({"Shift", "Meta", key} for key in "3456"),
)
# CGMouseButton, down, up and dragged CGEventType.
_BUTTONS = {"left": (0, 1, 2, 6), "right": (1, 3, 4, 7), "middle": (2, 25, 26, 27)}


class Controls:
    """Created by the host only after its owner grants interactive access."""

    def __init__(self):
        reason = availability(True)
        if reason:
            raise OSError(reason)
        self._api = _api()
        self._display = self._api.display()
        self._bounds = self._api.bounds(self._display)
        if (not self._display or self._bounds.origin.x != 0 or self._bounds.origin.y != 0
                or not all(isfinite(n) and n >= 1 for n in (self._bounds.width, self._bounds.height))):
            raise OSError("screen")
        self._keys: dict[str, None] = {}
        self._buttons: dict[str, int] = {}
        self._point = _Point()
        self._click = None
        self._dx = self._dy = 0
        self._source = self._api.source(-1)  # kCGEventSourceStatePrivate
        if not self._source:
            raise OSError("permission")
        self._api.suppression(self._source, 0.0)

    def _check(self):
        if not self._source:
            raise OSError("ended")
        reason = availability(True)
        if not reason and (self._api.display() != self._display
                           or bytes(self._api.bounds(self._display)) != bytes(self._bounds)):
            reason = "screen"
        if reason:
            # An old session must not resume, even if the owner immediately unlocks.
            self._discard()
            raise OSError(reason)

    def _post(self, event, *, flags=None, clicks=0, wheel=False, text=None, repeat=False):
        if not event:
            raise OSError("failed")
        api = self._api
        try:
            if flags is None:
                flags = sum(_MODIFIERS.get(k, 0) for k in self._keys)
            api.flags(event, flags)
            if clicks:
                api.integer(event, 1, clicks)  # kCGMouseEventClickState
            if wheel:
                api.location(event, self._point)
            if repeat:
                api.integer(event, 8, 1)  # kCGKeyboardEventAutorepeat
            if text is not None:
                api.unicode(event, len(text), text)
            api.post(1, event)  # kCGSessionEventTap
        finally:
            api.free(event)

    def _key(self, key, down):
        held = key in self._keys
        if (not down and not held) or (down and held and key in _MODIFIERS):
            return
        keys = set(self._keys)
        if down:
            keys.add(key)
            if any(chord <= keys for chord in _BLOCKED):
                raise OSError("denied")
        else:
            keys.remove(key)
        flags = sum(_MODIFIERS.get(k, 0) for k in keys)
        self._post(self._api.keyboard(self._source, _KEYS[key], down),
                   flags=flags, repeat=down and held)
        if down:
            self._keys[key] = None
        else:
            del self._keys[key]

    def _text(self, text):
        if self._keys.keys() - {"Shift"}:
            return
        # Split on Unicode scalars. Each event carries at most 16 UTF-16 code units.
        for start in range(0, len(text), 8):
            if start:
                self._check()
            raw = text[start:start + 8].encode("utf-16-le")
            units = (c_uint16 * (len(raw) // 2)).from_buffer_copy(raw)
            press = self._api.keyboard(self._source, 0, True)
            if not press:
                raise OSError("failed")
            lift = self._api.keyboard(self._source, 0, False)
            if not lift:
                self._api.free(press)
                raise OSError("failed")
            try:
                self._post(press, flags=0, text=units)
            finally:
                self._post(lift, flags=0, text=units)

    def _button(self, name, down):
        if down == (name in self._buttons):
            return
        button, press, release, _ = _BUTTONS[name]
        point = self._point
        if down:
            now = monotonic()
            count = 1
            if self._click:
                previous, then, pos, number = self._click
                if (previous == name and now - then <= 0.5
                        and abs(pos.x - point.x) <= 4 and abs(pos.y - point.y) <= 4):
                    count = number % 3 + 1
            self._post(self._api.mouse(self._source, press, point, button), clicks=count)
            self._buttons[name] = count
            self._click = name, now, point, count
        else:
            self._post(self._api.mouse(self._source, release, point, button),
                       clicks=self._buttons[name])
            del self._buttons[name]

    def _pointer(self, event):
        # Quartz events use display bounds in global points, even on Retina screens.
        bounds = self._bounds
        self._point = _Point(bounds.origin.x + round(event["x"] * (bounds.width - 1)),
                             bounds.origin.y + round(event["y"] * (bounds.height - 1)))
        if event["type"] == "button":
            self._button(event["button"], event["down"])
        elif event["type"] == "wheel":
            # Three lines per 120 Qt angle units. Carry sub-line trackpad deltas.
            self._dx += event["dx"]
            self._dy += event["dy"]
            dx, dy = int(self._dx / 40), int(self._dy / 40)
            self._dx -= dx * 40
            self._dy -= dy * 40
            if dx or dy:
                self._post(self._api.wheel(self._source, 1, 2, dy, dx, 0), wheel=True)
        else:
            button, motion = 0, 5  # kCGEventMouseMoved
            if self._buttons:
                button, _, _, motion = _BUTTONS[next(iter(self._buttons))]
            self._post(self._api.mouse(self._source, motion, self._point, button))

    def apply(self, event: dict) -> None:
        if not self._source:
            raise OSError("ended")
        try:
            event = validate_input(event)
            kind = event["type"]
            if kind == "release":
                self.release()
                return
            self._check()
            if kind == "key":
                self._key(event["key"], event["down"])
            elif kind == "text":
                self._text(event["text"])
            else:
                self._pointer(event)
        except (OSError, ValueError):
            self.close()
            raise

    def release(self) -> None:
        """Release only our own presses while still on the authorized desktop."""
        self._click = None
        self._dx = self._dy = 0
        if not self._keys and not self._buttons:
            return
        self._check()
        for button in reversed(tuple(self._buttons)):
            self._button(button, False)
        for key in reversed(tuple(self._keys)):
            self._key(key, False)

    def _discard(self):
        if self._source:
            self._api.free(self._source)
            self._source = None
            self._keys.clear()
            self._buttons.clear()
            self._point = _Point()
            self._click = None

    def close(self) -> None:
        try:
            self.release()
        except OSError:
            # Never route even a cleanup event to a different or protected session.
            pass
        finally:
            self._discard()
