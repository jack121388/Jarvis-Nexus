"""Live Jarvis session shared by the native desktop views."""
import re
import time
from dataclasses import dataclass
from random import randrange
from typing import Optional

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from shiboken6 import isValid

from ..i18n import tr
from ..office.scenes import SCENES, valid_scene
from ._task_state import mutable_head, pending_task
from .changes import ChangeRequests, version
from .channels import channels_from
from .host_directory import HostDirectory
from .transport import Api


_PAGE = 40
_FINISHED = ("done", "error", "stopped")


def context_usage(chat, turns):
    """Return the occupied percentage, label and token counts for the current turn."""
    unavailable = None, tr("暂未收到上下文用量"), ""
    if not chat:
        return unavailable
    compact = chat.get("compact") or {}
    latest = chat.get("latestTurn")
    if compact.get("state") == "unknown":
        return unavailable
    if compact.get("state") == "done":
        if latest and compact.get("turn", latest) != latest:
            return unavailable
        usage = compact.get("usage")
    else:
        # Earlier turns may predate a compaction or model change.
        if not turns or latest and turns[-1].get("id") != latest:
            return unavailable
        usage = turns[-1].get("usage")
    if not isinstance(usage, dict):
        return unavailable
    used, total = usage.get("contextUsed"), usage.get("contextWindow")
    if (type(used) is not int or not 0 <= used < 2**53
            or type(total) is not int or not 0 < total < 2**53):
        return unavailable
    percent = min(100, used * 100 / total)
    amount = "<1%" if 0 < percent < 1 else f"{percent:.0f}%"
    return percent, tr("上下文已用 ") + amount, f"{used:,} / {total:,} tokens"


def quota_duration(minutes):
    if not minutes:
        return tr("账号")
    if minutes == 10080:
        return tr("每周")
    for unit, label in ((1440, tr("天")), (60, tr("小时")), (1, tr("分钟"))):
        if minutes % unit == 0:
            return f"{minutes // unit} {label}"


def _quota_windows(rows, now):
    """Preserve primary-first order and never infer a percentage from missing data."""
    windows, expired = [], False
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        used, minutes, reset = (row.get(k) for k in ("usedPercent", "windowDurationMins", "resetsAt"))
        if (type(used) is not int or not 0 <= used <= 100
                or minutes is not None and (type(minutes) is not int or not 0 < minutes < 2**53)
                or reset is not None and (type(reset) is not int or not 0 <= reset <= 253402300799)):
            continue
        if reset is not None and reset <= now:
            expired = True
            continue
        windows.append(dict(usedPercent=used, windowDurationMins=minutes, resetsAt=reset))
    return tuple(windows), expired


def unread_target(chat):
    """Identify an unread reply with no other pending work in its conversation."""
    activity = chat.get("activity") or {}
    if (not activity.get("unread") or activity.get("manual") or chat.get("archived")
            or chat.get("status") not in _FINISHED or chat.get("waiting") or chat.get("saving")
            or chat.get("stopping") or (chat.get("compact") or {}).get("state") == "running"
            or chat.get("queued") or chat.get("steering") or chat.get("paused") or pending_task(chat)
            or not activity.get("turn") or not activity.get("stamp")):
        return None
    return chat["project"], chat["id"], activity["turn"], activity["stamp"]


@dataclass
class _Stop:
    api: Api
    binding: tuple
    after: Optional[int] = None

    def pending(self, s):
        return (self.api is s.api and self.binding == s._binding == s._identity(s.data)
                and (self.after is None or s.state_applied <= self.after))


class _Read:
    """Keep the cancellation handle on the same ticket checked by late callbacks."""

    cancel = None

    def release(self):
        if self.cancel is not None:
            self.cancel()
            self.cancel = None


def _empty():
    return dict(rev=-1, chats=[], projects=[], device="", online={}, channels={},
                queue=[], question=None, turns=[], turnIds=[], earlier=[], latestDone="")


def _peers(result):
    online = result.get("online")
    return online if isinstance(online, dict) else {}


@dataclass(frozen=True)
class DesktopTarget:
    """A selection survives a heartbeat, never a changed device registration."""

    key: str
    origin: tuple
    binding: str
    pinned: bool


