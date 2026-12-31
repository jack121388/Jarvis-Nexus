"""Non-interactive, fixed OS power actions. Never invoke a shell or elevate."""
from __future__ import annotations

import ctypes as ct
import os
import subprocess
import sys

from .protocol import ResourceError

ACTIONS = ("sleep", "restart", "shutdown", "hibernate")
_LOGIN = ("/usr/bin/busctl", "--system", "--no-pager", "--allow-interactive-authorization=no",
          "--timeout=4s", "call", "org.freedesktop.login1", "/org/freedesktop/login1",
          "org.freedesktop.login1.Manager")
_METHODS = {"sleep": "Suspend", "shutdown": "PowerOff", "restart": "Reboot", "hibernate": "Hibernate"}


def run(*args):
    """A failed probe never means a setting is enabled."""
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=6, check=False,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise ResourceError("uncertain") from None
    except PermissionError:
        raise ResourceError("denied") from None
    except OSError:
        raise ResourceError("unsupported") from None
    if result.returncode:
        raise ResourceError("power_failed")
    return result.stdout


def _run_action(*args):
    try:
        run(*args)
    except ResourceError as error:
        # A started helper can exit nonzero after losing the OS reply (e.g.
        # busctl's own deadline precedes our process deadline).
        if error.code == "power_failed":
            return "uncertain"
        raise
    return "submitted"


def _linux_check(action):
    answer = run(*_LOGIN, "Can" + _METHODS[action]).strip()
    if answer == b's "yes"':
        return "available"
    if answer in (b's "challenge"', b's "no"'):
        return "denied"
    return "unsupported"


def windows_tool(name):
    folder = ct.create_unicode_buffer(32768)
    size = ct.windll.kernel32.GetSystemDirectoryW(folder, len(folder))
    if not 0 < size < len(folder):
        raise ResourceError("unsupported")
    return os.path.join(folder.value, name)


