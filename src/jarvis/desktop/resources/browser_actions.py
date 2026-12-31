"""Native prompts and device-specific places for the two-pane file browser."""
from __future__ import annotations

import json

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QDialog, QFormLayout, QHBoxLayout, QInputDialog,
                               QLabel, QLineEdit, QPushButton, QVBoxLayout)
from shiboken6 import isValid

from ..design import confirm_action, protect_ime, tool
from ..i18n import tr
from . import browser_data as data
from .browser_view import date_text, size_text, type_text
from .labels import error_text, role_name


class Places(QObject):
    """Use registration IDs, not role names, for private on-device path history."""

    changed = Signal()

    def __init__(self, page):
        super().__init__(page)
        self.hub = page.hub
        self.path = self.hub.root / "browser.json"
        self.values = {}
        self.waiting = []
        self.writing = self.dirty = self.unavailable = False
        self.hub.submit(self, lambda: data.read_places(self.path), self._loaded, self._failed)

    def _loaded(self, values):
        self.values = values
        pending, self.waiting = self.waiting, None
        for args in pending:
            self.update(*args)
        self.changed.emit()

    def _failed(self, _code):
        self.writing = False
        if self.waiting is not None:
            self.unavailable = True
            self._loaded({})
        self.hub.notify(tr("无法读写收藏和最近路径"))

    def paths(self, binding, key):
        return self.values.get(key, {}).get(binding, [])

    def update(self, binding, key, path):
        if not binding:
            return
        if self.waiting is not None:
            self.waiting.append((binding, key, path))
            return
        current = self.paths(binding, key)
        others = [p for p in current if not data.same_path(path, p)] if path else []
        if not path:
            items = []
        elif key == "favorites" and len(others) != len(current):
            items = others
        elif key == "favorites" and len(current) >= 32:
            self.hub.notify(tr("收藏已满，请先移除一个文件夹"))
            return
        else:
            items = [path] + others
            if key == "recent":
                items = items[:12]
        if items != current:
            self.values.setdefault(key, {})[binding] = items
            self.dirty = True
            self.changed.emit()
            self._write()

    def _write(self):
        if self.unavailable or self.writing or not self.dirty:
            return
        self.writing = True
        self.dirty = False
        payload = json.dumps(self.values, ensure_ascii=False, separators=(",", ":")).encode()
        self.hub.submit(self, lambda: data.save_places(self.path, payload), self._saved, self._failed)

    def _saved(self, _):
        self.writing = False
        self._write()


def _name(parent, title, initial, directory):
    dialog = QInputDialog(parent)
    dialog.setWindowTitle(title)
    dialog.setLabelText(tr("名称"))
    dialog.setTextValue(initial)
    dialog.setOkButtonText(tr("确定"))
    dialog.setCancelButtonText(tr("取消"))
    field = dialog.findChild(QLineEdit)
    field.setMinimumWidth(270)
    protect_ime(field)
    if initial and not directory and "." in initial[1:]:
        stem = initial.rsplit(".", 1)[0]
        # QInputDialog selects all text when shown, including the extension.
        length = len(stem.encode("utf-16-le")) // 2
        QTimer.singleShot(0, field, lambda: field.setSelection(0, length))
    accepted = dialog.exec() == QDialog.Accepted
    if not isValid(dialog):
        return None
    result = dialog.textValue() if accepted else None
    dialog.deleteLater()
    return result


def edit(pane, command, entry=None):
    title = {"mkdir": tr("新建文件夹"), "create": tr("新建文件"), "rename": tr("重命名")}[command]
    previous = entry["name"] if entry else ""
    context = pane.context()
    name = _name(pane, title, previous, command == "mkdir" or (entry and entry["kind"] == "dir"))
    if name is None or not isValid(pane) or not pane.current(context):
        return
    if entry and name == previous:
        return
    role, folder, identity, call = pane.role, pane.path, pane.identity, pane.hub.call
    if not name.strip() or name in (".", "..") or "\0" in name or data.path_module(folder).basename(name) != name:
        pane.hub.notify(tr("请输入有效的文件或文件夹名称"))
        return

    def work():
        params = {"parent": folder, "name": name}
        if identity:
            params["parentIdentity"] = identity
        if entry:
            params.update(path=entry["path"], version=entry["version"])
            return data.validate_entry(call(role, "files.rename", params)[0])
        if command == "mkdir":
            return data.validate_entry(call(role, "files.mkdir", params)[0])
        return data.validate_entry(data.create_empty(call, role, folder, name, identity))

    pane.page.mutate(pane, work, lambda result: result["path"])


def delete(pane, entries):
    context = pane.context()
    role, call = pane.role, pane.hub.call
    names = [data.display(entry["name"]) for entry in entries[:4]]
    if len(entries) > 4:
        names.append(tr("另有 {} 项", len(entries) - 4))
    detail = data.display(pane.path) + "\n\n" + "\n".join(names)
    detail += "\n\n" + tr("文件夹中的内容也会移入回收站。恢复方式取决于目标系统。")
    if not confirm_action(pane, tr("移入回收站"), tr("将 {} 上的 {} 项移入回收站？", role_name(role), len(entries)),
                          tr("移入回收站"), detail=detail):
        return
    if not isValid(pane) or not pane.current(context):
        return

    def finished(result):
        count, code = result
        if code:
            pane.hub.notify(tr("已确认移入回收站 {} 项，其余操作已停止。{}", count, error_text(code)))
        else:
            pane.hub.notify(tr("已将 {} 项移入回收站", count))

    pane.page.mutate(pane, lambda: data.remove_many(call, role, entries), finished)


def properties(pane, item):
    dialog = QDialog(pane)
    dialog.setAttribute(Qt.WA_DeleteOnClose)
    dialog.setWindowTitle(tr("属性"))
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(18, 18, 18, 18)
    form = QFormLayout()
    form.setRowWrapPolicy(QFormLayout.WrapLongRows)
    layout.addLayout(form)
    values = [
        (tr("设备"), role_name(pane.role)),
        (tr("名称"), data.display(item["name"])),
        (tr("类型"), type_text(item)),
    ]
    if item["kind"] == "file":
        values.append((tr("大小"), tr("{}（{} 字节）", size_text(item["size"]), item["size"])))
    values.extend(((tr("修改时间"), date_text(item["mtime"], True)),
                   (tr("创建时间"), date_text(item.get("created"), True))))
    for title, value in values:
        label = QLabel()
        label.setTextFormat(Qt.PlainText)
        label.setText(value)
        label.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        label.setWordWrap(True)
        form.addRow(title, label)
    path = QLineEdit(item["path"])
    path.setReadOnly(True)
    path.setAccessibleName(tr("路径"))
    path.setMinimumWidth(210)
    row = QHBoxLayout()
    row.addWidget(path)
    row.addWidget(tool("copy", tr("复制路径"), lambda: QApplication.clipboard().setText(item["path"])))
    form.addRow(tr("路径"), row)
    close = QPushButton(tr("关闭"))
    close.setDefault(True)
    close.clicked.connect(dialog.accept)
    layout.addWidget(close, 0, Qt.AlignTrailing)
    dialog.resize(440, dialog.sizeHint().height())
    dialog.open()
