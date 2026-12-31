"""UIA client for Calculator labels, style toggles and opaque selection comparisons."""
from __future__ import annotations

from contextlib import ExitStack
import ctypes as ct
from ctypes import wintypes as w
from functools import lru_cache
import ntpath
import re
from uuid import UUID

from ..remote.windows import availability
from .teaching_common import (
    FAILED, LOST, SELECTION_REQUIRED, UNAVAILABLE, UNSUPPORTED, TeachingError, require_one, style_action,
)

_P = ct.c_void_p
_I = ct.c_int
_U = ct.c_uint
_BUTTON, _CHECK, _TEXT, _BAR, _GROUP = 50000, 50002, 50020, 50021, 50026
_DOCUMENT = 50030
_CONTAINERS = {_BAR, _GROUP, 50018, 50019, 50025, 50033, 50040}
_CALC = {
    **{str(n): f"num{n}Button" for n in range(10)},
    "add": "plusButton", "subtract": "minusButton", "multiply": "multiplyButton",
    "divide": "divideButton", "equals": "equalButton", "clear": "clearButton",
}
_TOGGLE = "94cf8058-9b8d-4ab9-8bfd-4cd0a33c8c70"
_TEXT_PATTERN = "32eba289-3583-42c9-9c59-3b6d9a1e9b6a"
_INVOKE = "fb377fbe-8ea6-46d5-9c73-6499642d3059"
_LEGACY = "828055ad-355b-4435-86d5-3b51c14a9b1b"
_FORMATTING = {"font", "字体", "字型", "formatting", "格式", "格式设置", "格式設定"}
_OPS = str.maketrans("−×÷", "-*/")
_NUMBER = re.compile(r"-?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?")


def _label(text: str, *, equation: bool) -> str:
    """Only English/Chinese static narrator prefixes and unambiguous numeric formats."""
    if len(text) > 128:
        raise TeachingError(UNSUPPORTED)
    text = re.sub(r"[\s\u200b-\u200f\u202a-\u202e\u2066-\u2069]", "", text).casefold()
    prefixes = (("expressionis", "表达式为", "表达式是", "运算式为", "表达式", "算式为", "算式是")
                if equation else ("displayis", "显示为", "显示的是", "显示是", "显示", "结果为"))
    for prefix in prefixes:
        if text.startswith(prefix):
            text = text[len(prefix):].lstrip(":：")
            break
    text = (text.translate(_OPS).replace("minus", "-").replace("减号", "-")
            .replace("减", "-").replace("负", "-"))
    if equation:
        if not re.fullmatch(r"[0-9.,+*/=-]{0,48}", text):
            raise TeachingError(UNSUPPORTED)
        parts = re.split(r"([+*/=-])", text)
        if any(chunk and not _NUMBER.fullmatch(chunk) for chunk in parts[::2]):
            raise TeachingError(UNSUPPORTED)
    elif not _NUMBER.fullmatch(text):
        raise TeachingError(UNSUPPORTED)
    return text.replace(",", "")


class _Variant(ct.Structure):
    # VARIANT's largest member is BRECORD, a pair of pointers.
    _fields_ = [("type", ct.c_ushort), ("reserved", ct.c_ushort * 3), ("value", _P * 2)]


def _guid(text):
    return (ct.c_ubyte * 16).from_buffer_copy(UUID(text).bytes_le)


@lru_cache(maxsize=64)
def _signature(*args):
    return ct.WINFUNCTYPE(ct.c_long, _P, *args)


def _method(instance, slot, *args):
    # Vtable indices follow UIAutomationClient.h (IUIAutomation2, IUIAutomationElement).
    table = ct.cast(instance, ct.POINTER(ct.POINTER(_P))).contents
    return _signature(*args)(table[slot])


def _call(instance, slot, types=(), *args):
    if _method(instance, slot, *types)(instance, *args) < 0:
        raise TeachingError(UNSUPPORTED)


def _release(instance):
    _method(instance, 2)(instance)


def _pointer(scope, instance, slot, types=(), *args):
    result = _P()
    _call(instance, slot, types + (_P,), *args, ct.byref(result))
    if not result.value:
        raise TeachingError(UNSUPPORTED)
    scope.callback(_release, result.value)
    return result.value


def _int(instance, slot):
    result = _I()
    _call(instance, slot, (_P,), ct.byref(result))
    return result.value


def _endpoints(source, start, other, end):
    # IUIAutomationTextRange::CompareEndpoints. No GetText or document-wide range.
    result = _I(1)
    _call(source, 5, (_I, _P, _I, _P), start, other, end, ct.byref(result))
    return result.value


