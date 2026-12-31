"""Feature-scoped desktop surfaces bound to an authenticated registration."""

from ..i18n import tr
from ..shell.tools import ToolWindow, binding
from ..tasks.shell import sync

_TABS = {
    "teach": ("教会 Jarvis", "play"),
    "plugins": ("插件", "link"),
    "models": ("模型接入", "model"),
    "exchange": ("工作流共享", "transfer"),
}


def _page(kind):
    if kind == "teach":
        from .teach import Page
    elif kind == "plugins":
        from .plugins import Page
    elif kind == "models":
        from .models import Page
    else:
        from .exchange import Page
    return Page


def open_extensions(window, kind="teach"):
    if window._closed or window._locked or kind not in _TABS:
        return
    if not binding(window.s) or window.s.data.get("extensions") != 1:
        window.notify(tr("请先升级 Jarvis 服务器，再使用扩展。"))
        return
    sync(window)
    panel = window.tool_windows.get("extensions")
    if not panel:
        panel = ToolWindow(window, "extensions", "扩展", _TABS, _page)
        window.tool_windows["extensions"] = panel
    return panel.present(kind)
