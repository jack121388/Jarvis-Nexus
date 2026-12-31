"""Explicit, single-window demonstrations. No keyboard, clipboard or global event hooks."""
from __future__ import annotations

from decimal import Decimal, localcontext
from fractions import Fraction
import re
import sys
import threading
import time

from .teaching_common import (
    CANCELLED, FAILED, LOST, MAX_SECONDS, MAX_STEPS, PARAMETER, SELECTION_CHANGED,
    SELECTION_REQUIRED, TIMEOUT, UNAVAILABLE, UNSUPPORTED, TeachingError, safe_labels,
)

_STYLES = {"bold": "加粗", "italic": "斜体", "underline": "下划线"}
_CALCULATOR = {
    "number": "输入整数", "add": "加", "subtract": "减", "multiply": "乘",
    "divide": "除", "equals": "等于",
}
APPS = {}
if sys.platform == "win32":
    APPS["calculator"] = "Windows 计算器"
if sys.platform in ("win32", "darwin"):
    APPS["word"] = "Microsoft Word"
if sys.platform in ("win32", "darwin", "linux"):
    APPS["libreoffice"] = "LibreOffice"
ACTIONS = {app: dict(_CALCULATOR if app == "calculator" else _STYLES) for app in APPS}

_INTEGER = re.compile(r"(?:0|[1-9][0-9]{0,7})")
_OPERATORS = {"+": "add", "-": "subtract", "*": "multiply", "/": "divide"}
_EXPRESSION = re.compile(r"([0-9]{1,8})([+*/-])([0-9]{1,8})=")
_BAD_STEP = "步骤无效，请检查目标应用和操作。"
_BAD_VALUE = "参数缺失或值不符合操作要求。"
_BAD_CALC = "请用两个最多八位的非负整数完成一次加、减、乘或除运算，并按等号。"
_BAD_RESULT = "无法精确核验此结果。请检查除数并缩短数字或小数位数。"
_CLEAR_FIRST = "请先在标准计算器中按 C 清零，再开始示范。"
_NO_STEPS = "未检测到支持的操作。"
_LIMIT = "示范步骤已达上限，请缩短示范。"
_WAIT = "未找到前台目标。请先打开选定的应用，然后在 15 秒内切换到该窗口。"


def supported_values(app: str, action: str) -> tuple[str, ...]:
    if app in APPS and app != "calculator" and action in _STYLES:
        return "on", "off"
    return ()


def validate(app: str, steps: list[dict]) -> list[dict]:
    """Return a JSON-safe copy without any OS handles or window metadata."""
    if (type(app) is not str or app not in APPS or type(steps) is not list
            or not 1 <= len(steps) <= MAX_STEPS):
        raise TeachingError(_BAD_STEP)
    result = []
    for item in steps:
        if type(item) is not dict or set(item) != {"action", "value"}:
            raise TeachingError(_BAD_STEP)
        action, value = item["action"], item["value"]
        if (type(action) is not str or action not in ACTIONS[app]
                or type(value) is not str or len(value) > 35):
            raise TeachingError(_BAD_STEP)
        if action in _STYLES:
            valid = value in ("on", "off") or PARAMETER.fullmatch(value)
        elif action == "number":
            valid = _INTEGER.fullmatch(value) or PARAMETER.fullmatch(value)
        else:
            valid = value == ""
        if not valid:
            raise TeachingError(_BAD_VALUE)
        result.append({"action": action, "value": value})
    if app == "calculator":
        actions = [item["action"] for item in result]
        if (len(actions) != 4 or actions[1] not in _OPERATORS.values()
                or actions[::2] != ["number", "number"] or actions[-1] != "equals"):
            raise TeachingError(_BAD_CALC)
        if actions[1] == "divide" and result[2]["value"] == "0":
            raise TeachingError(_BAD_RESULT)
        if all(_INTEGER.fullmatch(item["value"]) for item in result[::2]):
            _expected(app, result)
    return result


def _bind(app, steps, params):
    if type(params) is not dict or len(params) > MAX_STEPS:
        raise TeachingError(_BAD_VALUE)
    result = validate(app, steps)
    safe_labels("", result)
    required = set()
    for item in result:
        match = PARAMETER.fullmatch(item["value"])
        if match:
            name = match[1]
            required.add(name)
            value = params.get(name)
            if type(value) is not str or len(value) > 8 or PARAMETER.fullmatch(value):
                raise TeachingError(_BAD_VALUE)
            item["value"] = value
    if required != set(params):
        raise TeachingError(_BAD_VALUE)
    return validate(app, result)


