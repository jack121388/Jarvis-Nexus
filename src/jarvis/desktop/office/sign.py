"""A hanging sign above the room, independent of its camera and hit map."""

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, Qt, Signal, QVariantAnimation
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath
from PySide6.QtWidgets import QAbstractButton, QApplication, QStyleOptionMenuItem, QToolTip, QWidget

from ..i18n import bind, tr
from ..design import ComposerMenu, color, icon, motion_curve, motion_enabled, on_motion_disabled
from .room import scene_preview
from .scenes import DISPLAY_SCENES, valid_display_scene, valid_scene


def _plank(p, x, y, w, h, tone):
    # Stepped ends stay crisp at the same pixel pitch as the office furniture.
    p.fillRect(x + 4, y, w - 8, h, tone)
    p.fillRect(x + 2, y + 2, w - 4, h - 4, tone)
    p.fillRect(x, y + 4, w, h - 8, tone)


class _SceneMenu(ComposerMenu):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("sceneMenu")
        self.setCursor(Qt.PointingHandCursor)
        bounds = parent.screen().availableGeometry().adjusted(6, 6, -6, -6)
        self.setMinimumWidth(min(180, bounds.width()))
        # On a short screen Qt otherwise wraps the last scenes into a
        # second column, which can extend past the edge at high scaling.
        box = QRect(parent.mapToGlobal(QPoint()), parent.size())
        room = max(box.top() - bounds.top(), bounds.bottom() - box.bottom()) - 3
        count = len(DISPLAY_SCENES) + 1
        if room < count * self.fontMetrics().height() + 24:
            room = bounds.height()
        row = (room - 24) // count
        padding = min(7, max(0, (row - self.fontMetrics().height()) // 2))
        # Qt mirrors the text inset on RTL styles. Reserve room at both
        # ends there so a platform's mirroring never lands on the thumbnail.
        left, right = (56, 56) if self.isRightToLeft() else (56, 32)
        self.setStyleSheet("""
            QMenu::item { padding: %dpx %dpx %dpx %dpx; }
            QMenu::indicator { width: 0; height: 0; }
        """ % (padding, right, padding, left))
        # QMenu measures the action text before initStyleOption is called.
        label_width = max(1, bounds.width() - left - right - 22)
        for i, scene in enumerate(DISPLAY_SCENES):
            name = tr(scene.name)
            if not valid_scene(i):
                name = tr("{} · 本机", name)
            action = self.addAction(self.fontMetrics().elidedText(name, Qt.ElideRight, label_width))
            action.setToolTip(name)
            action.setData(i)
            action.setCheckable(True)
            action.setChecked(i == parent.index)
        self.addSeparator()
        settings = tr("办公室环境")
        self.settings = self.addAction(self.fontMetrics().elidedText(settings, Qt.ElideRight, label_width))
        self.settings.setToolTip(settings)

    def place(self):
        sign = self.parentWidget()
        box = QRect(sign.mapToGlobal(QPoint()), sign.size())
        bounds = sign.screen().availableGeometry().adjusted(6, 6, -6, -6)
        size = self.sizeHint()
        x = box.left() + (box.width() - size.width()) // 2
        y = box.bottom() + 4
        if y + size.height() > bounds.bottom() + 1 and box.top() - 3 - size.height() >= bounds.top():
            y = box.top() - 3 - size.height()
        point = QPoint(max(bounds.left(), min(x, bounds.right() - size.width() + 1)),
                       max(bounds.top(), min(y, bounds.bottom() - size.height() + 1)))
        if self.isVisible():
            self.move(point)
        else:
            self.popup(point)
            QApplication.instance().installEventFilter(self)

    def hideEvent(self, event):
        QApplication.instance().removeEventFilter(self)
        super().hideEvent(event)

    def eventFilter(self, target, event):
        if (event.type() in (QEvent.Move, QEvent.Resize) and isinstance(target, QWidget)
                and (target is self.parentWidget() or target.isAncestorOf(self.parentWidget()))):
            self.place()
        return super().eventFilter(target, event)

    def event(self, event):
        if event.type() == QEvent.ToolTip:
            action = self.actionAt(event.pos())
            if action and action.toolTip() != action.text():
                QToolTip.showText(event.globalPos(), action.toolTip(), self, self.actionGeometry(action))
                return True
        return super().event(event)

    def initStyleOption(self, option, action):
        super().initStyleOption(option, action)
        # Keep the action checked for accessibility. Cocoa would otherwise
        # paint another check behind the preview despite the indicator style.
        option.checkType = QStyleOptionMenuItem.NotCheckable
        option.checked = False

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Home, Qt.Key_End):
            self.setActiveAction(self.actions()[0 if event.key() == Qt.Key_Home else -1])
            event.accept()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        # Keep the native menu's labels, navigation and hit testing. Only the
        # room previews and the check at the end of each row are custom.
        super().paintEvent(event)
        with QPainter(self) as p:
            p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
            edge = QColor(color("fg"))
            edge.setAlpha(32)
            p.setPen(edge)
            for action in self.actions():
                row = self.actionGeometry(action)
                if action.isSeparator() or not row.intersects(event.rect()):
                    continue
                y = row.center().y()
                x = row.right() - 28 if self.isRightToLeft() else row.left() + 28
                if action is self.settings:
                    icon("settings").paint(p, QRect(x - 9, y - 9, 18, 18))
                    continue
                h = min(22, row.height() - 4)
                w = round(h * 40 / 22)
                box = QRectF(x - w / 2, y - h / 2, w, h)
                shape = QPainterPath()
                shape.addRoundedRect(box, 4, 4)
                p.save()
                p.setClipPath(shape)
                p.drawImage(box, scene_preview(action.data()))
                p.restore()
                p.drawPath(shape)
                if action.isChecked():
                    x = row.left() + 7 if self.isRightToLeft() else row.right() - 24
                    icon("check").paint(p, QRect(x, y - 9, 18, 18))


class SceneSign(QAbstractButton):
    selected = Signal(int)
    ambienceRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("sceneSign")
        self.setFixedSize(140, 40)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self._highlight = QVariantAnimation(self)
        self._highlight.setDuration(140)
        self._highlight.setEasingCurve(motion_curve("ease"))
        self._highlight.setStartValue(0.)
        self._highlight.setEndValue(1.)
        self._highlight.valueChanged.connect(self.update)
        self._highlight.stateChanged.connect(self.update)
        on_motion_disabled(self._highlight.stop)
        self.clicked.connect(self._open)
        self.before_open = None
        self._menu = self._context = None
        self.index = -1
        self.set_scene(0, ())

    def set_scene(self, index, context):
        index = index if valid_display_scene(index) else 0
        if index == self.index and self._context == context:
            return
        self.dismiss()
        self._context, self.index = context, index
        bind(self, "text", DISPLAY_SCENES[index].name)
        self.setToolTip(tr("切换办公室场景") + " · " + self.text())
        self.setAccessibleName(tr("切换场景，当前为{}", self.text()))
        self.update()

    def dismiss(self, *, stale=True):
        self.setDown(False)
        menu, self._menu = self._menu, None
        if menu is not None:
            interrupted = stale and QApplication.activePopupWidget() is menu
            menu.close()
            # Do not let Return intended for a displaced menu send a draft.
            if interrupted and not QApplication.activePopupWidget():
                (self.parentWidget() or self).setFocus(Qt.OtherFocusReason)

    def hideEvent(self, event):
        self._highlight.stop()
        self.dismiss()
        super().hideEvent(event)

    def changeEvent(self, event):
        if event.type() == QEvent.EnabledChange and not self.isEnabled():
            self.dismiss()
        super().changeEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Down):
            if not event.isAutoRepeat():
                self.click()
            event.accept()
        else:
            super().keyPressEvent(event)

    def _open(self):
        if not self.isVisible() or not self.isEnabled() or self._menu is not None:
            return
        if self.before_open and not self.before_open():
            return
        menu = self._menu = _SceneMenu(self)

        def select(action):
            # Qt can hide the popup before delivering the selected action.
            # A context change revokes this menu even on an A-B-A round trip.
            if self._menu is menu and self.isEnabled() and self.isVisible():
                self.dismiss(stale=False)
                if action is menu.settings:
                    self.ambienceRequested.emit()
                elif valid_display_scene(action.data()) and action.data() != self.index:
                    self.selected.emit(action.data())

        def released():
            if self._menu is menu:
                self._menu = None

        menu.triggered.connect(select)
        menu.aboutToHide.connect(self.update)
        menu.aboutToHide.connect(menu.deleteLater)
        menu.destroyed.connect(released)
        menu.place()
        menu.setActiveAction(menu.actions()[self.index])
        self.update()

    def enterEvent(self, event):
        if self.isEnabled() and motion_enabled():
            self._highlight.setDirection(QVariantAnimation.Forward)
            self._highlight.start()
        super().enterEvent(event)

    def leaveEvent(self, event):
        if self.isEnabled() and motion_enabled():
            self._highlight.setDirection(QVariantAnimation.Backward)
            self._highlight.start()
        super().leaveEvent(event)

    def paintEvent(self, event):
        opened = self._menu is not None and self._menu.isVisible()
        hover = float(self.underMouse() or opened)
        if not opened and self._highlight.state() == QVariantAnimation.Running:
            hover = self._highlight.currentValue()
        focus = self.hasFocus() and self.property("focusVisible")
        accent = QColor(DISPLAY_SCENES[self.index].accent)
        edge, brass = QColor("#563337"), QColor("#ffce79")
        with QPainter(self) as p:
            if not self.isEnabled():
                p.setOpacity(.62)
            for x in (19, 115):
                p.fillRect(x, 0, 6, 9, edge)
                p.fillRect(x + 2, 0, 2, 7, brass)
                p.fillRect(x + 1, 2, 4, 2, QColor("#9e5734"))
            if self.isDown() or opened:
                p.translate(0, 1)
            if focus:
                _plank(p, 0, 3, 140, 36, QColor(color("focus")))
            _plank(p, 2, 5, 136, 32, edge)
            _plank(p, 4, 7, 132, 28, QColor("#b66d41"))
            _plank(p, 4, 7, 132, 25, QColor(255, 206 + round(29 * hover), 121 + round(49 * hover)))
            _plank(p, 7, 9, 126, 22, QColor("#784333"))
            _plank(p, 9, 11, 122, 18, accent.darker(215 - round(30 * hover)))
            for x in (10, 127):
                p.fillRect(x, 18, 3, 4, brass)
                p.fillRect(x, 18, 2, 2, QColor("#fff7d2"))
            # A four-point glint balances the menu arrow across the lettering.
            p.save()
            if self.isRightToLeft():
                p.translate(self.width(), 0)
                p.scale(-1, 1)
            p.fillRect(21, 15, 2, 10, brass)
            p.fillRect(17, 19, 10, 2, brass)
            p.fillRect(20, 18, 4, 4, QColor("#fff9cf"))
            for n in range(3):
                p.fillRect(113 + n * 2, 18 + (2 - n if opened else n) * 2, 10 - n * 4, 2, brass)
            p.restore()
            font = p.font()
            font.setFamilies(["Microsoft YaHei UI", "PingFang SC"])
            font.setPixelSize(15)
            font.setWeight(QFont.Bold)
            while font.pixelSize() > 10 and QFontMetrics(font).horizontalAdvance(self.text()) > 82:
                font.setPixelSize(font.pixelSize() - 1)
            p.setFont(font)
            p.setPen(QColor("#fffcdf"))
            p.drawText(QRect(28, 7, 84, 26), Qt.AlignCenter, p.fontMetrics().elidedText(self.text(), Qt.ElideRight, 84))
