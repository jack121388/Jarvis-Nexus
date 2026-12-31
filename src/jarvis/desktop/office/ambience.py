"""Conversation-specific office preferences. Never write these to a chat."""

from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from itertools import permutations
import json

from PySide6.QtCore import QEvent, QSettings, QTimer
from shiboken6 import isValid

from ..i18n import tr
from ..remote.access import scope_of
from .scenes import Ambience, DISPLAY_SCENES, LOCAL_SCENES, valid_display_scene, valid_scene


OPTIONS = {
    "theme": ("本机场景", (("", "沿用对话场景"),) + tuple((s.key, s.name) for s in LOCAL_SCENES)),
    "lighting": ("光照", (("scene", "场景默认"), ("auto", "跟随本机时间"),
                         ("dawn", "晨光"), ("day", "日光"), ("dusk", "余晖"), ("night", "夜灯"))),
    "season": ("季节", (("scene", "场景默认"), ("auto", "按月份（北半球）"), ("spring", "春季"),
                        ("summer", "夏季"), ("autumn", "秋季"), ("winter", "冬季"))),
    "weather": ("天气特效", (("scene", "场景默认"), ("clear", "无特效"),
                          ("rain", "细雨"), ("snow", "飘雪"), ("mist", "薄雾"))),
    "decor": ("窗边装饰", (("scene", "场景默认"), ("plants", "绿植"),
                         ("lights", "暖色灯串"), ("pennants", "彩旗"))),
}
ORDERS = tuple(permutations(Ambience().order))


@dataclass(frozen=True, repr=False)
class _Place:
    api: object = field(hash=False)
    binding: tuple
    registration: str
    project: str
    chat: str
    draft: int = 0

    def key(self):
        # Development sessions have no enrolled certificate. Keep those
        # settings and an unacknowledged new-chat preview in memory only.
        if not self.registration or not self.chat:
            return ""
        raw = json.dumps([self.registration, self.binding, self.project, self.chat])
        return "office/ambience/" + sha256(raw.encode()).hexdigest()


def _place(window):
    s = window.s
    binding = getattr(s, "_binding", None)
    if (window._closed or window._locked or getattr(s, "authorization_lost", False)
            or getattr(s, "_closed", False) or getattr(s.api, "_closed", False)
            or not binding or binding != s._identity(s.data)
            or not s.pid or s.missing_project or s.project().get("id") != s.pid):
        return None
    scope = scope_of(s.data)
    if s.data.get("desktopScope") and not scope:
        return None
    chat = s.chat()
    if s.cid and (chat.get("id") != s.cid or chat.get("project") != s.pid):
        return None
    return _Place(s.api, binding, scope, s.pid, s.cid, 0 if s.cid else s.navigation)


def _editable(window):
    s = window.s
    place = _place(window)
    if (not place or not s.online or not getattr(s.api, "token", None)
            or s.loading or s.switching_editor or s.chat().get("archived")):
        return None
    if not s.cid:
        delivery = window.compose.delivery
        if delivery.busy or delivery.uncertain:
            return None
    if getattr(window, "_scene_preview", None):
        return None
    return place, window._scene_context(s.chat())


def _parse(raw):
    if not isinstance(raw, str) or len(raw) > 1024:
        return Ambience()
    try:
        record = json.loads(raw)
    except (ValueError, RecursionError):
        return Ambience()
    if not isinstance(record, dict):
        return Ambience()
    values = {key: record[key] for key, (_, choices) in OPTIONS.items()
              if any(value == record.get(key) for value, _ in choices)}
    order = record.get("order")
    if isinstance(order, list) and tuple(order) in ORDERS:
        values["order"] = tuple(order)
    return Ambience(**values)


def _remember(window, place, options):
    if not hasattr(window, "_office_options"):
        window._office_options = {}
    cache = window._office_options
    if len(cache) >= 64 and place not in cache:
        del cache[next(iter(cache))]
    cache[place] = options


def _read(window, place):
    if not place:
        return Ambience()
    cached = getattr(window, "_office_options", {}).get(place)
    if cached is not None:
        return cached
    key = place.key()
    options = _parse(QSettings().value(key)) if key else Ambience()
    _remember(window, place, options)
    return options


def _write(window, place, options):
    key = place.key()
    if key:
        prefs = QSettings()
        previous = prefs.value(key)
        if options == Ambience():
            prefs.remove(key)
        else:
            prefs.setValue(key, json.dumps(asdict(options), separators=(",", ":")))
        prefs.sync()
        if prefs.status() != QSettings.Status.NoError:
            if previous is None:
                prefs.remove(key)
            else:
                prefs.setValue(key, previous)
            return False
    _remember(window, place, options)
    return True


