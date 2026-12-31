"""Read-only selection of files on an enrolled device or active primary tasks."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton, QSizePolicy, QVBoxLayout,
)
from shiboken6 import isValid

from .._selection import bind_selection, selected_item
from ..design import icon, tool
from ..i18n import tr
from ..resources import browser_data as files
from ..resources.labels import error_text
from ._editor_summary import clean, role_name
from ._flow_model import ID


class Picker(QDialog):
    """All requests belong to one dialog, session epoch and resource registration."""

    def __init__(self, editor, parent, kind, role="", path=""):
        super().__init__(parent)
        self.editor, self.kind, self.role = editor, kind, role
        self.hub = getattr(editor.w, "resource_hub", None) if kind != "task" else None
        self.identity = self.hub.binding(role) if self.hub and role else ""
        self.epoch = editor.s.connection_epoch
        self.value = self.folder = self.parent_path = self.cursor = ""
        self.roots = self._ticket = None
        self._closed = False
        self.setSizeGripEnabled(True)
        self.resize(min(590, max(380, editor.width() - 20)), min(430, max(300, editor.height() - 36)))
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        layout.addLayout(top)
        task = kind == "task"
        if task:
            self.setWindowTitle(tr("选择进行中的主任务"))
            self.search = QLineEdit()
            self.search.setMaxLength(160)
            self.search.setClearButtonEnabled(True)
            self.search.setAccessibleName(tr("搜索任务"))
            self.search.setPlaceholderText(tr("按名称或编号搜索"))
            self.search.returnPressed.connect(self._search)
            self.search.textEdited.connect(self._invalidate)
            top.addWidget(self.search, 1)
            top.addWidget(tool("search", tr("搜索任务"), self._search))
        else:
            self.setWindowTitle(tr("选择路径") + " · " + role_name(role))
            top.addWidget(tool("server", tr("磁盘列表"), lambda: self._go("")))
            top.addWidget(tool("folder", tr("主目录"), lambda: self._go(None)))
            self.up = tool("chevronUp", tr("上级目录"), lambda: self._go(self.parent_path))
            top.addWidget(self.up)
            self.location = QLineEdit()
            self.location.setReadOnly(True)
            self.location.setAccessibleName(tr("当前目录"))
            top.addWidget(self.location, 1)
            self.up.setEnabled(False)
        self.items = QListWidget()
        self.items.setTextElideMode(Qt.ElideMiddle)
        self.items.setAccessibleName(self.windowTitle())
        bind_selection(self.items, self._selection)
        self.items.itemActivated.connect(self._open)
        layout.addWidget(self.items, 1)
        bottom = QHBoxLayout()
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setProperty("muted", True)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        bottom.addWidget(self.status, 1)
        self.more = tool("right", tr("下一页"), self._next)
        bottom.addWidget(self.more)
        self.choose = QPushButton(tr("选择"))
        self.choose.setProperty("primary", True)
        cancel = QPushButton(tr("取消"))
        cancel.clicked.connect(self.reject)
        self.choose.clicked.connect(self._choose)
        for btn in (cancel, self.choose):
            btn.setAutoDefault(False)
            bottom.addWidget(btn)
        layout.addLayout(bottom)
        self._invalidate()
        if task:
            self._search()
        elif not self.identity:
            self.status.setText(tr("请先选择已授权的在线设备。"))
        else:
            self._go(path if files.absolute(path) else None, locate=True)

    def _valid(self):
        return (isValid(self) and not self._closed and self.editor.ready()
                and self.epoch == self.editor.s.connection_epoch
                and (self.kind == "task" or (self.identity and self.editor.w.resource_hub is self.hub
                                            and self.hub.binding(self.role) == self.identity)))

    def _invalidate(self):
        self._ticket = None
        self.cursor = self.folder = self.parent_path = ""
        self.items.clear()
        self.more.setEnabled(False)
        self.choose.setEnabled(False)
        self.status.clear()
        if self.kind != "task":
            self.location.clear()
            self.up.setEnabled(False)

    def _start(self):
        self._invalidate()
        self._ticket = object()
        self.status.setText(tr("正在载入…"))
        return self._ticket

    def _next(self):
        if self.cursor:
            if self.kind == "task":
                self._tasks(self.cursor)
            else:
                self._go(self.folder, cursor=self.cursor)

    def _search(self):
        self._tasks(0)

    def _tasks(self, offset):
        if not self._valid():
            self.status.setText(tr("连接已变化，请重新打开。"))
            return
        ticket = self._start()

        def received(data):
            if not isValid(self) or self._ticket is not ticket:
                return
            self._ticket = None
            rows = data.get("items") if isinstance(data, dict) else None
            if (not self._valid() or not isinstance(rows, list) or len(rows) > 50
                    or type(data.get("total")) is not int or data.get("offset") != offset):
                self.status.setText(tr("无法读取任务，请重试。"))
                return
            for row in rows:
                if (not isinstance(row, dict) or row.get("kind") != "turn"
                        or not isinstance(row.get("id"), str) or not ID.fullmatch(row["id"])):
                    continue
                text = row["id"][:8] + " · " + clean(row.get("name"))[:160]
                self._item("task", text, row["id"])
            self.cursor = offset + len(rows) if rows and offset + len(rows) < data["total"] else ""
            self.more.setEnabled(bool(self.cursor))
            if not self.items.count():
                self.status.setText(tr("没有匹配的进行中主任务。"))

        self.editor.s.api.post("tasks", dict(action="list", status="active", kind="turn",
                                             query=self.search.text(), offset=offset, limit=50),
                               received, lambda _: received(None))

    def _go(self, target, *, cursor="", locate=False):
        if not self._valid():
            self.status.setText(tr("请先选择已授权的在线设备。"))
            return
        ticket = self._start()
        roots, call, role = self.roots, self.hub.call, self.role

        def read():
            if cursor:
                return roots, files.read_page(call, role, target, cursor), ""
            return files.load(call, role, roots, target, locate and bool(target))

        def received(result=None, error=""):
            if not isValid(self) or self._ticket is not ticket:
                return
            self._ticket = None
            if not self._valid() or error:
                self.status.setText(error_text(error or "changed"))
                return
            self.roots, page, focus = result
            self.folder, self.parent_path, self.cursor = page["path"], page["parent"], page.get("next")
            self.location.setText(clean(self.folder) if self.folder else tr("磁盘列表"))
            self.up.setEnabled(bool(self.folder))
            self.more.setEnabled(bool(self.cursor))
            for entry in page["items"][:files.PAGE_SIZE]:
                kind = entry["kind"]
                if kind != "dir" and (kind != "file" or self.kind == "dir"):
                    continue
                item = self._item(kind, clean(entry["name"] or entry["path"]), entry["path"])
                if entry["path"] == focus:
                    self.items.setCurrentItem(item)
            self._selection()

        self.hub.submit(self, read, received, lambda code: received(error=code))

    def _item(self, kind, name, value):
        item = QListWidgetItem(icon("folder" if kind == "dir" else kind), name)
        item.setData(Qt.UserRole, (kind, value))
        self.items.addItem(item)
        return item

    def _choice(self):
        item = selected_item(self.items)
        if item:
            kind, value = item.data(Qt.UserRole)
            return value if kind == self.kind or self.kind == "any" else ""
        return self.folder if not self.items.selectedItems() and self.kind in ("dir", "any") else ""

    def _selection(self):
        value = self._choice()
        self.choose.setEnabled(bool(value))
        if self.kind == "task":
            self.status.setText(value)
        elif not selected_item(self.items) and value:
            self.status.setText(tr("选择当前目录，或双击进入子目录。"))
        elif not value and self.kind == "file":
            self.status.setText(tr("双击打开目录，选中所需文件。"))
        else:
            self.status.clear()

    def _open(self, item):
        if item is not selected_item(self.items):
            return
        kind, value = item.data(Qt.UserRole)
        if kind == "dir":
            self._go(value)
        else:
            self._choose()

    def _choose(self):
        value = self._choice()
        if value and self._valid():
            self.value = value
            self.accept()
        else:
            self.reject()

    def done(self, result):
        self._closed = True
        self._ticket = None
        super().done(result)
