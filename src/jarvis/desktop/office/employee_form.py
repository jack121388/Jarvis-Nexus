"""The native employee editor. Only the selected profile lives in the controls."""

from PySide6.QtCore import QEvent, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup, QComboBox, QGridLayout, QHBoxLayout, QLineEdit, QSizePolicy, QStyle, QStyledItemDelegate,
    QToolButton, QVBoxLayout, QWidget,
)

from ...agent_names import EMPLOYEE_TOOLS, MAX_AVATAR, MAX_INSTRUCTIONS, OCCUPATIONS
from ..chat.answer_text import TextOnlyEdit
from ..design import color, icon, protect_ime
from ..i18n import bind, labeled, tr
from ..shell.actions import _button
from ..shell.devices import device_name
from ..shell.setting_controls import Page, caption
from .sprites import draw_person


JOBS = {
    "auto": "自动", "engineer": "软件工程师", "designer": "UI 设计师", "qa": "测试工程师",
    "operations": "运维工程师", "product": "产品经理", "reviewer": "代码审查员",
}
_TOOLS = {"files": "文件", "shell": "终端", "git": "Git", "web": "网页", "testing": "测试", "design": "设计"}


def portraits():
    """Use the same fixed frames as the office. Zero is reserved for the boss."""
    icons = [icon("account", 28, "muted")]
    for index in range(1, MAX_AVATAR + 1):
        image = QPixmap(72, 108)
        image.setDevicePixelRatio(2)
        image.fill(Qt.transparent)
        with QPainter(image) as painter:
            draw_person(painter, 17, 51, .82, 1, index, "stand", 0)
        icons.append(QIcon(image))
    return icons


