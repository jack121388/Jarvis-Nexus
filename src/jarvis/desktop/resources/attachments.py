"""Copy an explicit device selection into the current, editable chat draft."""
from __future__ import annotations

from shiboken6 import isValid

from ...resources.protocol import ROLES, ResourceError, pinned
from ..chat.attachments import _LIMIT_MSG, prepare_attachment
from ..chat.media import _name
from ..i18n import tr
from .browser_data import absolute, display, parse_drop, path_module, same_path, validate_entry
from .browser_view import FileView
from .labels import error_text


_CHUNK = 1 << 20


def resource_drop(composer, event, commit):
    """The native MIME payload alone cannot authorize reading a device path."""
    source = event.source()
    if not isinstance(source, FileView) or not isValid(source) or not source.dragging:
        return False
    pane = source.pane
    hub = getattr(composer.w, "resource_hub", None)
    context, versions = source.dragging
    if (not hub or pane.hub is not hub or hub.window.compose is not composer or pane.view is not source
            or not pane.current(context) or not pane.ready() or not composer.attachment_context()):
        return False
    paths, role = list(versions), pane.role
    if parse_drop(event.mimeData(), hub.role) != (role, paths):
        return False
    return not commit or hub.attach(role, paths, versions=versions)


def _read(call, role, item, stop):
    # Even an empty file needs one version-checked read before acceptance.
    size = item["size"]
    parts = []
    for offset in range(0, max(1, size), _CHUNK):
        if stop.is_set():
            raise ResourceError("cancelled")
        count = min(_CHUNK, size - offset)
        params = dict(path=item["path"], version=item["version"], offset=offset, limit=max(1, count))
        reply, data = call(role, "files.read", params)
        if (not isinstance(reply, dict) or type(reply.get("offset")) is not int
                or reply["offset"] != offset or reply.get("eof") is not (offset + count == size)
                or not isinstance(data, bytes) or len(data) != count):
            raise ResourceError("changed")
        parts.append(data)
    if stop.is_set():
        raise ResourceError("cancelled")
    return prepare_attachment(item["name"], b"".join(parts))


def _prepare(call, role, paths, versions, remaining, stop):
    # Preflight the entire batch before downloading a single byte.
    items = []
    for path in paths:
        if stop.is_set():
            raise ResourceError("cancelled")
        entry, data = call(role, "files.stat", {"path": path})
        item = validate_entry(entry)
        if data or not same_path(path, item["path"]) or (versions and versions[path] != item["version"]):
            raise ResourceError("changed")
        if item["kind"] != "file":
            raise ResourceError("not_file")
        name = item["name"]
        if name != path_module(path).basename(item["path"]) or display(name) != name:
            raise ResourceError("invalid_name")
        try:
            _name(name)
        except ValueError:
            raise ResourceError("invalid_name") from None
        remaining -= item["size"]
        if remaining < 0:
            raise ResourceError("too_large")
        items.append(dict(item, path=path))
    return [_read(call, role, item, stop) for item in items]


def _failure(code):
    if code == "too_large":
        return tr(_LIMIT_MSG)
    if code == "not_file":
        return tr("附件只支持普通文件，请勿选择文件夹或链接")
    if code == "invalid_name":
        return tr("文件名过长或包含不支持的字符，请改名后重试")
    return tr("未添加附件，{}", error_text(code))


def attach(hub, role, paths, *, version="", versions=None):
    """Schedule one atomic batch. Local device selections use the same pinned RPC path."""
    window = hub.window
    composer = window.compose
    if window.resource_hub is not hub or not composer.attachment_context():
        hub.notify(tr("请先打开可编辑的对话"))
        return False
    bar = composer.attachments
    slots, remaining = bar.capacity()
    if role not in ROLES or not isinstance(paths, (list, tuple)) or not paths:
        hub.notify(_failure("invalid"))
        return False
    if len(paths) > slots:
        hub.notify(tr(_LIMIT_MSG))
        return False
    paths = tuple(paths)
    if (not all(absolute(path) for path in paths) or len(set(paths)) != len(paths)
            or not isinstance(version, str) or version and (len(paths) != 1 or versions is not None)):
        hub.notify(_failure("invalid"))
        return False
    if version:
        versions = {paths[0]: version}
    if versions is not None and (not isinstance(versions, dict) or versions.keys() != set(paths)
                                 or not all(isinstance(v, str) and 0 < len(v) <= 1024
                                            for v in versions.values())):
        hub.notify(_failure("invalid"))
        return False
    expected = dict(versions or {})
    binding = hub.binding(role)
    if not binding:
        hub.notify(_failure("offline"))
        return False
    request = composer.begin_attachment_read()
    if not request:
        hub.notify(tr("正在读取附件，请稍后再试"))
        return False
    context, stop = request
    call = hub.call

    def work():
        # Also check the identity captured before the composer updated its UI.
        with pinned({role: binding}):
            return _prepare(call, role, paths, expected, remaining, stop)

    def finish(prepared, code=""):
        if not composer.end_attachment_read(stop) or stop.is_set():
            return
        if (window.resource_hub is not hub or window.compose is not composer
                or context != composer.attachment_context()):
            hub.notify(tr("当前草稿已更改，未添加附件"))
        elif binding != hub.binding(role):
            hub.notify(_failure("changed"))
        elif code:
            hub.notify(_failure(code))
        elif bar.add_prepared(prepared):
            hub.notify(tr("附件已添加到当前草稿"))

    hub.submit(composer, work, finish, lambda code: finish(None, code))
    return True
