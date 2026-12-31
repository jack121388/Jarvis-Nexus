"""Local keyboard shortcuts in Settings and the single-command binding editor."""
from PySide6.QtCore import QEvent, QKeyCombination, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QKeySequence
from PySide6.QtWidgets import (
    QDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QPushButton, QStyle, QStyledItemDelegate,
    QVBoxLayout, QWidget,
)

from ..i18n import bind, tr
from ..design import color, icon, protect_ime, tool
from .keymap import portable
from .setting_controls import SettingsButton


def _native(key):
    return QKeySequence.fromString(key, QKeySequence.SequenceFormat.PortableText).toString(
        QKeySequence.SequenceFormat.NativeText)


def _button(name, text, callback, primary=False):
    button = QPushButton(text)
    button.setObjectName(name)
    button.setAutoDefault(False)
    button.setFocusPolicy(Qt.StrongFocus)
    button.setCursor(Qt.PointingHandCursor)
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

    def __init__(self, name, title, *, search=False):
        super().__init__()
        self.search = search
        self.setObjectName(name)
        self.setAccessibleName(title)
        self.setReadOnly(True)
        self.setMinimumHeight(35)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        bind(self, 'placeholderText', "按下组合键")
        self.key = self.error = ""

    def assign(self, key="", error=""):
        if self.search and error:
            key = ""
        self.key, self.error = key, error
        self.setText(_native(key) if key else "")
        self.setAccessibleDescription(error)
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
        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        grid.setHorizontalSpacing(9)
        grid.setVerticalSpacing(8)
        layout.addLayout(grid)
        self.fields = []
        for i, title in enumerate((tr("主快捷键"), tr("备用键 1"), tr("备用键 2"))):
            label = _label(title)
            label.setMinimumWidth(74)
            grid.addWidget(label, i, 0)
            field = _Recorder(f"shortcutKey{i}", title)
            field.setMinimumWidth(156)
            label.setBuddy(field)
            self.fields.append(field)
            grid.addWidget(field, i, 1)
            clear = tool("x", tr("移除") + " " + title, field.assign)
            clear.setObjectName(f"shortcutClear{i}")
            field.recorded.connect(lambda f=field, b=clear: b.setEnabled(bool(f.key or f.error)))
            clear.clicked.connect(field.setFocus)
            grid.addWidget(clear, i, 2)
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
        self.resize(max(450, self.minimumSizeHint().width()), self.sizeHint().height())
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
        for field in self.fields:
            field.setAccessibleDescription(field.error or warning)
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
    """Leave a fixed target for the edit action, even with several long chords."""

    editRequested = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.pencil = icon("edit", 16, "sideText")
        self.pressed = None

    def sizeHint(self, option, index):
        return QSize(100, option.fontMetrics.height() + (24 if index.data(Qt.UserRole) else 15))

    @staticmethod
    def target(rect, direction):
        return QStyle.visualRect(direction, rect, rect.adjusted(rect.width() - 38, 0, 0, 0))

    def editorEvent(self, event, model, option, index):
        if (event.type() not in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease)
                or event.button() != Qt.LeftButton):
            return False
        hot = self.target(option.rect, option.direction).contains(event.pos())
        command = index.data(Qt.UserRole) if hot else None
        if event.type() == QEvent.MouseButtonPress:
            self.pressed = command
            return False
        pressed, self.pressed = self.pressed, None
        if command and command == pressed:
            self.editRequested.emit()
            return True
        return False

    def paint(self, painter, option, index):
        painter.save()
        try:
            self._draw(painter, option, index)
        finally:
            painter.restore()

    def _draw(self, painter, option, index):
        rect = option.rect.adjusted(1, 1, -1, -1)
        painter.setRenderHint(painter.RenderHint.Antialiasing)
        font = QFont(option.font)
        label = index.data()

        def visual(area):
            return QStyle.visualRect(option.direction, rect, area)

        if not index.data(Qt.UserRole):
            font.setWeight(QFont.Weight.DemiBold)
            font.setPixelSize(12)
            painter.setFont(font)
            painter.setPen(QColor(color("muted")))
            area = rect.adjusted(11, 4, -11, 0)
            painter.drawText(area, Qt.AlignLeading | Qt.AlignVCenter,
                             QFontMetrics(font).elidedText(label, Qt.ElideRight, area.width()))
            return

        selected = bool(option.state & QStyle.State_Selected)
        if selected or option.state & QStyle.State_MouseOver:
            focused = bool(option.state & QStyle.State_HasFocus)
            painter.setPen(QColor(color("focus")) if focused else Qt.NoPen)
            painter.setBrush(QColor(color("active" if selected else "hover")))
            painter.drawRoundedRect(rect, 8, 8)
            self.pencil.paint(painter, self.target(option.rect, option.direction))

        small = QFont(font)
        small.setPixelSize(13)
        painter.setFont(small)
        metrics = QFontMetrics(small)
        keys = index.data(Qt.UserRole + 1)
        custom = index.data(Qt.UserRole + 2)
        area = rect.adjusted(11, 0, -39, 0)
        budget = area.width() - min(area.width() // 2, option.fontMetrics.horizontalAdvance(label) + 18)
        if keys:
            widths = [metrics.horizontalAdvance(key) + 16 for key in keys]
            visible = len(keys)
            while (visible > 1 and sum(widths[:visible]) + (visible - 1) * 6
                   + (30 if visible < len(keys) else 0) > budget):
                visible -= 1
            center = Qt.AlignCenter | Qt.TextForceLeftToRight
            if visible < len(keys):
                painter.setPen(QColor(color("muted")))
                painter.drawText(visual(area.adjusted(area.width() - 25, 0, 0, 0)), center,
                                 f"+{len(keys) - visible}")
                area.adjust(0, 0, -30, 0)
                budget -= 30
            for key, width in reversed(list(zip(keys[:visible], widths))):
                cap = area.adjusted(0, 0, 0, 0)
                cap.setSize(QSize(min(width, budget), metrics.height() + 6))
                cap.moveRight(area.right())
                cap.moveTop(rect.center().y() - cap.height() // 2)
                painter.setPen(QColor(color("accent" if custom else "border")))
                painter.setBrush(QColor(color("bg" if selected else "code")))
                painter.drawRoundedRect(visual(cap), 5, 5)
                painter.setPen(QColor(color("accent" if custom else "fg")))
                painter.drawText(visual(cap), center, metrics.elidedText(key, Qt.ElideMiddle, cap.width() - 10))
                area.setRight(cap.left() - 7)
        else:
            painter.setPen(QColor(color("accent" if custom else "muted")))
            empty = metrics.elidedText(tr("未设置"), Qt.ElideRight, budget)
            painter.drawText(visual(area), Qt.AlignTrailing | Qt.AlignVCenter, empty)
            area.adjust(0, 0, -metrics.horizontalAdvance(empty) - 6, 0)
        painter.setFont(font)
        painter.setPen(QColor(color("fg")))
        area.adjust(0, 0, -6, 0)
        painter.drawText(visual(area), Qt.AlignLeading | Qt.AlignVCenter,
                         option.fontMetrics.elidedText(label, Qt.ElideRight, area.width()))


class ShortcutPage(QWidget):
    def __init__(self, w):
        super().__init__()
        self.keys = w.keys
        self.setObjectName("shortcutEditor")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        bar = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setObjectName("shortcutQuery")
        bind(self.query, 'accessibleName', "查找命令")
        bind(self.query, 'toolTip', "按名称或快捷键查找命令")
        self.query.addAction(icon("search", 16, "muted"), QLineEdit.ActionPosition.LeadingPosition)
        self.query.setClearButtonEnabled(True)
        self.recorder = _Recorder("shortcutFilter", tr("按组合键查找"), search=True)
        bind(self.recorder, 'accessibleName', "按组合键查找")
        bind(self.recorder, 'toolTip', "按下组合键查找，退格键清空")
        self.clear = self.recorder.addAction(icon("x", 16, "muted"), QLineEdit.ActionPosition.TrailingPosition)
        self.clear.triggered.connect(lambda: self.recorder.assign())
        self.recorder.hide()
        self.by_key = SettingsButton()
        self.by_key.setObjectName("shortcutByKey")
        self.by_key.setMinimumWidth(50)
        self.by_key.setMinimumHeight(35)
        self.by_key.setCheckable(True)
        self.by_key.toggled.connect(self._switch)
        bind(self.by_key, 'toolTip', "切换命令名称和按键查找")
        bind(self.by_key, 'accessibleName', "按键查找")
        for field in (self.query, self.recorder):
            field.setMinimumHeight(35)
            field.installEventFilter(self)
            field.returnPressed.connect(self._edit)
            bar.addWidget(field, 1)
        bar.addWidget(self.by_key)
        layout.addLayout(bar)
        self.rows = QListWidget()
        self.rows.setObjectName("shortcutList")
        bind(self.rows, 'accessibleName', "命令与快捷键")
        delegate = _Row(self.rows)
        self.rows.setItemDelegate(delegate)
        delegate.editRequested.connect(self._edit)
        self.rows.setMouseTracking(True)
        self.rows.viewport().installEventFilter(self)
        self.rows.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.rows.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        layout.addWidget(self.rows, 1)
        self.empty = _label("")
        self.empty.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.empty, 1)
        bottom = QHBoxLayout()
        bottom.setSpacing(12)
        self.message = _label("")
        self.message.setStyleSheet("font-size: 12px;")
        self.reset = _button("shortcutReset", "", self._reset)
        self.reset.setMinimumWidth(50)
        self.reset.setIcon(icon("restore", 16))
        bind(self.reset, 'accessibleName', "全部恢复默认")
        bind(self.reset, 'toolTip', "全部恢复默认")
        bottom.addWidget(self.message, 1)
        bottom.addWidget(self.reset)
        layout.addLayout(bottom)
        self.keys.changed.connect(self._draw)
        self.query.textChanged.connect(self._draw)
        protect_ime(self.query)
        self.recorder.recorded.connect(self._draw)
        self.rows.itemActivated.connect(self._edit)
        self.setFocusProxy(self.query)
        self.refresh_ui()

    def refresh_ui(self):
        self.by_key.setStyleSheet(
            f"QPushButton:checked {{ background: {color('selection')}; color: {color('accent')}; }}")
        self.clear.setToolTip(tr("清空"))
        self._fit_actions()
        if self.recorder.error:
            self.recorder.assign()
        else:
            self._draw()

    def _fit_actions(self):
        width = max(48, self.width() // 2 - 45)
        for button in (self.by_key, self.reset):
            button.setText(button.fontMetrics().elidedText(button.accessibleName(), Qt.ElideRight, width))
        available = self.width() - self.by_key.sizeHint().width() - 58
        full = self.query.toolTip()
        self.query.setPlaceholderText(full if self.query.fontMetrics().horizontalAdvance(full) <= available
                                      else self.query.accessibleName())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_actions()

    def _switch(self):
        by_key = self.by_key.isChecked()
        self.by_key.setIcon(icon("check", 16, "accent") if by_key else QIcon())
        self.recorder.setVisible(by_key)
        self.query.setVisible(not by_key)
        field = self.recorder if by_key else self.query
        self.setFocusProxy(field)
        self._draw()
        field.setFocus()

    def eventFilter(self, field, event):
        if event.type() == QEvent.MouseMove and field is self.rows.viewport():
            index = self.rows.indexAt(event.pos())
            target = _Row.target(self.rows.visualRect(index), self.layoutDirection())
            hot = index.data(Qt.UserRole) and target.contains(event.pos())
            field.setCursor(Qt.PointingHandCursor if hot else Qt.ArrowCursor)
        if (event.type() == QEvent.KeyPress and not event.modifiers() and field in (self.query, self.recorder)
                and not self.query._ime_guard.composing):
            if event.key() == Qt.Key_Escape:
                if field is self.recorder and (field.key or field.error):
                    field.assign()
                elif field is self.recorder:
                    self.by_key.click()
                elif field.text():
                    field.clear()
                else:
                    return False
                return True
            if event.key() in (Qt.Key_Down, Qt.Key_Up):
                step = 1 if event.key() == Qt.Key_Down else -1
                for row in range(self.rows.currentRow() + step, self.rows.count() if step > 0 else -1, step):
                    if self.rows.item(row).data(Qt.UserRole):
                        self.rows.setCurrentRow(row)
                        break
                return True
        return False

    def _current(self):
        row = self.rows.currentItem()
        return row.data(Qt.UserRole) if row else None

    def _draw(self):
        self.message.setText(tr("双击命令或按 Enter 编辑。更改仅在本机生效。"))
        self.clear.setVisible(bool(self.recorder.key or self.recorder.error))
        previous = self._current()
        self.rows.clear()
        by_key = self.by_key.isChecked()
        query = self.query.text().strip().casefold()
        modified = False
        group = selected = first = None
        for cmd in self.keys.commands:
            values = self.keys.bindings(cmd.id)
            custom = values != cmd.defaults
            modified |= custom
            labels = [_native(key) for key in values]
            if by_key:
                if self.recorder.error or (self.recorder.key and self.recorder.key not in values):
                    continue
            elif query and query not in " ".join((cmd.group, cmd.label, *labels, *values)).casefold():
                continue
            if group != cmd.group:
                group = cmd.group
                header = QListWidgetItem(group, self.rows)
                header.setFlags(Qt.NoItemFlags)
            item = QListWidgetItem(cmd.label, self.rows)
            item.setData(Qt.UserRole, cmd.id)
            item.setData(Qt.UserRole + 1, labels)
            item.setData(Qt.UserRole + 2, custom)
            description = cmd.label + "  " + ("  /  ".join(labels) or tr("未设置"))
            item.setToolTip(description)
            item.setData(Qt.AccessibleTextRole, description)
            if first is None:
                first = item
            if previous == cmd.id:
                selected = item
        self.empty.setText((self.recorder.error or tr("这个组合键还没有分配给任何命令"))
                           if by_key else tr("未找到匹配的命令"))
        self.empty.setStyleSheet("color: " + color("error") if by_key and self.recorder.error else "")
        self.rows.setVisible(first is not None)
        self.empty.setVisible(first is None)
        if first is not None:
            self.rows.setCurrentItem(selected or first)
            if not selected or selected is first:
                self.rows.scrollToTop()
        self.reset.setEnabled(modified)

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
