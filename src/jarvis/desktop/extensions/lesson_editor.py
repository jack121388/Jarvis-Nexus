"""Editor for the fixed action schema of a local application."""
from __future__ import annotations

from PySide6.QtCore import QRegularExpression, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QRegularExpressionValidator
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem, QSizePolicy, QVBoxLayout, QWidget

from .._selection import bind_selection, selected_item, selected_row
from ..design import protect_ime
from ..i18n import bind, tr
from ..shell.actions import NewChatGuard
from ..tasks._center_view import Button, Caption
from ..workflows._editor_fields import Choice, label
from ..workflows._flow_panel import control
from . import teaching
from .lesson_model import new_parameter
from .teaching_common import MAX_STEPS


_TOGGLE = {"on": "开启", "off": "关闭"}


def field(title, length, pattern=None):
    widget = QLineEdit()
    widget.setMaxLength(length)
    widget.setMinimumWidth(50)
    widget.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
    protect_ime(widget)
    for key in ("placeholderText", "accessibleName"):
        bind(widget, key, title)
    if pattern:
        widget.setValidator(QRegularExpressionValidator(QRegularExpression(pattern), widget))
    return widget


def choices(menu, values, current):
    with QSignalBlocker(menu):
        menu.clear()
        for key, source in values.items():
            menu.addItem(tr(source), key)
            menu.setItemData(menu.count() - 1, tr(source), Qt.ToolTipRole)
        menu.setCurrentIndex(max(0, menu.findData(current)))
        menu.setToolTip(menu.currentText())


def menu(title):
    widget = Choice(title, {}, None)
    widget.currentTextChanged.connect(widget.setToolTip)
    widget.setMinimumWidth(65)
    return widget


def describe(app, step):
    action = tr(teaching.ACTIONS[app][step["action"]])
    value = step["value"]
    if not value:
        return action
    return action + "  ·  " + (tr(_TOGGLE[value]) if value in _TOGGLE else value)


