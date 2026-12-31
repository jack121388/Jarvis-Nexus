"""Fixed schemas shared by the local accessibility adapters."""
from __future__ import annotations

import re
import unicodedata

MAX_STEPS = 40
MAX_ROWS = 20
MAX_SECONDS = 120
PARAMETER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]{0,31})\}")

UNAVAILABLE = "当前设备无法使用此应用的辅助功能。"
PERMISSION = "请在系统设置中允许辅助功能，再重新示范。"
LOST = "目标窗口已切换或关闭，操作已停止。"
SELECTION_REQUIRED = "无法核对文档选区。请在正文中选中一段连续文字，并保持选区不变。"
SELECTION_CHANGED = "文档或选区已变化，或已无法核对。操作已停止，请重新选择文字。"
UNSUPPORTED = "找不到可验证的控件。请显示标准工具栏或切换到标准计算器。"
FAILED = "控件结果与预期不符，已停止后续步骤。"
CANCELLED = "已取消"
TIMEOUT = "示范或执行已超时，请重新开始。"


class TeachingError(ValueError):
    """Only fixed message keys cross the boundary into the GUI."""

    def __init__(self, key: str):
        super().__init__(key)
        self.key = key


SENSITIVE = "示范名称和参数不能包含密码、密钥或验证码。"
_SECRET = re.compile(
    r"密码|密钥|口令|验证码|配对码|私钥|安全码|passw(?:or)?d|passphrase|passcode|"
    r"(?:private|api|signing)[ _-]?key|(?:access|refresh|auth|api|session|bearer)[ _-]?token|"
    r"(?:client|app)[ _-]?secret|one[ _-]?time[ _-]?code|令牌|授权码|动态码|助记词|"
    r"(?<![a-z])(?:otp|totp|mfa|2fa|pin|pwd|secret|token|cvv|credential)(?![a-z])|"
    r"(?:^|[ _-])(?:sk-|sk_(?:live|test)_|gh[pousr]_|xox[baprs]-|github_pat_)", re.I,
)


def parameters(steps):
    result = []
    for step in steps:
        match = PARAMETER.fullmatch(step["value"])
        if match and match[1] not in result:
            result.append(match[1])
    return result


def safe_labels(name, steps=()):
    # Check deliberately entered labels, never inspect an external text field.
    for label in (name, *parameters(steps)):
        text = unicodedata.normalize("NFKC", label)
        text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
        text = "".join(c for c in text if unicodedata.category(c) not in ("Cf", "Mn")).casefold()
        if _SECRET.search(text) or _SECRET.search(re.sub(r"[ _-]+", "", text)):
            raise TeachingError(SENSITIVE)


# Match only static action captions from trusted, non-editable toolbar buttons.
# Never use regexes from lessons, partial name matches or positional fallbacks.
_STYLE_NAMES = {
    "bold": ("bold", "粗体", "加粗", "粗體"),
    "italic": ("italic", "斜体", "倾斜", "斜體"),
    "underline": ("underline", "下划线", "底線", "下劃線"),
}


def style_action(caption: str) -> str:
    if not caption or len(caption) > 48:
        return ""
    text = caption.strip().casefold().replace("&", "")
    for action, names in _STYLE_NAMES.items():
        for suffix in ("", f" (ctrl+{action[0]})", f"({action[0]})", f" (⌘{action[0]})"):
            if any(text == name + suffix for name in names):
                return action
    return ""


def require_one(mapping: dict, action: str, control) -> None:
    if action in mapping:
        raise TeachingError(UNSUPPORTED)
    mapping[action] = control