class RosterDelegate(QStyledItemDelegate):
    """Keep names and occupations separately legible in a narrow sidebar."""

    def paint(self, painter, option, index):
        rect = option.rect
        selected = option.state & QStyle.State_Selected
        enabled = option.state & QStyle.State_Enabled
        name, _, occupation = index.data().partition("\n")
        avatar = QRect(rect.left() + 3, rect.center().y() - 22, 32, 46)
        text = QStyle.visualRect(option.direction, rect, rect.adjusted(41, 0, -7, 0))
        alignment = Qt.AlignVCenter | (Qt.AlignRight if option.direction == Qt.RightToLeft else Qt.AlignLeft)
        painter.save()
        try:
            painter.setRenderHint(QPainter.Antialiasing)
            if selected or option.state & QStyle.State_MouseOver:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(color("selection" if selected else "hover")))
                painter.drawRoundedRect(rect.adjusted(0, 1, 0, -1), 8, 8)
            index.data(Qt.DecorationRole).paint(painter, QStyle.visualRect(option.direction, rect, avatar))
            font = painter.font()
            for label, secondary in ((name, False), (occupation, True)):
                if secondary:
                    font.setPixelSize(max(12, option.fontMetrics.height() * 2 // 3))
                font.setBold(bool(selected) and not secondary)
                painter.setFont(font)
                line = QRect(text.x(), text.center().y() + (0 if secondary else -text.height() // 2 + 5),
                             text.width(), text.height() // 2 - 4)
                tone = "error" if index.data(Qt.UserRole) else "muted" if secondary else "fg"
                painter.setPen(QColor(color(tone if enabled else "disabled")))
                painter.drawText(line, alignment, painter.fontMetrics().elidedText(label, Qt.ElideRight, line.width()))
        finally:
            painter.restore()


class _Choice(QComboBox):
    def __init__(self):
        super().__init__()
        self.setMinimumContentsLength(1)
        self.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setItemDelegate(QStyledItemDelegate(self))
        self.setFocusPolicy(Qt.StrongFocus)
        self.currentTextChanged.connect(self.setToolTip)

    def wheelEvent(self, event):
        # A wheel over the form should scroll the page without changing a preference.
        event.ignore()

    def paintEvent(self, event):
        rect = self.rect().adjusted(1, 1, -1, -1)
        label = QStyle.visualRect(self.layoutDirection(), rect, rect.adjusted(9, 0, -28, 0))
        arrow = QRect(rect.right() - 22, rect.center().y() - 7, 16, 16)
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            p.setBrush(QColor(color("hover" if self.underMouse() else "bg")))
            p.setPen(QColor(color("focus" if self.hasFocus() else "border")))
            p.drawRoundedRect(rect, 8, 8)
            p.setPen(QColor(color("fg" if self.isEnabled() else "disabled")))
            p.drawText(label, Qt.AlignLeading | Qt.AlignVCenter,
                       self.fontMetrics().elidedText(self.currentText(), Qt.ElideRight, label.width()))
            icon("down", 16, "muted").paint(p, QStyle.visualRect(self.layoutDirection(), rect, arrow))


class _Choices(QWidget):
    """Reflow whole controls for compact windows and long translated labels."""

    def __init__(self, buttons):
        super().__init__()
        self.buttons, self.columns = buttons, 0
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(5)
        self.arrange()

    def arrange(self):
        gap = self.grid.spacing()
        required = max(b.sizeHint().width() for b in self.buttons) + gap
        columns = next((c for c in (12, 6, 4, 3, 2) if len(self.buttons) % c == 0
                        and c * required <= self.width() + gap), 1)
        if self.columns != columns:
            self.columns = columns
            for i, button in enumerate(self.buttons):
                self.grid.removeWidget(button)
                self.grid.addWidget(button, i // columns, i % columns)
            self.updateGeometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.arrange()


def _line():
    field = QLineEdit()
    field.setAcceptDrops(False)
    protect_ime(field)
    return field


def _field(source, key, control, *, counter=None):
    box = QVBoxLayout()
    box.setSpacing(5)
    label = caption(source)
    label.setBuddy(control)
    title = QHBoxLayout()
    title.addWidget(label, 1)
    if counter:
        title.addWidget(counter)
    box.addLayout(title)
    box.addWidget(control)
    control.setObjectName(key)
    bind(control, "accessibleName", source)
    return box


class EmployeeForm(Page):
    edited = Signal()

    def __init__(self, session, icons):
        super().__init__()
        self.s, self.filling = session, False
        self.content.setContentsMargins(0, 2, 8, 4)
        self.content.setSpacing(11)
        self.name, self.specialties = _line(), _line()
        self.content.addLayout(_field("姓名", "employeeName", self.name))
        self.occupation, self.device = _Choice(), _Choice()
        for value in OCCUPATIONS:
            self.occupation.addItem(tr(JOBS[value]), value)
        settings = QHBoxLayout()
        settings.setSpacing(12)
        settings.addLayout(_field("职业", "employeeOccupation", self.occupation), 1)
        settings.addLayout(_field("首选设备", "employeeDevice", self.device), 1)
        self.content.addLayout(settings)
        self.content.addLayout(_field("专长", "employeeSpecialties", self.specialties))
        bind(self.specialties, "placeholderText", "用逗号分隔专长，帮助 Jarvis 匹配任务")
        bind(self.specialties, "toolTip", "用逗号分隔专长，帮助 Jarvis 匹配任务")
        self.instructions = TextOnlyEdit()
        self.instructions.setTabChangesFocus(True)
        self.instructions.setFixedHeight(max(84, self.instructions.fontMetrics().lineSpacing() * 4 + 16))
        self.counter = caption(secondary=True)
        self.counter.setWordWrap(False)
        self.counter.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        instructions = _field("工作指令", "employeeInstructions", self.instructions, counter=self.counter)
        instructions.addWidget(caption("已登记的设备可查看档案。请勿填写密码或密钥。", secondary=True))
        self.content.addLayout(instructions)

        self.tools = {}
        for key in EMPLOYEE_TOOLS:
            button = labeled(_button, _TOOLS[key], self._changed)
            button.setObjectName("employeeTool_" + key)
            button.setAttribute(Qt.WA_LayoutUsesWidgetRect)
            button.setCheckable(True)
            button.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            self.tools[key] = button
        self.tool_grid = _Choices(list(self.tools.values()))
        tools = _field("偏好工具", "employeeTools", self.tool_grid)
        tools.addWidget(caption("不选则自动匹配。工具和设备偏好不会改变权限。", secondary=True))
        self.content.addLayout(tools)

        self.avatar = QButtonGroup(self)
        automatic = labeled(_button, "自动", self._changed)
        automatic.setCheckable(True)
        automatic.setObjectName("employeeAvatar_0")
        bind(automatic, "accessibleDescription", "办公形象")
        self.avatar.addButton(automatic, 0)
        buttons = []
        for index in range(1, MAX_AVATAR + 1):
            choice = QToolButton()
            choice.setObjectName("employeeAvatar_" + str(index))
            choice.setCheckable(True)
            choice.setCursor(Qt.PointingHandCursor)
            choice.setFocusPolicy(Qt.StrongFocus)
            choice.setIcon(icons[index])
            choice.setIconSize(QSize(36, 54))
            choice.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            choice.setAccessibleName(tr("形象 {}", index))
            choice.setToolTip(choice.accessibleName())
            choice.clicked.connect(self._changed)
            self.avatar.addButton(choice, index)
            buttons.append(choice)
        self.gallery = _Choices(buttons)
        self.content.addLayout(_field("办公形象", "employeeAvatars", self.gallery, counter=automatic))
        self.content.addStretch()
        for field in (self.name, self.specialties, self.instructions):
            field.textChanged.connect(self._changed)
        for choice in (self.occupation, self.device):
            choice.currentIndexChanged.connect(self._changed)
        for field in (self.name, self.occupation, self.device, self.specialties, self.instructions,
                      *self.tools.values(), *self.avatar.buttons()):
            field.installEventFilter(self)
        self.refresh_theme()

    def eventFilter(self, field, event):
        # Tab can enter from the sidebar, and arrow keys can change the
        # exclusive portrait selection without going through QScrollArea.
        if (event.type() == QEvent.FocusIn and event.reason() != Qt.MouseFocusReason
                and self.widget() and self.widget().isAncestorOf(field)):
            center = field.mapTo(self.widget(), field.rect().center())
            self.ensureVisible(center.x(), center.y(), 0, field.height() // 2 + 10)
        return super().eventFilter(field, event)

    def refresh_theme(self):
        self.setStyleSheet(f"""
            QToolButton {{ background: {color("code")}; }}
            QToolButton:hover {{ background: {color("hover")}; }}
            QPushButton:checked, QToolButton:checked {{
                background: {color("selection")}; color: {color("accent")}; border-color: {color("accent")};
            }}
            QPushButton[focusVisible=true]:focus, QToolButton[focusVisible=true]:focus {{
                border: 2px solid {color("focus")};
            }}
        """)
        self.gallery.arrange()
        self.tool_grid.arrange()

    def composing(self):
        return self.name._ime_guard.composing or self.specialties._ime_guard.composing or self.instructions.composing

    def _changed(self):
        if not self.filling:
            self.counter.setText(f"{len(self.instructions.message_text())} / {MAX_INSTRUCTIONS}")
            self.edited.emit()

    def fill(self, profile, devices):
        self.filling = True
        try:
            self.name.setText(profile["name"])
            self.occupation.setCurrentIndex(self.occupation.findData(profile["occupation"]))
            self.device.clear()
            self.device.addItem(tr("自动"), "auto")
            for key in devices:
                self.device.addItem(device_name(self.s, key), key)
            self.device.setCurrentIndex(self.device.findData(profile["device"]))
            self.specialties.setText(profile["specialties"])
            self.instructions.setPlainText(profile["instructions"])
            self.counter.setText(f"{len(profile['instructions'])} / {MAX_INSTRUCTIONS}")
            for key, button in self.tools.items():
                button.setChecked(key in profile["tools"])
            self.avatar.button(profile["avatar"]).setChecked(True)
            self.verticalScrollBar().setValue(0)
        finally:
            self.filling = False

    def fields(self):
        return dict(name=self.name.text(), specialties=self.specialties.text(), instructions=self.instructions.message_text(),
                    avatar=self.avatar.checkedId(), occupation=self.occupation.currentData(), device=self.device.currentData(),
                    tools=[key for key, button in self.tools.items() if button.isChecked()])
