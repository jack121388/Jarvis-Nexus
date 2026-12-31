"""Shared private chat indicators for Settings and the office."""

from datetime import datetime
from time import time

from ..i18n import tr


_FLAGS = ("configured", "connected", "paired", "stale")
_STATES = ("disabled", "starting", "connected", "stopping", "offline", "auth_error",
           "invalid_config", "missing_dependency", "storage_error", "worker_error")
_COUNTS = ("received", "sent", "sendFailed", "acknowledged", "ackFailed")
_OUTCOMES = (("lastSend", "sent", "sendFailed"), ("lastAck", "acknowledged", "ackFailed"))
_HEARTBEAT_SECONDS = 45


def _available(session):
    return (session.online and not getattr(session, "authorization_lost", False)
            and not getattr(session, "_closed", False)
            and not getattr(getattr(session, "api", None), "_closed", False))


def _expired(row):
    # Older servers only provide the stale flag. Bound newer snapshots locally
    # as well, including after sleep or a stalled long poll.
    if "updated" not in row:
        return False
    stamp = row["updated"]
    return type(stamp) is not int or not -5 <= int(time()) - stamp <= _HEARTBEAT_SECONDS


def _activity(row):
    # A partial/malformed extension must never break a valid binding.
    if (row["state"] != "connected" or not row["configured"] or not row["connected"]
            or not row["paired"] or row["stale"] or _expired(row)):
        return {}
    out = {"updated": row["updated"]} if "updated" in row else {}
    if any(type(row.get(k)) is not int or not 0 <= row[k] < 2**53 for k in _COUNTS):
        return out
    out.update({k: row[k] for k in _COUNTS})
    if "updated" not in row:
        # A counts-only snapshot cannot establish when an event happened.
        return out
    received = row.get("lastReceivedAt")
    if row["received"] and type(received) is int and 0 < received <= row["updated"]:
        out["lastReceivedAt"] = received
    for prefix, good, bad in _OUTCOMES:
        when, ok = row.get(prefix + "At"), row.get(prefix + "Ok")
        if type(when) is int and 0 < when <= row["updated"] and type(ok) is bool and row[good if ok else bad]:
            out[prefix + "At"], out[prefix + "Ok"] = when, ok
    return out


def channels_from(result):
    """Keep only public heartbeat fields in a desktop snapshot."""
    channels = result.get("channels") if isinstance(result, dict) else None
    if not isinstance(channels, dict):
        return {}
    rows = {}
    for key in ("dingtalk", "weixin"):
        row = channels.get(key)
        if (isinstance(row, dict) and row.get("state") in _STATES
                and all(type(row.get(flag)) is bool for flag in _FLAGS)):
            rows[key] = {field: row[field] for field in (*_FLAGS, "state")}
            if row["state"] == "connected" and _expired(row):
                rows[key].update(state="offline", connected=False, stale=True)
            else:
                rows[key].update(_activity(row))
    return rows


def watch_expiry(timer, session, *keys):
    """Wake only for visible status snapshots. Never poll or restart a setup."""
    timer.stop()
    channels = session.data.get("channels")
    if not _available(session) or not isinstance(channels, dict):
        return
    expires = [row["updated"] + _HEARTBEAT_SECONDS + 1 for key in keys
               if isinstance(row := channels.get(key), dict) and "updated" in row and not _expired(row)]
    if expires:
        timer.start(max(1, int((min(expires) - time()) * 1000) + 1))


def _status(session, key):
    if not _available(session):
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
    if state in ("connected", "offline") and (row.get("stale") is True or _expired(row)):
        return "offline", tr("状态已过期")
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


def _local_time(stamp):
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")


def _traffic(row):
    if "received" not in row:
        return ""
    if not any(row[k] for k in _COUNTS):
        return tr("本次运行尚无收发记录。")
    lines = [tr("本次运行累计收到 {} 条", row["received"])]
    if "lastReceivedAt" in row:
        lines[0] += " · " + tr("最近收到 {}", _local_time(row["lastReceivedAt"]))
    for prefix, good, bad in _OUTCOMES:
        if not row[good] and not row[bad]:
            # A pre-receipt heartbeat also reports both receipt counters as zero.
            continue
        label = tr("回复和通知") if prefix == "lastSend" else tr("“处理中”回执")
        lines.append(label + " · " + tr("已发 {} · 失败或未确认 {}", row[good], row[bad]))
        if prefix + "At" in row:
            when = _local_time(row[prefix + "At"])
            lines.append(tr("最近发送成功 {}", when) if row[prefix + "Ok"] else tr("最近发送未确认 {}", when))
    # Counts span the lifetime of this channel worker configuration. Do not
    # turn a historical failure into an alert after a more recent success.
    if row["sendFailed"] and not row.get("lastSendOk"):
        lines.append(tr("回复或通知可能未送达，请在桌面查看结果。"))
    if row["ackFailed"] and not row.get("lastAckOk"):
        lines.append(tr("即使没收到“处理中”，任务也可能在继续。重发前请先查看进度。"))
    return "\n".join(lines)


def status_detail(session, key):
    """Desktop-only text. No provider messages, credentials or conversation IDs."""
    if not _available(session):
        return ""
    channels = session.data.get("channels")
    row = channels.get(key) if isinstance(channels, dict) else None
    if not isinstance(row, dict) or row.get("configured") is not True:
        return ""
    state = row.get("state")
    if state in ("connected", "offline") and (row.get("stale") is True or _expired(row)):
        return tr("请刷新连接状态，并核对服务器和本机时间。")
    if state == "auth_error":
        return tr("原绑定已保留。服务器会自动重试。此处只能刷新连接状态。")
    if state == "invalid_config":
        return tr("请检查服务器上的渠道配置和文件权限。")
    if state == "missing_dependency":
        return tr("服务器缺少接入组件，请更新 Jarvis 服务端。")
    if state == "storage_error":
        return tr("服务器读写消息队列失败，请检查磁盘空间和权限。")
    if state == "worker_error":
        return tr("消息服务中断，服务器会自动重试。")
    if state == "offline":
        return tr("服务器与手机应用的连接中断，请检查网络后刷新。")
    return _traffic(_activity(row)) if status_kind(session, key) == "online" else ""
