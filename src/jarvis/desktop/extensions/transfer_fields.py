"""Editable, device-aware bindings for a checked portable definition."""
from __future__ import annotations

from copy import deepcopy

from PySide6.QtCore import QDateTime, QEvent, QSignalBlocker, QTime, Qt
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLineEdit, QVBoxLayout, QWidget
from shiboken6 import isValid

from ...resources.exchange_format import NAME_ERROR, check_package, safe_binding, safe_name
from ..design import protect_ime
from ..i18n import bind, tr
from ..workflows._editor_fields import Choice, _Date, _Spin, _Time, _zones, label, local_offset
from ..workflows._editor_picker import Picker
from ..workflows._editor_summary import METRICS, OPS, RECIPES, ROLES, STATES, action_name, trigger_name, zone
from ..workflows._flow_panel import control


_LABELS = {
    "name": "工作流名称", "role": "运行设备", "target": "目标设备",
    "source": "源文件或目录", "destination": "目标目录", "root": "项目目录",
    "path": "待校验文件", "sha256": "预期 SHA-256", "repo": "公开仓库",
    "task": "任务编号", "branch": "分支（可选）", "at": "运行时间（本机时区）",
    "time": "运行时间", "offset": "时区",
    "metric": "资源指标", "op": "比较方式", "percent": "触发阈值", "seconds": "运行间隔",
    "state": "设备状态", "mode": "监测方式", "recipe": "执行方案",
}
_HINTS = {
    "path": "绝对路径", "source": "绝对路径", "destination": "已存在的目录",
    "root": "已在目标设备批准的目录", "sha256": "64 位十六进制字符",
    "repo": "owner/repo", "branch": "默认分支",
}
_PICK = {"source": "any", "destination": "dir", "path": "file", "root": "dir", "task": "task"}
_CHOICES = {"metric": METRICS, "op": OPS, "state": STATES,
            "mode": {"change": "创建、更改或移除", "settled": "等待文件稳定"}}


def _options(package):
    """Only locally chosen, closed options. Never interpret labels from a file."""
    trigger = package["trigger"]
    for key in (*_CHOICES, "seconds", "percent"):
        if key in trigger:
            yield dict(key="trigger." + key, step=0, field=key, default=trigger[key],
                       choices=_CHOICES.get(key), required=False)
    for i, step in enumerate(package["steps"], 1):
        if step["action"] in RECIPES:
            yield dict(key=f"s{i}.recipe", step=i, field="recipe", default=step["params"]["recipe"],
                       choices=RECIPES[step["action"]], required=False)