class _Clock(QTimer):
    """Let local lighting advance even when animation is disabled."""

    def __init__(self, office):
        super().__init__(office, interval=60_000)
        self.enabled = False
        self.timeout.connect(office.update)
        office.installEventFilter(self)

    def sync(self, enabled):
        self.enabled = enabled
        if enabled and self.parent().isVisible():
            if not self.isActive():
                self.start()
        else:
            self.stop()

    def eventFilter(self, target, event):
        if event.type() == QEvent.Show and self.enabled:
            self.start()
        elif event.type() == QEvent.Hide:
            self.stop()
        return super().eventFilter(target, event)


def apply(window, base, context):
    """Called on refresh, including a server-side preview of an original scene."""
    place = _place(window)
    options = _read(window, place)
    pending = getattr(window, "_office_shared_scene", None)
    if pending:
        # The user left a local theme for a different shared scene. Keep
        # the override on disk until that exact selection is acknowledged.
        origin, target = pending
        s = window.s
        if origin != (place, s.navigation, s.connection_epoch) or not s.online:
            window._office_shared_scene = None
        elif getattr(window, "_scene_preview", None):
            options = replace(options, theme="")
        else:
            window._office_shared_scene = None
            if base == target and _editable(window):
                shared = replace(options, theme="")
                if _write(window, place, shared):
                    options = shared
                else:
                    window.notify(tr("无法保存办公室环境，请检查本机设置目录的写入权限"))
    index = options.display_index(base)
    window.scene_sign.set_scene(index, (place, context))
    window.office.set_scene(index, options)
    automatic = "auto" in (options.lighting, options.season)
    clock = getattr(window, "_office_clock", None)
    if automatic and clock is None:
        clock = window._office_clock = _Clock(window.office)
    if clock:
        clock.sync(automatic)


def choose(window, index):
    """Consume local actions. Hand only legacy scene indices to the server."""
    if not valid_display_scene(index):
        return True
    selection = _editable(window)
    if not selection or window.scene_sign._context != selection:
        window.notify(tr("对话已变化，请重新选择场景"))
        return True
    place = selection[0]
    current = _read(window, place)
    theme = "" if valid_scene(index) else DISPLAY_SCENES[index].key
    if current.theme != theme:
        if not theme and place.chat and index != window.s.current_scene():
            origin = place, window.s.navigation, window.s.connection_epoch
            window._office_shared_scene = origin, index
            return False
        if not _write(window, place, replace(current, theme=theme)):
            window.notify(tr("无法保存办公室环境，请检查本机设置目录的写入权限"))
            return True
        window._refresh_scene()
    return bool(theme)


def attach(window, chat):
    """Carry a new-chat preview only through its verified first-send receipt."""
    if not getattr(window, "_office_options", None):
        return
    place = _place(window)
    if (not place or place.chat or not chat or not window.s.online or not getattr(window.s.api, "token", None)
            or window.s.switching_editor or window.s.loading):
        return
    options = window._office_options.get(place)
    if options and options != Ambience():
        if not _write(window, replace(place, chat=chat, draft=0), options):
            window.notify(tr("无法保存办公室环境，请检查本机设置目录的写入权限"))


def edit(window, parent=None):
    """Open the same native editor from preferences and the room sign."""
    from .ambience_editor import Editor

    previous = getattr(window, "_ambience_editor", None)
    if previous is not None and isValid(previous):
        previous.raise_()
        previous.activateWindow()
        return previous
    context = _editable(window)
    if not context:
        s = window.s
        if s.chat().get("archived"):
            window.notify(tr("请先恢复已归档的对话"))
        elif not s.pid or s.missing_project:
            window.notify(tr("请先选择项目或对话"))
        elif getattr(window, "_scene_preview", None):
            window.notify(tr("正在确认上一次操作"))
        elif not s.cid and (window.compose.delivery.busy or window.compose.delivery.uncertain):
            window.notify(tr("正在确认首条消息，请稍后再切换场景"))
        else:
            window.notify(tr("请等待连接和对话加载完成"))
        return
    dialog = Editor(window, parent or window, context, _read(window, context[0]))
    window._ambience_editor = dialog

    def finished():
        if window._ambience_editor is dialog:
            window._ambience_editor = None
        dialog.deleteLater()

    dialog.finished.connect(finished)
    dialog.open()
    return dialog
