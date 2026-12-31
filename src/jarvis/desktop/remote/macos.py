"""Visible macOS session checks and local permission requests for desktop sharing."""
from __future__ import annotations

from ctypes import (
    CDLL, CFUNCTYPE, Structure, c_bool, c_char_p, c_double, c_uint32, c_ulong, c_void_p,
)
from functools import lru_cache
from math import isfinite
import os
import sys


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
        self.locked = string(None, b"CGSSessionScreenIsLocked", 0x08000100)
        if not (self.true and self.on_console and self.logged_in and self.locked):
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
                    or self.value(session, self.logged_in) != self.true
                    or self.value(session, self.locked) == self.true):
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
    """Non-prompting checks only, including during an active share."""
    api = _api()
    if api is None:
        return "unsupported"
    if not api.visible_session():
        return "locked"
    bounds = api.bounds(api.display())
    if (bounds.origin.x != 0 or bounds.origin.y != 0
            or not all(isfinite(n) and n >= 2 for n in (bounds.width, bounds.height))):
        return "screen"
    return _missing_permission(api, control)


def _missing_permission(api, control: bool) -> str:
    if not api.screen():
        return "screen"
    if control and not (api.trusted(None) and api.can_post()):
        return "permission"
    return ""


def permission_status() -> tuple[bool | None, bool | None]:
    """Independent, non-prompting probes for Settings. Never authorize a session here."""
    api = _api()
    if api is None:
        return None, None
    try:
        recording = bool(api.screen())
    except (OSError, RuntimeError):
        recording = None
    try:
        control = bool(api.trusted(None) and api.can_post())
    except (OSError, RuntimeError):
        control = None
    return recording, control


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
