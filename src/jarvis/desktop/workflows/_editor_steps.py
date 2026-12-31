"""Edit ordered steps without making display order an implicit dependency."""
from __future__ import annotations

from copy import deepcopy

from PySide6.QtCore import QItemSelectionModel, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from .._selection import bind_selection, selected_row
from ..design import confirm_action, icon, tool
from ..i18n import tr
from ._editor_fields import Choice, Fields, label
from ._editor_rules import allowed_roles, descendants
from ._editor_summary import ACTIONS, action_name, clean, role_name


def new_step(key, needs):
    return dict(id=key, name=action_name("health"), action="health", role="auto", params={}, needs=needs)


def _caption(row, i):
    return f"{i + 1}.  " + clean(row["name"])


def _drop(form):
    if form is not None:
        form.hide()
        form.setParent(None)
        form.deleteLater()


class Steps(QWidget):
    def __init__(self, editor):
        super().__init__()
        self.editor = editor
        self.rows = []
        self.index = -1
        self.form = self.fields = None
        self.cache = {}
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(8)
        top = QHBoxLayout()
        self.body.addLayout(top)
        self.count = label(heading=True)
        top.addWidget(self.count, 1)
        self.compact = Choice("选择步骤", {}, None)
        self.compact.currentIndexChanged.connect(self.select)
        top.addWidget(self.compact, 1)
        self.add = tool("plus", tr("添加步骤"), self._add)
        self.up = tool("up", tr("上移步骤"), lambda: self._move(-1))
        self.down = tool("sendDown", tr("下移步骤"), lambda: self._move(1))
        self.remove = tool("trash", tr("删除步骤"), self._remove)
        for control in (self.add, self.up, self.down, self.remove):
            top.addWidget(control)
        columns = QHBoxLayout()
        columns.setSpacing(15)
        self.body.addLayout(columns, 1)
        self.list = QListWidget()
        self.list.setAccessibleName(tr("工作流步骤"))
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setTextElideMode(Qt.ElideRight)
        self.list.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        bind_selection(self.list, self._selection_changed)
        columns.addWidget(self.list, 2)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        columns.addWidget(self.scroll, 4)
        self._arrange()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange()

    def refresh_language(self):
        self.list.setAccessibleName(tr("工作流步骤"))
        for control, title in ((self.add, "添加步骤"), (self.up, "上移步骤"),
                               (self.down, "下移步骤"), (self.remove, "删除步骤")):
            control.setAccessibleName(tr(title))
            control.setToolTip(tr(title))
        self._arrange()

    def _arrange(self):
        narrow = self.width() < 565
        self.list.setVisible(not narrow)
        self.count.setVisible(not narrow)
        self.compact.setVisible(narrow)
        if not narrow:
            self.add.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            self.add.setText(tr("添加步骤"))
            self.add.setFixedWidth(min(185, self.add.fontMetrics().horizontalAdvance(self.add.text()) + 39))
        else:
            self.add.setToolButtonStyle(Qt.ToolButtonIconOnly)
            self.add.setFixedWidth(30)

    def load(self, rows, index=0):
        self.rows, self.cache = rows, {}
        self._refresh(index)

    def _refresh(self, index):
        self.index = -1
        with QSignalBlocker(self.list), QSignalBlocker(self.compact):
            self.list.clear()
            self.compact.clear()
            for i, row in enumerate(self.rows):
                self.list.addItem(QListWidgetItem())
                self.compact.addItem("", row["id"])
                self._caption(i)
        self.select(index)

    def _caption(self, i):
        row = self.rows[i]
        text = _caption(row, i)
        details = action_name(row["action"]) + " · " + role_name(row["role"])
        item = self.list.item(i)
        item.setText(text + "\n" + details)
        item.setData(Qt.AccessibleTextRole, text + " · " + details)
        item.setIcon(icon("branch" if row["needs"] else "play", 17, "sideText"))
        self.compact.setItemText(i, text)

    def _selection_changed(self):
        index = selected_row(self.list)
        if index >= 0:
            self.select(index)
        elif 0 <= self.index < len(self.rows):
            # This form always edits a step. Keep its row highlighted on a
            # Ctrl-click or an accessibility request to clear the selection.
            with QSignalBlocker(self.list):
                self.list.setCurrentRow(self.index, QItemSelectionModel.ClearAndSelect)

    def select(self, index):
        if index == self.index or not 0 <= index < len(self.rows):
            return
        self.index = index
        with QSignalBlocker(self.list), QSignalBlocker(self.compact):
            self.list.setCurrentRow(index)
            self.compact.setCurrentIndex(index)
        self.count.setText(tr("步骤 {} / {}", index + 1, len(self.rows)))
        self.up.setEnabled(index > 0)
        self.down.setEnabled(index + 1 < len(self.rows))
        self.remove.setEnabled(len(self.rows) > 1)
        self.add.setEnabled(len(self.rows) < 24)
        self._form(self.rows[index])

    def _form(self, row):
        old = self.scroll.takeWidget()
        self.form = QWidget()
        self.body_form = box = QVBoxLayout(self.form)
        box.setContentsMargins(2, 2, 9, 10)
        box.setSpacing(7)
        self.name = QLineEdit()
        self.name.setText(row["name"])
        self.name.setCursorPosition(0)
        self.name.setAccessibleName(tr("步骤名称"))
        self.name.textChanged.connect(self._rename)
        self.action = Choice("操作", ACTIONS, row["action"])
        self.action.currentIndexChanged.connect(self._change)
        for control in (self.name, self.action):
            title = label(control.accessibleName(), heading=True)
            title.setBuddy(control)
            box.addWidget(title)
            box.addWidget(control)
        self.fields = self._fields(row)
        box.addWidget(self.fields)
        box.addSpacing(4)
        if len(self.rows) > 1:
            box.addWidget(label(tr("等待以下步骤完成"), heading=True))
        self.dependencies = QListWidget()
        self.dependencies.setAccessibleName(tr("选择前置步骤"))
        self.dependencies.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.dependencies.setTextElideMode(Qt.ElideRight)
        self.dependencies.setSelectionMode(QListWidget.NoSelection)
        self.dependencies.setVisible(len(self.rows) > 1)
        self._dependencies(row)
        self.dependencies.itemChanged.connect(self._dependency)
        box.addWidget(self.dependencies)
        if len(self.rows) > 1:
            hint = "不勾选时可独立运行。灰色步骤依赖当前步骤，不能反向勾选。列表顺序只影响显示。"
        else:
            hint = "添加步骤后可设置前置条件，选择顺序或并行运行。"
        box.addWidget(label(tr(hint), muted=True))
        box.addStretch(1)
        self.scroll.setWidget(self.form)
        self.scroll.verticalScrollBar().setValue(0)
        _drop(old)

    def _fields(self, row):
        fields = Fields(self.editor, row, trigger=False)
        fields.widgets["role"].currentIndexChanged.connect(lambda _: self._caption(self.index))
        return fields

    def _dependencies(self, row):
        blocked = descendants(self.rows, row["id"])
        for i, other in enumerate(self.rows):
            key = other["id"]
            if key == row["id"]:
                continue
            item = QListWidgetItem(_caption(other, i) + " · " + role_name(other["role"]))
            item.setFlags(Qt.ItemIsUserCheckable | (Qt.ItemIsEnabled if key not in blocked else Qt.NoItemFlags))
            item.setData(Qt.UserRole, key)
            item.setCheckState(Qt.Checked if key in row["needs"] else Qt.Unchecked)
            self.dependencies.addItem(item)
        if self.dependencies.count():
            item_height = max(self.dependencies.sizeHintForRow(0), self.fontMetrics().height() + 10)
            self.dependencies.setFixedHeight(item_height * min(5, self.dependencies.count()) + 6)

    def _dependency(self, item):
        needs = self.rows[self.index]["needs"]
        key = item.data(Qt.UserRole)
        if item.checkState() == Qt.Checked:
            if key in needs:
                return
            if sum(len(s["needs"]) for s in self.rows) >= 96:
                with QSignalBlocker(self.dependencies):
                    item.setCheckState(Qt.Unchecked)
                self.editor.feedback("步骤之间最多可以设置 96 条依赖")
                return
            needs.append(key)
        elif key in needs:
            needs.remove(key)
        self._caption(self.index)
        self.editor.edited()

    def _rename(self, name):
        self.rows[self.index]["name"] = name
        self._caption(self.index)
        self.editor.edited()

    def _change(self):
        row = self.rows[self.index]
        key = row["id"]
        previous, action = row["action"], self.action.currentData()
        self.cache[key, previous] = (row["role"], row["params"])
        role = row["role"] if row["role"] in allowed_roles(action) else ""
        if action in ("notify", "service"):
            role = "server"
        row["action"] = action
        row["role"], row["params"] = self.cache.get((key, action), (role, {}))
        if not row["name"].strip() or row["name"] == action_name(previous):
            self.name.setText(action_name(action))
        old = self.fields
        self.fields = self._fields(row)
        self.body_form.replaceWidget(old, self.fields)
        _drop(old)
        self._caption(self.index)
        self.editor.edited()

    def _add(self):
        if len(self.rows) >= 24:
            return
        ids = {s["id"] for s in self.rows}
        key = next("s" + str(i) for i in range(1, 25) if "s" + str(i) not in ids)
        needs = [self.rows[self.index]["id"]] if sum(len(s["needs"]) for s in self.rows) < 96 else []
        self.rows.append(new_step(key, needs))
        self._refresh(len(self.rows) - 1)
        self.name.setFocus()
        self.name.selectAll()
        self.editor.edited()

    def _move(self, direction):
        target = self.index + direction
        if 0 <= target < len(self.rows):
            self.rows.insert(target, self.rows.pop(self.index))
            self._refresh(target)
            self.editor.edited()

    def _remove(self):
        if len(self.rows) <= 1:
            return
        key = self.rows[self.index]["id"]
        count = sum(key in s["needs"] for s in self.rows)
        text = tr("删除当前步骤？")
        if count:
            text = tr("另有 {} 个步骤等待此步骤完成。删除后会同时解除这些依赖，可能使后续步骤提前运行。", count)
        if not confirm_action(self, tr("删除步骤"), text, tr("删除步骤")) or not isValid(self) or self.editor.closed:
            return
        del self.rows[self.index]
        for row in self.rows:
            if key in row["needs"]:
                row["needs"].remove(key)
        self.cache = {k: v for k, v in self.cache.items() if k[0] != key}
        self._refresh(min(self.index, len(self.rows) - 1))
        self.editor.edited()

    def focus_field(self, index, key):
        self.select(index)
        control = self.name if key == "name" else self.fields.widgets.get(key, self.action)
        control.setFocus()
        self.scroll.ensureWidgetVisible(control)

    def value(self):
        rows = deepcopy(self.rows)
        for row in rows:
            row["name"] = row["name"].strip()
            if row["action"] == "verify" and not row["params"].get("sha256"):
                row["params"].pop("sha256", None)
        return rows
