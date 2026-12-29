"""Win32 input for one locally approved, visible sharing session."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as w
from functools import lru_cache
import os
import struct
import sys

from jarvis.remote import validate_input


_VK = {
    **{key: ord(key) for key in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"},
    **{f"F{n}": 0x6F + n for n in range(1, 13)},
    "Shift": 0xA0, "Ctrl": 0xA2, "Alt": 0xA4, "Meta": 0x5B,
    "Space": 0x20, "Backspace": 0x08, "Tab": 0x09, "Return": 0x0D, "Esc": 0x1B,
    "Delete": 0x2E, "Home": 0x24, "End": 0x23, "PageUp": 0x21, "PageDown": 0x22,
    "Left": 0x25, "Right": 0x27, "Up": 0x26, "Down": 0x28, "Insert": 0x2D,
    "Minus": 0xBD, "Equal": 0xBB, "BracketLeft": 0xDB, "BracketRight": 0xDD,
    "Backslash": 0xDC, "Semicolon": 0xBA, "Apostrophe": 0xDE, "Comma": 0xBC,
    "Period": 0xBE, "Slash": 0xBF, "Grave": 0xC0,
}
_EXTENDED = {"Meta", "Delete", "Home", "End", "PageUp", "PageDown",
             "Left", "Right", "Up", "Down", "Insert"}
_SECURE_ATTENTION = {"Ctrl": 0x11, "Alt": 0x12, "Delete": 0x2E}
# Physical button VK, MOUSEEVENTF_*DOWN, MOUSEEVENTF_*UP.
_BUTTONS = {"left": (1, 0x02, 0x04), "right": (2, 0x08, 0x10), "middle": (4, 0x20, 0x40)}
_MOVE, _ABSOLUTE, _WHEEL, _HWHEEL = 0x01, 0x8000, 0x0800, 0x1000
_EXTENDEDKEY, _KEYUP, _UNICODE = 1, 2, 4
_WM_NCHITTEST = 0x0084
_HTCAPTION, _HTLEFT, _HTBOTTOMRIGHT = 2, 10, 17


class _Mouse(ct.Structure):
    _fields_ = [("dx", w.LONG), ("dy", w.LONG), ("data", w.DWORD),
                ("flags", w.DWORD), ("time", w.DWORD), ("extra", ct.c_size_t)]


class _Keyboard(ct.Structure):
    _fields_ = [("vk", w.WORD), ("scan", w.WORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("extra", ct.c_size_t)]


class _Payload(ct.Union):
    _fields_ = [("mouse", _Mouse), ("keyboard", _Keyboard)]


class _Input(ct.Structure):
    _fields_ = [("type", w.DWORD), ("payload", _Payload)]


def _mouse(flags, data=0, x=0, y=0):
    return _Input(0, _Payload(mouse=_Mouse(x, y, data, flags)))


def _keyboard(vk, flags, scan=0):
    return _Input(1, _Payload(keyboard=_Keyboard(vk, scan, flags)))


def _bind(function, result, *args):
    function.argtypes, function.restype = args, result
    return function


class _Windows:
    def __init__(self):
        user = ct.WinDLL("user32")
        kernel = ct.WinDLL("kernel32")
        security = ct.WinDLL("advapi32")
        self.send = _bind(user.SendInput, w.UINT, w.UINT, ct.POINTER(_Input), ct.c_int)
        self.key_state = _bind(user.GetAsyncKeyState, w.SHORT, ct.c_int)
        self.metrics = _bind(user.GetSystemMetrics, ct.c_int, ct.c_int)
        self.thread_id = _bind(kernel.GetCurrentThreadId, w.DWORD)
        self.window_at = _bind(user.WindowFromPoint, w.HWND, w.POINT)
        self.window_thread = _bind(user.GetWindowThreadProcessId, w.DWORD, w.HWND, w.LPDWORD)
        self.message = _bind(user.SendMessageW, ct.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.desktop = _bind(user.GetThreadDesktop, w.HANDLE, w.DWORD)
        self.info = _bind(user.GetUserObjectInformationW, w.BOOL, w.HANDLE,
                          ct.c_int, w.LPVOID, w.DWORD, w.LPDWORD)
        self.console = _bind(kernel.WTSGetActiveConsoleSessionId, w.DWORD)
        session_id = _bind(kernel.ProcessIdToSessionId, w.BOOL, w.DWORD, w.LPDWORD)
        session = w.DWORD()
        self.session = session.value if session_id(os.getpid(), ct.byref(session)) else 0
        self.open_token = _bind(security.OpenProcessToken, w.BOOL, w.HANDLE,
                                w.DWORD, ct.POINTER(w.HANDLE))
        self.token_info = _bind(security.GetTokenInformation, w.BOOL, w.HANDLE,
                                ct.c_int, w.LPVOID, w.DWORD, w.LPDWORD)
        self.process = _bind(kernel.GetCurrentProcess, w.HANDLE)
        self.close = _bind(kernel.CloseHandle, w.BOOL, w.HANDLE)

    def own_frame(self, move):
        """Identify the host GUI thread's own non-client area only."""
        mouse = move.payload.mouse
        x = mouse.dx * self.metrics(0) >> 16
        y = mouse.dy * self.metrics(1) >> 16
        if not (0 <= x <= 32767 and 0 <= y <= 32767):
            return None
        window = self.window_at(w.POINT(x, y))
        if window and self.window_thread(window, None) == self.thread_id():
            hit = self.message(window, _WM_NCHITTEST, 0, (y << 16) | x)
            if hit >= _HTCAPTION:
                return window, hit
        return None

    def interactive(self):
        if not self.session or self.console() != self.session:
            return False
        # UOI_NAME and UOI_IO refer to the GUI thread's own desktop. Never
        # open or switch to a lock screen, secure prompt or another desktop.
        desktop = self.desktop(self.thread_id())
        name, active = ct.create_unicode_buffer(32), w.BOOL()
        return (desktop and self.info(desktop, 2, name, ct.sizeof(name), None)
                and name.value.casefold() == "default"
                and self.info(desktop, 6, ct.byref(active), ct.sizeof(active), None)
                and active.value)

    def ordinary_token(self):
        token = w.HANDLE()
        if not self.open_token(self.process(), 0x0008, ct.byref(token)):  # TOKEN_QUERY
            return False
        try:
            flag, size = w.DWORD(), w.DWORD()
            for field in (20, 26):  # TokenElevation, TokenUIAccess
                if not self.token_info(token, field, ct.byref(flag), ct.sizeof(flag),
                                       ct.byref(size)) or flag.value:
                    return False
            return True
        finally:
            self.close(token)