def _expected(app: str, steps: list[dict]) -> str:
    if app != "calculator":
        states = {step["action"]: step["value"] for step in steps}
        return ", ".join(f"{name}={states[name]}" for name in _STYLES if name in states)
    a, b = int(steps[0]["value"]), int(steps[2]["value"])
    operator = steps[1]["action"]
    if operator == "divide" and not b:
        raise TeachingError(_BAD_RESULT)
    number = {"add": a + b, "subtract": a - b, "multiply": a * b}.get(operator)
    exact = Fraction(a, b) if number is None else Fraction(number)
    with localcontext() as context:
        context.prec = 32
        value = (Decimal(exact.numerator) / Decimal(exact.denominator)).normalize()
        if (Fraction(value) != exact or len(value.as_tuple().digits) > 12
                or value.as_tuple().exponent < -8 or abs(value) >= 10**12):
            raise TeachingError(_BAD_RESULT)
        return format(value, "f")


def evaluate(app: str, steps: list[dict], params: dict[str, str]) -> str:
    """Validate the entire resolved recipe before any interaction is allowed."""
    return _expected(app, _bind(app, steps, params))


def _backend(app: str):
    if sys.platform == "win32":
        from .teaching_windows import WindowsDriver
        return WindowsDriver(app)
    if sys.platform == "darwin":
        from .teaching_macos import MacDriver
        return MacDriver(app)
    if sys.platform == "linux":
        from .teaching_linux import LinuxDriver
        return LinuxDriver(app)
    raise TeachingError(UNAVAILABLE)


class _Stopped(Exception):
    pass