def desktop_target(session, key):
    data = session.data
    local = data.get("device")
    if local not in ("mac", "windows") or key == local or key not in ("server", "mac", "windows"):
        return None
    api = getattr(session, "api", None)
    origin = (id(api), getattr(api, "base", ""), getattr(session, "connection_epoch", 0),
              local, data.get("initialProject"), data.get("desktopScope"))
    if key == "server":
        return DesktopTarget(key, origin, "", False)
    pinned = "desktopTargetBinding" in data
    version = data.get("desktopTargetBinding")
    if pinned and (type(version) is not int or version != 1):
        return None
    if not pinned and "pairedDevice" not in data:
        # An old server can predate both pair metadata and the bound wire.
        return DesktopTarget(key, origin, "", False)
    pair = data.get("pairedDevice")
    if (not isinstance(pair, dict) or pair.get("id") != key or not isinstance(pair.get("binding"), str)
            or not re.fullmatch("[0-9a-f]{64}", pair["binding"])):
        return None
    return DesktopTarget(key, origin, pair["binding"], pinned)


def _clear_chat(snapshot):
    snapshot.update(turns=[], earlier=[], turnIds=[], queue=[], question=None, latestDone="")
    snapshot.pop("nearby", None)
    snapshot.pop("after", None)


def _validate_targets(snapshot):
    """A saved editor must map to exactly one project and, if present, chat."""
    projects, chats = {}, set()
    for row in snapshot["projects"]:
        key = row["id"]
        if not isinstance(key, str) or not key or key in projects:
            raise ValueError
        projects[key] = []
    for row in snapshot["chats"]:
        key, archived = row["id"], row["archived"]
        if (not isinstance(key, str) or not key or key in chats or row["project"] not in projects
                or type(archived) not in (bool, int) or archived not in (0, 1)):
            raise ValueError
        chats.add(key)
        projects[row["project"]].append(key)
    return projects


def project_ids(snapshot, index=None):
    """Only a complete, deletion-aware index may retire local project state."""
    if not snapshot.get("defaultProject"):
        return None
    if index is None:
        try:
            index = _validate_targets(snapshot)
        except (KeyError, TypeError, ValueError):
            return None
    projects = snapshot["projects"]
    if (snapshot["defaultProject"] not in index
            or sum(p.get("unscoped") is True for p in projects) != 1):
        return None
    for project in projects:
        if project.get("unscoped") is True:
            continue
        if (not version(project, "delete", project=True) or type(project.get("chatCount")) is not int
                or project["chatCount"] != len(index[project["id"]])):
            return None
    return frozenset(index)


def _history(snapshot, previous, after, *, checkpoint=None):
    """Keep ordinals through gaps. Only completed bodies can survive a resync."""
    tail = snapshot["turns"]
    # A missing state would break the next incremental read before it can
    # dispatch. Reject the whole response while the previous snapshot is intact.
    for rows in (tail, snapshot.get("nearby", [])):
        if not isinstance(rows, list) or any(
                not isinstance(t, dict) or not isinstance(t.get("id"), str) or not t["id"]
                or not isinstance(t.get("state"), str) or not t["state"] for t in rows):
            raise ValueError
    ready = {t["id"]: t for t in previous["turns"] if t["state"] in _FINISHED}
    # A replacement can fall outside both windows during a long disconnect
    # or explicit navigation. Keep its ordinal as a gap until it is reloaded.
    ready.pop(checkpoint, None)
    if after and snapshot.get("after") == after:
        # Everything after the anchor is replaced, including a streaming reply.
        ids = previous["turnIds"]
        prefix = ids[:ids.index(after) + 1]
        latest = next((t["id"] for t in reversed(tail) if t["state"] == "done"),
                      previous["latestDone"])
    else:
        prefix = snapshot.get("earlier", [])
        if not isinstance(prefix, list) or not all(isinstance(key, str) and key for key in prefix):
            raise ValueError
        ready.update((t["id"], t) for t in snapshot.get("nearby", []))
        latest = snapshot.get("latestDone", "")
    ids = prefix + [t["id"] for t in tail]
    if len(ids) != len(set(ids)):
        raise ValueError(tr("重复的消息编号"))
    snapshot.update(turnIds=ids, earlier=[key for key in prefix if key not in ready],
                    turns=[ready[key] for key in prefix if key in ready] + tail,
                    latestDone=latest)
    snapshot.pop("nearby", None)


