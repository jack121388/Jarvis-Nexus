"""Submit the version the user saw. Resolve a lost response without replaying a write."""
import re
from uuid import uuid4

from PySide6.QtCore import QTimer

from ..i18n import tr
from ..office.scenes import valid_scene
from .transport import RequestError


_VERSION = re.compile("[0-9a-f]{32}")
_RECHECK_MS = (350, 1000)


def supports_scene(snapshot):
    capability = snapshot.get("sceneVersion")
    return type(capability) is int and capability == 1


def version(record, field, *, project=False):
    if not isinstance(record, dict):
        return ""
    if project:
        stamp = {"pinned": record.get("pinVersion"), "delete": record.get("deleteVersion")}.get(field)
    else:
        stamps = record.get("versions")
        stamp = stamps.get(field) if isinstance(stamps, dict) else None
    return stamp if isinstance(stamp, str) and _VERSION.fullmatch(stamp) else ""


def _error(reason, uncertain=False):
    message = tr("未能确认操作结果，请先核对最新状态") if uncertain else str(reason)
    error = RequestError(message, getattr(reason, "status", 0), getattr(reason, "sent", uncertain))
    error.uncertain = uncertain
    return error


def _request(snapshot, record, field, value, project):
    if project and field == "delete":
        pid = record["id"]
        current = next((p for p in snapshot["projects"] if p["id"] == pid), None)
        stamp = version(record, field, project=True)
        if value is not True or not _VERSION.fullmatch(pid) or record.get("unscoped"):
            raise ValueError(tr("不能删除此项目"))
        if not stamp:
            raise ValueError(tr("请先升级 Jarvis 服务器后再删除项目"))
        if (not current or current.get("unscoped") or current["name"] != record.get("name")
                or current.get("chatCount") != record.get("chatCount")
                or current.get("deleteVersion") != stamp):
            raise ValueError(tr("项目或对话已变化，请重新确认"))
        return "project/delete", dict(project=pid, expectedVersion=stamp, requestId=uuid4().hex)

    fields = ("pinned",) if project else ("title", "pinned", "archived", "scene")
    if field not in fields:
        raise ValueError(tr("无法识别此操作"))
    if field == "title":
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 96:
            raise ValueError(tr("请输入 1 到 96 个字的对话名称"))
    elif field == "scene":
        if not valid_scene(value):
            raise ValueError(tr("请选择有效的办公室场景"))
        if not supports_scene(snapshot) or not version(record, field):
            raise ValueError(tr("请先升级 Jarvis 服务器以切换场景"))
    elif type(value) is not bool:
        raise ValueError(tr("操作参数无效"))
    body = {"project" if project else "id": record["id"], field: value}
    # Legacy requests are allowed only for snapshots with no version information.
    # Never substitute a freshly loaded stamp for the one in an open menu.
    if "changes" not in snapshot and ("pinVersion" if project else "versions") not in record:
        return ("project/pin" if project else "chat"), body
    stamp = version(record, field, project=project)
    capability = snapshot.get("changes", 1)
    if not stamp or type(capability) is not int or capability != 1:
        raise ValueError(tr("无法核对操作版本，请刷新后重试"))
    body.update(expectedVersion=stamp, requestId=uuid4().hex)
    if field == "archived":
        body["expectedTurn"] = record.get("latestTurn") or ""
    return "change", body


class ChangeRequests:
    """Serialize edits per resource. connected_api returns a usable transport or None."""

    def __init__(self, connected_api):
        self._connected_api = connected_api
        self._pending = {}

    def busy(self, key=None):
        return bool(self._pending) if key is None else key in self._pending

    def close(self):
        """Detach all callbacks. An edit already accepted by the server still stands."""
        self._pending.clear()
        self._connected_api = None

    def submit(self, snapshot, record, field, value, done, failed, *, project=False):
        if self._connected_api is None:
            return False
        key = record.get("id") if isinstance(record, dict) else None
        try:
            if not isinstance(key, str) or not key:
                raise ValueError(tr("无法核对操作对象，请刷新后重试"))
            if self.busy(key):
                raise ValueError(tr("正在确认上一次操作"))
            api = self._connected_api()
            if api is None or snapshot is None:
                raise ValueError(tr("请等待连接和对话加载完成"))
            path, body = _request(snapshot, record, field, value, project)
        except ValueError as exc:
            failed(_error(exc))
            return False

        # A distinct body per submission also identifies late replies. Retain
        # callbacks only here so close() releases them even during a timeout.
        self._pending[key] = body, done, failed
        self._send(api, key, path, body)
        return True

    def _send(self, api, key, path, body):
        modern = path in ("change", "project/delete")

        def active():
            item = self._pending.get(key)
            return item is not None and item[0] is body

        def fail(reason, uncertain=False):
            if active():
                _, _, failed = self._pending.pop(key)
                failed(_error(reason, uncertain))

        def accepted(result):
            if not isinstance(result, dict) or result.get("ok") is not True:
                return False
            stamp = result.get("version")
            if modern and (not isinstance(stamp, str) or not _VERSION.fullmatch(stamp)):
                return False
            if active():
                _, done, _ = self._pending.pop(key)
                done(dict(ok=True, version=stamp) if modern else dict(ok=True))
            return True

        def check(reason, attempt=0):
            if not active():
                return
            if self._connected_api() is not api:
                return fail(reason, uncertain=True)

            def recheck(error=None):
                if not active():
                    return
                # A missing receipt can race the commit, even on the last read.
                if attempt == len(_RECHECK_MS) or getattr(error, "status", 0) in (401, 403, 404):
                    return fail(reason, uncertain=True)
                QTimer.singleShot(_RECHECK_MS[attempt], lambda: check(reason, attempt + 1))

            def receipt(result):
                if not accepted(result):
                    recheck()

            api.get("change-receipt", {"id": body["requestId"]}, receipt, recheck)

        def rejected(reason):
            status = getattr(reason, "status", 0)
            if not getattr(reason, "sent", True) or (400 <= status < 500 and status not in (408, 499)):
                fail(reason)
            elif modern:
                check(reason)
            else:
                fail(reason, uncertain=True)

        def received(result):
            if not accepted(result):
                rejected(tr("服务器未返回有效回执"))

        api.post(path, body, received, rejected)