@lru_cache(maxsize=1)
def _windows():
    return _Windows()


def availability(control: bool) -> str:
    if sys.platform != "win32":
        return "unsupported"
    try:
        api = _windows()
        if not api.interactive():
            return "locked"
        if api.metrics(0) <= 0 or api.metrics(1) <= 0:
            return "screen"
        if control and not api.ordinary_token():
            return "permission"
    except (AttributeError, OSError):
        return "unsupported"
    return ""


def request_permission(code: str) -> None:
    """Windows has no interactive permission prompt for ordinary SendInput."""


def _send(items):
    inputs = (_Input * len(items))(*items)
    reason = availability(True)
    if reason:
        raise OSError(reason)
    return _windows().send(len(inputs), inputs, ct.sizeof(_Input))


class Controls:
    """Created by the GUI host only after its local control grant."""

    def __init__(self):
        reason = availability(True)
        if reason:
            raise OSError(reason)
        self._held: dict[str, _Input] = {}
        self._frame_press = None
        self._closed = False

    def apply(self, event: dict):
        if self._closed:
            raise OSError("denied")
        try:
            self._apply(validate_input(event))
        except (OSError, ValueError) as error:
            if error.args == ("locked",):
                # The session lost its desktop. Don't replay any pending
                # key-up in a newly active session during error cleanup.
                self._held.clear()
            self.close()
            raise

    def _apply(self, event):
        kind = event["type"]
        if kind == "release":
            self.release()
            return
        if kind == "key":
            key = event["key"]
            if event["down"] and key in _SECURE_ATTENTION and all(
                k == key or k in self._held or _windows().key_state(vk) < 0
                for k, vk in _SECURE_ATTENTION.items()
            ):
                raise OSError("denied")
            vk = _VK[key]
            flags = _EXTENDEDKEY if key in _EXTENDED else 0
            self._change(key, vk, event["down"], _keyboard(vk, flags),
                         _keyboard(vk, flags | _KEYUP))
            return
        if kind == "text":
            units = struct.iter_unpack("<H", event["text"].encode("utf-16-le"))
            items = [_keyboard(0, flags, unit) for (unit,) in units
                     for flags in (_UNICODE, _UNICODE | _KEYUP)]
            sent = _send(items)
            if sent != len(items):
                if sent % 2:
                    self._held["text"] = items[sent]  # matching Unicode key-up
                raise OSError("permission")
            return

        # Absolute input without VIRTUALDESK maps directly to the physical
        # primary display. Qt logical pixels and DPI never enter the mapping.
        move = _mouse(_MOVE | _ABSOLUTE, x=round(event["x"] * 65535),
                      y=round(event["y"] * 65535))
        if kind == "button":
            name = event["button"]
            vk, press, lift = _BUTTONS[name]
            if name == "left" and self._frame_click(event["down"], move):
                return
            self._change(name, vk, event["down"], _mouse(press), _mouse(lift), move)
            return
        items = [move]
        if kind == "wheel":
            for axis, flag in (("dy", _WHEEL), ("dx", _HWHEEL)):
                if event[axis]:
                    items.append(_mouse(flag, event[axis]))
        if _send(items) != len(items):
            raise OSError("permission")

    def _frame_click(self, down, move):
        # Windows tracks caption buttons and resize handles in a modal loop
        # on this very thread. A separate Qt event for mouse-up cannot run
        # there. Keep the pointer live, then submit the whole gesture together.
        api = _windows()
        vk, press, lift = _BUTTONS["left"]
        if down:
            if self._frame_press is not None:
                return True
            if "left" in self._held or api.key_state(vk) < 0:
                return False
            target = api.own_frame(move)
            if target is None:
                return False
            if _send([move]) != 1:
                raise OSError("permission")
            self._frame_press = move, target
            return True
        if self._frame_press is None:
            return False
        start, target = self._frame_press
        self._frame_press = None
        if api.key_state(vk) < 0 or api.own_frame(start) != target:
            return True
        # A drag may end anywhere. A caption button must still be under
        # the pointer on the same window when the user releases it.
        hit = target[1]
        drag = hit == _HTCAPTION or _HTLEFT <= hit <= _HTBOTTOMRIGHT
        if not drag and api.own_frame(move) != target:
            return True
        sent = _send([start, _mouse(press), move, _mouse(lift)])
        if sent != 4:
            if sent >= 2:
                self._held["left"] = _mouse(lift)
            raise OSError("permission")
        return True

    def _change(self, name, vk, down, press, lift, *prefix):
        # Don't take ownership of an already held local key or button. A
        # pointer move precedes the button in the same, ordered input batch.
        if name not in self._held and (not down or _windows().key_state(vk) < 0):
            return
        items = (*prefix, press if down else lift)
        if _send(items) != len(items):
            raise OSError("permission")
        if down:
            self._held[name] = lift
        else:
            del self._held[name]

    def release(self):
        self._frame_press = None
        while self._held:
            names = list(reversed(self._held))
            sent = _send([self._held[name] for name in names])
            if not sent:
                raise OSError("permission")
            # A short write may already have released some keys. Send
            # only the remainder, rechecking the desktop before each batch.
            for name in names[:sent]:
                del self._held[name]

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.release()
        except OSError:
            # Never retry on a different desktop or after the user unlocks.
            self._held.clear()