def _native(dll, name, result, *args):
    func = getattr(dll, name)
    func.restype, func.argtypes = result, args
    return func


class WindowsDriver:
    """One MTA worker, one UIA client and one live process/window per demonstration."""

    def __init__(self, app):
        self.app = app
        self.check = lambda: None
        self._scope = ExitStack()
        self._controls = {}
        self._h = self._frame = self._pid = self._process = None
        if availability(True):
            raise TeachingError(UNAVAILABLE)
        try:
            self._setup()
        except BaseException:
            self.close()
            raise

    def close(self):
        self._document = self._selection = None
        self._scope.close()

    def _setup(self):
        kernel, user = ct.WinDLL("kernel32"), ct.WinDLL("user32")
        ole, strings = ct.WinDLL("ole32"), ct.WinDLL("oleaut32")
        self._foreground = _native(user, "GetForegroundWindow", _P)
        self._window_pid = _native(user, "GetWindowThreadProcessId", _U, _P, _P)
        self._visible = _native(user, "IsWindowVisible", _I, _P)
        self._class = _native(user, "GetClassNameW", _I, _P, w.LPWSTR, _I)
        self._find_child = _native(user, "FindWindowExW", _P, _P, _P, w.LPCWSTR, w.LPCWSTR)
        self._is_child = _native(user, "IsChild", _I, _P, _P)
        self._open = _native(kernel, "OpenProcess", _P, _U, _I, _U)
        self._close = _native(kernel, "CloseHandle", _I, _P)
        self._wait = _native(kernel, "WaitForSingleObject", _U, _P, _U)
        self._image = _native(kernel, "QueryFullProcessImageNameW", _I, _P, _U, w.LPWSTR, _P)
        self._family = _native(kernel, "GetPackageFamilyName", _I, _P, _P, w.LPWSTR)
        self._length = _native(strings, "SysStringLen", _U, _P)
        self._free = _native(strings, "SysFreeString", None, _P)
        self._bstr = _native(strings, "SysAllocString", _P, w.LPCWSTR)
        self._paths = set()
        if self.app != "calculator":
            folder = _native(ct.WinDLL("shell32"), "SHGetKnownFolderPath", ct.c_long, _P, _U, _P, _P)
            free = _native(ole, "CoTaskMemFree", None, _P)
            for key in ("905e63b6-c1bf-494e-b29c-65b732d3d21a", "7c5a40ef-a0fb-4bfc-874a-c0f2e0b9fa8e"):
                base = _P()
                if folder(_guid(key), 0, None, ct.byref(base)) >= 0 and base.value:
                    try:
                        root = ct.wstring_at(base)
                        parts = (["Microsoft Office\\root\\Office16\\WINWORD.EXE",
                                  "Microsoft Office\\Office16\\WINWORD.EXE"] if self.app == "word"
                                 else ["LibreOffice\\program\\soffice.bin"])
                        self._paths.update(ntpath.join(root, item).casefold() for item in parts)
                    finally:
                        free(base)

        init = _native(ole, "CoInitializeEx", ct.c_long, _P, _U)
        if init(None, 0) < 0:
            raise TeachingError(UNAVAILABLE)
        self._scope.callback(_native(ole, "CoUninitialize", None))
        create = _native(ole, "CoCreateInstance", ct.c_long, _P, _P, _U, _P, _P)
        client = _P()
        if create(_guid("e22ad333-b25f-460c-83d0-0581107395c9"), None, 1,
                  _guid("34723aff-0c9d-49d0-9896-7ab52df8cd8a"), ct.byref(client)) < 0 or not client:
            raise TeachingError(UNAVAILABLE)
        self._client = client.value
        self._scope.callback(_release, self._client)
        _call(self._client, 59, (_I,), 0)     # Do not move keyboard focus.
        _call(self._client, 61, (_U,), 1200)  # Connection timeout, milliseconds.
        _call(self._client, 63, (_U,), 900)   # Transaction timeout, milliseconds.
        self._all = _pointer(self._scope, self._client, 21)

    def _owner(self, window):
        pid = _U()
        self._window_pid(window, ct.byref(pid))
        return pid.value

    def _target(self, frame):
        if not frame or not self._visible(frame):
            return None
        name = ct.create_unicode_buffer(96)
        if not self._class(frame, name, len(name)):
            return None
        if self.app == "calculator":
            if name.value == "ApplicationFrameWindow":
                child = self._find_child(frame, None, "Windows.UI.Core.CoreWindow", None)
                if not child or self._find_child(frame, child, "Windows.UI.Core.CoreWindow", None):
                    return None
                return child
            return frame
        classes = ("OpusApp",) if self.app == "word" else ("SALFRAME", "SALFRAME_WPARAM")
        return frame if name.value in classes else None

    def _trusted(self, process):
        buf = ct.create_unicode_buffer(1024)
        length = _U(len(buf))
        if self.app == "calculator":
            return (self._family(process, ct.byref(length), buf) == 0
                    and buf.value.casefold() == "microsoft.windowscalculator_8wekyb3d8bbwe")
        return (self._image(process, 0, buf, ct.byref(length))
                and buf.value.casefold() in self._paths)

    def bind(self):
        if availability(True):
            raise TeachingError(UNAVAILABLE)
        frame = self._foreground()
        handle = self._target(frame)
        if not handle or not self._visible(handle):
            return False
        pid = self._owner(handle)
        process = self._open(0x00101000, 0, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
        if not process:
            return False
        with ExitStack() as pending:
            pending.callback(self._close, process)
            if not self._trusted(process):
                return False
            self._scope.enter_context(pending.pop_all())
        self._h, self._frame, self._pid, self._process = handle, frame, pid, process
        self._guard()
        self._root = _pointer(self._scope, self._client, 6, (_P,), handle)
        if _int(self._root, 20) != pid:
            raise TeachingError(LOST)
        if self.app == "calculator":
            self._calculator()
        else:
            self._toolbar()
        return True

    def active(self):
        return (not availability(True) and self._foreground() == self._frame
                and (self._h == self._frame or self._is_child(self._frame, self._h))
                and self._visible(self._h) and self._owner(self._h) == self._pid
                and self._wait(self._process, 0) == 258)

    def _guard(self):
        self.check()
        if not self.active():
            raise TeachingError(LOST)

    def _string(self, element, slot):
        value = _P()
        _call(element, slot, (_P,), ct.byref(value))
        if not value:
            return ""
        try:
            size = self._length(value)
            if size > 128 and slot == 23 and self.app == "calculator":
                # A long visible expression must never masquerade as a blank display.
                raise TeachingError(UNSUPPORTED)
            return ct.wstring_at(value, size) if size <= 128 else ""
        finally:
            self._free(value)

    def _safe(self, element):
        return (_int(element, 20) == self._pid and not _int(element, 35)
                and not _int(element, 38) and _int(element, 28))

    def _find(self, scope, parent, tree=2, condition=None):
        elements = _pointer(scope, parent, 6, (_I, _P), tree, condition or self._all)
        count = _int(elements, 3)
        if not 0 <= count <= 384:
            raise TeachingError(UNSUPPORTED)
        for index in range(count):
            if index % 8 == 0:
                self._guard()
            yield _pointer(scope, elements, 4, (_I,), index)

    def _calculator(self):
        # Descendants of the verified Calculator process only. No window title or history.
        for element in self._find(self._scope, self._root, 4):
            if _int(element, 21) != _BUTTON or not self._safe(element):
                continue
            name = self._string(element, 29)
            if name in {"openParenthesisButton", "sinButton", "hexButton", "powerButton"}:
                raise TeachingError(UNSUPPORTED)
            if name in _CALC.values():
                require_one(self._controls, name, element)
        if set(self._controls) != set(_CALC.values()):
            raise TeachingError(UNSUPPORTED)

    def _toolbar(self):
        # Never descend into document, edit, web, list, grid or dialog subtrees.
        self._document = self._selection = None
        work = [(self._root, False, 0)]
        visited = 0
        while work:
            parent, inside, depth = work.pop()
            self._guard()
            if depth > 16:
                raise TeachingError(UNSUPPORTED)
            for element in self._find(self._scope, parent):
                visited += 1
                if visited > 720:
                    raise TeachingError(UNSUPPORTED)
                role = _int(element, 21)
                if role == _DOCUMENT and not inside and self._safe(element) and _int(element, 26):
                    if self._document is not None:
                        raise TeachingError(SELECTION_REQUIRED)
                    self._document = element
                    continue
                if role not in _CONTAINERS | {_BUTTON, _CHECK} or not self._safe(element):
                    continue
                if role in _CONTAINERS:
                    trusted = inside or (role in (_BAR, _GROUP)
                                         and self._string(element, 23).casefold() in _FORMATTING)
                    work.append((element, trusted, depth + 1))
                elif inside:
                    action = style_action(self._string(element, 23))
                    if action:
                        require_one(self._controls, action, element)
        if not self._controls:
            raise TeachingError(UNSUPPORTED)

    def selection_matches(self, *, pin):
        # The document reference came from the verified window. Query its focus
        # directly, without asking UIA for a desktop-wide focused element.
        doc = self._document
        if (not doc or pin != (self._selection is None) or not pin and doc != self._selection[0]
                or not self._safe(doc) or _int(doc, 21) != _DOCUMENT or not _int(doc, 26)):
            return False
        with ExitStack() as scope:
            self.check()
            pattern = _pointer(scope, doc, 14, (_I, _P), 10014, _guid(_TEXT_PATTERN))
            self.check()
            ranges = _pointer(scope, pattern, 5)  # IUIAutomationTextPattern::GetSelection
            if _int(ranges, 3) != 1:
                return False
            current = _pointer(scope, ranges, 4, (_I,), 0)
            if _endpoints(current, 0, current, 1) >= 0:
                return False  # A caret is not a selected range.
            self.check()
            if pin:
                self._selection = (doc, _pointer(self._scope, current, 3))  # Clone, owned by this worker.
            anchor = self._selection[1]
            return (anchor != current and _endpoints(anchor, 0, current, 0) == 0
                    and _endpoints(anchor, 1, current, 1) == 0
                    and bool(_int(doc, 26)))

    def _static(self, identifier):
        if identifier not in ("CalculatorExpression", "CalculatorResults"):
            raise TeachingError(UNSUPPORTED)
        with ExitStack() as scope:
            text = self._bstr(identifier)
            if not text:
                raise TeachingError(UNSUPPORTED)
            scope.callback(self._free, text)
            variant = _Variant()
            variant.type, variant.value[0] = 8, text  # VT_BSTR
            condition = _pointer(scope, self._client, 23, (_I, _Variant), 30011, variant)
            items = list(self._find(scope, self._root, 4, condition))
            if not items and identifier == "CalculatorExpression":
                return ""
            if len(items) != 1:
                raise TeachingError(UNSUPPORTED)
            element = items[0]
            if (_int(element, 20) != self._pid or _int(element, 21) != _TEXT
                    or _int(element, 35) or self._string(element, 29) != identifier):
                raise TeachingError(UNSUPPORTED)
            # On clear or first entry Calculator can retain a hidden expression.
            # Never read its Name. Session verifies visible digits and requires
            # a matching visible expression after the operator.
            if _int(element, 38):
                if identifier == "CalculatorExpression":
                    return ""
                raise TeachingError(UNSUPPORTED)
            if not _int(element, 28):
                raise TeachingError(UNSUPPORTED)
            return self._string(element, 23)

    def _display(self, completed_only):
        self._guard()
        expr = _label(self._static("CalculatorExpression"), equation=True)
        if completed_only and "=" not in expr:
            return expr, ""
        self._guard()
        result = _label(self._static("CalculatorResults"), equation=False)
        return expr, result

    def display(self):
        return self._display(False)

    def completed_expression(self):
        # Do not sample the intermediate entry while the user composes a number.
        return self._display(True)

    def press(self, action, guard):
        identifier = _CALC[action]
        element = self._controls[identifier]
        guard()
        if (not self._safe(element) or _int(element, 21) != _BUTTON
                or self._string(element, 29) != identifier):
            raise TeachingError(UNSUPPORTED)
        with ExitStack() as scope:
            pattern = _pointer(scope, element, 14, (_I, _P), 10000, _guid(_INVOKE))
            guard()
            _call(pattern, 3)

    def _style(self, action, expected=None, guard=None):
        element = self._controls[action]
        self._guard()
        if (not self._safe(element) or _int(element, 21) not in (_CHECK, _BUTTON)
                or style_action(self._string(element, 23)) != action):
            raise TeachingError(UNSUPPORTED)
        with ExitStack() as scope:
            try:
                pattern = _pointer(scope, element, 14, (_I, _P), 10015, _guid(_TOGGLE))
            except TeachingError:
                # MSAA bridges may expose only a check-button role and its checked bit.
                pattern = _pointer(scope, element, 14, (_I, _P), 10018, _guid(_LEGACY))
                flags = _int(pattern, 11)
                if _int(pattern, 10) != 44 or flags & (1 | 32 | 0x8000 | 0x10000 | 0x20000000):
                    raise TeachingError(UNSUPPORTED)
                state, method = bool(flags & 16), 4
            else:
                value = _int(pattern, 4)
                if value not in (0, 1):
                    raise TeachingError(UNSUPPORTED)
                state, method = bool(value), 3
            if guard is not None:
                if state != expected:
                    raise TeachingError(FAILED)
                guard()
                _call(pattern, method)
            return state

    def styles(self):
        return {action: self._style(action) for action in self._controls}

    def toggle(self, action, expected, guard):
        self._style(action, expected, guard)
