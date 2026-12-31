"""Linux: direct, local AT-SPI requests, with no desktop-wide event listener or name cache."""
from __future__ import annotations

from contextlib import ExitStack
import ctypes as ct
import os
import re

from .teaching_common import (
    FAILED, LOST, SELECTION_REQUIRED, UNAVAILABLE, UNSUPPORTED, TeachingError, require_one, style_action,
)


_P, _I, _U, _S = ct.c_void_p, ct.c_int, ct.c_uint, ct.c_char_p
_ACCESS = "org.a11y.atspi.Accessible"
_ACTION = "org.a11y.atspi.Action"
_DOCUMENT = "org.a11y.atspi.Document"
_TEXT = "org.a11y.atspi.Text"
_DOC_ROLES = {"document text", "document frame"}
_REGISTRY = ("org.a11y.atspi.Registry", "/org/a11y/atspi/accessible/root")
_DBUS = ("org.freedesktop.DBus", "/org/freedesktop/DBus")
_CONTAINERS = {"frame", "root pane", "panel", "tool bar", "filler", "layered pane", "grouping"}
_INSTALLED = {"/usr/lib/libreoffice/program/soffice.bin", "/usr/lib64/libreoffice/program/soffice.bin"}
# State bit positions from atspi-constants.h.
_ACTIVE, _CHECKED, _DEFUNCT, _EDITABLE, _ENABLED = 1, 4, 6, 7, 8
_FOCUSED = 12
_ICONIFIED, _MODAL, _PRESSED, _SHOWING, _STALE, _VISIBLE, _MIXED = 15, 16, 20, 25, 27, 30, 32


def _flags(words):
    if len(words) != 2:
        raise TeachingError(UNSUPPORTED)
    bits = words[0] | words[1] << 32
    return {i for i in range(64) if (bits >> i) & 1}


def _func(dll, name, result, *args):
    function = getattr(dll, name)
    function.argtypes, function.restype = args, result
    return function


class _Bus:
    """Bounded GDBus messages. Decode only the specific wire types used below."""

    def __init__(self, scope):
        gio = ct.CDLL("libgio-2.0.so.0")
        glib = ct.CDLL("libglib-2.0.so.0")
        unref = _func(ct.CDLL("libgobject-2.0.so.0"), "g_object_unref", None, _P)
        self._unref = _func(glib, "g_variant_unref", None, _P)
        self._tuple = _func(glib, "g_variant_new_tuple", _P, _P, ct.c_size_t)
        self._string = _func(glib, "g_variant_new_string", _P, _S)
        self._integer = _func(glib, "g_variant_new_int32", _P, _I)
        self._type = _func(glib, "g_variant_get_type_string", _S, _P)
        self._size = _func(glib, "g_variant_get_size", ct.c_size_t, _P)
        self._count = _func(glib, "g_variant_n_children", ct.c_size_t, _P)
        self._child = _func(glib, "g_variant_get_child_value", _P, _P, ct.c_size_t)
        self._text = _func(glib, "g_variant_get_string", _S, _P, _P)
        self._number = _func(glib, "g_variant_get_uint32", _U, _P)
        self._signed = _func(glib, "g_variant_get_int32", _I, _P)
        self._boolean = _func(glib, "g_variant_get_boolean", _I, _P)
        self._call = _func(gio, "g_dbus_connection_call_sync", _P, _P, _S, _S, _S, _S,
                           _P, _P, _U, _I, _P, _P)
        bus = _func(gio, "g_bus_get_sync", _P, _I, _P, _P)
        connect = _func(gio, "g_dbus_connection_new_for_address_sync", _P, _S, _U, _P, _P, _P)
        self._session = bus(2, None, None)
        if not self._session:
            raise TeachingError(UNAVAILABLE)
        scope.callback(unref, self._session)
        address = self.call(("org.a11y.Bus", "/org/a11y/bus"), "org.a11y.Bus",
                            "GetAddress", "(s)", session=True)
        if not re.fullmatch(r"unix:(?:path|abstract)=[^;\s]{1,500}", address):
            raise TeachingError(UNAVAILABLE)
        self._access = connect(address.encode(), 1 | 8, None, None, None)
        if not self._access:
            raise TeachingError(UNAVAILABLE)
        scope.callback(unref, self._access)
        scope.callback(_func(gio, "g_dbus_connection_close_sync", _I, _P, _P, _P),
                       self._access, None, None)

    def _decode(self, variant):
        try:
            kind = self._type(variant)
            if kind in (b"s", b"o") and self._size(variant) <= 1024:
                return self._text(variant, None).decode("utf-8")
            if kind == b"u":
                return self._number(variant)
            if kind == b"i":
                return self._signed(variant)
            if kind == b"b":
                return bool(self._boolean(variant))
            if kind == b"v":
                child = self._child(variant, 0)
                if self._type(child) != b"s":
                    self._unref(child)
                    raise TeachingError(UNSUPPORTED)
                return self._decode(child)
            if kind == b"a((so)i(so)ib)" and self._count(variant) != 1:
                raise TeachingError(UNSUPPORTED)
            if (kind in (b"(so)", b"a(so)", b"au", b"a((so)i(so)ib)", b"((so)i(so)ib)")
                    and self._count(variant) <= 256):
                return tuple(self._decode(self._child(variant, i)) for i in range(self._count(variant)))
            raise TeachingError(UNSUPPORTED)
        finally:
            self._unref(variant)

    def call(self, target, interface, method, reply, *args, session=False):
        connection = self._session if session else self._access
        params = None
        if args:
            fields = (_P * len(args))(*(self._integer(v) if type(v) is int else self._string(v.encode())
                                         for v in args))
            params = self._tuple(fields, len(args))  # The call takes the floating reference.
        result = self._call(connection, target[0].encode(), target[1].encode(), interface.encode(),
                            method.encode(), params, None, 1, 600, None, None)
        if not result:
            raise TeachingError(UNAVAILABLE)
        try:
            if self._type(result) != reply.encode() or self._size(result) > 65536:
                raise TeachingError(UNSUPPORTED)
            if reply == "(ii)":
                return tuple(self._decode(self._child(result, i)) for i in (0, 1))
            return self._decode(self._child(result, 0))
        finally:
            self._unref(result)


