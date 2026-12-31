"""Editable, device-aware bindings for a checked portable definition."""
from __future__ import annotations

from PySide6.QtCore import QDateTime, QEvent, QSignalBlocker, QTime, Qt
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLineEdit, QVBoxLayout, QWidget
from shiboken6 import isValid

from ...resources.exchange_format import safe_binding
from ..design import protect_ime
from ..i18n import bind, tr
from ..workflows._editor_fields import Choice, _Date, _Time, _zones, label, local_offset
from ..workflows._editor_picker import Picker
from ..workflows._editor_summary import ROLES, action_name, trigger_name, zone
from ..workflows._flow_panel import control


_LABELS = {
    "name": "工作流名称", "role": "运行设备", "target": "目标设备",
    "source": "源文件或目录", "destination": "目标目录", "root": "项目目录",
    "path": "待校验文件", "sha256": "预期 SHA-256", "repo": "公开仓库",
    "task": "任务编号", "branch": "分支（可选）", "at": "运行时间（本机时区）",
    "time": "运行时间", "offset": "时区",
}
_HINTS = {
    "path": "绝对路径", "source": "绝对路径", "destination": "已存在的目录",
    "root": "已在目标设备批准的目录", "sha256": "64 位十六进制字符",
    "repo": "owner/repo", "branch": "默认分支",
}
_PICK = {"source": "any", "destination": "dir", "path": "file", "root": "dir", "task": "task"}


