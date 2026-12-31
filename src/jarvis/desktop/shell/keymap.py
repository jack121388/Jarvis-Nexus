"""Window commands and local, editable keyboard shortcuts."""
from __future__ import annotations

import json
import sys
from functools import partial
from typing import NamedTuple

from PySide6.QtCore import QEvent, QKeyCombination, QObject, QSettings, Qt, Signal
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import QApplication, QLineEdit, QMessageBox, QPlainTextEdit, QTextEdit


from ..i18n import tr
_MAC = sys.platform == "darwin"
_PREF = "shortcuts/bindings"
_K = Qt.Key
_MOD = Qt.KeyboardModifier
_CTRL, _ALT, _SHIFT, _META = (_MOD.ControlModifier, _MOD.AltModifier,
                             _MOD.ShiftModifier, _MOD.MetaModifier)
_FORMAT = QKeySequence.SequenceFormat


class Command(NamedTuple):
    id: str
    label: str
    group: str
    defaults: tuple[str, ...]


def _sequence(text):
    return QKeySequence.fromString(text, _FORMAT.PortableText)


def _commands():
    # Qt maps Ctrl to Command on macOS and Meta to the physical Control key.
    groups = (
        (tr("常用"), (
            ("new", tr("新对话"), "Ctrl+N", "Ctrl+Shift+O"),
            ("search", tr("搜索对话与命令"), "Ctrl+K"),
            ("commands", tr("打开命令菜单"), "Ctrl+Shift+P"),
            ("sidebar", tr("切换侧栏"), "Ctrl+B", "Ctrl+Shift+S"),
            ("settings", tr("设置"), "Ctrl+,"),
            ("shortcuts", tr("键盘快捷键"), "Ctrl+/"),
        )),
        (tr("导航"), (
            ("back", tr("后退"), "Ctrl+[", *(("Alt+Left",) if not _MAC else ())),
            ("forward", tr("前进"), "Ctrl+]", *(("Alt+Right",) if not _MAC else ())),
            ("previous", tr("上一个对话"), "Ctrl+Shift+[", "Meta+Shift+Tab" if _MAC else "Ctrl+Shift+Tab",
             "Ctrl+Alt+Left" if _MAC else "Ctrl+PgUp"),
            ("next", tr("下一个对话"), "Ctrl+Shift+]", "Meta+Tab" if _MAC else "Ctrl+Tab",
             "Ctrl+Alt+Right" if _MAC else "Ctrl+PgDown"),
            ("attention", tr("下一个需要关注的对话"), "Ctrl+Alt+A"),
            ("archive", tr("已归档")),
        )),
        (tr("当前对话"), (
            ("find", tr("查找"), "Ctrl+F"),
            ("outline", tr("对话目录"), "Ctrl+Alt+G"),
            ("pin", tr("置顶或取消置顶"), "Ctrl+Alt+P"),
            ("rename", tr("重命名对话"), "Ctrl+Alt+R"),
            ("unread", tr("标为未读"), "Ctrl+Shift+U"),
            ("archive_chat", tr("归档当前对话"), "Ctrl+Shift+A"),
            ("compact", tr("压缩上下文")),
            ("tasks", tr("任务详情")),
        )),
        (tr("输入"), (
            ("model", tr("选择模型"), "Meta+Ctrl+M" if _MAC else "Alt+M"),
            ("effort", tr("选择推理强度"), "Meta+Shift+M" if _MAC else "Ctrl+Shift+M"),
            ("plan", tr("切换计划模式")),
            ("recall", tr("提问历史")),
        )),
        (tr("项目与文件"), (
            ("projects", tr("选择项目"), "Ctrl+Alt+Shift+O"),
            ("project", tr("新建项目")),
            ("export", tr("导出项目")),
            ("save", tr("保存文件"), "Ctrl+S"),
            ("quick", tr("快速打开文件"), "Ctrl+P"),
            ("tree", tr("打开文件树"), "Ctrl+Shift+E"),
            ("file_search", tr("在文件中搜索"), "Ctrl+Shift+F"),
            ("review", tr("审阅改动"), "Ctrl+Shift+G"),
            ("history", tr("提交历史")),
            ("commit", tr("提交改动")),
        )),
        (tr("连接与偏好"), (
            ("devices", tr("设备与权限")),
            ("limits", tr("使用额度")),
            ("connection", tr("服务器连接与登录")),
        )),
        (tr("按位置切换"), (
            *((f"number{i}", tr("切换到第 {} 个对话", i), f"Ctrl+{i}") for i in range(1, 10)),
            *((f"recent{i}", tr("最近对话 {}", i), f"Ctrl+Alt+{i}") for i in range(1, 7)),
        )),
    )
    return tuple(Command(name, label, group, tuple(portable(_sequence(key)) for key in keys))
                 for group, rows in groups for name, label, *keys in rows)


