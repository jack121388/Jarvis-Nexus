"""Plain-text widgets shared by the plugin catalog and template editor."""
from html import escape

from PySide6.QtCore import QRect, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QPainter, QTextOption
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QSizePolicy,
    QStyle, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ..chat.attachments import _Click
from ..design import color, exec_child_dialog, icon, protect_ime
from ..i18n import bind, tr
from ..tasks._center_view import Button, Caption
from ..workflows._flow_panel import combo
from .adapters import SCOPE_NAMES, format_result
from .manifest import template_for


def title(row):
    return row["name"] if row["custom"] else tr(row["name"])


def state(row):
    if row.get("unavailable") or not row["actions"]:
        return tr("不可用"), "alert", "error"
    if not row["installed"]:
        return tr("未安装"), "download", "muted"
    if row["update_available"]:
        return tr("有可用更新"), "refresh", "accent"
    if row["enabled"]:
        return tr("已启用"), "check", "ok"
    return tr("已停用"), "pause", "muted"


def version(row):
    if not row["installed_version"] and not row["version"]:
        return "—"
    if row["update_available"] and row["installed_version"] != row["version"]:
        return f'v{row["installed_version"]}  →  v{row["version"]}'
    return "v" + (row["installed_version"] or row["version"])


def scope_name(scope):
    return tr(SCOPE_NAMES[scope])


def action_name(row, action):
    return action["name"] if row.get("schema") == 2 else tr(action["name"])


def field_label(field):
    if "required" not in field:
        return field["name"]
    return field["name"] + ("（必填）" if field["required"] else "（选填）")


def compatibility(row):
    minimum = row["min_jarvis"]
    if "max_jarvis" in row:
        return f'适用 Jarvis 版本  {minimum} – {row["max_jarvis"]}'
    return f"适用 Jarvis 版本  {minimum} 及以上"


def tip(text):
    # The themed desktop escapes raw tooltip values itself. Standalone dialogs may lack its filter.
    if hasattr(QApplication.instance(), "_jarvis_controls") or ("<" not in text and "&" not in text):
        return text
    return "<qt>" + escape(text).replace("\n", "<br>") + "</qt>"


class Paragraph(QLabel):
    """QLabel normally clips a single word wider than the entire viewport."""

    def __init__(self, *, muted=False):
        super().__init__()
        self.setProperty("muted", muted)
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setWordWrap(True)

    def _flags(self):
        align = QStyle.visualAlignment(self.layoutDirection(), self.alignment())
        return int(align) | int(Qt.TextWordWrap | Qt.TextWrapAnywhere)

    def heightForWidth(self, width):
        if width >= self.minimumSizeHint().width():
            return super().heightForWidth(width)
        margins = self.contentsMargins()
        area = QRect(0, 0, max(1, width - margins.left() - margins.right()), 0)
        height = self.fontMetrics().boundingRect(area, self._flags(), self.text()).height()
        return height + margins.top() + margins.bottom()

    def paintEvent(self, event):
        if self.width() >= self.minimumSizeHint().width():
            return super().paintEvent(event)
        with QPainter(self) as painter:
            painter.setPen(self.palette().windowText().color())
            painter.drawText(self.contentsRect(), self._flags(), self.text())


def plain_editor(read_only=False):
    edit = QPlainTextEdit()
    edit.setReadOnly(read_only)
    edit.setUndoRedoEnabled(not read_only)
    edit.setAcceptDrops(False)
    edit.setTabChangesFocus(True)
    edit.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    edit.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    edit.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
    return edit


def choose_path(parent, name, kind, extensions):
    """Parent the dialog to the active page so revocation can dismiss it."""
    dialog = QFileDialog(parent, name)
    dialog.setOption(QFileDialog.ReadOnly)
    dialog.setOption(QFileDialog.DontResolveSymlinks)
    if kind == "directory":
        dialog.setFileMode(QFileDialog.Directory)
        dialog.setOption(QFileDialog.ShowDirsOnly)
    else:
        dialog.setFileMode(QFileDialog.ExistingFile)
        if extensions:
            pattern = " ".join("*" + ext for ext in extensions.split())
            dialog.setNameFilter(name + " (" + pattern + ")")
    accepted = exec_child_dialog(dialog) == QDialog.Accepted
    if not isValid(dialog):
        return ""
    selection = dialog.selectedFiles() if accepted else []
    dialog.deleteLater()
    return selection[0] if len(selection) == 1 else ""