def _windows(action, probe):
    # Check the caller's existing SeShutdownPrivilege on a temporary thread
    # impersonation token. Do not enable it on other Jarvis worker threads.
    from ctypes import wintypes as w

    class Privileges(ct.Structure):
        _fields_ = [("count", w.DWORD), ("low", w.DWORD), ("high", w.LONG), ("attributes", w.DWORD)]

    users = ct.WinDLL("advapi32", use_last_error=True)
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentThread.restype = w.HANDLE
    if action in ("sleep", "hibernate"):
        suspend = ct.WinDLL("powrprof", use_last_error=True)
        allowed = suspend.IsPwrHibernateAllowed if action == "hibernate" else suspend.IsPwrSuspendAllowed
        allowed.restype = ct.c_ubyte
        if not allowed():
            return "unsupported"
    token, privilege = w.HANDLE(), Privileges(1, 0, 0, 2)
    if not users.ImpersonateSelf(2):  # SecurityImpersonation
        return "denied"
    try:
        access = 0x08 if probe else 0x28  # TOKEN_QUERY, plus TOKEN_ADJUST_PRIVILEGES for execution only
        if not (users.OpenThreadToken(w.HANDLE(kernel.GetCurrentThread()), access, True, ct.byref(token))
                and users.LookupPrivilegeValueW(None, "SeShutdownPrivilege", ct.byref(privilege, 4))):
            return "denied"
        if probe:
            # Reading capabilities must never enable a token privilege. A
            # disabled but assigned privilege can be enabled when submitting.
            size = w.DWORD()
            users.GetTokenInformation(token, 3, None, 0, ct.byref(size))  # TokenPrivileges
            if not 4 <= size.value <= 65536:
                return "denied"
            entries = ct.create_string_buffer(size.value)
            if not users.GetTokenInformation(token, 3, entries, size.value, ct.byref(size)):
                return "denied"
            count = min(w.DWORD.from_buffer(entries).value, (len(entries) - 4) // 12)
            for n in range(count):
                # TOKEN_PRIVILEGES is a DWORD count followed by LUID_AND_ATTRIBUTES.
                if entries[4 + n * 12:12 + n * 12] == bytes(privilege)[4:12]:
                    return "available"
            return "denied"
        ct.set_last_error(0)
        if (not users.AdjustTokenPrivileges(token, False, ct.byref(privilege), 0, None, None)
                or ct.get_last_error()):
            return "denied"
        if action in ("sleep", "hibernate"):
            suspend.SetSuspendState.argtypes = [ct.c_ubyte] * 3
            suspend.SetSuspendState.restype = ct.c_ubyte
            ok = suspend.SetSuspendState(action == "hibernate", False, False)
        else:
            # EWX_REBOOT or EWX_POWEROFF. Let applications prompt for saves.
            shutdown = ct.WinDLL("user32", use_last_error=True).ExitWindowsEx
            shutdown.argtypes = [w.UINT, w.DWORD]
            ok = shutdown(2 if action == "restart" else 8, 0x80000000)
        return "submitted" if ok else "power_failed"
    finally:
        if token:
            kernel.CloseHandle(token)
        users.RevertToSelf()


def _four(code):
    return int.from_bytes(code, "big")


def _mac(action, probe):
    # loginwindow handles the normal logout flow, including document prompts.
    # Target a fixed bundle ID directly rather than executing AppleScript.
    # pmset sleepnow requests sleep. Never rewrite the machine-wide sleep
    # policy to emulate an explicit hibernate request.
    if action == "hibernate":
        return "unsupported"
    if os.getuid() != os.geteuid() or not os.getuid() or os.stat("/dev/console").st_uid != os.getuid():
        return "denied"
    if action == "sleep":
        if not os.access("/usr/bin/pmset", os.X_OK):
            return "unsupported"
        if probe:
            return "available"
        return _run_action("/usr/bin/pmset", "sleepnow")

    class Descriptor(ct.Structure):
        _fields_ = [("kind", ct.c_uint32), ("data", ct.c_void_p)]

    ae = ct.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
    desc = ct.POINTER(Descriptor)
    ae.AECreateDesc.argtypes = [ct.c_uint32, ct.c_void_p, ct.c_long, desc]
    ae.AEDeterminePermissionToAutomateTarget.argtypes = [desc, ct.c_uint32, ct.c_uint32, ct.c_ubyte]
    ae.AECreateAppleEvent.argtypes = [ct.c_uint32, ct.c_uint32, desc, ct.c_int16, ct.c_int32, desc]
    ae.AESendMessage.argtypes = [desc, desc, ct.c_int32, ct.c_int32]
    ae.AEDisposeDesc.argtypes = [desc]
    target, event, reply = Descriptor(), Descriptor(), Descriptor()
    name = b"com.apple.loginwindow"
    group = _four(b"aevt")
    event_id = _four(b"rest" if action == "restart" else b"shut")
    if ae.AECreateDesc(_four(b"bund"), name, ct.c_long(len(name)), ct.byref(target)):
        return "unsupported"
    try:
        # No implicit consent prompts on an unattended Mac.
        if ae.AEDeterminePermissionToAutomateTarget(ct.byref(target), group, event_id, False):
            return "denied"
        if probe:
            return "available"
        if ae.AECreateAppleEvent(group, event_id, ct.byref(target), -1, 0, ct.byref(event)):
            return "power_failed"
        # kAENoReply. A successful send is not proof of shutdown.
        result = ae.AESendMessage(ct.byref(event), ct.byref(reply), 1, 240)
        if result == -1712:  # errAETimeout
            return "uncertain"
        return "submitted" if not result else "power_failed"
    finally:
        for item in (reply, event, target):
            if item.data:
                ae.AEDisposeDesc(ct.byref(item))


def _action(action, probe):
    if action not in ACTIONS:
        raise ResourceError("invalid")
    try:
        if sys.platform == "win32":
            return _windows(action, probe)
        if sys.platform == "darwin":
            return _mac(action, probe)
        if sys.platform == "linux":
            status = _linux_check(action)
            if probe or status != "available":
                return status
            return _run_action(*_LOGIN, _METHODS[action], "b", "false")
    except (OSError, AttributeError, ct.ArgumentError):
        return "unsupported"
    except ResourceError as error:
        return "unsupported" if probe and error.code != "denied" else error.code
    return "unsupported"


def capabilities(actions=ACTIONS):
    return {action: _action(action, True) for action in actions}


def submit(action):
    return _action(action, False)