class Session(QObject):
    """Commit server state atomically. A new local draft can be edited earlier."""

    changed = Signal()
    hosts_changed = Signal()
    host_stats_changed = Signal()
    projects_removed = Signal(object, object)
    profileRefreshChanged = Signal()
    quotaChanged = Signal()
    notice = Signal(str)
    focused = Signal(str)

    def __init__(self, base, parent=None):
        super().__init__(parent)
        from .device_link import Link
        self.api = Api(base, self)
        self.api.link = Link(self.api.base)
        self.api.error.connect(self.notice.emit)
        self.api.unauthorized.connect(self._unauthorized)
        self.data = _empty()
        # A state read started before a write reply may contain an older queue.
        self.state_started = self.state_applied = 0
        self._pending_stops = {}
        self._deletions = ChangeRequests(self._deletion_api)
        self._catalog = {}
        self.connection_epoch = 0
        self.profile = {}
        self.profile_unavailable = False
        self.quota_windows = ()
        self.quota_error = ""
        self._quota_read = self._quota_account = None
        self._quota_after = 0
        self.cid = self.pid = self.focus = ""
        self._focus_event = None
        self.online = self.loading = self.paging = False
        self.authorization_lost = False
        self.transient_disconnect = False
        self.connection_issue = ""
        self._closed = False
        self._started = False
        self._destination = self._unread_match = None
        self.navigation = 0
        self.opened_chat_navigation = 0
        self._new_scene = randrange(len(SCENES))
        self._new_chat = self.missing_project = False
        self._binding = None
        self._read = self._watch = self._profile = self._page = None
        self._cancel_read = None
        self._again = False
        self._delay = 1000
        self._retry = self._timer(self.refresh)
        self._poll = self._timer(self._listen)
        self._watch_grace = self._timer(self._replace_watch)
        self._renew = self._timer(self.refresh_profile)
        self._quota_reset = self._timer(self.refresh_quota)
        self._quota_reset.setTimerType(Qt.TimerType.PreciseTimer)
        self._hosts = HostDirectory(self)

    @property
    def host_origin(self):
        return self._hosts.origin

    @property
    def host_stats_supported(self):
        return self._hosts.stats_supported

    def host_stats_for(self, host):
        return self._hosts.stats_for(host)

    @property
    def host_files_supported(self):
        return self._hosts.files_supported

    def host_file_peer(self, host):
        return self._hosts.file_peer(host)

    def refresh_hosts(self):
        self._hosts.refresh()

    def host_action(self, action, body, done, failed):
        self._hosts.action(action, body, done, failed)

    def _timer(self, callback):
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(callback)
        return timer

    def project(self):
        return next((p for p in self.data["projects"] if p["id"] == self.pid), {})

    def _deletion_api(self):
        if (not self._closed and self.online and not self.authorization_lost and not getattr(self.api, "_closed", False)
                and self._binding and self._binding == self._identity(self.data)):
            return self.api

    def deleting_project(self, pid=None):
        return self._deletions.busy(pid)

    def delete_project(self, project, done, failed):
        """Delete the confirmed snapshot, without retargeting a later navigation."""
        if self._closed:
            return False
        if self.deleting_project():
            failed(tr("正在确认上一次删除"))
            return False
        if self.loading or self.switching_editor or self._deletion_api() is None:
            failed(tr("请等待连接和对话加载完成"))
            return False
        if project_ids(self.data) is None:
            failed(tr("无法核对项目，请刷新并确认 Jarvis 服务器已更新"))
            return False

        def finish(error=None):
            if error is None or getattr(error, "uncertain", False):
                # A state read issued before the write may still contain the project.
                self._read = None
                self._finish_page()
                self._finish_watch()
                self._again = False
            self.refresh()
            if error is None:
                done()
            else:
                failed(str(error))

        return self._deletions.submit(self.data, project, "delete", True, lambda _: finish(), finish,
                                      project=True)

    def chat(self):
        chat = next((c for c in self.data["chats"] if c["id"] == self.cid), {})
        return self.chat_state(chat)

    def chat_state(self, chat):
        """Project a pending stop onto this turn without editing the server snapshot."""
        if self._pending_stops and chat.get("status") == "running":
            key = chat.get("project"), chat.get("id"), chat.get("latestTurn")
            request = self._pending_stops.get(key)
            if request and request.pending(self):
                return dict(chat, stopping=True)
        return chat

    def request_stop(self, pid, cid, tid, *, failure=None):
        """Stop the confirmed turn even if a different conversation is in front."""
        if self._closed:
            return False
        tell = failure or self.notice.emit
        if (not self.online or self.loading or self.authorization_lost or self.switching_editor
                or getattr(self.api, "_closed", False)
                or not self._binding or self._binding != self._identity(self.data)):
            tell(tr("请等对话连接恢复后再停止任务"))
            return False
        key = pid, cid, tid
        chat = next((c for c in self.data["chats"] if c["id"] == cid), {})
        if (not all(isinstance(v, str) and v.strip() for v in key)
                or not any(p["id"] == pid for p in self.data["projects"])
                or chat.get("project") != pid or chat.get("latestTurn") != tid
                or chat.get("status") != "running" or chat.get("archived") or chat.get("saving")
                or (chat.get("compact") or {}).get("state") == "running"):
            tell(tr("任务状态已变化，请确认最新进度"))
            return False
        if self.chat_state(chat).get("stopping"):
            return False
        request = self._pending_stops[key] = _Stop(self.api, self._binding)

        def finish(error=None):
            if (not isValid(self) or self._closed or self._pending_stops.get(key) is not request
                    or request.after is not None or not request.pending(self)):
                return
            status = getattr(error, "status", 0)
            rejected = (not getattr(error, "sent", False)
                        or (400 <= status < 500 and status not in (403, 408, 499)))
            if error is not None and rejected:
                del self._pending_stops[key]
                self.changed.emit()
            else:
                # Reads already in flight may still show the old running turn.
                request.after = self.state_started
            if error is not None and self.online and not self.loading and not self.authorization_lost:
                current = next((c for c in self.data["chats"] if c["id"] == cid), {})
                if (current.get("project") == pid and current.get("latestTurn") == tid
                        and current.get("status") == "running" and not current.get("stopping")):
                    if self.cid == cid:
                        tell(tr("上次停止请求失败（{}）", error) if rejected
                             else tr("上次停止请求未收到确认，请以最新任务状态为准"))
                    elif failure is not None:
                        tell(tr("其他对话的停止请求失败，请核对任务状态") if rejected
                             else tr("其他对话的停止请求未收到确认，请以最新任务状态为准"))
            self.refresh()

        self.api.post("stop", {"id": cid, "expectedTurn": tid}, lambda _: finish(), finish)
        self.changed.emit()
        return True

    def start(self, chat=""):
        if not self._closed and not self._started:
            self._started = True
            if chat:
                self.select(chat)
            else:
                self.refresh()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._hosts.sync()
        self._deletions.close()
        self._pending_stops.clear()
        self._focus_event = None
        self._read = None
        self._finish_watch()
        self._finish_page()
        self._cancel_read = None
        self._retry.stop()
        self._poll.stop()
        self._renew.stop()
        self._clear_quota()
        self._finish_profile()
        self.api.close()

    @property
    def focus_match(self):
        """Local search match or unread stamp during this navigation's signals only."""
        return self._focus_event[1] if self._focus_event else None

    def select(self, cid="", pid="", focus="", *, match=None):
        if self._closed:
            return
        self._navigate(cid or "", pid or self.pid, focus or "", match)

    @property
    def new_chat_project(self):
        """A second click during navigation belongs to the requested project."""
        if self._destination:
            cid, pid, _ = self._destination
            return next((c["project"] for c in self.data["chats"] if c["id"] == cid), pid)
        if self.missing_project:
            ids = [p["id"] for p in self.data["projects"]]
            initial = self.data.get("defaultProject") or self.data.get("initialProject")
            return initial if initial in ids else ids[0] if ids else ""
        return self.pid

    @property
    def switching_editor(self):
        # A transient failure clears loading, but a retry may still switch chats.
        return bool(self._destination and self._destination[:2] != (self.cid, self.pid))

    @property
    def drafting_new(self):
        return self._new_chat and self.loading and not self.switching_editor and not self.authorization_lost

    def current_scene(self):
        """Keep the preview stable until a newly created chat has a server ID."""
        if not self.cid:
            return self._new_scene
        scene = self.chat().get("scene")
        return scene if valid_scene(scene) else 0

    def set_new_scene(self, scene):
        if (self._closed or self.authorization_lost or self.cid or self.switching_editor
                or not valid_scene(scene)):
            return False
        if self._new_scene != scene:
            self._new_scene = scene
            self.changed.emit()
        return True

    def new_chat(self, pid="", *, created=False, reroll=True):
        """Show the project's local editor now. Writes still wait for state."""
        if self._closed or self.authorization_lost:
            return
        if reroll:
            self._new_scene = randrange(len(SCENES))
        pid = pid or self.new_chat_project
        bound = bool(pid and self._binding and self._binding == self._identity(self.data))
        # A successful create can return an ID before the next project list.
        if bound and (created or any(p["id"] == pid for p in self.data["projects"])):
            if created:
                self._catalog.setdefault(pid, [])
            self.pid, self.cid, self.focus = pid, "", ""
            self.data = dict(self.data)
            _clear_chat(self.data)
            self.missing_project = False
        self._navigate("", pid, "", new=bound)

    def _identity(self, state):
        # The write token rotates on restart. Device and workspace do not.
        identity = getattr(self.api, "base", ""), state.get("device"), state.get("initialProject")
        if all(isinstance(v, str) and v for v in identity):
            return identity
        return None

    def _navigate(self, cid, pid, focus, match=None, *, new=False):
        self.navigation += 1
        if new or self._new_chat:
            # Notify the editor even when replacing another pending request.
            self.loading = False
        self._new_chat = new
        self._focus_event = None
        self._destination = cid, pid, focus
        # Preserve the unread target on retry, never the search query.
        self._unread_match = match if match and match[0] == "unread" else None
        # A late reply cannot switch the editor to an earlier destination.
        self._read = None
        self._finish_page()
        self._again = False
        self._read_state(match)

    def refresh(self):
        self._read_state(self._unread_match)

    def _read_state(self, match):
        if self._closed:
            return
        if self._read is not None:
            self._again = True
            return
        # A superseded navigation may still be reading a large response.
        # Release its API slot before issuing the replacement state request.
        if self._cancel_read is not None:
            self._cancel_read()
            self._cancel_read = None
        self._retry.stop()
        ticket = self._read = object()
        target = self._destination
        cid, pid, focus = target or (self.cid, self.pid, "")
        params, after = {}, ""
        checkpoint = mutable_head(self.chat()) if cid and cid == self.cid else None
        if cid:
            params = dict(chat=cid, recent=_PAGE)
            if focus:
                params["focus"] = focus
            elif not target and self.online:
                # A stopped/error body may be a checkpoint. Re-read it until
                # resolved: recovery can replace it in place with the same ID.
                after = next((t["id"] for t in reversed(self.data["turns"])
                              if t["state"] in _FINISHED and t["id"] != checkpoint), "")
                if after:
                    params["after"] = after
            if checkpoint and not after and not focus:
                # Ask for the checkpoint even if it has slipped out of the
                # latest page. This is a read hint, not a UI navigation.
                params["focus"] = checkpoint

        def failed(message):
            if self._read is ticket:
                self._read = self._cancel_read = None
                # Unlike a write, reading state authenticates the device alone.
                # Stay covered across network errors until a fresh state arrives.
                if getattr(message, "status", None) == 403:
                    self.authorization_lost = True
                    message = tr("设备授权已失效，请重新验证")
                self._disconnected(message)

        def received(result):
            if self._read is not ticket:
                # Reject any foreign credentials if a superseded callback still runs.
                if (not self._closed and self._binding and isinstance(result, dict)
                        and self._identity(result) != self._binding and result.get("token")
                        and self.api.token == result["token"]):
                    self.api.invalidate_credentials()
                    self.refresh()
                return
            try:
                snapshot = dict(result)
                snapshot.pop("token", None)
                snapshot.pop("drafts", None)  # Older servers include these in state.
                snapshot["online"] = _peers(snapshot)
                # Once negotiated, missing capability metadata must not turn
                # a bound desktop request into a legacy role-only request.
                if "desktopTargetBinding" in self.data and "desktopTargetBinding" not in snapshot:
                    snapshot["desktopTargetBinding"] = None
                snapshot["channels"] = channels_from(snapshot)
                if type(snapshot["rev"]) is not int:
                    raise ValueError
                identity = self._identity(snapshot)
                binding = self._binding or self._identity(self.data)
                if binding and binding != identity:
                    # Api accepts refreshed credentials before delivering state.
                    # Never use a new workspace's token with the previous editors.
                    self.authorization_lost = True
                    self.api.invalidate_credentials()
                    failed(tr("设备或工作区已变化，请重新连接原服务器，或重启 Jarvis 切换工作区"))
                    return
                index = _validate_targets(snapshot)
                live = project_ids(snapshot, index)
                removed = frozenset(self._catalog.keys() - live) if live and binding else frozenset()
                removed_chats = frozenset(c for p in removed for c in self._catalog[p])
                # A remote archive must not silently replace the focused draft
                # with the project's blank-chat draft. Keep this thread in view
                # until the user restores it or explicitly navigates elsewhere.
                chat = next((c for c in snapshot["chats"]
                             if c["id"] == cid and (cid == self.cid or not c["archived"])), None)
                missing = False
                if chat:
                    _history(snapshot, self.data if cid == self.cid else _empty(), after,
                             checkpoint=checkpoint)
                    project_id = chat["project"]
                else:
                    _clear_chat(snapshot)
                    projects = snapshot["projects"]
                    default = snapshot.get("defaultProject") or next(
                        (p["id"] for p in projects if p["name"] == "Jarvis"), snapshot.get("initialProject"))
                    project_id = (pid if pid in index else default if default in index
                                  else projects[0]["id"] if projects else "")
                    # Only proven deletion retires a draft. For a missing target
                    # on an older server keep its editor available for copying.
                    if pid in removed or cid in removed_chats:
                        project_id = next(p["id"] for p in projects if p.get("unscoped") is True)
                    elif self._new_chat or (not target and not cid and pid and self._binding):
                        project_id = pid
                        missing = pid not in index
            except (ValueError, KeyError, TypeError):
                failed(tr("无法读取对话状态，正在重新连接"))
                return
            if target and chat and not chat.get("archived"):
                # A successful explicit open can revisit the same chat.
                self.opened_chat_navigation = self.navigation
            resuming = not self.online
            self._read = self._cancel_read = self._destination = self._unread_match = None
            self._delay = 1000
            self.authorization_lost = False
            self.transient_disconnect = False
            self.connection_issue = ""
            self.online, self.loading = True, False
            self._binding = identity
            if (self._watch and snapshot["rev"] != self.data["rev"]
                    and not self._watch_grace.isActive()):
                # A healthy long poll should already be waking up. Let its
                # queued reply arrive, but don't wait a socket timeout on an
                # old link. Repeated state updates can't extend this deadline.
                self._watch_grace.start(250)
            self.data = snapshot
            self.api.link.ensure(self.api.token, snapshot.get("desktopScope"))
            # Keep the last complete membership through partial/legacy reads.
            # No messages or draft content need to survive in this index.
            if identity and (live or not self._catalog):
                self._catalog = {p["id"]: index[p["id"]] for p in snapshot["projects"]
                                 if not p.get("unscoped")}
            self.state_applied = serial
            if self._pending_stops:
                running = {(c["project"], c["id"], c.get("latestTurn")) for c in snapshot["chats"]
                           if c.get("status") == "running"}
                self._pending_stops = {k: v for k, v in self._pending_stops.items()
                                       if k in running and v.pending(self)}
            self.cid = cid if chat else ""
            self.pid = project_id
            self.missing_project = missing
            self._new_chat = False
            if not chat:
                self._finish_page()
            # A newer result or task can supersede the clicked inbox item in
            # transit. Open normally, preserving the user's reading position.
            expired = (match and match[0] == "unread" and chat
                       and unread_target(chat) != (pid, cid, focus, match[1]))
            if target or not chat:
                self.focus = focus if not expired and focus in snapshot["turnIds"] else ""
            again, self._again = self._again, False
            matched = focus and (self.pid, self.cid, self.focus) == (pid, cid, focus)
            self._focus_event = ticket, match if matched else None
            try:
                if removed:
                    self.projects_removed.emit(removed, removed_chats)
                self.changed.emit()
                # A slot can start and even finish or cancel another navigation.
                if self._focus_event and self._focus_event[0] is ticket:
                    if not chat and (pid in removed or cid in removed_chats):
                        self.notice.emit(tr("原项目已删除，已切换到「不在项目中工作」"))
                    elif cid and not chat:
                        self.notice.emit(tr("对话已归档或不存在"))
                    elif focus and self.focus:
                        self.focused.emit(self.focus)
                    elif focus and not expired:
                        self.notice.emit(tr("找不到指定的消息，已打开对话"))
            finally:
                self._focus_event = None
            if resuming:
                self.refresh_profile()
            if self._closed or not self.online or self._destination:
                return
            if again and not self._read:
                self.refresh()
            else:
                self._listen()

        if (target or not self._started or self.data["rev"] < 0 or self.authorization_lost) and not self.loading:
            self.loading = True
            self.changed.emit()
        if self._read is ticket:
            self.state_started += 1
            serial = self.state_started
            cancel = self.api.get("state", params, received, failed)
            if self._read is ticket:
                self._cancel_read = cancel

    def _unauthorized(self):
        self.transient_disconnect = False
        if self._closed or self.api._closed or self.authorization_lost:
            return
        # Only refresh credentials. A rejected or unconfirmed write belongs
        # to its initiating control and must never be replayed by this loop.
        if self.online and self._read is None:
            self._disconnected(tr("设备授权已更新，正在重新连接"))
        else:
            self.connection_epoch += 1
            if self.online:
                self.profile_unavailable = True
                self._renew.start(10000)
                self._finish_profile()
            self._clear_quota()

    def _disconnected(self, message):
        self.connection_epoch += 1
        self._focus_event = None
        self.transient_disconnect = bool(getattr(message, "transient", False)
                                         and self.api.token and not self.authorization_lost)
        self.connection_issue = str(message or tr("连接中断，正在重新连接"))
        self.online = self.loading = self._again = False
        if self.profile:
            self.profile_unavailable = True
        self._finish_page()
        self._finish_watch()
        self._poll.stop()
        self._renew.stop()
        self._retry.start(self._delay)
        self._delay = min(10000, self._delay * 2)
        self._clear_quota()
        self._finish_profile()
        if self._closed or self.online:
            return
        self.changed.emit()

    def _finish_watch(self):
        self._watch_grace.stop()
        ticket, self._watch = self._watch, None
        if ticket:
            ticket.release()

    def _replace_watch(self):
        self._finish_watch()
        self._listen()

    def _listen(self):
        if self._closed or not self.online or self._watch or self._read:
            return
        ticket = self._watch = _Read()
        revision = self.data["rev"]
        applied = self.state_applied

        def failed(message):
            if self._watch is ticket:
                self._finish_watch()
                if self._read:
                    return
                if self.state_applied != applied:
                    # A newer state already succeeded while this poll was in
                    # flight. Probe once with the current connection before
                    # treating the old failure as a new outage.
                    self.refresh()
                else:
                    self._disconnected(message)

        def received(result):
            if self._watch is not ticket:
                return
            if not isinstance(result, dict) or type(result.get("rev")) is not int:
                failed(tr("无法同步任务状态，正在重新连接"))
                return
            self._finish_watch()
            if self.data["rev"] == revision:
                # A server restart may reset the revision to a smaller number.
                if result["rev"] != revision:
                    self.refresh()
                    return
                online, channels = _peers(result), channels_from(result)
                paired = result.get("pairedDevice")
                if (online != self.data["online"] or channels != self.data.get("channels", {})
                        or paired != self.data.get("pairedDevice")
                        or ("pairedDevice" in result) != ("pairedDevice" in self.data)):
                    if self.state_applied == applied:
                        self.data = dict(self.data, online=online, channels=channels)
                        if "pairedDevice" in result:
                            self.data["pairedDevice"] = paired
                        else:
                            self.data.pop("pairedDevice", None)
                        self.changed.emit()
                    elif self._read is None:
                        # Heartbeat changes don't advance the chat revision.
                        # Confirm a conflicting poll instead of overwriting
                        # newer state or waiting another full poll interval.
                        self.refresh()
            if self.online and not self._closed:
                self._poll.start(50)

        ticket.cancel = self.api.get("watch", {"rev": revision}, received, failed)

    @property
    def profile_refreshing(self):
        return self._profile is not None

    def _finish_profile(self):
        if self.profile_refreshing:
            ticket, self._profile = self._profile, None
            ticket.release()
            self.profileRefreshChanged.emit()

    def recheck_account(self):
        """Discard in-flight reads even when the same server is paired again."""
        if not self._closed:
            self.profile_unavailable = True
            self._clear_quota()
            self._finish_profile()
            self.refresh_profile()

    def refresh_profile(self):
        if self._closed or self.profile_refreshing or not self.online:
            return
        ticket = self._profile = _Read()

        def receive(result):
            if self._profile is not ticket:
                return
            account = result.get("account") if isinstance(result, dict) else None
            known = isinstance(account, dict) and type(account.get("loggedIn")) is bool
            profile = self.profile
            if known:
                profile = result
            elif isinstance(result, dict) and "account" not in result and isinstance(result.get("models"), list):
                # A models-only response must not sign the user out.
                profile = dict(self.profile, models=result["models"])
            self._renew.start(180000 if known and profile.get("models") else 10000)
            changed = self.profile_unavailable != (not known) or self.profile != profile
            if changed:
                self.profile, self.profile_unavailable = profile, not known
            self._finish_profile()
            self.refresh_quota()
            if changed and not self._closed:
                self.changed.emit()

        # A slot may disconnect or close the session before dispatch.
        self.profileRefreshChanged.emit()
        if self._profile is ticket:
            ticket.cancel = self.api.get("profile", {}, receive, lambda message: receive(None))

    @property
    def quota_loading(self):
        return self._quota_read is not None

    def _quota_scope(self):
        account = self.profile.get("account")
        if (self._closed or not self.online or self.authorization_lost or self.profile_unavailable
                or not isinstance(account, dict) or account.get("loggedIn") is not True
                or self._binding != self._identity(self.data)):
            return None
        return self.api, self.connection_epoch, self._binding, dict(account)

    def _clear_quota(self):
        if self._quota_account is not None:
            self._quota_reset.stop()
            self._quota_read = self._quota_account = None
            self._quota_after = 0
            self.quota_windows, self.quota_error = (), ""
            if not self._closed:
                self.quotaChanged.emit()

    def refresh_quota(self):
        """Share a single limits read between the sidebar and account details."""
        scope = self._quota_scope()
        if scope is None:
            self._clear_quota()
            return
        if self._quota_account != scope:
            self._quota_reset.stop()
            self._quota_account, self._quota_read = scope, None
            self._quota_after, self.quota_windows = 0, ()
        if any(w["resetsAt"] is not None and w["resetsAt"] <= time.time() for w in self.quota_windows):
            self._quota_after, self.quota_windows = 0, ()
            if self.quota_loading:
                self.quotaChanged.emit()
                return
        if self.quota_loading or time.monotonic() < self._quota_after:
            return
        ticket = self._quota_read = object()
        self.quota_error = ""

        def receive(result):
            if not isValid(self) or self._quota_read is not ticket:
                return
            if scope != self._quota_scope():
                self._clear_quota()
                return
            self._quota_read = None
            rows = result.get("windows") if isinstance(result, dict) else None
            now = time.time()
            self.quota_windows, expired = _quota_windows(rows, now)
            self._quota_after = time.monotonic() + (60 if self.quota_windows else 8)
            if not self.quota_windows:
                self.quota_error = "暂未提供账号额度" if rows == [] else "暂时无法读取账号额度"
            self._quota_reset.stop()
            delays = [w["resetsAt"] - now for w in self.quota_windows if w["resetsAt"] is not None]
            if expired:
                # The server can still be serving a pre-reset snapshot for one minute.
                delays.append(61)
            if delays:
                self._quota_reset.start(min(86400000, int(min(delays) * 1000) + 1))
            self.quotaChanged.emit()

        self.quotaChanged.emit()
        if self._quota_read is ticket:
            self.api.get("limits", {}, receive, lambda _: receive(None))

    def _finish_page(self):
        ticket, self._page = self._page, None
        self.paging = False
        if ticket:
            ticket.release()

    def load_older(self, turn_id=""):
        """Read a single missing run without overwriting newer live messages."""
        if (self._closed or self.paging or not self.online or self.loading
                or not self.cid or not self.data["earlier"]):
            return
        cid = self.cid
        ids = self.data["turnIds"]
        missing = set(self.data["earlier"])
        if turn_id and turn_id not in missing:
            return
        end = ids.index(turn_id or self.data["earlier"][-1])
        start = end
        while start > 0 and end - start + 1 < _PAGE and ids[start - 1] in missing:
            start -= 1
        while end + 1 < len(ids) and end - start + 1 < _PAGE and ids[end + 1] in missing:
            end += 1
        wanted = ids[start:end + 1]
        ticket = self._page = _Read()
        self.paging = True
        self.changed.emit()

        def finish(error=""):
            if self._page is ticket:
                self._finish_page()
                self.changed.emit()
                if error:
                    self.notice.emit(error)

        def receive(result):
            if self._page is not ticket:
                return
            order = self.data["turnIds"]
            try:
                rows = result["turns"]
                if (result["chat"] != cid or self.cid != cid
                        or order[start:end + 1] != wanted
                        or [row["id"] for row in rows] != wanted
                        or any(row["state"] not in _FINISHED for row in rows)):
                    raise ValueError
                bodies = {row["id"]: row for row in rows}
                bodies.update((row["id"], row) for row in self.data["turns"])
                self.data = dict(self.data, turns=[bodies[t] for t in order if t in bodies],
                                 earlier=[t for t in order if t not in bodies])
            except (TypeError, KeyError, ValueError):
                finish(tr("历史消息已改变，请重新加载"))
                return
            finish()

        if self._page is ticket:
            ticket.cancel = self.api.get("turns", dict(chat=cid, first=wanted[0], last=wanted[-1]), receive, finish)