class Bindings(QWidget):
    def __init__(self, page, package, variables):
        super().__init__()
        self.page, self.package = page, package
        self.variables = {v["key"]: v for v in variables}
        self.inputs, self.captions, self.groups, self.pickers = {}, {}, {}, {}
        box = QVBoxLayout(self)
        box.setContentsMargins(4, 2, 10, 8)
        box.setSpacing(6)
        sections = {}
        for item in variables:
            key, i = item["key"], item["step"]
            if item["field"] != "zone":
                sections.setdefault(-1 if key == "name" else i, []).append(item)
        for i, entries in sorted(sections.items()):
            if i >= 0:
                box.addSpacing(6)
                self.groups[i] = label(heading=True)
                box.addWidget(self.groups[i])
            for item in entries:
                key, field = item["key"], item["field"]
                widget = self.inputs[key] = self._input(item)
                widget.installEventFilter(self)
                caption = self.captions[key] = label()
                caption.setBuddy(widget)
                box.addWidget(caption)
                row = QHBoxLayout()
                row.addWidget(widget, 1)
                if field in _PICK:
                    action = "选择任务" if field == "task" else "选择路径"
                    button = control("search" if field == "task" else "folder", action, lambda k=key: self._pick(k))
                    button.installEventFilter(self)
                    self.pickers[key] = button
                    row.addWidget(button)
                box.addLayout(row)
        box.addStretch()
        self.refresh_language()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.FocusIn and self.page.form is self:
            self.page.scroll.ensureWidgetVisible(obj, 6, 36)
        return super().eventFilter(obj, event)

    def _input(self, item):
        key, field = item["key"], item["field"]
        if field in ("role", "target"):
            options = {v: ROLES[v] for v in item["options"]}
            widget = Choice(_LABELS[field], options, item["default"])
            widget.currentIndexChanged.connect(lambda: self._device_changed(key))
        elif field == "at":
            widget = _Date()
            widget.setMinimumDateTime(QDateTime.fromSecsSinceEpoch(0))
            widget.setDateTime(QDateTime.currentDateTime().addSecs(3600))
            widget.setCalendarPopup(True)
            widget.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
            widget.dateTimeChanged.connect(self.page.edited)
        elif field == "time":
            widget = _Time()
            widget.setDisplayFormat("HH:mm")
            widget.setTime(QTime(9, 0))
            widget.timeChanged.connect(self.page.edited)
        elif field == "offset":
            offset = local_offset()
            choices = {v: zone(v) for v in sorted(set(range(-720, 841, 15)) | {offset})}
            choices.update({v: v for v in sorted(_zones())})
            widget = Choice("时区", choices, offset)
            widget.currentIndexChanged.connect(self.page.edited)
        else:
            widget = QLineEdit()
            widget.setMaxLength(4097)
            widget.setClearButtonEnabled(True)
            if field in _HINTS:
                bind(widget, "placeholderText", _HINTS[field])
            if field != "name":
                widget.setLayoutDirection(Qt.LeftToRight)
            protect_ime(widget)
            widget.textChanged.connect(self.page.edited)
        return widget

    def _device_changed(self, key):
        prefix, field = key.split(".")
        # An absolute path chosen for one device must not silently move to another.
        for name in ("destination",) if field == "target" else ("source", "root", "path"):
            target = self.inputs.get(prefix + "." + name)
            if target:
                with QSignalBlocker(target):
                    target.setText("")
        self.page.edited(device_changed=True)

    def devices(self):
        return {key: widget.currentData() for key, widget in self.inputs.items()
                if self.variables[key]["field"] in ("role", "target")}

    def _pick(self, key):
        if not self.page.ready() or self.page.form is not self:
            return
        spec = self.variables[key]
        field, entry = spec["field"], self.inputs[key]
        kind = _PICK[field]
        if field == "path" and spec["step"] == 0 and self.package["trigger"]["mode"] == "change":
            kind = "any"
        role_key = key.split(".")[0] + (".target" if field == "destination" else ".role")
        choice = self.inputs.get(role_key)
        role = choice.currentData() if choice else spec["role"]
        picker = Picker(self.page, self, kind, role, entry.text() if safe_binding(entry.text()) else "")
        accepted = picker.exec()
        if isValid(picker):
            if (accepted and isValid(entry) and self.page.ready() and self.page.form is self
                    and (not choice or choice.currentData() == role)):
                entry.setText(picker.value)
            picker.deleteLater()

    def refresh_language(self):
        for i, title in self.groups.items():
            if i:
                title.setText(f"s{i} · " + action_name(self.package["steps"][i - 1]["action"]))
            else:
                title.setText(trigger_name(self.package["trigger"]["kind"]))
        for key, widget in self.inputs.items():
            item = self.variables[key]
            field, index = item["field"], item["step"]
            text = _LABELS[field]
            if not index:
                text = {"role": "观察设备", "path": "监测路径"}.get(field, text)
            elif field == "role" and self.package["steps"][index - 1]["action"] in ("backup", "sync"):
                text = "源设备"
            caption = tr(text)
            self.captions[key].setText(caption + (" *" if item["required"] else ""))
            group = self.groups.get(index) if key != "name" else None
            accessible = (group.text() + " · " if group else "") + caption
            widget.setAccessibleName(accessible)
            if field in ("role", "target"):
                with QSignalBlocker(widget):
                    for j in range(widget.count()):
                        widget.setItemText(j, tr(ROLES[widget.itemData(j)]))
            if key in self.pickers:
                action = tr("选择任务" if field == "task" else "选择路径")
                self.pickers[key].setAccessibleName(action + " · " + accessible)

    def values(self):
        result = {}
        for key, widget in self.inputs.items():
            spec = self.variables[key]
            if isinstance(widget, QComboBox):
                value = widget.currentData()
                if spec["field"] == "offset" and isinstance(value, str):
                    result["trigger.zone"], value = value, 0
                value = str(value)
            elif isinstance(widget, _Time):
                value = widget.time().toString("HH:mm")
            elif isinstance(widget, _Date):
                value = str(widget.dateTime().toSecsSinceEpoch())
            else:
                value = widget.text()
                if spec["field"] == "name":
                    value = value.strip()
                    if len(value) > 80:
                        widget.setFocus()
                        raise ValueError("请填写 1 至 80 个字符的工作流名称。")
                if len(value) > 2048:
                    widget.setFocus()
                    raise ValueError("内容过长或包含无效字符")
            if not safe_binding(value) or not value.strip() and spec["required"]:
                widget.setFocus()
                raise ValueError("请勿输入凭据或链接" if value.strip() else "请填写必填参数")
            if value.strip():
                result[key] = value
        return result
