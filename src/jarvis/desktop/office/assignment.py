"""Address the current draft and copy explicitly dropped files into it."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import stat

from PySide6.QtCore import Qt
from PySide6.QtGui import QTextCursor

from ...agent_names import clean_name, clean_names, name_key
from ...resources.protocol import ResourceError, pinned, valid_binding
from ..chat.attachments import _LIMIT_MSG, prepare_attachment
from ..chat.composer import _text_issue
from ..chat.media import _name
from ..i18n import tr
from ..remote.access import scope_of
from ..resources.attachments import _failure, _prepare, resource_drop
from ..resources.browser_data import MIME, display, parse_drop
from ..shell.devices import device_status
from .model import _caption, _public


def identity(w):
    s = w.s
    token = s.api.token
    if (w._closed or w._locked or s._closed or s.authorization_lost or not s.online
            or s.api._closed or not isinstance(token, str) or not token
            or not s._binding or s._binding != s._identity(s.data)):
        return None
    return (s.api, s._binding, s.connection_epoch, s.data.get("desktopScope"), sha256(token.encode()).digest())


def worker(w, key, *, active=False):
    s, feed = w.s, w.agents.feed
    if (not key or not s.cid or feed.s is not s or not feed.available or feed.error
            or hasattr(feed, "current") and not feed.current(s)):
        return None
    for row in feed.agents:
        if row["chat"] != s.cid or row["id"] != key or not _public(row):
            continue
        turn = next((t for t in reversed(s.data["turns"]) if t["id"] == row["turn"]), None)
        if turn and (not _public(turn) or turn.get("chat", s.cid) != s.cid):
            return None
        if not active or (turn and turn.get("state") == "running" and s.chat().get("status") == "running"
                          and row["turn"] == s.chat().get("latestTurn")
                          and row["status"] in ("pending", "running", "waiting")):
            return row
    return None


def _editor(w):
    s, c = w.s, w.compose
    auth = identity(w)
    if (not auth or s.loading or s.switching_editor or s.missing_project or not s.pid
            or c._key != (s.pid, s.cid) or c._restoring or c._cancelling or c._resource_read
            or c.input.composing or c.input.isReadOnly() or not c.input.isEnabled()
            or not c.attachments.isEnabled() or c.delivery.busy or c.delivery.uncertain):
        return None
    chat = s.chat()
    if (not s.project() or s.deleting_project(s.pid)
            or s.cid and (chat.get("project") != s.pid or chat.get("archived"))):
        return None
    doc = c.input.document()
    return (auth, c.attachments.draft_context(), doc, doc.revision(), chat.get("latestTurn"),
            s.data.get("employeeRevision"))


def _roster(s):
    data = s.data.get("agentNames")
    if isinstance(data, dict):
        try:
            return {name_key(name): name for name in clean_names(data.get("names"))}
        except ValueError:
            pass
    return {}


def _label(row):
    # The server generates a display fallback from a worker ID. Keep the
    # identifier out of messages, including when targeting a temporary worker.
    if not row.get("alias") and row["name"] == "子 Agent " + row["id"][:6]:
        return tr("子 Agent")
    return _caption(row["name"])


def _recipient(w, key):
    if not key:
        return "", False
    row = worker(w, key, active=True)
    if not row:
        return None
    try:
        name = clean_name(_label(row))
    except ValueError:
        return None
    registered = _roster(w.s).get(name_key(name))
    # A temporary display name is not a durable employee identity. Do not
    # translate it into an @mention, especially after a roster change.
    if row.get("alias") == name and registered:
        if "employeeIds" in w.s.data:
            # A deleted employee's name can be reused while the old task runs.
            ids = w.s.data["employeeIds"]
            current = ids.get(registered) if isinstance(ids, dict) else None
            if (not isinstance(current, str) or not re.fullmatch("[0-9a-f]{32}", current)
                    or current != row.get("employeeId")):
                return None
        return registered, True
    if registered or row.get("alias"):
        return None
    if any(other["id"] != key and other["chat"] == row["chat"] and other["turn"] == row["turn"]
           and other["status"] in ("pending", "running", "waiting") and _public(other)
           and name_key(_label(other)) == name_key(name) for other in w.agents.feed.agents):
        return None
    return name, False


def _mention(line):
    # Match the server's employee router, including fullwidth and small @.
    key = name_key(line)
    return key[1:].strip() if key.startswith("@") else ""


def _prefix(w, recipient):
    name, regular = recipient
    text = w.compose.text()
    header = text.partition("\n")[0]
    first = header.strip()
    if regular:
        line = "@" + name
    elif name:
        line = tr("请将附件交给「{}」处理。", name)
    else:
        line = ""
    mention = _mention(header)
    # Scheduling reads 8192 raw characters. A cutoff inside a name could
    # address a different employee from the one visible in the draft.
    if len(header) > 8192 and (routed := _mention(header[:8192])) != mention:
        roster = _roster(w.s)
        if routed in roster or mention in roster:
            w.notify(tr("草稿首行过长，无法确认收件人。请将 @姓名 单独写在第一行。"))
            return None
    if first == line or (regular and mention == name_key(name)):
        return ""
    start, marker, end = tr("请将附件交给「{}」处理。").partition("{}")
    if (mention in _roster(w.s)
            or (marker and (start or end) and first.startswith(start) and first.endswith(end))):
        w.notify(tr("草稿已指定其他员工，请先确认收件人"))
        return None
    insertion = line + "\n" if line else ""
    issue = _text_issue(insertion, len(text))
    if issue:
        w.notify(issue)
        return None
    return insertion


def _insert(c, prefix, *, focus=True):
    # Keep the user's text, selection, undo history, references and device.
    if prefix:
        cursor = QTextCursor(c.input.document())
        cursor.beginEditBlock()
        cursor.insertText(prefix)
        cursor.endEditBlock()
        c.input.split_typing()
    c.dismiss()
    if focus:
        c.focus_input()


def address(window, name):
    """Explicit employee-profile action. Never submit or change send mode."""
    if not _editor(window):
        window.notify(tr("请先打开可编辑的对话"))
        return False
    match = _roster(window.s).get(name_key(_caption(name)))
    if not match:
        window.notify(tr("员工信息已变化，请重新选择"))
        return False
    prefix = _prefix(window, (match, True))
    if prefix is None:
        return False
    _insert(window.compose, prefix)
    return True


@dataclass(frozen=True, repr=False)
class _Drop:
    editor: tuple
    paths: tuple
    remote: tuple = ()


def _grant(w, hub, role):
    if hub is not w.resource_hub or hub._closed or hub.window is not w:
        return None
    if role not in (hub.role, "server"):
        pair = w.s.data.get("pairedDevice")
        if (not isinstance(pair, dict) or pair.get("id") != role
                or not hub._paired or pair.get("binding") != hub._paired):
            return None
    access = w.s.data.get("resources")
    options = access.get(role) if isinstance(access, dict) else None
    if (hub.host.enabled and hub.transport is getattr(getattr(w.s.api, "link", None), "resources", None)
            and hub.scope and hub.scope == scope_of(w.s.data) and hub.role == w.s.data["device"]
            and w.remote.sharing_enabled and not w.remote.revocation_pending
            and device_status(w.s, role)[0] and isinstance(options, list)
            and "files" in options and "files" in hub.features(role)
            and valid_binding(binding := hub.binding(role))):
        return binding, hub.host.epoch
    return None


def drop_snapshot(w, event):
    """Validate the native drag at entry and release. Do not retain Qt events."""
    if not (event.possibleActions() & Qt.CopyAction and (editor := _editor(w))):
        return None
    mime = event.mimeData()
    if mime.hasFormat(MIME):
        # No fallback to the native URLs also offered by the device browser.
        if not resource_drop(w.compose, event, False):
            return None
        source = event.source()
        role, paths = source.pane.role, tuple(source.dragging[1])
        hub = w.resource_hub
        grant = _grant(w, hub, role)
        if grant:
            return _Drop(editor, paths, (hub, role, grant, tuple(source.dragging[1].items())))
    elif event.source() is None and mime.hasUrls():
        parsed = parse_drop(mime, w.s.data["device"])
        if (parsed and all(not url.authority() and not url.hasQuery() and not url.hasFragment()
                           for url in mime.urls())):
            paths = tuple(parsed[1])
            if all(Path(path).is_absolute() for path in paths):
                return _Drop(editor, paths)
    return None


def _version(st):
    # Windows can report different ctime fields via path and file handle.
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _local(paths, remaining):
    batch = []
    for value in paths:
        path = Path(value)
        name = _name(path.name)
        if display(name) != name or (os.name == "nt" and ":" in value[2:]):
            raise ResourceError("invalid_name")
        st = path.lstat()
        if (not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ResourceError("not_file")
        remaining -= st.st_size
        if remaining < 0:
            raise ResourceError("too_large")
        with path.open("rb") as handle:
            before = os.fstat(handle.fileno())
            if _version(before) != _version(st):
                raise OSError
            data = handle.read(st.st_size + 1)
            after = os.fstat(handle.fileno())
            if (len(data) != st.st_size or _version(after) != _version(before)
                    or after.st_ctime_ns != before.st_ctime_ns):
                raise OSError
        batch.append(prepare_attachment(name, data))
    return batch


class Assignments:
    def __init__(self, window):
        self.w = window
        self._read = None
        self._closed = False

    def shutdown(self):
        self._closed = True
        if self._read:
            self._read.set()
            self.w.compose.end_attachment_read(self._read)
            self._read = None

    def snapshot(self, event):
        if not self._closed and self.w._office and self.w.office.isEnabled():
            return drop_snapshot(self.w, event)

    def drop(self, key, drop):
        w, c = self.w, self.w.compose
        if self._closed or not isinstance(drop, _Drop):
            return
        if drop.editor != _editor(w):
            return w.notify(tr("当前草稿已更改，未添加附件"))
        target = _recipient(w, key)
        if target is None:
            return w.notify(tr("员工信息已变化，请重新选择"))
        prefix = _prefix(w, target)
        if prefix is None:
            return
        slots, remaining = c.attachments.capacity()
        if len(drop.paths) > slots:
            return w.notify(tr(_LIMIT_MSG))

        def commit(prepared):
            if drop.editor != _editor(w):
                return w.notify(tr("当前草稿已更改，未添加附件"))
            if target != _recipient(w, key):
                return w.notify(tr("员工信息已变化，请重新选择"))
            if c.attachments.add_prepared(prepared):
                # Never steal Return from a different control after a slow read.
                _insert(c, prefix, focus=not drop.remote)
                w.notify(tr("附件已添加到当前草稿"))

        if not drop.remote:
            try:
                prepared = _local(drop.paths, remaining)
            except (OSError, OverflowError):
                return w.notify(tr("无法读取附件，请检查文件是否存在并允许访问"))
            except ValueError:
                return w.notify(_failure("invalid_name"))
            except ResourceError as exc:
                return w.notify(_failure(exc.code))
            return commit(prepared)

        hub, role, grant, versions = drop.remote
        if grant != _grant(w, hub, role):
            return w.notify(_failure("changed"))
        request = c.begin_attachment_read()
        if not request:
            return w.notify(tr("正在读取附件，请稍后再试"))
        context, stop = request
        self._read = stop

        def work():
            with pinned({role: grant[0]}):
                return _prepare(hub.call, role, drop.paths, dict(versions), remaining, stop)

        def finish(prepared, code=""):
            if self._closed or self._read is not stop:
                return
            self._read = None
            if not c.end_attachment_read(stop) or stop.is_set():
                return
            if context != c.attachment_context() or w.compose is not c:
                return w.notify(tr("当前草稿已更改，未添加附件"))
            if grant != _grant(w, hub, role):
                return w.notify(_failure("changed"))
            if code:
                return w.notify(_failure(code))
            commit(prepared)

        hub.submit(c, work, finish, lambda code: finish(None, code))
