"""Verify a local, unlocked graphical login before and during file review."""
from __future__ import annotations

import os
import re
import sys
from time import monotonic

from PySide6.QtWidgets import QApplication


_LOCKERS = (
    ("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver"),
    ("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver"),
    ("org.freedesktop.ScreenSaver", "/ScreenSaver"),
)
_ABSENT = {
    "org.freedesktop.DBus.Error.ServiceUnknown",
    "org.freedesktop.DBus.Error.NameHasNoOwner",
    "org.freedesktop.DBus.Error.UnknownObject",
    "org.freedesktop.DBus.Error.UnknownMethod",
}
_LOGIN = "org.freedesktop.login1"


def _local_display(env, platform):
    if (any(env.get(k) for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))
            or not re.fullmatch(r"unix:(?:path|abstract)=[^;\s]{1,512}", env.get("DBUS_SESSION_BUS_ADDRESS", ""))
            or ("DBUS_SYSTEM_BUS_ADDRESS" in env and env["DBUS_SYSTEM_BUS_ADDRESS"] not in
                ("unix:path=/run/dbus/system_bus_socket", "unix:path=/var/run/dbus/system_bus_socket"))):
        return False
    if platform == "xcb":
        return bool(re.fullmatch(r":\d{1,5}(?:\.\d{1,3})?", env.get("DISPLAY", "")))
    return (platform in ("wayland", "wayland-egl")
            and bool(re.fullmatch(r"wayland-\d{1,5}", env.get("WAYLAND_DISPLAY", ""))))


def _query(bus, service, path, interface, method, *args):
    from PySide6.QtDBus import QDBus, QDBusMessage, QDBusObjectPath, QDBusVariant

    if not bus.isConnected():
        raise OSError
    message = QDBusMessage.createMethodCall(service, path, interface, method)
    message.setAutoStartService(False)
    message.setArguments(list(args))
    # Do not run a nested GUI event loop during a consent check.
    reply = bus.call(message, QDBus.CallMode.Block, 45)
    if reply.type() == QDBusMessage.MessageType.ErrorMessage and reply.errorName() in _ABSENT:
        raise LookupError
    if (reply.type() != QDBusMessage.MessageType.ReplyMessage or len(reply.arguments()) != 1
            or reply.signature() != {"GetSession": "o", "Get": "v", "GetActive": "b"}[method]):
        raise OSError
    value = reply.arguments()[0]
    if isinstance(value, QDBusVariant):
        value = value.variant()
    if isinstance(value, QDBusObjectPath):
        value = value.path()
    return value


def _unlocked(system, session, login, username):
    # A desktop launcher may be managed by the per-user systemd instance.
    # Verify the named login belongs to this user, even in that case.
    path = "/org/freedesktop/login1/session/auto"
    if login:
        if not re.fullmatch(r"[a-zA-Z0-9]{1,32}", login):
            return False
        path = _query(system, _LOGIN, "/org/freedesktop/login1", _LOGIN + ".Manager", "GetSession", login)
        if type(path) is not str or not re.fullmatch(r"/org/freedesktop/login1/session/[a-zA-Z0-9_]+", path):
            return False

    def field(name):
        return _query(system, _LOGIN, path, "org.freedesktop.DBus.Properties", "Get", _LOGIN + ".Session", name)

    if (field("Name") != username or field("Type") not in ("x11", "wayland")
            or field("Class") != "user" or field("Active") is not True
            or field("Remote") is not False or field("LockedHint") is not False):
        return False
    # LockedHint alone may lag the actual screen locker. A missing locker,
    # timeout, ambiguous reply or access error cannot grant local consent.
    for service, location in _LOCKERS:
        try:
            return _query(session, service, location, service, "GetActive") is False
        except LookupError:
            continue
    return False


def interactive():
    if sys.platform != "linux":
        return False
    try:
        import pwd
        from PySide6.QtDBus import QDBusConnection

        uid = os.getuid()
        if (not uid or uid != os.geteuid() or os.getgid() != os.getegid()
                or not _local_display(os.environ, QApplication.platformName())):
            return False
        started = monotonic()
        return (_unlocked(QDBusConnection.systemBus(), QDBusConnection.sessionBus(),
                          os.environ.get("XDG_SESSION_ID"), pwd.getpwuid(uid).pw_name)
                and monotonic() - started < .18)
    except (AttributeError, ImportError, LookupError, OSError, RuntimeError, TypeError, ValueError):
        return False