def choose_workbook(parent):
    """The destination is selected afresh for each invocation and stays in the host."""
    title = tr("新建 Excel 工作簿")
    dialog = QFileDialog(parent, title)
    dialog.setAcceptMode(QFileDialog.AcceptSave)
    dialog.setFileMode(QFileDialog.AnyFile)
    dialog.setOption(QFileDialog.ReadOnly)
    dialog.setOption(QFileDialog.DontResolveSymlinks)
    # No misleading overwrite prompt. The host never replaces a file.
    dialog.setOption(QFileDialog.DontConfirmOverwrite)
    dialog.setNameFilter(title + " (*.xlsx)")
    dialog.setDefaultSuffix("xlsx")
    dialog.selectFile("Data.xlsx")
    accepted = exec_child_dialog(dialog) == QDialog.Accepted
    if not isValid(dialog):
        return ""
    selection = dialog.selectedFiles() if accepted else []
    dialog.deleteLater()
    return selection[0] if len(selection) == 1 else ""


class Parameters(QWidget):
    """Build fields from the host's validated action schema. Paths are picker-only."""

    changed = Signal()

    def __init__(self, action, custom, target):
        super().__init__()
        self.action, self.custom = action, custom
        self.inputs = {}
        self._labels = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        for field in action["fields"]:
            key, kind = field["id"], field["kind"]
            label = self._labels[key] = Paragraph(muted=True) if "required" in field else Caption(muted=True)
            layout.addWidget(label)
            row = QHBoxLayout()
            row.setSpacing(6)
            if custom:
                edit = plain_editor()
                edit.setFixedHeight(max(72, edit.fontMetrics().height() * 3 + 20))
            else:
                edit = QLineEdit()
                edit.setAcceptDrops(False)
                edit.setMinimumWidth(65)
                edit.setReadOnly(kind != "text")
                edit.setClearButtonEnabled(kind == "text")
                protect_ime(edit)
            self.inputs[key] = edit
            # User-supplied labels may contain literal ampersands, never mnemonics.
            if "required" not in field:
                label.setBuddy(edit)
            edit.textChanged.connect(self.changed)
            row.addWidget(edit, 1)
            if kind in ("file", "directory"):
                button = Button("选择文件夹" if kind == "directory" else "打开文件", "folderOpen")
                button.setMaximumWidth(170)
                _Click(button, target, lambda spec=field: self._browse(spec, target))
                row.addWidget(button)
            layout.addLayout(row)
        self.refresh_language()

    def refresh_language(self):
        for field in self.action["fields"]:
            key = field["id"]
            name = field_label(field) if self.custom else tr(field["name"])
            label = self._labels[key]
            label.setText(name)
            label.setToolTip(tip(name))
            edit = self.inputs[key]
            edit.setAccessibleName(name)
            if not self.custom:
                edit.setPlaceholderText(tr(field.get("placeholder", "")))

    def _browse(self, field, target):
        ticket = target()
        if not ticket or not self.isEnabled():
            return
        path = choose_path(self, tr(field["name"]), field["kind"], field.get("filter", ""))
        if isValid(self) and ticket == target() and path:
            edit = self.inputs[field["id"]]
            edit.setMaxLength(max(edit.maxLength(), len(path) * 2))
            edit.setText(path)
            edit.end(False)

    def values(self):
        if self.custom:
            return {key: edit.toPlainText() for key, edit in self.inputs.items()}
        return {key: edit.text() for key, edit in self.inputs.items()}

    def complete(self):
        if self.custom:
            return all(self.inputs[field["id"]].toPlainText().strip()
                       for field in self.action["fields"] if field.get("required", True))
        return all(edit.text().strip() for edit in self.inputs.values())

    def clear(self):
        for edit in self.inputs.values():
            if self.custom:
                edit.setPlainText("")
            else:
                edit.setText("")