def portable(sequence: QKeySequence) -> str:
    """Normalize a single recorded stroke, including keyboard aliases used by Qt."""
    if sequence.count() != 1:
        raise ValueError(tr("请按一组快捷键"))
    stroke = sequence[0]
    key = stroke.key()
    mods = stroke.keyboardModifiers() & (_CTRL | _ALT | _SHIFT | _META | _MOD.GroupSwitchModifier)
    primary = mods & (_CTRL | _ALT | _META)
    if key == _K.Key_Backtab:
        key, mods = _K.Key_Tab, mods | _SHIFT
    text = QKeySequence(QKeyCombination(mods, key)).toString(_FORMAT.PortableText)
    function = _K.Key_F1 <= key <= _K.Key_F12
    arrow = key in (_K.Key_Left, _K.Key_Right)
    if not text or not (function or _K.Key_Exclam <= key <= _K.Key_AsciiTilde or arrow
                        or key in (_K.Key_Tab, _K.Key_PageUp, _K.Key_PageDown, _K.Key_Escape)):
        raise ValueError(tr("请使用字母、数字、符号或功能键，避开编辑和输入法按键"))
    if mods & _MOD.GroupSwitchModifier or (not _MAC and mods & _META):
        raise ValueError(tr("此组合由系统或输入法使用"))
    if key == _K.Key_Escape:
        if mods != _SHIFT:
            raise ValueError(tr("Esc 用于取消操作"))
    elif not function and not primary:
        raise ValueError(tr("请同时按住修饰键，避免影响文字输入"))
    if (key == _K.Key_Tab and primary != (_META if _MAC else _CTRL)
            or key == _K.Key_F2 and not mods
            or text in ("Shift+F10", "Alt+F4", "Ctrl+F4", "Ctrl+Q", "Ctrl+W")
            or arrow and primary in (_CTRL, _META)
            or primary == _CTRL and key in (_K.Key_C, _K.Key_V, _K.Key_X, _K.Key_Y, _K.Key_Z)
            or text == "Ctrl+A"
            or _MAC and (primary == _ALT and not function or
                         text in ("Ctrl+H", "Ctrl+M", "Ctrl+Alt+H", "Ctrl+Alt+M"))):
        raise ValueError(tr("此快捷键已用于系统操作、文本编辑或菜单"))
    return text


def _native(value):
    return _sequence(value).toString(_FORMAT.NativeText)


