"""Project the current conversation and the shared agent feed into one office."""

import re
from dataclasses import dataclass

from ..i18n import labels, tr


@dataclass(frozen=True)
class Device:
    key: str
    name: str
    theme: int
    online: bool


@dataclass(frozen=True)
class Worker:
    key: str
    name: str
    device: str
    status: str
    text: str
    updated: float
    peer: str = ""
    peer_at: float = 0.0
    turn: str = ""
    started: float = 0.
    assigned_name: bool = False


@dataclass(frozen=True)
class Snapshot:
    chat: str
    devices: tuple[Device, ...]
    workers: tuple[Worker, ...]
    boss: str
    reports: tuple[Worker, ...] = ()
    busy: bool = False
    turn: str = ""
    receiving: bool = False
    thinking: bool = False


_SLOTS = labels({"windows": "Windows", "server": "服务器 · 公共区", "mac": "Mac"})
_ACTIVE = ("pending", "running", "waiting")
_ACTIONS = {
    "command": "我来跑一下命令。", "files": "我来改一下文件。",
    "search": "我去查一查。", "agent": "我和大家对一下进度。",
    "context": "我来整理一下上下文。", "image": "我来处理这张图。",
}
_ACTIVITY = labels({
    "正在启动": "我来看看。", "正在执行": "这部分我来做。",
    "读取文件": "我来看看文件。", "搜索内容": "我来找找相关内容。",
    "列出目录": "我先看看目录。", "编辑文件": _ACTIONS["files"],
    "运行命令": _ACTIONS["command"], "搜索网页": _ACTIONS["search"],
    "查看图片": "我来看看这张图。", "生成图片": "我来画这张图。",
    "压缩上下文": _ACTIONS["context"], "调用工具": "我用工具试试。",
    "等待输入或批准": "等你确认一下。",
})


def _working(turn):
    tools = turn.get("tools")
    for tool in reversed(tools) if isinstance(tools, list) else ():
        if isinstance(tool, dict) and tool.get("status") == "running" and not tool.get("isSecret"):
            return tr(_ACTIONS.get(tool.get("kind"), "我用工具试试。"))
    # This is a UI status. Never read or display private reasoning.
    return tr("正在思考")


def _devices(online, connected):
    # Match the device bar, including its offline slots. Keep additional
    # registered desks in a stable order across heartbeat updates.
    peers = online if isinstance(online, dict) else {}
    labels = _SLOTS.copy()
    extras = (key for key in peers if isinstance(key, str) and 0 < len(key) <= 64
              and key.isprintable() and key.strip() and key not in labels and key not in ("auto", "boss"))
    for key in sorted(extras):
        labels[key] = key
    return tuple(Device(key, name, index, connected and (key == "server" or peers.get(key) is True))
                 for index, (key, name) in enumerate(labels.items()))


def _reply(turn):
    # Only the public reply, plan and commentary shown by the conversation
    # reader. Never fall back to an assignment, a user prompt or tool output.
    if turn.get("isSecret", False) is not False:
        return ""
    for key in ("answer", "proposed"):
        text = turn.get(key)
        if isinstance(text, str) and text.strip():
            return text
    progress = turn.get("progress")
    for step in reversed(progress) if isinstance(progress, list) else ():
        if isinstance(step, dict) and step.get("isSecret", False) is False:
            text = step.get("text")
            if isinstance(text, str) and text.strip():
                return text
    return ""


def snapshot(session, feed, receiving=False) -> Snapshot:
    """Read only the selected chat. The feed itself spans all projects."""
    data = session.data
    binding = getattr(session, "_binding", None)
    locked = (getattr(session, "authorization_lost", False) or getattr(session, "_closed", False)
              or getattr(getattr(session, "api", None), "_closed", False)
              or binding and binding != session._identity(data))
    connected = session.online and not locked
    devices = _devices({} if locked else data.get("online"), connected)
    chat = session.cid
    if not connected or not chat or getattr(session, "switching_editor", False):
        return Snapshot("", devices, (), "", receiving=bool(connected and receiving))
    selected = session.chat()
    if not selected:
        return Snapshot("", devices, (), "")

    turns = data["turns"]
    latest = turns[-1] if turns else {}
    if selected.get("latestTurn") and selected["latestTurn"] != latest.get("id"):
        latest = {"id": selected["latestTurn"]}
        receiving = True
    boss = _reply(latest)
    turn = latest.get("id", "")
    running = latest.get("state") == "running"
    waiting = selected.get("waiting") or data.get("question")
    busy = running and not (waiting or selected.get("stopping") or selected.get("saving"))
    thinking = False
    if running and not boss and latest.get("isSecret", False) is False:
        if selected.get("saving"):
            boss = tr("我来保存结果。")
        elif selected.get("stopping"):
            boss = tr("正在停止")
        elif waiting:
            boss = tr("等你确认一下。")
        else:
            boss = _working(latest)
            thinking = boss == tr("正在思考")
    connected_feed = feed.available and not feed.error and feed.s is session
    rows = [row for row in feed.agents if row["chat"] == chat] if connected_feed else []
    active = {row["id"] for row in rows if row["status"] in _ACTIVE}
    completed = {(row["turn"], row["id"]) for row in rows if row["status"] == "done"}
    keys = {device.key for device in devices}
    targets = {turn["id"]: turn.get("target") for turn in turns}
    workers, reports = [], []
    for row in rows:
        key, status = row["id"], row["status"]
        peer = row.get("peer", "")
        # A nested result can arrive in the same poll as its recipient's
        # completion. Keep that address only for a confirmed same-turn report.
        delivered = status == "done" and row.get("report") and (row["turn"], peer) in completed
        if peer != "boss" and (peer == key or (peer not in active and not delivered)):
            peer = ""
        if status in _ACTIVE:
            text = _ACTIVITY.get(row["activity"], tr(row["activity"]))
            destination = workers
        elif status == "done":
            # Keep the public result even after the server's brief signal
            # expires. The stage decides which completions are new.
            # One speech bubble shows one excerpt. Keep numbering in the
            # agent's full result, where the rest of the list is visible.
            # A top-level preview supplies the words only. Leave the contact
            # and delivery time to the verified report above.
            caption = row.get("report") or row.get("completionPreview") or ""
            # List markers may run straight into an opening CJK quote.
            # Preserve decimal numbers and version strings in actual text.
            text = re.sub(r"^\d{1,9}[.)](?:\s+(?=\S)|(?=[「『“]))", "", caption, count=1)
            destination = reports
        else:
            continue
        # The sending desktop (turn.device) can differ from both the default
        # target and the actual tool's device. Never infer one from free text.
        device = row.get("device")
        if device not in keys:
            device = targets.get(row["turn"])
        if not isinstance(device, str) or device not in keys:
            device = "server"
        name = row["name"] or row["role"] or tr("子 Agent")
        assigned_name = bool(row.get("alias"))
        if not assigned_name and name == "子 Agent " + key[:6]:
            name = tr("子 Agent") + " " + key[:6]
        destination.append(Worker(key, name, device, status, text, row["updated"],
                                  peer, row.get("peerAt", 0.0) if peer else 0.0, row["turn"],
                                  row.get("started") or 0., assigned_name))
    return Snapshot(chat, devices, tuple(workers), boss, tuple(reports), busy, turn, receiving, thinking)
