"""The project menu shared by the composer and the new conversation heading."""

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QInputMethodEvent, QPainter
from PySide6.QtWidgets import (
    QApplication, QBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton,
    QStyle, QStyledItemDelegate, QStyleOptionViewItem, QVBoxLayout, QWidget, QWidgetAction,
)

from ..i18n import bind, project_name, labeled, tr
from ..design import ComposerMenu, ProjectLabels, color, icon, project_text, protect_ime


_ROW = 34
_OUTSIDE = "不在项目中工作"
_ID = Qt.ItemDataRole.UserRole


class _Row(QStyledItemDelegate):
    def __init__(self, items, projects, pid):
        super().__init__(items)
        self.labels = ProjectLabels(projects)
        self.pid = pid

    def sizeHint(self, option, index):
        return QSize(1, _ROW)

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if option.rect.width() > 0:
            option.text = project_text(option.text, self.labels, option.fontMetrics, option.rect.width() - 65)

    def paint(self, painter, option, index):
        option = QStyleOptionViewItem(option)
        self.initStyleOption(option, index)
        rect = option.rect
        enabled = bool(index.flags() & Qt.ItemFlag.ItemIsEnabled)
        ink = "fg" if enabled else "disabled"
        painter.save()
        if enabled and option.state & (QStyle.State_Selected | QStyle.State_MouseOver | QStyle.State_HasFocus):
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QColor(color("focus")) if option.state & QStyle.State_HasFocus else Qt.NoPen)
            painter.setBrush(QColor(color("active" if option.state & QStyle.State_Selected else "hover")))
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 11, 11)
        painter.setPen(QColor(color(ink)))
        y = rect.top() + (rect.height() - 16) // 2
        leading = QStyle.visualRect(option.direction, rect, QRect(rect.left() + 9, y, 16, 16))
        icon("chat" if index.row() == 0 else "folder", 16, ink).paint(painter, leading)
        area = QStyle.visualRect(option.direction, rect, rect.adjusted(33, 0, -32, 0))
        align = QStyle.visualAlignment(option.direction, Qt.AlignLeft | Qt.AlignVCenter)
        painter.drawText(area, align, option.text)
        if enabled and index.data(_ID) == self.pid:
            trailing = QStyle.visualRect(option.direction, rect, QRect(rect.right() - 24, y, 16, 16))
            icon("check", 16).paint(painter, trailing)
        painter.restore()


class _List(QListWidget):
    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            if not event.isAutoRepeat() and self.currentItem():
                self.itemActivated.emit(self.currentItem())
            return
        super().keyPressEvent(event)


class _Filter(QLineEdit):
    def __init__(self, items):
        super().__init__()
        self.items = items
        protect_ime(self)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key_Escape and self._ime_guard.composing:
            QApplication.inputMethod().reset()
            QApplication.sendEvent(self, QInputMethodEvent())
            return
        if key in (Qt.Key_Up, Qt.Key_Down) and not event.modifiers():
            if not self._ime_guard.composing:
                step = 1 if key == Qt.Key_Down else -1
                count = self.items.count()
                start = self.items.currentRow()
                if start == -1 and step < 0:
                    start = 0
                for offset in range(1, count + 1):
                    item = self.items.item((start + step * offset) % count)
                    if not item.isHidden() and item.flags() & Qt.ItemIsEnabled:
                        self.items.setCurrentItem(item)
                        self.items.scrollToItem(item)
                        break
            return
        super().keyPressEvent(event)


