"""One watch-driven read for the visible agent list and its selected detail."""

import re
from contextlib import suppress

from PySide6.QtCore import QObject, QTimer, Signal
from shiboken6 import isValid

from ...agent_names import MAX_AVATAR, OCCUPATIONS, clean_name
from ..i18n import tr


_ID = re.compile("[0-9a-f]{32}")
_STATES = ("pending", "running", "waiting", "done", "error", "stopped", "unknown")
_KINDS = ("task", "message", "tool", "status", "result")
_FIELDS = ("chat", "turn", "id", "parentId", "name", "role", "model", "task", "status", "activity")


def _revision(data):
    rev = data.get("rev") if isinstance(data, dict) else None
    if type(rev) is int or isinstance(rev, str) and rev:
        return rev


def _origin(session):
    api = getattr(session, "api", None)
    identity = (getattr(api, "base", ""), session.data.get("device"),
                session.data.get("initialProject"), session.data.get("desktopScope"))
    return api, identity, getattr(session, "_binding", None)


def _row(data):
    row = {k: data[k] for k in _FIELDS}
    timestamp = data["updated"]
    if (data.get("isSecret", False) is not False or data.get("moderation")
            or data.get("hidden") or data.get("isHidden") or data.get("private") or data.get("isPrivate")
            or data.get("visibility") in ("private", "hidden", "secret", "internal")
            or not all(isinstance(v, str) for v in row.values())
            or not all(_ID.fullmatch(row[k]) for k in ("chat", "turn", "id"))
            or row["parentId"] and not _ID.fullmatch(row["parentId"])
            or row["status"] not in _STATES or type(timestamp) not in (float, int)
            or not 0 <= timestamp <= 253402300799):
        raise ValueError
    row["updated"] = timestamp
    # The server publishes roster names in the ordinary name field too, so
    # older clients and the office always show the same worker identity.
    alias = data.get("alias")
    if alias and alias == row["name"]:
        with suppress(ValueError):
            row["alias"] = row["name"] = clean_name(alias)
    # Only accept the public appearance assigned to this alias. A device
    # preference is not evidence that the worker actually ran a tool there.
    employee = data.get("employeeId")
    if "alias" in row and isinstance(employee, str) and _ID.fullmatch(employee):
        row["employeeId"] = employee
        avatar = data.get("avatar")
        if type(avatar) is int and 0 <= avatar <= MAX_AVATAR:
            row["avatar"] = avatar
        if data.get("occupation") in OCCUPATIONS:
            row["occupation"] = data["occupation"]
        if data.get("preferredDevice") in ("auto", "server", "windows", "mac"):
            row["preferredDevice"] = data["preferredDevice"]
    started = data.get("started")
    if type(started) in (float, int) and 0 < started <= timestamp:
        row["started"] = started
    # Office hints are optional. Older servers and responses with malformed
    # hints still provide the ordinary list and detail.
    device = data.get("device")
    if isinstance(device, str) and 0 < len(device) <= 64 and device.isprintable():
        row["device"] = device
    peer, at = data.get("peer"), data.get("peerAt")
    if (isinstance(peer, str) and (peer == "boss" or _ID.fullmatch(peer))
            and peer != row["id"] and type(at) in (float, int) and 0 < at <= timestamp):
        row.update(peer=peer, peerAt=at)
        report = data.get("report")
        if row["status"] == "done" and isinstance(report, str) and len(report) <= 512 and report.strip():
            row["report"] = report
    elif row["status"] == "done" and not row["parentId"] and not peer:
        preview = data.get("completionPreview")
        if (isinstance(preview, str) and len(preview) <= 512 and preview.strip()
                and "\x00" not in preview and len(preview.splitlines()) == 1):
            row["completionPreview"] = preview
    return row


def _snapshot(data, key):
    if (_revision(data) is None or type(data["more"]) is not bool
            or not isinstance(data["agents"], list)):
        raise ValueError
    rows = tuple(_row(item) for item in data["agents"])
    if len({(r["chat"], r["id"]) for r in rows}) != len(rows):
        raise ValueError
    detail = data["agent"]
    if detail is not None:
        item = _row(detail)
        if ((item["chat"], item["id"]) != key or not isinstance(detail["result"], str)
                or not isinstance(detail["events"], list) or len(detail["events"]) > 40):
            raise ValueError
        events = []
        for event in detail["events"]:
            if (event["kind"] not in _KINDS or event["status"] not in _STATES
                    or not isinstance(event["text"], str)):
                raise ValueError
            events.append({k: event[k] for k in ("kind", "text", "status")})
        detail = dict(item, result=detail["result"], events=events)
    completed = data.get("completed")
    if type(completed) is not int or not 0 <= completed < 2**53:
        completed = None
    return rows, detail, data["more"], completed


