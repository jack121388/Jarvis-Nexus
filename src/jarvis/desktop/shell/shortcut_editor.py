"""Search and change the shortcuts of the current desktop application."""
from PySide6.QtCore import QEvent, QKeyCombination, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QPushButton, QStyle, QStyledItemDelegate,
    QVBoxLayout,
)

from ..i18n import bind, tr
from ..design import color, icon, protect_ime, tool
from .keymap import portable


def _native(key):
    return QKeySequence.fromString(key, QKeySequence.SequenceFormat.PortableText).toString(
        QKeySequence.SequenceFormat.NativeText)


def _button(name, text, callback, primary=False):
    button = QPushButton(text)
    button.setObjectName(name)
    button.setAutoDefault(False)
    button.setProperty("primary", primary)
    button.clicked.connect(lambda _: callback())
    return button


def _label(text, tone="muted"):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setProperty(tone, True)
    label.setWordWrap(True)
    return label


class _Recorder(QLineEdit):
    """Capture a single chord only while this field has keyboard focus."""

    recorded = Signal()

    def __init__(self, name, title):
        super().__init__()
        self.setObjectName(name)
        self.setAccessibleName(title)
        self.setReadOnly(True)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        bind(self, 'placeholderText', "按下组合键")
        self.key = self.error = ""

    def assign(self, key="", error=""):
        self.key, self.error = key, error
        self.setText(_native(key) if key else "")
        self.recorded.emit()

    def event(self, event):
        kind = event.type()
        if kind == QEvent.Type.InputMethod:
            event.accept()
            return True
        if kind not in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress):
            return super().event(event)
        key, mods = event.key(), event.modifiers()
        if ((key in (Qt.Key_Tab, Qt.Key_Backtab) and mods in (Qt.NoModifier, Qt.ShiftModifier))
                or (not mods and key in (Qt.Key_Escape, Qt.Key_Return, Qt.Key_Enter))):
            return super().event(event)
        event.accept()
        if (kind == QEvent.Type.ShortcutOverride or event.isAutoRepeat()
                or key in (Qt.Key_Shift, Qt.Key_Control, Qt.Key_Meta, Qt.Key_Alt, Qt.Key_AltGr)):
            return True
        if key in (Qt.Key_Backspace, Qt.Key_Delete) and not mods:
            self.assign()
        elif (mods & Qt.GroupSwitchModifier or key == Qt.Key_unknown
              or Qt.Key_Dead_Grave <= key <= Qt.Key_Dead_Longsolidusoverlay):
            self.assign(self.key, tr("请使用其他组合键"))
        else:
            chord = event.keyCombination()
            if key == Qt.Key_Backtab:
                chord = QKeyCombination(mods | Qt.ShiftModifier, Qt.Key_Tab)
            try:
                self.assign(portable(QKeySequence(chord)))
            except ValueError as error:
                self.assign(self.key, str(error))
        return True


class _Binding(QDialog):
    """Stage all alternatives together. Only Save can change the keymap."""

    def __init__(self, parent, command):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setObjectName("shortcutBinding")
        bind(self, 'windowTitle', "编辑快捷键")
        self.keys, self.command = parent.keys, command
        self.original = self.keys.bindings(command.id)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(12)
        layout.addWidget(_label(command.label, "heading"))
        layout.addWidget(_label(tr("选中输入框后按下组合键。按退格键可移除，按 Esc 放弃更改。")))
        self.fields = []
        for i, title in enumerate((tr("主快捷键"), tr("备用键 1"), tr("备用键 2"))):
            row = QHBoxLayout()
            label = QLabel(title)
            label.setMinimumWidth(74)
            row.addWidget(label)
            field = _Recorder(f"shortcutKey{i}", title)
            label.setBuddy(field)
            self.fields.append(field)
            row.addWidget(field, 1)
            clear = tool("x", tr("移除") + title, field.assign)
            clear.setObjectName(f"shortcutClear{i}")
            field.recorded.connect(lambda f=field, b=clear: b.setEnabled(bool(f.key or f.error)))
            row.addWidget(clear)
            layout.addLayout(row)
        self.error = _label("")
        self.error.setObjectName("shortcutError")
        self.error.setStyleSheet("color: " + color("error"))
        layout.addWidget(self.error)
        footer = QHBoxLayout()
        self.restore = _button("shortcutRestore", tr("恢复默认"), lambda: self._load(command.defaults))
        self.save = _button("shortcutSave", tr("保存"), self._save, True)
        self.save.setDefault(True)
        footer.addWidget(self.restore)
        footer.addStretch()
        footer.addWidget(_button("shortcutCancel", tr("取消"), self.reject))
        footer.addWidget(self.save)
        layout.addLayout(footer)
        self._load(self.original)
        for field in self.fields:
            field.recorded.connect(self._check)
        self.resize(440, self.sizeHint().height())
        self.fields[0].setFocus()

    def _load(self, values):
        for i, field in enumerate(self.fields):
            field.assign(values[i] if i < len(values) else "")
        self._check()

    def _values(self):
        return tuple(f.key for f in self.fields if f.key)

    def _check(self):
        values = self._values()
        warning = next((f.error for f in self.fields if f.error), "")
        if not warning:
            try:
                self.keys.validate({self.command.id: values})
            except ValueError as exc:
                warning = str(exc)
        self.error.setText(warning)
        self.restore.setEnabled(bool(warning) or values != self.command.defaults)
        self.save.setEnabled(not warning and values != self.original)

    def _save(self):
        if not self.save.isEnabled():
            return
        try:
            self.keys.apply({self.command.id: self._values()})
        except ValueError as exc:
            self.error.setText(str(exc))
        else:
            self.accept()


