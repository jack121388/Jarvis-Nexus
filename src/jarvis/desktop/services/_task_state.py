"""Display the head task without changing the conversation's write protocol."""

from typing import NamedTuple

from ..i18n import tr


class Badge(NamedTuple):
    key: str
    short: str
    detail: str
    icon: str


class RunActivity(NamedTuple):
    """Shared display state for running turns without a more specific action."""

    streaming: bool
    has_log: bool

    @property
    def thinking(self):
        return not self.streaming and not self.has_log

    @property
    def label(self):
        if self.streaming:
            return tr("正在生成回复")
        return tr("正在处理") if self.has_log else tr("正在思考…")


def run_activity(turn):
    # This is the chat's waiting indicator. It uses only the presence of
    # public activity fields and never reads or produces reasoning content.
    plan = turn.get("plan")
    planned = isinstance(plan, dict) and (plan.get("steps") or plan.get("explanation"))
    return RunActivity(bool(turn.get("answer") or turn.get("proposed")),
                       bool(planned or turn.get("tools") or turn.get("progress") or turn.get("replies")))


def _journal(chat):
    row = chat.get("taskState")
    if (isinstance(row, dict) and chat.get("latestTurn") and row.get("turn") == chat["latestTurn"]
            and chat.get("status") in ("running", "stopped", "error")
            and row.get("status") in ("queued", "running", "waiting_user", "waiting_device",
                                      "paused", "cancelled")
            and type(row.get("submitted")) is bool):
        return row
    return {}


def pending_task(chat):
    """A local stop or error can be a checkpoint awaiting a final outcome."""
    return _journal(chat).get("status") not in (None, "cancelled")


def mutable_head(chat):
    """A retry can inspect an earlier submission and recover its original ID."""
    if chat.get("status") not in ("stopped", "error") or not isinstance(chat.get("latestTurn"), str):
        return None
    row = _journal(chat)
    # A legacy server has no task projection. Its last error/stop may
    # subsequently be replaced by a verified result under the same ID.
    if not row or row["submitted"] or row["status"] != "cancelled":
        return chat.get("latestTurn")


def _device(row):
    if row.get("target") == "mac":
        return tr("Mac")
    if row.get("target") == "windows":
        return tr("Windows")
    return ""


def badge(chat, question=None):
    """Return an override only. Ordinary work keeps its live tool and reply text."""
    if chat.get("_disconnected"):
        return _offline()
    row = _journal(chat)
    control, status, code = row.get("control"), row.get("status"), row.get("code")
    if chat.get("saving"):
        return Badge("saving", tr("保存中"), tr("正在保存结果"), "save")
    if control == "pause":
        return Badge("pausing", tr("暂停中"), tr("正在暂停任务"), "pause")
    if control == "changed" or status == "waiting_user" and code == "unbound":
        return Badge("review", tr("待核对"), tr("设备授权待核对"), "alert")
    if control == "restart":
        return Badge("restart", tr("保存中"), tr("正在保存检查点"), "save")
    if control != "lost" and (chat.get("stopping") or control == "cancel"):
        return Badge("stopping", tr("停止中"), tr("正在停止"), "stop")
    if control == "lost" or status == "waiting_device":
        device = _device(row)
        if device:
            text = (tr("等待 {} 重新上线，结果待核对", device) if row["submitted"]
                    else tr("等待 {} 上线，尚未提交", device))
        else:
            reason = tr("上次执行结果待核对") if row["submitted"] else tr("指令尚未提交到执行引擎")
            text = tr("等待设备上线") + " · " + reason
        return Badge("waiting_device", tr("等待设备"), text, "devices")
    if status == "paused":
        return Badge("paused", tr("已暂停"), tr("任务已暂停"), "pause")
    if status == "queued":
        return Badge("queued", tr("排队中"), tr("排队中"), "queue")
    if status == "cancelled":
        return Badge("cancelled", tr("已取消"), tr("已取消"), "stop")
    if status == "waiting_user" and code in ("review", "uncertain"):
        text = tr("上次执行结果待核对") if code == "uncertain" else tr("任务记录待核对")
        return Badge("review", tr("待核对"), text, "alert")
    if chat.get("waiting") or question:
        return Badge("waiting", tr("待回答"), tr("等待你的回答"), "chat")
    if status == "waiting_user":
        return Badge("waiting_user", tr("等待用户"), tr("等待用户"), "chat")
    if status == "running" and not row["submitted"]:
        device = _device(row)
        text = tr("正在准备，尚未提交")
        if code == "online":
            text = tr("{} 已上线，正在准备", device) if device else tr("设备已上线") + " · " + text
        return Badge("preparing", tr("准备中"), text, "queue")
    return None


def _offline():
    return Badge("offline", tr("连接中断"), tr("连接中断，等待重连"), "alert")


def turn_badge(session, chat, turn, cid):
    """A chat's live question or checkpoint never describes a history row."""
    if (not cid or cid != session.cid or chat.get("id", cid) != cid or turn.get("chat", cid) != cid
            or chat.get("project", getattr(session, "pid", None)) != getattr(session, "pid", None)
            or not turn.get("id") or turn.get("id") != chat.get("latestTurn", turn["id"])):
        return None
    if not session.online and (turn.get("state") == "running" or pending_task(chat)):
        return _offline()
    if turn.get("state") == "running" or _journal(chat):
        return badge(chat, session.data.get("question"))
    return None


def run_start(chat, turn, override):
    """Do not count time spent offline, queued or paused as execution time."""
    if override or turn.get("state") != "running":
        return None
    row = _journal(chat)
    started = row.get("started") if row.get("turn") == turn.get("id") else None
    if type(started) in (int, float) and 0 < started < 253402300800:
        return started
    return turn.get("created")
