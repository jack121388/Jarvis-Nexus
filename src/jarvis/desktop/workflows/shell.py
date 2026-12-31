"""Open a workflow workspace for the current desktop registration."""

from ..i18n import tr
from ..shell.tools import binding, ToolWindow
from ..tasks.shell import sync

_TABS = {
    "dashboard": ("工作流", "branch"),
    "placement": ("算力调度", "devices"),
    "recipes": ("构建授权", "shield"),
    "maintenance": ("服务维护", "activity"),
}


def _page(kind):
    if kind == "dashboard":
        from .dashboard import Page
    elif kind == "placement":
        from .placement import Page
    elif kind == "recipes":
        from .recipes import Page
    else:
        from .maintenance import Page
    return Page


def open_workflows(window, kind="dashboard", workflow=""):
    if window._closed or window._locked or kind not in _TABS:
        return
    if not binding(window.s) or window.s.data.get("workflows") != 1:
        window.notify(tr("请先升级 Jarvis 服务器，再使用工作流。"))
        return
    sync(window)
    panel = window.tool_windows.get("workflows")
    if not panel:
        panel = ToolWindow(window, "workflows", "工作流", _TABS, _page)
        window.tool_windows["workflows"] = panel
    page = panel.present(kind)
    if workflow and kind == "dashboard":
        page.focus_workflow(workflow)
