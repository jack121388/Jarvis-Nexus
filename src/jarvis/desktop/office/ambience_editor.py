"""Native editor and content-free, local preview for office preferences."""

from PySide6.QtCore import QRectF, QSignalBlocker, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath
from PySide6.QtWidgets import (QComboBox, QGridLayout, QLabel, QSizePolicy, QStyledItemDelegate,
                               QStyle, QStyleOptionComboBox, QStylePainter, QWidget)

from ..design import color
from ..i18n import bind, labeled, tr
from ..shell.actions import _ActionRow, _Panel, _button, _label
from .ambience import OPTIONS, ORDERS, _editable, _write
from .room import Room
from .scenes import Ambience, DISPLAY_SCENES


_NAMES = {"windows": "Windows", "server": "服务器", "mac": "Mac"}


class _Choice(QComboBox):
    def __init__(self, field, title):
        super().__init__()
        self.setObjectName("office_" + field)
        bind(self, "accessibleName", title)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setItemDelegate(QStyledItemDelegate(self))
        self.setStyleSheet("QComboBox { combobox-popup: 0; }")
        self.currentTextChanged.connect(self.setToolTip)

    def wheelEvent(self, event):
        # Scrolling the page must not silently edit a setting.
        if self.view().isVisible():
            super().wheelEvent(event)
        else:
            event.ignore()

    def paintEvent(self, event):
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        rect = self.style().subControlRect(QStyle.CC_ComboBox, option, QStyle.SC_ComboBoxEditField, self)
        option.currentText = self.fontMetrics().elidedText(option.currentText, Qt.ElideRight, max(1, rect.width() - 6))
        with QStylePainter(self) as p:
            p.drawComplexControl(QStyle.CC_ComboBox, option)
            p.drawControl(QStyle.CE_ComboBoxLabel, option)


class _Preview(QWidget):
    """A real room crop, with only the three layout names and no activity."""

    def __init__(self, base, compact):
        super().__init__()
        self.base = base
        self.room = Room()
        self.order = Ambience().order
        self.setFixedHeight(84 if compact else 128)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        bind(self, "accessibleName", "环境预览")

    def display(self, options):
        self.room.set_scene(options.display_index(self.base), options)
        self.order = options.order
        self.update()

    def paintEvent(self, event):
        world = max(720, round(self.width() * 104 / (self.height() - 30)))
        frame = self.room._render((world, 428, world // 2, (), 428), 2.)
        with QPainter(self) as p:
            shape = QPainterPath()
            shape.addRoundedRect(QRectF(self.rect()), 10, 10)
            p.setClipPath(shape)
            # Preserve square pixels as the dialog narrows or grows.
            height = self.height() * frame.width() / max(1, self.width())
            p.drawImage(QRectF(self.rect()), frame, QRectF(0, 0, frame.width(), min(height, frame.height())))
            width = self.width() / 3
            for i, role in enumerate(self.order):
                box = QRectF(i * width + 5, self.height() - 32, width - 10, 26)
                p.setPen(Qt.NoPen)
                p.setBrush(QColor("#d91b1b32"))
                p.drawRoundedRect(box, 7, 7)
                p.setPen(QColor("#fff9e9"))
                label = p.fontMetrics().elidedText(tr(_NAMES[role]), Qt.ElideRight, int(box.width()) - 8)
                p.drawText(box, Qt.AlignCenter, label)


class Editor(_Panel):
    def __init__(self, window, parent, context, options):
        super().__init__(parent, tr("办公室环境"), 564)
        self.w, self.context, self.original = window, context, options
        self.setObjectName("officeAmbience")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        if self.compact:
            self.content.setSpacing(5)
            self.layout().setSpacing(5)
        self.preview = _Preview(window.s.current_scene(), self.compact)
        self.content.addWidget(self.preview)
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(2 if self.compact else 5)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        self.content.addLayout(grid)
        self.fields = {}
        entries = list(OPTIONS.items()) + [("order", ("设备分区（从左到右）", ()))]
        for i, (field, (title, choices)) in enumerate(entries):
            combo = self.fields[field] = _Choice(field, title)
            label = labeled(QLabel, title)
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            label.setBuddy(combo)
            row, col = divmod(i, 2)
            grid.addWidget(label, row * 3, col)
            grid.addWidget(combo, row * 3 + 1, col)
            grid.setRowMinimumHeight(row * 3 + 2, 1 if self.compact else 4)
            if field == "order":
                for index, keys in enumerate(ORDERS):
                    names = "  ·  ".join(tr(_NAMES[k]) for k in keys)
                    combo.addItem("\u2066" + names + "\u2069", index)
            for key, name in choices:
                caption = tr(name)
                if field == "theme" and not key:
                    caption += " · " + tr(DISPLAY_SCENES[self.preview.base].name)
                combo.addItem(caption, key)
            for index in range(combo.count()):
                combo.setItemData(index, combo.itemText(index), Qt.ToolTipRole)
            combo.currentIndexChanged.connect(self._refresh)

        note = tr("环境设置仅影响本机上的当前对话，天气特效不读取实际天气。")
        if not context[0].registration:
            note += " " + tr("设备未登记，设置仅在本次运行中生效。")
        self.content.addWidget(_label(note, muted=True))
        self.message = _label("")
        self.message.setStyleSheet("color:" + color("error"))
        self.message.hide()
        self.layout().addWidget(self.message)
        footer = _ActionRow()
        self.reset = labeled(_button, "恢复默认", lambda: self._set(Ambience()))
        self.save = labeled(_button, "保存", self._save, True)
        footer.row.addWidget(self.reset)
        footer.row.addStretch()
        footer.row.addWidget(labeled(_button, "取消", self.reject))
        footer.row.addWidget(self.save)
        self.layout().addWidget(footer)
        self._set(options)
        self.fit()
        window.s.changed.connect(self._check)

    def _set(self, options):
        for name, combo in self.fields.items():
            value = ORDERS.index(options.order) if name == "order" else getattr(options, name)
            with QSignalBlocker(combo):
                combo.setCurrentIndex(combo.findData(value))
            combo.setToolTip(combo.currentText())
        self._refresh()

    def _refresh(self):
        values = {name: combo.currentData() for name, combo in self.fields.items()}
        values["order"] = ORDERS[values["order"]]
        self.options = Ambience(**values)
        self.reset.setEnabled(self.options != Ambience())
        self.save.setEnabled(bool(self.context and self.options != self.original))
        self.preview.display(self.options)

    def _check(self):
        if self.context and _editable(self.w) == self.context:
            return True
        self.context = None
        self.save.setEnabled(False)
        self.area.setEnabled(False)
        self.reset.setEnabled(False)
        self.message.setText(tr("对话已变化，请重新选择场景"))
        self.message.show()
        return False

    def _save(self):
        if not self._check():
            return
        if not _write(self.w, self.context[0], self.options):
            self.message.setText(tr("无法保存办公室环境，请检查本机设置目录的写入权限"))
            self.message.show()
            return
        self.w._refresh_scene()
        self.accept()