class _Row(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(100, option.fontMetrics.height() + (21 if index.data(Qt.UserRole) else 14))

    def paint(self, painter, option, index):
        painter.save()
        rect = option.rect.adjusted(1, 1, -1, -1)
        painter.setRenderHint(painter.RenderHint.Antialiasing)
        font = QFont(option.font)
        label = index.data()
        if not index.data(Qt.UserRole):
            font.setWeight(QFont.Weight.DemiBold)
            font.setPixelSize(12)
            painter.setFont(font)
            painter.setPen(QColor(color("muted")))
            painter.drawText(rect.adjusted(10, 4, -10, 0), Qt.AlignVCenter, label)
            painter.restore()
            return
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        if selected or option.state & QStyle.StateFlag.State_MouseOver:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(color("active" if selected else "hover")))
            painter.drawRoundedRect(rect, 7, 7)
        keys = index.data(Qt.UserRole + 1)
        right = rect.right() - 12
        small = QFont(font)
        small.setPixelSize(13)
        painter.setFont(small)
        metrics = QFontMetrics(small)
        if keys:
            widths = [metrics.horizontalAdvance(key) + 18 for key in keys]
            budget = rect.width() - min(195, option.fontMetrics.horizontalAdvance(label) + 35)
            visible = len(keys)
            while visible > 1 and sum(widths[:visible]) + visible * 7 + (30 if visible < len(keys) else 0) > budget:
                visible -= 1
            if visible < len(keys):
                painter.setPen(QColor(color("muted")))
                painter.drawText(right - 24, rect.top(), 24, rect.height(), Qt.AlignCenter,
                                 f"+{len(keys) - visible}")
                right -= 30
            for key, width in reversed(list(zip(keys[:visible], widths))):
                cap = rect.adjusted(0, 0, 0, 0)
                cap.setSize(QSize(width, metrics.height() + 6))
                cap.moveRight(right)
                cap.moveTop(rect.center().y() - cap.height() // 2)
                painter.setPen(QColor(color("border")))
                painter.setBrush(QColor(color("bg" if selected else "code")))
                painter.drawRoundedRect(cap, 5, 5)
                painter.setPen(QColor(color("fg")))
                painter.drawText(cap, Qt.AlignCenter, key)
                right -= width + 7
        else:
            painter.setPen(QColor(color("muted")))
            painter.drawText(rect.adjusted(0, 0, -12, 0), Qt.AlignRight | Qt.AlignVCenter, tr("未设置"))
            right -= 60
        painter.setFont(font)
        painter.setPen(QColor(color("fg")))
        space = rect.adjusted(11, 0, right - rect.right() - 4, 0)
        painter.drawText(space, Qt.AlignVCenter, option.fontMetrics.elidedText(label, Qt.ElideRight, space.width()))
        painter.restore()


class _Editor(QDialog):
    def __init__(self, parent, keys):
        super().__init__(parent)
        self.keys = keys
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setObjectName("shortcutEditor")
        bind(self, 'windowTitle', "键盘快捷键")
        self.resize(650, 575)
        self.setMinimumSize(425, 325)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        bar = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setObjectName("shortcutQuery")
        bind(self.query, 'accessibleName', "查找命令")
        bind(self.query, 'placeholderText', "查找命令")
        self.query.addAction(icon("search", 16, "muted"), QLineEdit.ActionPosition.LeadingPosition)
        self.query.setClearButtonEnabled(True)
        self.recorder = _Recorder("shortcutFilter", tr("按组合键查找"))
        bind(self.recorder, 'placeholderText', "按下组合键查找，退格键清空")
        self.recorder.hide()
        self.by_key = _button("shortcutByKey", tr("按键查找"), self._switch)
        self.by_key.setCheckable(True)
        bind(self.by_key, 'toolTip', "切换命令名称和按键查找")
        bar.addWidget(self.query, 1)
        bar.addWidget(self.recorder, 1)
        bar.addWidget(self.by_key)
        layout.addLayout(bar)
        self.rows = QListWidget()
        self.rows.setObjectName("shortcutList")
        bind(self.rows, 'accessibleName', "命令与快捷键")
        self.rows.setItemDelegate(_Row(self.rows))
        self.rows.setMouseTracking(True)
        self.rows.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.rows.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        layout.addWidget(self.rows, 1)
        self.empty = _label(tr("未找到匹配的命令"))
        self.empty.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.empty, 1)
        self.message = _label("")
        layout.addWidget(self.message)
        bottom = QHBoxLayout()
        self.reset = _button("shortcutReset", tr("全部恢复默认"), self._reset)
        self.edit = _button("shortcutEdit", tr("编辑"), self._edit)
        bottom.addWidget(self.reset)
        bottom.addStretch()
        bottom.addWidget(self.edit)
        bottom.addWidget(_button("shortcutDone", tr("完成"), self.accept, True))
        layout.addLayout(bottom)
        self.keys.changed.connect(self._draw)
        self.query.textChanged.connect(self._draw)
        self.query.returnPressed.connect(self._edit)
        protect_ime(self.query)
        self.recorder.recorded.connect(self._draw)
        self.recorder.returnPressed.connect(self._edit)
        self.rows.itemActivated.connect(self._edit)
        self._draw()
        self.query.setFocus()

    def _switch(self):
        by_key = self.by_key.isChecked()
        self.recorder.setVisible(by_key)
        self.query.setVisible(not by_key)
        self._draw()
        (self.recorder if by_key else self.query).setFocus()

    def _current(self):
        row = self.rows.currentItem()
        return row.data(Qt.UserRole) if row else None

    def _draw(self):
        bind(self.message, 'text', "双击命令或按 Enter 编辑。更改仅在本机生效。")
        previous = self._current()
        self.rows.clear()
        by_key = self.by_key.isChecked()
        query = self.query.text().strip().casefold()
        modified = False
        group = selected = first = None
        for cmd in self.keys.commands:
            values = self.keys.bindings(cmd.id)
            modified |= values != cmd.defaults
            if by_key:
                if self.recorder.error or (self.recorder.key and self.recorder.key not in values):
                    continue
            elif query and query not in (cmd.group + " " + cmd.label).casefold():
                continue
            if group != cmd.group:
                group = cmd.group
                header = QListWidgetItem(group, self.rows)
                header.setFlags(Qt.NoItemFlags)
            item = QListWidgetItem(cmd.label, self.rows)
            item.setData(Qt.UserRole, cmd.id)
            labels = [_native(key) for key in values]
            item.setData(Qt.UserRole + 1, labels)
            description = cmd.label + "  " + ("  /  ".join(labels) or tr("未设置"))
            item.setToolTip(description)
            item.setData(Qt.AccessibleTextRole, description)
            if first is None:
                first = item
            if previous == cmd.id:
                selected = item
        self.empty.setText((self.recorder.error or tr("这个组合键还没有分配给任何命令"))
                           if by_key else tr("未找到匹配的命令"))
        self.rows.setVisible(first is not None)
        self.empty.setVisible(first is None)
        if first is not None:
            self.rows.setCurrentItem(selected or first)
        self.reset.setEnabled(modified)
        self.edit.setEnabled(first is not None)

    def _edit(self):
        command = next((c for c in self.keys.commands if c.id == self._current()), None)
        if command and not self.findChild(_Binding):
            _Binding(self, command).open()

    def _reset(self):
        prompt = QMessageBox(QMessageBox.Question, tr("全部恢复默认"), tr("恢复所有默认快捷键？"),
                             QMessageBox.Reset | QMessageBox.Cancel, self)
        prompt.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        prompt.setInformativeText(tr("本机自定义的快捷键将被移除。"))
        prompt.setDefaultButton(QMessageBox.Cancel)
        bind(prompt.button(QMessageBox.Reset), 'text', "全部恢复默认")
        bind(prompt.button(QMessageBox.Cancel), 'text', "取消")

        def confirmed(button):
            if prompt.standardButton(button) == QMessageBox.Reset:
                try:
                    self.keys.reset()
                except ValueError as exc:
                    self.message.setText(str(exc))
        prompt.buttonClicked.connect(confirmed)
        prompt.open()


def show_shortcuts(w):
    previous = getattr(w, "_shortcut_editor", None)
    if previous is not None:
        previous.raise_()
        return previous
    parent = QApplication.activeModalWidget()
    if not parent or not w.isAncestorOf(parent):
        parent = w
    editor = w._shortcut_editor = _Editor(parent, w.keys)
    editor.finished.connect(lambda _: setattr(w, "_shortcut_editor", None))
    editor.open()
    return editor