class StepEditor(QWidget):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.app = None
        self.steps = []
        self._step = -1
        body = QVBoxLayout(self)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(6)
        tools = QHBoxLayout()
        self.title = Caption()
        self.title.setProperty("heading", True)
        tools.addWidget(self.title, 1)
        self.add = Button("添加步骤", "plus")
        self.add.clicked.connect(self._add)
        self.up = control("up", "上移步骤", lambda: self._move(-1))
        self.down = control("sendDown", "下移步骤", lambda: self._move(1))
        self.delete = control("trash", "删除步骤", self._delete)
        for button in (self.add, self.up, self.down, self.delete):
            tools.addWidget(button)
        body.addLayout(tools)
        content = QHBoxLayout()
        content.setSpacing(14)
        self.list = QListWidget()
        bind(self.list, "accessibleName", "工作流步骤")
        self.list.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self.list.setMinimumHeight(138)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setTextElideMode(Qt.ElideRight)
        content.addWidget(self.list, 5)
        form = QVBoxLayout()
        self.action = menu("操作")
        self.mode = menu("值的来源")
        self.toggle = menu("状态")
        self.integer = field("整数", 8, "[0-9]{0,8}")
        self.parameter = field("参数名", 32, "[a-zA-Z_][a-zA-Z0-9_]{0,31}")
        self.hint = label(muted=True)
        for widget in (self.action, self.mode, self.toggle, self.integer, self.parameter, self.hint):
            form.addWidget(widget)
        form.addStretch()
        content.addLayout(form, 6)
        body.addLayout(content, 1)
        bind_selection(self.list, self._selection_changed)
        for button in (self.add, self.up, self.down, self.delete):
            NewChatGuard(button, lambda: (self.app, selected_item(self.list)))
        self.action.currentIndexChanged.connect(self._change_action)
        self.mode.currentIndexChanged.connect(self._change_mode)
        self.integer.textChanged.connect(self._edit)
        self.parameter.textChanged.connect(self._edit)
        self.toggle.currentIndexChanged.connect(self._edit)

    def load(self, app, steps):
        self.app, self.steps = app, [step.copy() for step in steps]
        self.refresh_language(index=0)

    def refresh_language(self, index=None):
        choices(self.action, teaching.ACTIONS.get(self.app, {}), self.action.currentData())
        choices(self.mode, {"fixed": "固定值", "parameter": "运行参数"}, self.mode.currentData())
        choices(self.toggle, _TOGGLE, self.toggle.currentData())
        self._refresh(selected_row(self.list) if index is None else index)

    def _refresh(self, index):
        with QSignalBlocker(self.list):
            self.list.clear()
            for i in range(len(self.steps)):
                self.list.addItem(QListWidgetItem())
                self._caption(i)
            self.list.setCurrentRow(index if self.steps else -1)
        self._select()

    def _caption(self, i):
        item = self.list.item(i)
        text = f"{i + 1}.    " + describe(self.app, self.steps[i])
        item.setText(text)
        item.setToolTip(text)
        item.setData(Qt.AccessibleTextRole, text)

    def _selection_changed(self):
        if self.integer._ime_guard.composing or self.parameter._ime_guard.composing:
            with QSignalBlocker(self.list):
                self.list.setCurrentRow(self._step)
            return
        self._select()

    def _select(self):
        i = self._step = selected_row(self.list)
        active = 0 <= i < len(self.steps)
        self.title.setText(tr("步骤 {} / {}", i + 1, len(self.steps)) if active else tr("工作流步骤"))
        self.add.setEnabled(bool(self.app) and len(self.steps) < MAX_STEPS)
        self.up.setEnabled(active and i > 0)
        self.down.setEnabled(active and i < len(self.steps) - 1)
        self.delete.setEnabled(active)
        self.action.setVisible(active)
        action = self.steps[i]["action"] if active else ""
        value = self.steps[i]["value"] if active else ""
        choices = teaching.supported_values(self.app, action) if active else ()
        accepts = action == "number" or bool(choices)
        parameter = value.startswith("${")
        self.mode.setVisible(accepts)
        self.toggle.setVisible(bool(choices) and not parameter)
        self.integer.setVisible(action == "number" and not parameter)
        self.parameter.setVisible(parameter)
        with QSignalBlocker(self.action), QSignalBlocker(self.mode), QSignalBlocker(self.toggle):
            self.action.setCurrentIndex(self.action.findData(action))
            self.mode.setCurrentIndex(int(parameter))
            self.toggle.setCurrentIndex(self.toggle.findData(value))
        with QSignalBlocker(self.integer), QSignalBlocker(self.parameter):
            self.integer.setText(value if action == "number" and not parameter else "")
            self.parameter.setText(value[2:-1] if parameter else "")
        if not active:
            hint = "开始示范，或手动添加步骤。"
        elif parameter:
            hint = "只保存参数名，运行前填写值。同名参数共用一个值。名称用英文字母或下划线开头。"
        elif action == "number":
            hint = "固定数字会以明文保存在本机，每次运行都用这个数。请勿填写密码或验证码。"
        else:
            hint = "使用运行参数，可在执行前指定不同的值。" if accepts else ""
        self.hint.setText(tr(hint))

    def _add(self):
        i = selected_row(self.list) + 1
        if not self.app or len(self.steps) >= MAX_STEPS:
            return
        if self.app == "calculator":
            action = ("number", "add", "number", "equals")[i % 4]
        else:
            actions = teaching.ACTIONS[self.app]
            action = next((key for key in actions if not any(r["action"] == key for r in self.steps)),
                          next(iter(actions)))
        self.steps.insert(i, {"action": action, "value": self._default(action)})
        self._refresh(i)
        self.changed.emit()

    def _default(self, action):
        values = teaching.supported_values(self.app, action)
        return values[0] if values else ""

    def _move(self, offset):
        i = selected_row(self.list)
        if 0 <= i < len(self.steps) and 0 <= i + offset < len(self.steps):
            self.steps.insert(i + offset, self.steps.pop(i))
            self._refresh(i + offset)
            self.changed.emit()

    def _delete(self):
        i = selected_row(self.list)
        if 0 <= i < len(self.steps):
            self.steps.pop(i)
            self._refresh(min(i, len(self.steps) - 1))
            self.changed.emit()

    def _change_action(self):
        i = selected_row(self.list)
        key = self.action.currentData()
        if i >= 0 and key:
            self.steps[i] = {"action": key, "value": self._default(key)}
            self._caption(i)
            self._select()
            self.changed.emit()

    def _change_mode(self):
        i = selected_row(self.list)
        if i < 0:
            return
        step = self.steps[i]
        parameter = self.mode.currentData() == "parameter"
        step["value"] = new_parameter(self.steps, i + 1) if parameter else self._default(step["action"])
        self._caption(i)
        self._select()
        if parameter:
            self.parameter.setFocus()
            self.parameter.selectAll()
        self.changed.emit()

    def _edit(self):
        i = selected_row(self.list)
        if i < 0 or i != self._step:
            return
        step = self.steps[i]
        if self.mode.currentData() == "parameter":
            step["value"] = "${" + self.parameter.text() + "}"
        else:
            step["value"] = self.integer.text() if step["action"] == "number" else self.toggle.currentData()
        self._caption(i)
        self.changed.emit()