class Bindings(QWidget):
    def __init__(self, page, package, variables):
        super().__init__()
        self.page, self.package = page, package
        self.options = {v["key"]: v for v in _options(package)}
        self.variables = {v["key"]: v for v in variables}
        self.variables.update(self.options)
        self.inputs, self.captions, self.groups, self.pickers = {}, {}, {}, {}
        self.reuse = {}
        box = QVBoxLayout(self)
        box.setContentsMargins(4, 2, 10, 8)
        box.setSpacing(6)
        sections = {}
        for item in self.variables.values():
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
                if i > 0 and field in ("root", "source", "destination", "path") and self._sources(key):
                    link = self.reuse[key] = Choice("复用参数", {}, None)
                    link.installEventFilter(self)
                    link.currentIndexChanged.connect(lambda _, k=key: self._linked(k))
                    box.addWidget(link)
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
        if key in self.options:
            if item["choices"]:
                widget = Choice(_LABELS[field], item["choices"], item["default"])
                widget.currentIndexChanged.connect(lambda: self.page.edited(plan_changed=True))
            else:
                widget = _Spin()
                widget.setRange(*((1, 100) if field == "percent" else (60, 31536000)))
                widget.setValue(item["default"])
                widget.valueChanged.connect(lambda: self.page.edited(plan_changed=True))
        elif field in ("role", "target"):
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

    def _sources(self, key):
        # Earlier steps only. No links across field types or to a later step.
        item = self.variables[key]
        return [k for k, v in self.variables.items()
                if v["field"] == item["field"] and 0 < v["step"] < item["step"]]

    def _role(self, key):
        prefix, field = key.split(".")
        return self.inputs[prefix + (".target" if field == "destination" else ".role")].currentData()

    def _links(self):
        for key, menu in self.reuse.items():
            selected = menu.currentData()
            with QSignalBlocker(menu):
                menu.clear()
                menu.addItem(tr("单独填写"), "")
                for source in self._sources(key):
                    if self._role(source) == self._role(key):
                        i = self.variables[source]["step"]
                        menu.addItem(tr("复用 {} 的参数", self.groups[i].text()), source)
                menu.setCurrentIndex(max(0, menu.findData(selected)))
            menu.setVisible(menu.count() > 1)
            self._linked(key, notify=False)

    def _linked(self, key, *, notify=True):
        menu = self.reuse[key]
        linked = bool(menu.currentData())
        self.inputs[key].setVisible(not linked)
        self.pickers[key].setVisible(not linked)
        self.captions[key].setBuddy(menu if linked else self.inputs[key])
        if notify:
            self.page.edited()

    def _device_changed(self, key):
        prefix, field = key.split(".")
        # An absolute path chosen for one device must not silently move to another.
        for name in ("destination",) if field == "target" else ("source", "root", "path"):
            target = self.inputs.get(prefix + "." + name)
            if target:
                with QSignalBlocker(target):
                    target.setText("")
        self._links()
        self.page.edited(plan_changed=True)

    def devices(self):
        return {key: widget.currentData() for key, widget in self.inputs.items()
                if self.variables[key]["field"] in ("role", "target")}

    def draft(self):
        """Import-only choices must never change the object shown for sharing."""
        result = deepcopy(self.package)
        for key, item in self.options.items():
            i = item["step"]
            params = result["steps"][i - 1]["params"] if i else result["trigger"]
            widget = self.inputs[key]
            params[item["field"]] = widget.currentData() if item["choices"] else widget.value()
        return check_package(result)

    def _pick(self, key):
        if not self.page.ready() or self.page.form is not self:
            return
        spec = self.variables[key]
        field, entry = spec["field"], self.inputs[key]
        kind = _PICK[field]
        if field == "path" and spec["step"] == 0 and self.inputs["trigger.mode"].currentData() == "change":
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
            if key in self.reuse:
                self.reuse[key].setAccessibleName(tr("复用参数") + " · " + accessible)
            if key in self.options and not item["choices"]:
                widget.setSuffix("%" if field == "percent" else " " + tr("秒"))
            if field in ("role", "target") or key in self.options and item["choices"]:
                choices = ROLES if field in ("role", "target") else item["choices"]
                with QSignalBlocker(widget):
                    for j in range(widget.count()):
                        widget.setItemText(j, tr(choices[widget.itemData(j)]))
            if key in self.pickers:
                action = tr("选择任务" if field == "task" else "选择路径")
                self.pickers[key].setAccessibleName(action + " · " + accessible)
        self._links()

    def values(self):
        result = {}
        for key, widget in self.inputs.items():
            if key in self.options:
                continue
            spec = self.variables[key]
            source = self.reuse[key].currentData() if key in self.reuse else ""
            if source:
                if source not in result or source not in self._sources(key) or self._role(source) != self._role(key):
                    raise ValueError("请填写必填参数")
                value = result[source]
            elif isinstance(widget, QComboBox):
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
            if key == "name" and not safe_name(value):
                widget.setFocus()
                raise ValueError(NAME_ERROR)
            if not safe_binding(value) or not value.strip() and spec["required"]:
                widget.setFocus()
                raise ValueError("请勿输入凭据或链接" if value.strip() else "请填写必填参数")
            if value.strip():
                result[key] = value
        return result