class LinuxDriver:
    def __init__(self, app):
        if (app != "libreoffice" or os.getuid() != os.geteuid() or not os.getuid()
                or os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY")
                or not os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").startswith("unix:")
                or ";" in os.environ["DBUS_SESSION_BUS_ADDRESS"]):
            raise TeachingError(UNAVAILABLE)
        self.check = lambda: None
        self._scope = ExitStack()
        self._controls, self._service = {}, None
        self._document = self._selection = None
        try:
            self._bus = _Bus(self._scope)
            self._lock_service = self._screen_service()
        except BaseException:
            self.close()
            raise

    def _screen_service(self):
        for name, path in (("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver"),
                           ("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver"),
                           ("org.freedesktop.ScreenSaver", "/ScreenSaver")):
            try:
                locked = self._bus.call((name, path), name, "GetActive", "(b)", session=True)
            except TeachingError:
                continue
            if locked:
                raise TeachingError(UNAVAILABLE)
            return name, path
        raise TeachingError(UNAVAILABLE)

    def _unlocked(self):
        return not self._bus.call(self._lock_service, self._lock_service[0],
                                  "GetActive", "(b)", session=True)

    def close(self):
        self._document = self._selection = None
        self._scope.close()

    def _verified(self, name):
        if not re.fullmatch(r":[0-9]+\.[0-9]+", name):
            return False
        try:
            pid = self._bus.call(_DBUS, _DBUS[0], "GetConnectionUnixProcessID", "(u)", name)
            root = f"/proc/{pid}"
            return (os.stat(root).st_uid == os.getuid()
                    and os.readlink(root + "/exe") in _INSTALLED)
        except (OSError, TeachingError):
            return False

    def _children(self, target):
        children = self._bus.call(target, _ACCESS, "GetChildren", "(a(so))")
        return [item for item in children if item[0] == self._service]

    def _role(self, target):
        return self._bus.call(target, _ACCESS, "GetRoleName", "(s)")

    def _state(self, target):
        return _flags(self._bus.call(target, _ACCESS, "GetState", "(au)"))

    def _name(self, target):
        return self._bus.call(target, "org.freedesktop.DBus.Properties", "Get", "(v)",
                              _ACCESS, "Name")

    def _active(self, window):
        flags = self._state(window)
        return {_ACTIVE, _VISIBLE, _SHOWING} <= flags and not flags & {
            _DEFUNCT, _ICONIFIED, _MODAL, _STALE,
        }

    def bind(self):
        if not self._unlocked():
            raise TeachingError(UNAVAILABLE)
        apps = self._bus.call(_REGISTRY, _ACCESS, "GetChildren", "(a(so))")
        for app in apps:
            self.check()
            if not self._verified(app[0]):
                continue
            self._service = app[0]
            windows = [child for child in self._children(app)
                       if self._role(child) == "frame" and self._active(child)]
            if len(windows) == 1:
                self._window = windows[0]
                self._scan()
                return True
        return False

    def active(self):
        return (self._unlocked() and self._verified(self._service)
                and self._active(self._window))

    def _guard(self):
        self.check()
        if not self.active():
            raise TeachingError(LOST)

    def _scan(self):
        queue, seen = [(self._window, False, False)], set()
        while queue:
            self._guard()
            parent, toolbar, document_only = queue.pop()
            for child in self._children(parent):
                self.check()
                if child in seen:
                    continue
                seen.add(child)
                if len(seen) > 640:
                    raise TeachingError(UNSUPPORTED)
                role = self._role(child)
                if not toolbar and role in _DOC_ROLES:
                    # Stop at the document boundary. Do not walk its paragraphs.
                    if self._visible(self._state(child)):
                        if self._document is not None:
                            raise TeachingError(SELECTION_REQUIRED)
                        self._document = child
                elif not toolbar and role in ("scroll pane", "viewport"):
                    queue.append((child, False, True))
                elif role in _CONTAINERS:
                    if role == "tool bar":
                        if document_only:
                            continue
                        toolbar_name = self._name(child).casefold()
                        if toolbar_name not in ("formatting", "格式", "格式设置", "格式設定"):
                            continue
                    queue.append((child, toolbar or role == "tool bar", document_only))
                elif toolbar and role in ("toggle button", "check box"):
                    flags = self._state(child)
                    if ({_ENABLED, _SHOWING, _VISIBLE} <= flags
                            and not flags & {_EDITABLE, _DEFUNCT, _STALE}):
                        action = style_action(self._name(child))
                        if action:
                            require_one(self._controls, action, child)
        if not self._controls:
            raise TeachingError(UNSUPPORTED)

    @staticmethod
    def _visible(flags):
        return {_ENABLED, _VISIBLE, _SHOWING} <= flags and not flags & {_DEFUNCT, _STALE, _ICONIFIED}

    def _selected(self, document, flags, source):
        if source != _TEXT:
            try:
                rows = self._bus.call(document, _DOCUMENT, "GetTextSelections", "(a((so)i(so)ib))")
            except TeachingError as exc:
                if source or exc.key != UNAVAILABLE:
                    raise
            else:
                if len(rows) != 1:
                    return None
                first, start, last, end, start_active = rows[0]
                if (first[0] != self._service or last[0] != self._service
                        or start < 0 or end < 0 or first == last and start >= end):
                    return None
                focused = _FOCUSED in flags
                for endpoint in {first, last} - {document}:
                    self.check()
                    if self._role(endpoint) not in ("paragraph", "text"):
                        return None
                    state = self._state(endpoint)
                    if not self._visible(state):
                        return None
                    focused |= _FOCUSED in state
                return (_DOCUMENT, document, first, start, last, end, start_active) if focused else None
        # Older providers can expose Text directly on the focused document.
        # Never infer a document-wide selection from one paragraph's local offsets.
        self.check()
        if _FOCUSED not in flags or self._bus.call(document, _TEXT, "GetNSelections", "(i)") != 1:
            return None
        self.check()
        start, end = self._bus.call(document, _TEXT, "GetSelection", "(ii)", 0)
        self.check()
        if not 0 <= start < end or self._bus.call(document, _TEXT, "GetNSelections", "(i)") != 1:
            return None
        return (_TEXT, document, start, end) if _FOCUSED in self._state(document) else None

    def selection_matches(self, *, pin):
        doc = self._document
        if (not doc or doc[0] != self._service or pin != (self._selection is None)
                or not pin and doc != self._selection[1] or self._role(doc) not in _DOC_ROLES):
            return False
        flags = self._state(doc)
        if not self._visible(flags):
            return False
        self.check()
        current = self._selected(doc, flags, None if pin else self._selection[0])
        if current is None:
            return False
        if pin:
            self._selection = current
        return current == self._selection

    def _read(self, action):
        item = self._controls[action]
        flags = self._state(item)
        if (not {_VISIBLE, _SHOWING, _ENABLED} <= flags
                or flags & {_DEFUNCT, _EDITABLE, _MIXED, _STALE}
                or self._role(item) not in ("toggle button", "check box")
                or style_action(self._name(item)) != action):
            raise TeachingError(UNSUPPORTED)
        return bool(flags & {_CHECKED, _PRESSED})

    def styles(self):
        self._guard()
        return {action: self._read(action) for action in self._controls}

    def toggle(self, action, expected, guard):
        guard()
        item = self._controls[action]
        verb = self._bus.call(item, _ACTION, "GetName", "(s)", 0).casefold()
        if verb not in ("click", "press", "toggle", "activate", "单击", "按下", "切换"):
            raise TeachingError(UNSUPPORTED)
        if self._read(action) != expected:
            raise TeachingError(FAILED)
        guard()
        if not self._bus.call(item, _ACTION, "DoAction", "(b)", 0):
            raise TeachingError(FAILED)
