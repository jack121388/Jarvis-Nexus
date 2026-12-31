"""Task Center navigation and desktop notice ownership."""

from ..i18n import tr
from ..shell.tools import binding, ToolWindow


_TABS = {
    "center": ("任务中心", "tasks"),
    "timeline": ("操作时间线", "history"),
    "snapshots": ("文件快照", "shield"),
    "notifications": ("通知设置", "settings"),
}


def _page(kind):
    if kind == "center":
        from .center import Page
    elif kind == "timeline":
        from .timeline import Page
    elif kind == "snapshots":
        from .snapshots import Page
    else:
        from .notifications import Page
    return Page


def sync(window):
    active = not window._closed and not window._locked and binding(window.s)
    if active and window.s.data.get("taskCenter") == 1:
        if window.notifications is None:
            from ._notification_tray import Controller
            window.notifications = Controller(window)
    elif window.notifications is not None:
        window.notifications.shutdown()
        window.notifications = None
    for key, tool in list(window.tool_windows.items()):
        if not active or tool.binding != active or window.s.data.get(key) != 1:
            del window.tool_windows[key]
            tool.shutdown()


def open_tasks(window, kind="center", task=""):
    if window._closed or window._locked or kind not in _TABS:
        return
    if not binding(window.s) or not window.s.data.get("taskCenter"):
        window.notify(tr("请先升级 Jarvis 服务器，再使用任务中心。"))
        return
    sync(window)
    panel = window.tool_windows.get("taskCenter")
    if not panel:
        panel = ToolWindow(window, "taskCenter", "任务中心", _TABS, _page)
        window.tool_windows["taskCenter"] = panel
    page = panel.present(kind)
    if task and hasattr(page, "focus_task"):
        page.focus_task(task)
