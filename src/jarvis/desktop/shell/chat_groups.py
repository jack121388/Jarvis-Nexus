"""Shared task, queue and sidebar presentation for conversation lists."""

from typing import NamedTuple, Optional


from ..i18n import labels, tr
_PREVIEW = 5
_CHANNELS = labels({"dingtalk": "钉钉", "weixin": "微信"})


def channel_name(chat):
    channel = chat.get("channel")
    return _CHANNELS.get(channel, "") if isinstance(channel, str) else ""


def chat_title(chat):
    """Keep the channel visible without changing the editable title."""
    name = channel_name(chat)
    return f"{name} · {chat['title']}" if name else chat["title"]


def project_chat(session, chat):
    """Combine this turn's local stop request and, on older servers, queue details."""
    if hasattr(session, "chat_state"):
        chat = session.chat_state(chat)
    if ("pausedQueued" in chat or not chat.get("id") or chat["id"] != session.cid
            or chat.get("project") != getattr(session, "pid", chat.get("project"))):
        return chat
    rows = session.data.get("queue")
    if not rows or any(row.get("status") not in ("queued", "steering") or "paused" not in row
                       for row in rows):
        return chat
    waiting = [row for row in rows if row["status"] == "queued"]
    # Never combine a stale or partial detail list with another summary.
    totals = dict(queued=len(waiting), steering=len(rows) - len(waiting),
                  paused=sum(bool(row["paused"]) for row in rows))
    if any(key in chat and chat[key] != value for key, value in totals.items()):
        return chat
    return dict(chat, **totals, pausedQueued=sum(bool(row["paused"]) for row in waiting))


def _task(chat):
    # A pending stop can briefly coexist with a question in the last snapshot.
    if chat.get("saving"):
        return "saving"
    if (chat.get("compact") or {}).get("state") == "running":
        return "compact"
    if chat.get("stopping"):
        return "stopping"
    if chat.get("waiting"):
        return "waiting"
    return chat.get("status")


def _hold(chat):
    if "pausedQueued" in chat:
        return "paused" if chat.get("queued") and chat["pausedQueued"] else ""
    if not chat.get("paused") or chat.get("queued") == 0:
        return ""
    # Older summaries count steers in paused. A steer may succeed and
    # release its hold without pausing any of the queued follow-ups.
    if chat.get("status") == "running" and chat.get("steering") != 0:
        return "review"
    return "paused"


def attention(chat):
    return bool((chat.get("waiting") and _task(chat) == "waiting") or _hold(chat)
                or (chat.get("activity") or {}).get("unread"))


def attention_rank(chat):
    activity = chat.get("activity") or {}
    updated = chat.get("updated") or 0
    if _task(chat) == "waiting":
        priority = 0
    elif _hold(chat) == "paused":
        priority = 1
    elif activity.get("unread") and (activity.get("state") or chat.get("status")) == "error":
        priority = 2
    else:
        priority = 3
    return priority, -(activity.get("ended") or updated), -updated, chat.get("id") or ""


def busy(chat):
    return bool(chat.get("saving") or chat.get("stopping") or chat.get("status") == "running"
                or (chat.get("compact") or {}).get("state") == "running")


_LABELS = labels({
    "saving": ("保存中", "正在保存结果", "save"),
    "compact": ("压缩中", "正在压缩上下文", "compact"),
    "stopping": ("停止中", "正在停止", "stop"),
    "waiting": ("待回答", "待回答", "chat"),
    "running": ("运行中", "运行中", "refresh"),
    "error": ("出错", "执行出错", "alert"),
    "stopped": ("已停止", "已停止", "stop"),
})


class ChatStatus(NamedTuple):
    short: str
    task: str
    icon: str
    queued: int
    paused: bool
    steering: int
    review: bool
    steer: str

    @property
    def queue(self):
        if self.paused or self.review:
            label = tr("队列已暂停") if self.paused else tr("队列待核对")
            return label + (tr(" · 待发 {} 条", self.queued) if self.queued else "")
        return tr("待发 {} 条", self.queued) if self.queued else ""

    @property
    def long(self):
        return " · ".join(filter(None, (self.task, self.queue, self.steer)))


def chat_status(chat):
    queued = chat.get("queued") or 0
    hold = _hold(chat)
    steering = chat.get("steering") or 0
    steer = tr("正在引导 {} 条", steering) if steering else ""
    if ("steering" not in chat and chat.get("status") == "running"
            and chat.get("queued") == 0 and chat.get("paused")):
        steer = tr("正在引导")
    done = tr("已完成") if queued or hold or steer else ""
    short, task, icon = _LABELS.get(_task(chat), (done, tr("已完成"), "check"))
    return ChatStatus(short, task, icon, queued, hold == "paused", steering, hold == "review", steer)


class GroupView(NamedTuple):
    visible: list
    toggle_at: Optional[int] = None
    hidden_count: int = 0
    hidden_attention: int = 0
    hidden_busy: int = 0
    first_hidden: str = ""


def group_view(group, current, *, folded, expanded, pins):
    """Keep the current chat visible, even in a manually folded group."""
    if not folded and (pins or len(group) <= _PREVIEW + 1):
        return GroupView(group)

    visible = []
    first = ""
    needs_attention = working = 0
    for index, chat in enumerate(group):
        if (not folded and index < _PREVIEW) or chat["id"] == current:
            visible.append(chat)
            continue
        if not first:
            first = chat["id"]
        if folded or not expanded:
            needs_attention += attention(chat)
            working += busy(chat)

    hidden = len(group) - len(visible)
    if folded:
        return GroupView(visible, None, hidden, needs_attention, working, first)
    if hidden <= 1:
        # Showing the last chat costs the same space as a toggle.
        return GroupView(group)
    if expanded:
        # Keep the same toggle position and first newly visible target.
        return GroupView(group, _PREVIEW, first_hidden=first)
    return GroupView(visible, _PREVIEW, hidden, needs_attention, working, first)