class Keymap(QObject):
    changed = Signal()

    def __init__(self, window):
        super().__init__(window)
        self.w = window
        self.commands = _commands()
        self._defaults = {cmd.id: cmd.defaults for cmd in self.commands}
        self._bindings = self._defaults
        self._actions = {}
        prefs = QSettings()
        try:
            saved = json.loads(prefs.value(_PREF, "{}"))
            if isinstance(saved, dict):
                # Retired commands must not reset unrelated custom bindings.
                saved = {key: value for key, value in saved.items() if key in self._defaults}
            self._bindings = self._merged(saved)
        except (ValueError, TypeError, RecursionError):
            # Invalid preferences must not prevent the window from opening.
            self._bindings = self._defaults
        menu = self._menu = window.menuBar().addMenu(tr("操作")) if _MAC else None
        for cmd in self.commands:
            action = QAction(cmd.label, window)
            action.setMenuRole(QAction.MenuRole.NoRole)
            action.setAutoRepeat(False)
            action.triggered.connect(lambda checked=False, key=cmd.id: self.invoke(key))
            window.addAction(action)
            self._actions[cmd.id] = action
            if menu is not None and not cmd.id[-1].isdigit():
                menu.addAction(action)
        if menu is not None:
            quit_action = self._quit = QAction(tr("退出 Jarvis"), window)
            quit_action.setMenuRole(QAction.MenuRole.QuitRole)
            quit_action.setShortcut(QKeySequence.StandardKey.Quit)
            quit_action.setAutoRepeat(False)
            quit_action.triggered.connect(self._request_quit)
            menu.addAction(quit_action)
            QApplication.instance().commitDataRequest.connect(self._session_quit)
        window.installEventFilter(self)
        self._bind()
        if self._menu is not None:
            QApplication.instance().focusWindowChanged.connect(self._sync_window_actions)
            self._sync_window_actions()

    def _sync_window_actions(self, _window=None):
        # macOS resolves menu shortcuts before a modeless dialog can handle them.
        # Keep application Quit available while the dialog owns its local keys.
        enabled = QApplication.activeWindow() is self.w
        for action in self._actions.values():
            action.setEnabled(enabled)

    def _confirming_quit(self):
        # Re-entering closeAllWindows can skip a window already handling Close.
        return isinstance(QApplication.activeModalWidget(), QMessageBox) or self.w.local_drafts.closing

    def _session_quit(self, manager):
        # Cocoa asks about the session before sending the application Quit event.
        if self._confirming_quit():
            manager.cancel()

    def _request_quit(self, checked=False):
        if self._confirming_quit():
            return
        if self.w._active_overlay:
            self.w.close()
        else:
            QApplication.closeAllWindows()

    def refresh_labels(self):
        # The command palette and shortcut editor share these translated rows.
        # Preserve the live actions and their custom bindings across languages.
        commands = _commands()
        if self._menu is not None:
            self._menu.setTitle(tr("操作"))
            self._quit.setText(tr("退出 Jarvis"))
        if commands != self.commands:
            self.commands = commands
            for cmd in commands:
                self._actions[cmd.id].setText(cmd.label)
            self._bind()

    def _bind(self):
        rows = []
        for cmd in self.commands:
            keys = self.bindings(cmd.id)
            self._actions[cmd.id].setShortcuts([_sequence(key) for key in keys])
            rows.extend((cmd.label, key, partial(self.invoke, cmd.id)) for key in keys)
        self.w.shortcuts = rows

    def bindings(self, name):
        return self._bindings.get(name, ())

    def display(self, name):
        keys = self.bindings(name)
        return _native(keys[0]) if keys else ""

    def _merged(self, updates):
        if not isinstance(updates, dict) or updates.keys() - self._defaults.keys():
            raise ValueError(tr("无法识别的快捷键操作"))
        result = self._bindings.copy()
        for name, values in updates.items():
            if not isinstance(values, (tuple, list)) or len(values) > 3:
                raise ValueError(tr("每个操作最多可设置三组快捷键"))
            if any(not isinstance(value, str) or not value or len(value) > 64
                   or not value.isprintable() or value.strip() != value for value in values):
                raise ValueError(tr("无法识别此快捷键"))
            result[name] = tuple(portable(_sequence(value)) for value in values)
        used = {}
        for cmd in self.commands:
            for key in result[cmd.id]:
                if key in used:
                    other = used[key]
                    if cmd.id == other.id:
                        raise ValueError(tr("{} 已用于此操作", _native(key)))
                    if other.id in updates and cmd.id not in updates:
                        other = cmd
                    raise ValueError(tr("{} 已用于“{}”", _native(key), other.label))
                used[key] = cmd
        return result

    def validate(self, updates):
        self._merged(updates)

    def apply(self, updates):
        bindings = self._merged(updates)
        custom = {key: value for key, value in bindings.items() if value != self._defaults[key]}
        prefs = QSettings()
        previous = prefs.value(_PREF)
        if custom:
            prefs.setValue(_PREF, json.dumps(custom, separators=(",", ":")))
        else:
            prefs.remove(_PREF)
        prefs.sync()
        if prefs.status() != QSettings.Status.NoError:
            if previous is None:
                prefs.remove(_PREF)
            else:
                prefs.setValue(_PREF, previous)
            raise ValueError(tr("无法保存快捷键，请检查本机设置目录的写入权限"))
        if bindings != self._bindings:
            self._bindings = bindings
            self._bind()
            self.changed.emit()

    def reset(self):
        self.apply(self._defaults)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.ShortcutOverride and event.modifiers() == _ALT:
            if event.key() in (_K.Key_Left, _K.Key_Right) and isinstance(
                    QApplication.focusWidget(), (QLineEdit, QPlainTextEdit, QTextEdit)):
                event.accept()
                return True
        return False

    def invoke(self, name):
        w = self.w
        if (name not in self._actions or w._locked or w._active_overlay or getattr(w.s, "authorization_lost", False)
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()
                or getattr(w.compose.input, "composing", False)):
            return
        if name == "sidebar":
            return w.toggle_sidebar()
        if name in ("back", "forward"):
            return w.go_history(-1 if name == "back" else 1)
        if name in ("archive_chat", "unread", "pin", "rename"):
            return w.sidebar.chat_action(name)
        if name in ("model", "effort"):
            button = getattr(w.compose, name)
            if not button.isEnabled():
                w.notify(tr("暂无可用选项，请等待模型列表更新"))
                return
            if w.center.isHidden():
                w.close_panel()
            return button.click()
        if name == "find":
            return w._find()
        if name == "save":
            return w._save()
        if name == "review":
            return w._toggle_panel("review")
        if name in ("quick", "tree", "file_search"):
            return w.show_panel("files", None, "search" if name == "file_search" else name)
        if name[-1].isdigit():
            return w.run(name[:-1], int(name[-1]))
        return w.run(name)