class Detail(QWidget):
    """A single immutable catalog entry and its action form."""

    action = Signal(str, str)
    changed = Signal()

    def __init__(self, row, target):
        super().__init__()
        self.row, self.target = row, target
        self.form = None
        self._result = ""
        self.body = layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 2, 10, 8)
        layout.setSpacing(7)
        head = QHBoxLayout()
        self.name = Caption()
        self.name.setStyleSheet("font-size:17px; font-weight:600")
        self.state = Caption()
        self.state.setAlignment(Qt.AlignTrailing | Qt.AlignVCenter)
        head.addWidget(self.name, 3)
        head.addWidget(self.state, 2)
        layout.addLayout(head)
        self.meta = Caption(muted=True)
        self.description = Paragraph()
        layout.addWidget(self.meta)
        layout.addWidget(self.description)
        if row.get("schema") == 2:
            requirement = Paragraph(muted=True)
            requirement.setText(compatibility(row))
            layout.addWidget(requirement)
        self.buttons = {}
        controls = QHBoxLayout()
        controls.setSpacing(5)
        if not row["installed"]:
            self._button(controls, "install", "安装", "plus", "bg")
            controls.addStretch()
        else:
            if row["update_available"] or (row["custom"] and not row.get("unavailable")):
                self._button(controls, "update", "更新", "refresh")
            if row["enabled"]:
                self._button(controls, "disable", "停用", "pause")
            elif not row["update_available"] and not row.get("unavailable") and row["actions"]:
                self._button(controls, "enable", "启用", "check")
            controls.addStretch()
            self._button(controls, "uninstall", "卸载", "trash", "error")
        layout.addLayout(controls)
        if row["scopes"]:
            self._section("权限")
        self.permissions = {}
        for scope in row["scopes"]:
            line = QHBoxLayout()
            granted = scope in row["grants"]
            badge = QLabel()
            label = Paragraph()
            label.setMinimumWidth(105)
            self.permissions[scope] = (badge, label)
            line.addWidget(badge)
            line.addWidget(label, 1)
            if row["installed"] and not row["update_available"]:
                if granted:
                    self._button(line, "revoke", "撤销授权", "minus", scope=scope)
                else:
                    self._button(line, "grant", "授权", "shield", scope=scope)
            layout.addLayout(line)
        self.menu = combo("操作")
        self.menu.currentIndexChanged.connect(self._select)
        self.menu.currentTextChanged.connect(self._menu_tip)
        self.solo = Paragraph()
        self.solo.setProperty("heading", True)
        layout.addSpacing(4)
        layout.addWidget(self.menu)
        layout.addWidget(self.solo)
        many = len(row["actions"]) > 1
        self.solo.setVisible(len(row["actions"]) == 1)
        self.menu.setVisible(many)
        self.template = None
        if row["custom"] and row["actions"]:
            self._section("模板插件")
            self.template = plain_editor(True)
            bind(self.template, "accessibleName", "模板插件")
            self.template.setFixedHeight(90)
            layout.addWidget(self.template)
        self.form_layout = QVBoxLayout()
        layout.addLayout(self.form_layout)
        self.output_title = self._section("结果")
        self.output = plain_editor(True)
        self.output.setMinimumHeight(145)
        bind(self.output, "accessibleName", "结果")
        layout.addWidget(self.output, 1)
        layout.addStretch()
        self.refresh_language()
        self._select()

    def _section(self, key):
        label = Paragraph()
        label.setProperty("heading", True)
        bind(label, "text", key)
        label.setContentsMargins(0, 4, 0, 0)
        self.body.addWidget(label)
        return label

    def _button(self, layout, command, text, glyph, tone="fg", scope=""):
        button = Button(text, glyph, tone)
        if scope:
            button.setMaximumWidth(180)
        if tone == "bg":
            button.setProperty("primary", True)
        self.buttons[scope or command] = button
        _Click(button, self.target, lambda: self.action.emit(command, scope))
        layout.addWidget(button)

    def _menu_tip(self, name):
        self.menu.setToolTip(tip(name))

    def _select(self):
        if not self.row:
            return
        if self.form:
            self.form.hide()
            with QSignalBlocker(self.form):
                self.form.clear()
            self.form_layout.removeWidget(self.form)
            self.form.deleteLater()
            self.form = None
        index = self.menu.currentIndex()
        if not 0 <= index < len(self.row["actions"]):
            if self.template:
                self.template.clear()
            self._edited()
            return
        action = self.row["actions"][index]
        if self.template:
            self.template.setPlainText(template_for(self.row, action))
        self.form = Parameters(action, self.row["custom"], self.target)
        self.form_layout.addWidget(self.form)
        self.form.changed.connect(self._edited)
        self.form.setEnabled(self.allowed())
        self._edited()

    def _edited(self):
        if self._result:
            self.show_result("")
        self.changed.emit()

    def allowed(self):
        row = self.row
        return (row["installed"] and row["enabled"] and not row["update_available"] and bool(self.form)
                and self.menu.currentData() == self.form.action["id"]
                and all(scope in row["grants"] for scope in self.form.action["scopes"]))

    def focus_control(self):
        if self.allowed():
            if self.menu.isVisible():
                self.menu.setFocus(Qt.ShortcutFocusReason)
            else:
                picker = self.form.findChild(Button)
                field = picker or next(iter(self.form.inputs.values()), None)
                if field:
                    field.setFocus(Qt.ShortcutFocusReason)
            return
        missing = [scope for scope in self.row["scopes"] if scope not in self.row["grants"]]
        for key in ("install", "enable", *missing, "update", "uninstall"):
            if key in self.buttons:
                self.buttons[key].setFocus(Qt.ShortcutFocusReason)
                return

    def show_result(self, result):
        self._result = result
        self.output_title.setVisible(bool(result))
        self.output.setVisible(bool(result))
        self.output.setPlainText(result if self.row["custom"] else format_result(result, tr))

    def refresh_language(self):
        row = self.row
        self.name.setText(title(row))
        self.name.setToolTip(tip(title(row)))
        source = tr("模板插件" if row["custom"] else "内置插件")
        self.meta.setText("  ·  ".join((source, version(row), row["id"])))
        text = row["description"] if row["custom"] else tr(row["description"])
        self.description.setText(text)
        self.description.setToolTip(tip(text))
        self.description.setVisible(bool(text))
        for scope, (_, label) in self.permissions.items():
            label.setText(scope_name(scope))
            if scope in self.buttons:
                self.buttons[scope].setAccessibleDescription(scope_name(scope))
        with QSignalBlocker(self.menu):
            index = self.menu.currentIndex()
            self.menu.clear()
            for item in row["actions"]:
                name = action_name(row, item)
                self.menu.addItem(name, item["id"])
                self.menu.setItemData(self.menu.count() - 1, tip(name), Qt.ToolTipRole)
            self.menu.setCurrentIndex(max(0, index))
            self._menu_tip(self.menu.currentText())
            self.solo.setText(self.menu.currentText())
        if self.form:
            self.form.refresh_language()
        self.show_result(self._result)
        self.refresh_theme()

    def refresh_theme(self):
        text, _, tone = state(self.row)
        self.state.setText(text)
        self.state.setStyleSheet(f"color:{color(tone)}; font-weight:600")
        for scope, (badge, _) in self.permissions.items():
            granted = scope in self.row["grants"]
            badge.setPixmap(icon("check" if granted else "shield", 16, "ok" if granted else "muted").pixmap(16, 16))

    def clear(self):
        self.hide()
        if self.form:
            with QSignalBlocker(self.form):
                self.form.clear()
        self.show_result("")
        if self.template:
            self.template.clear()
        self.row = None
