"""Fixed schemas shared by the local accessibility adapters."""
from __future__ import annotations

import re

MAX_STEPS = 40
MAX_SECONDS = 120
PARAMETER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]{0,31})\}")

UNAVAILABLE = "当前设备无法使用此应用的辅助功能。"
PERMISSION = "请在系统设置中允许辅助功能，再重新示范。"
LOST = "目标窗口已切换或关闭，操作已停止。"
UNSUPPORTED = "找不到可验证的控件。请显示标准工具栏或切换到标准计算器。"
FAILED = "控件结果与预期不符，已停止后续步骤。"
CANCELLED = "已取消"
TIMEOUT = "示范或执行已超时，请重新开始。"


class TeachingError(ValueError):
    """Only fixed message keys cross the boundary into the GUI."""

    def __init__(self, key: str):
        super().__init__(key)
        self.key = key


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
