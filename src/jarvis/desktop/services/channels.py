"""Shared private chat indicators for Settings and the office."""

from ..i18n import tr
_FLAGS = ("configured", "connected", "paired", "stale")
_STATES = ("disabled", "starting", "connected", "stopping", "offline", "auth_error",
           "invalid_config", "missing_dependency", "storage_error", "worker_error")


def channels_from(result):
    """Keep only public heartbeat fields in a desktop snapshot."""
    channels = result.get("channels")
    if not isinstance(channels, dict):
        return {}
    rows = {}
    for key in ("dingtalk", "weixin"):
        row = channels.get(key)
        if (isinstance(row, dict) and row.get("state") in _STATES
                and all(type(row.get(flag)) is bool for flag in _FLAGS)):
            rows[key] = {field: row[field] for field in (*_FLAGS, "state")}
    return rows


def _status(session, key):
    if (not session.online or getattr(session, "authorization_lost", False)
            or getattr(session, "_closed", False)):
        return "offline", tr("已离线")
    channels = session.data.get("channels")
    row = channels.get(key) if isinstance(channels, dict) else None
    if not isinstance(row, dict):
        return "unknown", tr("状态未知")
    state = row.get("state")
    if state == "disabled" and row.get("configured") is False:
        return "idle", tr("未添加")
    if state == "auth_error":
        return "offline", tr("授权失效")
    if state in ("invalid_config", "missing_dependency"):
        return "offline", tr("配置异常")
    if state in ("storage_error", "worker_error"):
        return "offline", tr("服务异常")
    if row.get("configured") is True and state in ("starting", "stopping"):
        # New configurations have no heartbeat until the worker starts.
        return "pending", tr("连接中")
    if (row.get("configured") is True and row.get("stale") is False
            and state == "connected" and row.get("connected") is True):
        if row.get("paired") is True:
            return "online", tr("已连接")
        if row.get("paired") is False:
            return "pending", tr("待绑定")
    return "offline", tr("已离线")


def status_kind(session, key):
    return _status(session, key)[0]


def status_text(session, key):
    return _status(session, key)[1]
