"""Read-only AX discovery and narrow AXPress playback for signed local office apps."""
from __future__ import annotations

from contextlib import ExitStack
import ctypes as ct
import os

from ..remote.macos import _bind, _framework
from .teaching_common import (
    FAILED, LOST, PERMISSION, UNAVAILABLE, UNSUPPORTED, TeachingError, require_one, style_action,
)


_P, _I, _U = ct.c_void_p, ct.c_int, ct.c_uint
_UTF8 = 0x08000100
_PROFILES = {
    "word": ("com.microsoft.Word", "UBF8T346G9"),
    "libreoffice": ("org.libreoffice.script", "7P5S3ZLCN7"),
}
_CONTAINERS = {"AXGroup", "AXToolbar", "AXSplitGroup", "AXTabGroup", "AXLayoutArea"}
_BUTTONS = {"AXCheckBox", "AXButton"}
_CF_RANGE = 4  # kAXValueCFRangeType
_ATTRIBUTE_UNSUPPORTED = -25205


class _Range(ct.Structure):
    _fields_ = [("location", ct.c_ssize_t), ("length", ct.c_ssize_t)]


class MacDriver:
    def __init__(self, app):
        if app not in _PROFILES or not os.getuid() or os.geteuid() != os.getuid():
            raise TeachingError(UNAVAILABLE)
        self.app = app
        self.check = lambda: None
        self._scope = ExitStack()
        self._keys, self._controls = {}, {}
        self._document = self._selection = None
        try:
            self._setup()
        except BaseException:
            self.close()
            raise

    def close(self):
        self._document = self._selection = None
        self._scope.close()

    def _setup(self):
        cf, ax = _framework("CoreFoundation"), _framework("ApplicationServices")
        sec, cg = _framework("Security"), _framework("CoreGraphics")
        self._trusted = _bind(ax, "AXIsProcessTrustedWithOptions", ct.c_bool, _P)
        if not self._trusted(None):
            raise TeachingError(PERMISSION)
        self._free = _bind(cf, "CFRelease", None, _P)
        self._retain = _bind(cf, "CFRetain", _P, _P)
        self._equal = _bind(cf, "CFEqual", ct.c_bool, _P, _P)
        self._kind = _bind(cf, "CFGetTypeID", ct.c_ulong, _P)
        self._text_type = _bind(cf, "CFStringGetTypeID", ct.c_ulong)()
        self._array_type = _bind(cf, "CFArrayGetTypeID", ct.c_ulong)()
        self._number_type = _bind(cf, "CFNumberGetTypeID", ct.c_ulong)()
        self._element_type = _bind(ax, "AXUIElementGetTypeID", ct.c_ulong)()
        self._value_type = _bind(ax, "AXValueGetTypeID", ct.c_ulong)()
        self._value_kind = _bind(ax, "AXValueGetType", _U, _P)
        self._value = _bind(ax, "AXValueGetValue", ct.c_bool, _P, _U, _P)
        self._make = _bind(cf, "CFStringCreateWithCString", _P, _P, ct.c_char_p, _U)
        self._string = _bind(cf, "CFStringGetCString", ct.c_bool, _P, _P, ct.c_long, _U)
        self._count = _bind(cf, "CFArrayGetCount", ct.c_long, _P)
        self._item = _bind(cf, "CFArrayGetValueAtIndex", _P, _P, ct.c_long)
        self._number = _bind(cf, "CFNumberGetValue", ct.c_bool, _P, ct.c_long, _P)
        self._make_number = _bind(cf, "CFNumberCreate", _P, _P, ct.c_long, _P)
        self._dict = _bind(cf, "CFDictionaryCreate", _P, _P, _P, _P, ct.c_long, _P, _P)
        self._dict_value = _bind(cf, "CFDictionaryGetValue", _P, _P, _P)
        self._true = _P.in_dll(cf, "kCFBooleanTrue").value
        self._false = _P.in_dll(cf, "kCFBooleanFalse").value
        self._session = _bind(cg, "CGSessionCopyCurrentDictionary", _P)
        self._secure = _bind(_framework("Carbon"), "IsSecureEventInputEnabled", ct.c_bool)
        self._attribute = _bind(ax, "AXUIElementCopyAttributeValue", _I, _P, _P, _P)
        self._pid = _bind(ax, "AXUIElementGetPid", _I, _P, _P)
        self._perform = _bind(ax, "AXUIElementPerformAction", _I, _P, _P)
        self._timeout = _bind(ax, "AXUIElementSetMessagingTimeout", _I, _P, ct.c_float)
        self._system = self._own(self._scope, _bind(ax, "AXUIElementCreateSystemWide", _P)())
        self._guest = _bind(sec, "SecCodeCopyGuestWithAttributes", _I, _P, _P, _U, _P)
        self._valid = _bind(sec, "SecCodeCheckValidity", _I, _P, _U, _P)
        self._pid_key = _P.in_dll(sec, "kSecGuestAttributePid").value
        create = _bind(sec, "SecRequirementCreateWithString", _I, _P, _U, _P)
        identifier, team = _PROFILES[self.app]
        requirement = self._key(f'anchor apple generic and identifier "{identifier}" '
                                f'and certificate leaf[subject.OU] = "{team}"')
        out = _P()
        if create(requirement, 0, ct.byref(out)):
            raise TeachingError(UNAVAILABLE)
        self._requirement = self._own(self._scope, out.value)

    def _own(self, scope, ref):
        if not ref:
            raise TeachingError(UNSUPPORTED)
        scope.callback(self._free, ref)
        return ref

    def _key(self, name):
        if name not in self._keys:
            self._keys[name] = self._own(self._scope, self._make(None, name.encode(), _UTF8))
        return self._keys[name]

    def _signed(self, pid):
        with ExitStack() as scope:
            number = self._own(scope, self._make_number(None, 3, ct.byref(_I(pid))))
            keys, values = (_P * 1)(self._pid_key), (_P * 1)(number)
            attrs = self._own(scope, self._dict(None, keys, values, 1, None, None))
            code = _P()
            if self._guest(None, attrs, 0, ct.byref(code)):
                return False
            return self._valid(self._own(scope, code.value), 0, self._requirement) == 0

    def _available(self):
        if not self._trusted(None) or self._secure():
            return False
        with ExitStack() as scope:
            session = self._own(scope, self._session())
            return (self._dict_value(session, self._key("kCGSSessionOnConsoleKey")) == self._true
                    and self._dict_value(session, self._key("kCGSessionLoginDoneKey")) == self._true
                    and self._dict_value(session, self._key("CGSSessionScreenIsLocked")) != self._true)

    def _get(self, scope, element, name):
        ref = _P()
        if self._attribute(element, self._key(name), ct.byref(ref)) or not ref:
            return None
        return self._own(scope, ref.value)

    def _owner(self, item):
        pid = _I()
        if not item or self._kind(item) != self._element_type or self._pid(item, ct.byref(pid)):
            return None
        return pid.value

    def _text(self, element, name):
        with ExitStack() as scope:
            value = self._get(scope, element, name)
            if not value or self._kind(value) != self._text_type:
                return ""
            buf = ct.create_string_buffer(192)
            if not self._string(value, buf, len(buf), _UTF8):
                return ""
            return buf.value.decode("utf-8")

    def _action(self, item):
        return style_action(self._text(item, "AXTitle")) or style_action(self._text(item, "AXDescription"))

    def _front(self, scope):
        app = self._get(scope, self._system, "AXFocusedApplication")
        if not app or self._kind(app) != self._element_type:
            return None
        return app

    def bind(self):
        if not self._available():
            raise TeachingError(PERMISSION)
        with ExitStack() as scope:
            app = self._front(scope)
            pid = self._owner(app)
            if not pid or not self._signed(pid):
                return False
            if self._timeout(app, 0.6):
                raise TeachingError(UNAVAILABLE)
            window = self._get(scope, app, "AXFocusedWindow")
            if self._owner(window) != pid or self._text(window, "AXRole") != "AXWindow":
                return False
            self._process = pid
            self._window = self._own(self._scope, self._retain(window))
        self._scan()
        return True

    def active(self):
        if not self._available():
            return False
        with ExitStack() as scope:
            app = self._front(scope)
            if self._owner(app) != self._process:
                return False
            window = self._get(scope, app, "AXFocusedWindow")
            return (self._owner(window) == self._process and self._equal(window, self._window)
                    and self._get(scope, window, "AXMinimized") != self._true
                    and self._get(scope, window, "AXModal") != self._true)

    def _guard(self):
        self.check()
        if not self.active():
            raise TeachingError(LOST)

    def _range(self, scope, element):
        # Prefer the plural attribute so multiple selections cannot be mistaken
        # for a single one. Only an explicitly unsupported attribute permits fallback.
        ranges = _P()
        status = self._attribute(element, self._key("AXSelectedTextRanges"), ct.byref(ranges))
        if status == _ATTRIBUTE_UNSUPPORTED:
            value = self._get(scope, element, "AXSelectedTextRange")
        elif not status and ranges:
            array = self._own(scope, ranges.value)
            if self._kind(array) != self._array_type or self._count(array) != 1:
                return None
            value = self._item(array, 0)
        else:
            return None
        bounds = _Range()
        if (not value or self._kind(value) != self._value_type or self._value_kind(value) != _CF_RANGE
                or not self._value(value, _CF_RANGE, ct.byref(bounds))
                or bounds.location < 0 or bounds.length <= 0 or bounds.location + bounds.length >= 2**63):
            return None
        return status, bounds.location, bounds.length

    def selection_matches(self, *, pin):
        with ExitStack() as scope:
            app = self._front(scope)
            if self._owner(app) != self._process or pin != (self._document is None):
                return False
            editor = self._get(scope, app, "AXFocusedUIElement")
            if (self._owner(editor) != self._process or not pin and not self._equal(editor, self._document)
                    or self._timeout(editor, 0.6)):
                return False
            window = self._get(scope, editor, "AXWindow")
            if (self._owner(window) != self._process or not self._equal(window, self._window)
                    or self._text(editor, "AXRole") != "AXTextArea"
                    or self._text(editor, "AXSubrole") in ("AXSecureTextField", "AXSearchField")
                    or self._get(scope, editor, "AXFocused") != self._true
                    or self._get(scope, editor, "AXEnabled") != self._true
                    or self._get(scope, editor, "AXHidden") == self._true):
                return False
            self.check()
            selected = self._range(scope, editor)
            if selected is None or self._get(scope, editor, "AXFocused") != self._true:
                return False
            if pin:
                self._document = self._own(self._scope, self._retain(editor))
                self._selection = selected
            return selected == self._selection

    def _scan(self):
        # Walk chrome only. Do not inspect scroll areas, text, web or document content.
        with ExitStack() as scope:
            queue, visited = [(self._window, False)], 0
            while queue:
                self._guard()
                parent, inside = queue.pop()
                children = self._get(scope, parent, "AXVisibleChildren") or self._get(scope, parent, "AXChildren")
                if not children or self._kind(children) != self._array_type:
                    continue
                count = self._count(children)
                visited += count
                if visited > 640:
                    raise TeachingError(UNSUPPORTED)
                for i in range(count):
                    self.check()
                    child = self._item(children, i)
                    if self._owner(child) != self._process:
                        continue
                    if self._timeout(child, 0.6):
                        raise TeachingError(UNAVAILABLE)
                    role = self._text(child, "AXRole")
                    if role in _CONTAINERS:
                        trusted = inside or role == "AXToolbar"
                        if not trusted and role == "AXGroup" and self.app == "word":
                            trusted = self._text(child, "AXIdentifier") in {"GroupFont", "Font"}
                        queue.append((child, trusted))
                    elif inside and role in _BUTTONS:
                        action = self._action(child)
                        if action:
                            require_one(self._controls, action, self._own(self._scope, self._retain(child)))
        if not self._controls:
            raise TeachingError(UNSUPPORTED)

    def _read(self, action):
        item = self._controls[action]
        with ExitStack() as scope:
            if (self._owner(item) != self._process or self._text(item, "AXRole") not in _BUTTONS
                    or self._get(scope, item, "AXEnabled") != self._true
                    or self._get(scope, item, "AXHidden") == self._true or self._action(item) != action):
                raise TeachingError(UNSUPPORTED)
            window = self._get(scope, item, "AXWindow")
            if not window or not self._equal(window, self._window):
                raise TeachingError(LOST)
            value = self._get(scope, item, "AXValue")
            if value in (self._true, self._false):
                return value == self._true
            flag = _I()
            if (not value or self._kind(value) != self._number_type
                    or not self._number(value, 3, ct.byref(flag)) or flag.value not in (0, 1)):
                raise TeachingError(UNSUPPORTED)
            return bool(flag.value)

    def styles(self):
        self._guard()
        return {action: self._read(action) for action in self._controls}

    def toggle(self, action, expected, guard):
        guard()
        if not self._signed(self._process) or self._read(action) != expected:
            raise TeachingError(FAILED)
        guard()
        if self._perform(self._controls[action], self._key("AXPress")):
            raise TeachingError(FAILED)