class AgentFeed(QObject):
    changed = Signal()
    cleared = Signal()

    def __init__(self, session, parent=None):
        super().__init__(parent)
        self.s = session
        self.agents, self.agent, self.more, self.completed = (), None, False, None
        self.available = self.ready = self._visible = False
        self.error = ""
        self.generation = 0
        self._scope = self._key = self._read = None
        self._seen = ()
        self._delay = 1000
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._fetch)
        if hasattr(session, "projects_removed"):
            session.projects_removed.connect(self._projects_removed)
        if hasattr(session, "changed"):
            session.changed.connect(self.refresh)

    def _projects_removed(self, projects, chats):
        # An old /agents response may already be queued in the UI thread.
        # Retain unrelated tabs and refetch their totals on Session.changed.
        self._timer.stop()
        self._read, self._seen, self._delay = None, (), 1000
        self.agents = tuple(a for a in self.agents if a["chat"] not in chats)
        self.ready, self.more, self.completed = False, False, None
        if self._key and self._key[0] in chats:
            self._key = self.agent = None
        self.changed.emit()

    @property
    def loading(self):
        return self._visible and self._read is not None

    def current(self, session):
        """Session.changed can reach a consumer before this feed has reset."""
        if self.s is not session or not self.available or self.error:
            return False
        return self._scope == (_origin(session), getattr(session, "connection_epoch", 0), "")

    def set_visible(self, visible):
        self._visible = visible
        if not visible:
            self._timer.stop()
        else:
            self.refresh()

    def select(self, chat="", id=""):
        key = (chat, id) if chat or id else None
        if key and not all(isinstance(k, str) and _ID.fullmatch(k) for k in key):
            return
        if key != self._key:
            self._timer.stop()
            self._key, self.agent = key, None
            self.ready = bool(self._seen) and key is None
            if self.available:
                self.error = ""
            self._delay = 1000
            self.changed.emit()
        self.refresh()

    def retry(self):
        self._timer.stop()
        self._fetch()

    def _sync(self):
        # The list spans chats. Only switching the device or workspace invalidates
        # open tabs. A temporary disconnect keeps the selected key for reconnect.
        if not isValid(self):
            return False
        s = self.s
        origin = _origin(s)
        api, _, binding = origin
        rev = _revision(s.data.get("subagents"))
        issue = ""
        revoked = getattr(s, "authorization_lost", False)
        if (revoked
                or binding and hasattr(s, "_identity") and binding != s._identity(s.data)):
            issue = tr("请重新验证设备连接")
        elif (not getattr(s, "online", False) or api is None or getattr(s, "_closed", False)
              or getattr(api, "_closed", False)):
            issue = tr("连接服务器后可查看子 Agent")
        elif rev is None:
            issue = tr("请升级服务器以查看子 Agent")
        scope = origin, getattr(s, "connection_epoch", 0), issue
        if self._scope != scope:
            self.generation += 1
            reset = self._scope is not None and (self._scope[0] != origin or revoked)
            self._scope = scope
            self._timer.stop()
            self._read, self._seen, self._delay = None, (), 1000
            self.agents, self.agent, self.more, self.completed = (), None, False, None
            self.available, self.error, self.ready = not issue, issue, False
            if reset:
                self._key = None
                self.cleared.emit()
            if isValid(self):
                self.changed.emit()
        return isValid(self) and self.available and self._visible

    def refresh(self):
        if not self._sync() or self._read or self._timer.isActive():
            return
        if not self.ready or self.error:
            self._fetch()
        elif _revision(self.s.data["subagents"]) not in self._seen:
            # Do not restart this timer when a burst of tool events arrives.
            self._timer.start(120)

    def _fetch(self):
        if not self._sync() or self._read:
            return
        key, rev = self._key, _revision(self.s.data["subagents"])
        params = dict(chat=key[0], id=key[1]) if key else {}
        ticket = self._read = object()

        def finish(data):
            if not isValid(self) or self._read is not ticket:
                return
            visible = self._sync()
            if self._read is not ticket:
                if visible:
                    self.refresh()
                return
            self._read = None
            if not visible:
                return
            if self._key is not key:
                self.changed.emit()
                self.refresh()
                return
            current = _revision(self.s.data["subagents"])
            try:
                self.agents, self.agent, self.more, self.completed = _snapshot(data, key)
            except (KeyError, TypeError, ValueError):
                self.error = tr("暂时无法读取子 Agent，请稍后重试")
                self._timer.start(self._delay)
                self._delay = min(30000, self._delay * 2)
            else:
                # Reads are serialized. Show each snapshot, then catch up with
                # watch if it advanced during the read. Waiting for a quiet
                # revision would starve the view under continuous activity.
                self._seen = rev, data["rev"]
                self.ready, self.error, self._delay = True, "", 1000
                if current not in self._seen:
                    self._timer.start(120)
            self.changed.emit()

        if not self.ready or self.error:
            self.changed.emit()
        if self._sync() and self._read is ticket and self._key is key:
            self.s.api.get("agents", params, finish, lambda _: finish(None))
        elif isValid(self) and self._read is ticket:
            self._read = None
            self.refresh()