class ProjectPicker(ComposerMenu):
    chosen = Signal(str, bool)
    delete_current = Signal()
    cancelled = Signal()

    def __init__(self, parent, projects, current):
        super().__init__(parent)
        self.setObjectName("projectPicker")
        bind(self, 'accessibleName', "选择项目")
        self.setAttribute(Qt.WA_TranslucentBackground)
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)

        items = self.items = _List()
        query = self.query = _Filter(items)
        query.setObjectName("projectFilter")
        bind(query, 'accessibleName', "搜索项目")
        bind(query, 'placeholderText', "搜索项目")
        query.addAction(icon("search", 16, "muted"), QLineEdit.LeadingPosition)
        query.setStyleSheet("QLineEdit#projectFilter { border: none; padding: 2px 4px; }")
        query.setFixedHeight(_ROW)
        query.setClearButtonEnabled(True)
        layout.addWidget(query)

        items.setObjectName("projectList")
        items.setProperty("wrapItemTips", True)
        bind(items, 'accessibleName', "项目列表")
        items.setUniformItemSizes(True)
        items.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        items.viewport().setCursor(Qt.PointingHandCursor)
        items.setMouseTracking(True)
        items.setItemDelegate(_Row(items, projects, current))
        outside = [p for p in projects if p.get("unscoped") is True]
        # Only the server can supply an independent workspace. Never substitute
        # the current project or infer this choice from a user-entered name.
        rows = [outside[0] if len(outside) == 1 else None]
        rows.extend(sorted((p for p in projects if p.get("unscoped") is not True),
                           key=lambda p: p["id"] != current))
        for i, project in enumerate(rows):
            name = project_name(project, parent.s) if i else tr(_OUTSIDE)
            if i and name == tr(_OUTSIDE):
                name += tr("（项目）")
            item = QListWidgetItem(name, items)
            item.setData(Qt.AccessibleTextRole, name)
            if project is None:
                item.setFlags(Qt.NoItemFlags)
                bind(item, 'toolTip', "更新服务器后可在项目外工作")
            else:
                item.setData(_ID, project["id"])
                item.setToolTip(name)
                if project["id"] == current:
                    items.setCurrentItem(item)
                    item.setData(Qt.AccessibleDescriptionRole, tr("已选择"))
        self._list_height = _ROW * min(len(rows), 7)
        items.setFixedHeight(self._list_height)
        layout.addWidget(items)
        self.empty = labeled(QLabel, "没有匹配的项目", items.viewport())
        self.empty.setProperty("muted", True)
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        self.empty.hide()

        create = self.create = QPushButton(icon("folderPlus", 16), tr("  新建项目"))
        bind(create, 'accessibleName', "新建项目")
        create.setFixedHeight(_ROW)
        create.setProperty("flat", True)
        align = "right" if self.isRightToLeft() else "left"
        create.setStyleSheet("QPushButton { text-align: %s; padding: 0 8px; border-radius: 12px; }" % align)
        create.setCursor(Qt.PointingHandCursor)
        footer = self.footer = QBoxLayout(QBoxLayout.LeftToRight)
        footer.addWidget(create, 1)
        layout.addLayout(footer)
        self.remove = None
        active = next((p for p in projects if p["id"] == current and not p.get("unscoped")), None)
        if active:
            remove = self.remove = QPushButton(icon("trash", 16, "error"), tr(" 删除当前项目"))
            remove.setObjectName("deleteCurrentProject")
            remove.setToolTip(tr("删除当前项目“") + project_name(active, parent.s) + "”")
            remove.setAccessibleName(remove.toolTip())
            remove.setFixedHeight(_ROW)
            remove.setProperty("flat", True)
            remove.setStyleSheet("QPushButton { padding: 0 8px; border-radius: 12px; }")
            remove.setCursor(Qt.PointingHandCursor)
            remove.clicked.connect(self._delete)
            footer.addWidget(remove)
        self.content = QWidgetAction(self)
        self.content.setDefaultWidget(panel)
        self.addAction(self.content)
        query.textChanged.connect(self._search)
        query.returnPressed.connect(lambda: self._choose(items.currentItem()))
        items.itemClicked.connect(self._choose)
        items.itemActivated.connect(self._choose)
        create.clicked.connect(lambda: self._finish("", False))

    def focusNextPrevChild(self, forward):
        # QMenu normally moves between actions. This menu has one widget
        # action containing independently focusable controls.
        fields = (self.query, self.items, self.create)
        if self.remove and self.remove.isEnabled():
            fields += (self.remove,)
        current = QApplication.focusWidget()
        index = fields.index(current) if current in fields else -1
        fields[(index + (1 if forward else -1)) % len(fields)].setFocus(
            Qt.TabFocusReason if forward else Qt.BacktabFocusReason)
        return True

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.close()
            self.cancelled.emit()
        elif event.key() in (Qt.Key_Return, Qt.Key_Enter) and self.create.hasFocus():
            self.create.click()
        elif self.remove and self.remove.hasFocus() and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.remove.click()
        else:
            super().keyPressEvent(event)

    def _search(self, text):
        needle = text.strip().casefold()
        first = None
        for i in range(self.items.count()):
            item = self.items.item(i)
            hidden = needle not in item.text().casefold()
            item.setHidden(hidden)
            if first is None and not hidden and item.flags() & Qt.ItemIsEnabled:
                first = item
        current = self.items.currentItem()
        if not first:
            self.items.setCurrentRow(-1)
        elif not current or current.isHidden() or not current.flags() & Qt.ItemIsEnabled:
            self.items.setCurrentItem(first)
        self.empty.setGeometry(self.items.viewport().rect())
        self.empty.setVisible(not first and self.items.item(0).isHidden())

    def _choose(self, item):
        if item and not item.isHidden() and item.data(_ID) and item.flags() & Qt.ItemIsEnabled:
            self._finish(item.data(_ID), self.items.row(item) == 0)

    def _delete(self):
        if self.isVisible():
            self.close()
            self.delete_current.emit()

    def _finish(self, pid, unscoped):
        if self.isVisible():
            self.close()
            self.chosen.emit(pid, unscoped)

    def open_at(self, anchor):
        self.anchor = anchor
        self.ensurePolished()
        self._actions = [(button, button.text(), button.sizeHint().width())
                         for button in (self.create, self.remove) if button]
        self._place()
        self.query.setFocus(Qt.PopupFocusReason)
        QApplication.instance().installEventFilter(self)

    def hideEvent(self, event):
        QApplication.instance().removeEventFilter(self)
        super().hideEvent(event)

    def eventFilter(self, target, event):
        if (event.type() in (QEvent.Move, QEvent.Resize) and isinstance(target, QWidget)
                and (target is self.anchor or target.isAncestorOf(self.anchor))):
            self._place()
        return super().eventFilter(target, event)

    def _place(self):
        anchor = self.anchor
        box = QRect(anchor.mapToGlobal(QPoint()), anchor.size())
        if not anchor.isVisible():
            box = QRect(anchor.window().mapToGlobal(anchor.window().rect().center()), QSize(1, 1))
        screen = QApplication.screenAt(box.center()) or anchor.screen()
        bounds = screen.availableGeometry().adjusted(6, 6, -6, -6)
        panel = self.content.defaultWidget()
        footer = sum(size for _, _, size in self._actions) + (self.footer.spacing() if self.remove else 0)
        outside = self.items.fontMetrics().horizontalAdvance(self.items.item(0).text()) + 75
        width = min(max(272, outside, footer), 440, bounds.width() - 14)
        for button, text, size in self._actions:
            metrics = button.fontMetrics()
            room = metrics.horizontalAdvance(text) - max(0, size - width)
            caption = metrics.elidedText(text, Qt.ElideRight, max(0, room - 2)) if size > width else text
            if button.text() != caption:
                button.setText(caption)
                if button is self.create:
                    button.setToolTip(text.strip() if text != caption else "")
        self.footer.setDirection(QBoxLayout.TopToBottom if footer > width else QBoxLayout.LeftToRight)
        panel.setFixedWidth(width)
        overhead = panel.layout().sizeHint().height() - self.items.height() + 14
        above = box.top() - 5 - bounds.top()
        below = bounds.bottom() - box.bottom() - 5
        upward = above >= overhead + min(2 * _ROW, self._list_height) or above >= below
        room = (above if upward else below) - overhead
        self.items.setFixedHeight(min(self._list_height, max(1, room // _ROW) * _ROW))
        panel.layout().activate()
        width += 14  # Menu border and padding.
        height = overhead + self.items.height()
        x = box.right() - width + 1 if self.isRightToLeft() else box.left()
        x = max(bounds.left(), min(x, bounds.right() - width + 1))
        y = box.top() - height - 5 if upward else box.bottom() + 6
        y = max(bounds.top(), min(y, bounds.bottom() - height + 1))
        if self.isVisible():
            self.setGeometry(x, y, width, height)
            self.empty.setGeometry(self.items.viewport().rect())
        else:
            self.popup(QPoint(x, y))