class Session:
    """Create, use and close on one worker. A batch never reacquires another window."""

    def __init__(self, app: str):
        if type(app) is not str or app not in APPS:
            raise TeachingError(UNAVAILABLE)
        self.app = app
        self._driver = None
        self._bound = False
        self._selection_bound = False
        self._spent = False
        self._deadline = 0.0
        self._stop = self._cancel = None
        self._owner = None
        self._verified_state = None

    def __enter__(self):
        if self._spent or self._owner is not None:
            raise TeachingError(UNAVAILABLE)
        self._owner = threading.get_ident()
        return self

    def __exit__(self, kind, value, traceback):
        self._spent = True
        if self._driver is not None:
            self._driver.close()
            self._driver = None

    def _check(self):
        if self._spent or self._owner != threading.get_ident():
            raise TeachingError(UNAVAILABLE)
        if self._cancel.is_set():
            raise TeachingError(CANCELLED)
        if self._stop is not None and self._stop.is_set():
            raise _Stopped
        if time.monotonic() >= self._deadline:
            raise TeachingError(TIMEOUT)

    def _foreground(self):
        self._check()
        if not self._driver.active():
            if self._stop is not None:
                raise _Stopped
            raise TeachingError(LOST)
        self._check()

    def _guard(self):
        self._foreground()
        if self.app == "calculator":
            return
        # Pin once per session, including the entire batch. This is also the
        # final callback each adapter must invoke immediately before a toggle.
        try:
            same = self._driver.selection_matches(pin=not self._selection_bound)
        except TeachingError as exc:
            if exc.key in (CANCELLED, TIMEOUT, LOST):
                raise
            same = False
        self._foreground()
        if same is not True:
            # Unlike a normal stop, never return a partial mixed-context demonstration.
            raise TeachingError(SELECTION_CHANGED if self._selection_bound else SELECTION_REQUIRED)
        self._selection_bound = True

    def _styles(self):
        states = self._driver.styles()
        if (type(states) is not dict or not states
                or any(key not in _STYLES or type(value) is not bool for key, value in states.items())):
            raise TeachingError(UNSUPPORTED)
        return states.copy()

    def _start(self, cancel, on_ready, stop=None):
        self._cancel, self._stop = cancel, stop
        if not self._deadline:
            self._deadline = time.monotonic() + MAX_SECONDS
        self._check()
        if not self._bound:
            self._driver = _backend(self.app)
            self._driver.check = self._check
            until = time.monotonic() + 15
            while True:
                self._check()
                if self._driver.bind():
                    self._bound = True
                    break
                if time.monotonic() >= until:
                    raise TeachingError(_WAIT)
                cancel.wait(0.12)
        self._guard()
        baseline = None
        if stop is not None:
            if self.app == "calculator":
                if self._driver.display() != ("", "0"):
                    raise TeachingError(_CLEAR_FIRST)
            else:
                baseline = self._styles()
            self._guard()
        on_ready()
        self._guard()
        return baseline

    def record(self, stop: threading.Event, cancel: threading.Event, on_step, on_ready) -> list[dict]:
        steps = []
        try:
            previous = self._start(cancel, on_ready, stop)
            if self.app == "calculator":
                steps = self._record_calculator()
                for step in steps:
                    self._guard()
                    on_step(dict(step))
            else:
                while True:
                    self._cancel.wait(0.12)
                    self._guard()
                    current = self._styles()
                    self._guard()
                    if current.keys() != previous.keys():
                        raise TeachingError(UNSUPPORTED)
                    for action, state in current.items():
                        if state == previous[action]:
                            continue
                        if len(steps) == MAX_STEPS:
                            raise TeachingError(_LIMIT)
                        step = {"action": action, "value": "on" if state else "off"}
                        steps.append(step)
                        on_step(dict(step))
                        self._guard()
                    previous = current
        except _Stopped:
            pass
        except TeachingError as exc:
            # Losing focus while an adapter reads a snapshot has the same effect
            # as losing focus between snapshots. Keep only prior verified steps.
            if exc.key != LOST or not steps:
                raise
        except Exception:
            raise TeachingError(UNAVAILABLE) from None
        finally:
            self._spent = True
        if cancel.is_set():
            raise TeachingError(CANCELLED)
        if not steps:
            raise TeachingError(_NO_STEPS)
        return validate(self.app, steps)

    def _record_calculator(self):
        # Inspect only the two allowlisted static labels after an empty baseline.
        # Accept the displayed equation, never infer a user's sequence of keys.
        observe = getattr(self._driver, "completed_expression", self._driver.display)
        while True:
            self._cancel.wait(0.1)
            self._guard()
            expression, result = observe()
            self._guard()
            if "=" not in expression:
                continue
            match = _EXPRESSION.fullmatch(expression)
            if not match:
                raise TeachingError(_BAD_CALC)
            steps = [
                {"action": "number", "value": match[1]},
                {"action": _OPERATORS[match[2]], "value": ""},
                {"action": "number", "value": match[3]},
                {"action": "equals", "value": ""},
            ]
            expected = evaluate(self.app, steps, {})
            if result != expected:
                self._verify_display(expression, expected)
            return steps

    def _verify_display(self, expression, result):
        until = time.monotonic() + 1.5
        while True:
            self._guard()
            shown, answer = self._driver.display()
            self._guard()
            if shown == expression and answer == result:
                return
            if time.monotonic() >= until:
                raise TeachingError(FAILED)
            self._cancel.wait(0.05)

    def _play_calculator(self, steps, expected, on_step):
        # Do not clear a display that changed between two rows, even with focus unchanged.
        current = self._driver.display()
        self._guard()
        if self._verified_state is not None and current != self._verified_state:
            raise TeachingError(FAILED)
        self._driver.press("clear", self._guard)
        self._verify_display("", "0")
        expression = ""
        for i, item in enumerate(steps, 1):
            action = item["action"]
            if action == "number":
                digits = ""
                for digit in item["value"]:
                    self._driver.press(digit, self._guard)
                    digits += digit
                    self._verify_display(expression, digits)
            elif action == "equals":
                self._driver.press(action, self._guard)
                expression += steps[2]["value"] + "="
                self._verify_display(expression, expected)
            else:
                self._driver.press(action, self._guard)
                symbol = next(key for key, name in _OPERATORS.items() if name == action)
                expression = steps[0]["value"] + symbol
                self._verify_display(expression, steps[0]["value"])
            on_step(i)
            self._guard()
        self._verify_display(expression, expected)
        self._verified_state = (expression, expected)

    def _play_styles(self, steps, on_step):
        previous = self._styles()
        if self._verified_state is not None and previous != self._verified_state:
            raise TeachingError(FAILED)
        if any(step["action"] not in previous for step in steps):
            raise TeachingError(UNSUPPORTED)
        for i, step in enumerate(steps, 1):
            action, state = step["action"], step["value"] == "on"
            self._guard()
            if self._styles() != previous:
                raise TeachingError(FAILED)
            if previous[action] != state:
                self._driver.toggle(action, previous[action], self._guard)
                previous[action] = state
            until = time.monotonic() + 1.5
            while True:
                self._guard()
                actual = self._styles()
                self._guard()
                if actual == previous:
                    break
                if (actual.keys() != previous.keys()
                        or any(actual[key] != value for key, value in previous.items() if key != action)):
                    raise TeachingError(FAILED)
                if time.monotonic() >= until:
                    raise TeachingError(FAILED)
                self._cancel.wait(0.06)
            on_step(i)
            self._guard()
        if self._styles() != previous:
            raise TeachingError(FAILED)
        self._verified_state = previous

    def replay(self, steps: list[dict], params: dict[str, str], cancel: threading.Event,
               on_step, on_ready) -> str:
        try:
            resolved = _bind(self.app, steps, params)
            expected = _expected(self.app, resolved)
            self._start(cancel, on_ready)
            if self.app == "calculator":
                self._play_calculator(resolved, expected, on_step)
            else:
                self._play_styles(resolved, on_step)
            self._guard()
            return expected
        except TeachingError:
            self._spent = True
            raise
        except Exception:
            self._spent = True
            raise TeachingError(UNAVAILABLE) from None
