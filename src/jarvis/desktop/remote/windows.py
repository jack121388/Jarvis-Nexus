"""Windows foreground session and permission checks for desktop sharing."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as w
from functools import lru_cache
import os
import sys


def _bind(function, result, *args):
    function.argtypes, function.restype = args, result
    return function


class _Windows:
    def __init__(self):
        user = ct.WinDLL("user32")
        kernel = ct.WinDLL("kernel32")
        security = ct.WinDLL("advapi32")
        self.metrics = _bind(user.GetSystemMetrics, ct.c_int, ct.c_int)
        self.thread_id = _bind(kernel.GetCurrentThreadId, w.DWORD)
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

    def interactive(self):
        if self.session in (0, 0xffffffff) or self.console() != self.session:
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
        if not api.ordinary_token():
            # The native host also rejects elevated and UIAccess processes for viewing.
            return "permission" if control else "denied"
    except (AttributeError, OSError):
        return "unsupported"
    return ""
