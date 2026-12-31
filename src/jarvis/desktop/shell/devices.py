"""Connection indicators shared by the conversation header and the office."""

from functools import partial

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPolygonF
from PySide6.QtWidgets import (
    QApplication, QGraphicsDropShadowEffect, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget,
)

from ..i18n import labels, tr
from ..design import color
from ..services.session import desktop_target


_NAMES = labels({"server": "服务器", "windows": "Windows", "mac": "Mac"})


def device_name(session, key):
    return _NAMES.get(key, key) + (tr(" · 本机") if session.data.get("device") == key else "")


def device_status(session, key):
    # A disconnected Session keeps its last snapshot. Never show stale green
    # indicators or infer desktop permissions from a device heartbeat.
    if getattr(session, "authorization_lost", False) or getattr(session, "_closed", False):
        return False, tr("连接已断开")
    if not session.online:
        if key == "server":
            return False, tr("正在连接 Jarvis 服务") if session.loading else tr("连接中断，正在重连")
        return False, tr("等待服务器连接")
    if key == "server":
        return True, tr("Jarvis 服务已连接")
    peers = session.data.get("online")
    if isinstance(peers, dict):
        if key not in peers:
            return False, tr("未登记此设备")
        if peers[key] is True:
            return True, tr("设备已连接")
        if peers[key] is False:
            return False, tr("未检测到设备在线")
    return False, tr("暂时无法确认状态")


def _remote_target(session, key):
    local = session.data.get("device")
    if local not in ("windows", "mac") or key == local:
        return False
    peers = session.data.get("online")
    return key == "server" or (key in ("windows", "mac") and isinstance(peers, dict) and key in peers)


class _DeviceButton(QPushButton):
    def __init__(self, key, name):
        super().__init__(name)
        self.setObjectName("device" + key.capitalize())
        self.setProperty("flat", True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCheckable(True)
        self.setFixedHeight(36)
        self.healthy = False

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and event.modifiers() in (Qt.NoModifier, Qt.KeypadModifier):
            if not event.isAutoRepeat():
                self.click()
            return
        if event.key() in (Qt.Key_Left, Qt.Key_Right) and not event.modifiers():
            bar = self.parentWidget()
            buttons = list(bar.buttons.values())
            step = 1 if (event.key() == Qt.Key_Right) != self.isRightToLeft() else -1
            target = buttons[(buttons.index(self) + step) % len(buttons)]
            opened = bool(bar.current)
            target.setFocus(Qt.TabFocusReason)
            if opened:
                target.click()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(color("ok" if self.healthy else "error")))
            painter.drawEllipse(QPointF(self.width() / 2, self.height() - 8), 3, 3)


class _Bubble(QWidget):
    dismissRequested = Signal()

    def __init__(self, parent, session):
        super().__init__(parent)
        self.setObjectName("deviceStatusBubble")
        self.session = session
        self._anchor = None
        self._key = ""
        self._selection = self._desktop_press = None
        self.name = QLabel()
        self.name.setTextFormat(Qt.PlainText)
        self.name.setProperty("heading", True)
        self.message = QLabel()
        self.message.setTextFormat(Qt.PlainText)
        self.message.setProperty("muted", True)
        self.desktop = QPushButton()
        self.desktop.setProperty("primary", True)
        self.desktop.setAutoDefault(False)
        self.desktop.setCursor(Qt.PointingHandCursor)
        self.desktop.setFocusPolicy(Qt.StrongFocus)
        self.desktop.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.desktop.pressed.connect(self._begin_desktop)
        self.desktop.clicked.connect(self._open_desktop)
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QVBoxLayout.SetNoConstraint)
        layout.setContentsMargins(15, 19, 15, 13)
        layout.addWidget(self.name)
        layout.addWidget(self.message)
        layout.addWidget(self.desktop)
        self.setAttribute(Qt.WA_NoMousePropagation)
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(18)
        shadow.setOffset(0, 3)
        shadow.setColor(QColor(0, 0, 0, 32))
        self.setGraphicsEffect(shadow)
        self._tip = 0
        self._above = False
        # Qt may deliver hideEvent synchronously, even in a parent that
        # has not yet been shown. Finish creating the action first.
        self.hide()

    def _return_focus(self):
        if self.desktop.hasFocus():
            self._anchor.setFocus(Qt.BacktabFocusReason)

    def hideEvent(self, event):
        # Reusing this button for another device must cancel a held press.
        self._desktop_press = None
        self.desktop.setDown(False)
        super().hideEvent(event)

    def _begin_desktop(self):
        self._desktop_press = self._selection

    def _open_desktop(self):
        key = self._key
        selected, self._desktop_press = self._desktop_press, None
        # A presence update may have arrived between press and release.
        if (not selected or selected != self._selection or selected != desktop_target(self.session, key)
                or not self.desktop.isVisible() or not _remote_target(self.session, key)
                or not device_status(self.session, key)[0]):
            return
        self._return_focus()
        self.dismissRequested.emit()
        if selected == desktop_target(self.session, key):
            self.window().remote.open(key)

    def handle_key(self, target, event):
        key = event.key()
        if key == Qt.Key_Escape:
            self._return_focus()
            self.dismissRequested.emit()
            return True
        if (target is self._anchor and key == Qt.Key_Tab and not event.modifiers()
                and self.desktop.isVisible() and self.desktop.isEnabled()):
            self.desktop.setFocus(Qt.TabFocusReason)
            return True
        if target is self.desktop:
            if key == Qt.Key_Backtab or key == Qt.Key_Tab and event.modifiers() == Qt.ShiftModifier:
                self._return_focus()
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter) and event.modifiers() in (Qt.NoModifier, Qt.KeypadModifier):
                if not event.isAutoRepeat():
                    self.desktop.click()
                return True
        return False

    def place_at(self, plate, key, anchor, avoid=None):
        root = self.parentWidget()
        self.ensurePolished()
        selected = desktop_target(self.session, key)
        if not self.isHidden() and self._key == key and self._selection != selected:
            self.dismissRequested.emit()
            return
        self._selection = selected
        self._anchor, self._key = anchor, key
        title = device_name(self.session, key)
        online, message = device_status(self.session, key)
        remote = _remote_target(self.session, key)
        if remote and online and selected is None:
            online, message = False, tr("配对设备已变化，请核对后再连接。")
        if not (remote and online):
            self._return_focus()
        self.desktop.setVisible(remote)
        self.desktop.setEnabled(remote and online)
        self.layout().setSpacing(6 if remote else 4)
        fields = [(self.name, title, 30), (self.message, message, 30)]
        action_width = action_height = 0
        if remote:
            caption = tr("远程桌面")
            self.desktop.setText(caption)
            self.desktop.setAccessibleDescription(title)
            action = self.desktop.sizeHint()
            action_width, action_height = action.width() + 30, action.height() + 8
            padding = action_width - self.desktop.fontMetrics().horizontalAdvance(caption)
            fields.append((self.desktop, caption, padding))
        x = round(plate.center().x())
        margin = max(2, min(10, x - 2, root.width() - x - 2))
        start, end = margin, root.width() - margin
        name_metrics, metrics = self.name.fontMetrics(), self.message.fontMetrics()
        height = name_metrics.height() + metrics.height() + 38 + action_height
        below = round(plate.bottom()) + 2
        above = round(plate.top()) - 2
        bottom = root.contentsRect().bottom() - 1
        height = min(height, max(1, bottom))
        self._above = below + height > bottom and above >= height + 2
        y = min(above - height if self._above else below, bottom - height)
        if avoid and y < avoid.bottom() and y + height > avoid.top():
            if avoid.center().x() < root.width() / 2:
                start = max(start, round(avoid.right()) + 4)
            else:
                end = min(end, round(avoid.left()) - 4)
        width = min(max(164, action_width, name_metrics.horizontalAdvance(title) + 32,
                        metrics.horizontalAdvance(message) + 32), max(1, end - start))
        for label, text, padding in fields:
            visible = label.fontMetrics().elidedText(text, Qt.ElideRight, max(0, width - padding))
            label.setText(visible)
            label.setAccessibleName(text)
            label.setToolTip(text if visible != text else "")
        self.layout().setContentsMargins(15, 13 if self._above else 19, 15, 19 if self._above else 13)
        # A partly visible machine can be behind the rail. Keep the tail
        # inside the card even when the original centre is no longer reachable.
        left = max(start, min(end - width, x - width // 2))
        self._tip = max(1, min(width - 1, x - left))
        self.setGeometry(left, max(0, y), width, height)
        self.update()

    def paintEvent(self, event):
        box = QPainterPath()
        box.addRoundedRect(QRectF(self.rect()).adjusted(0.5, 7.5, -0.5, -0.5), 11, 11)
        arrow = QPainterPath()
        base = max(18, min(self.width() - 18, self._tip))
        arrow.addPolygon(QPolygonF([QPointF(base - 8, 9), QPointF(self._tip, 1), QPointF(base + 8, 9)]))
        arrow.closeSubpath()
        with QPainter(self) as painter:
            if self._above:
                painter.translate(0, self.height())
                painter.scale(1, -1)
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QColor(color("border")))
            painter.setBrush(QColor(color("bg")))
            painter.drawPath(box.united(arrow))


class DevicePopup(_Bubble):
    """Status bubble anchored to a device in the office viewport."""

    def __init__(self, office, session):
        super().__init__(office, session)
        self.dismissRequested.connect(self.dismiss)
        self.current = ""
        self._plate = QRectF()
        self._geometry = None

    def description(self, key):
        return f"{device_name(self.session, key)}，{device_status(self.session, key)[1]}"

    def _viewport(self):
        office = self.parentWidget()
        rail = getattr(self.window(), "view_rail", None)
        avoid = QRectF()
        if rail is not None and rail.isVisible():
            offset = office.mapFromGlobal(rail.mapToGlobal(QPoint()))
            avoid = QRectF(rail.rect().translated(offset))
        return QRectF(office.contentsRect()), avoid

    def toggle(self, key, plate):
        was_open = key == self.current
        self.dismiss()
        if was_open or not self.parentWidget().isVisible():
            return
        self.current = key
        self._plate = plate
        self.refresh()
        if self.current:
            self.show()
            self.raise_()
            QApplication.instance().installEventFilter(self)

    def sync(self, plates):
        # Scene paints can run many times per second. Only reposition when
        # the selected plate or its viewport actually changes.
        if self.current:
            plate = plates.get(self.current)
            if plate is None:
                self.dismiss()
            elif plate != self._plate or self._geometry != self._viewport():
                self._plate = plate
                self.refresh()

    def refresh(self):
        if not self.current:
            return
        self._geometry = bounds, rail = self._viewport()
        visible = bounds.intersected(self._plate)
        if visible.isEmpty() or getattr(self.session, "authorization_lost", False):
            self.dismiss()
            return
        self.place_at(visible, self.current, self.parentWidget(), rail)

    def dismiss(self):
        if self.current:
            QApplication.instance().removeEventFilter(self)
            self.current = ""
            self.hide()
            self.parentWidget().update()

    def eventFilter(self, target, event):
        kind = event.type()
        if kind == QEvent.KeyPress and self.handle_key(target, event):
            return True
        office = self.parentWidget()
        # Focus may move between the office and its action. The destination's
        # FocusIn below dismisses the popup when focus leaves both.
        if (kind == QEvent.WindowDeactivate and target is self.window()
                or target is office and kind in (QEvent.Hide, QEvent.Wheel)):
            self.dismiss()
        elif kind in (QEvent.MouseButtonPress, QEvent.FocusIn) and isinstance(target, QWidget):
            if target is self.desktop:
                return False
            if target is self or self.isAncestorOf(target):
                return kind == QEvent.MouseButtonPress and event.button() == Qt.LeftButton
            # The office toggles this plate on release. Let other clicks
            # through after dismissal so another device opens in one click.
            if target is not office or kind == QEvent.MouseButtonPress and (
                    event.button() != Qt.LeftButton or not self._plate.contains(event.position())):
                self.dismiss()
        return False


class DeviceBar(QWidget):
    def __init__(self, window):
        super().__init__()
        self.setObjectName("onlineDevices")
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.session = window.s
        self.buttons = {}
        self.current = ""
        self._pressed = None
        self.bubble = _Bubble(window.centralWidget(), self.session)
        self.bubble.dismissRequested.connect(self.dismiss)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        for key, name in _NAMES.items():
            button = self.buttons[key] = _DeviceButton(key, name)
            button.pressed.connect(partial(self._begin, key))
            button.clicked.connect(partial(self._toggle, key))
            layout.addWidget(button, 1)

    def sizeHint(self):
        # Reserve identical columns so the middle device stays on the header axis.
        size = super().sizeHint()
        widest = max(button.sizeHint().width() for button in self.buttons.values())
        size.setWidth(len(self.buttons) * max(62, widest))
        return size

    def refresh(self):
        for key, button in self.buttons.items():
            if button.text() != _NAMES[key]:
                button.setText(_NAMES[key])
            healthy, message = device_status(self.session, key)
            name = device_name(self.session, key)
            if button.healthy != healthy:
                button.healthy = healthy
                button.update()
            button.setAccessibleName(name)
            button.setAccessibleDescription(message)
            if self.current == key:
                self._place(button)

    def _place(self, button):
        plate = QRectF(button.rect())
        plate.moveTopLeft(button.mapTo(self.bubble.parentWidget(), QPoint()))
        self.bubble.place_at(plate, self.current, button)

    def _begin(self, key):
        self._pressed = key, desktop_target(self.session, key)

    def _toggle(self, key):
        pressed, self._pressed = self._pressed, None
        self.dismiss()
        if pressed != (key, desktop_target(self.session, key)):
            self.buttons[key].setChecked(False)
            return
        if self.buttons[key].isChecked():
            self.current = key
            button = self.buttons[key]
            button.setFocus()
            self.refresh()
            self.bubble.show()
            self.bubble.raise_()
            QApplication.instance().installEventFilter(self)

    def dismiss(self):
        if self.current:
            QApplication.instance().removeEventFilter(self)
            self.buttons[self.current].setChecked(False)
            self.current = ""
            self.bubble.hide()

    def hideEvent(self, event):
        self.dismiss()
        super().hideEvent(event)

    def eventFilter(self, target, event):
        kind = event.type()
        if kind == QEvent.KeyPress and self.bubble.handle_key(target, event):
            return True
        if kind == QEvent.WindowDeactivate and target is self.window():
            self.dismiss()
        elif kind in (QEvent.Move, QEvent.Resize) and isinstance(target, QWidget):
            # A connection banner can move the splitter without moving the
            # device bar inside its parent.
            button = self.buttons[self.current]
            if target is button or target.isAncestorOf(button):
                self._place(button)
        elif kind in (QEvent.MouseButtonPress, QEvent.FocusIn) and isinstance(target, QWidget):
            if (target is not self.buttons[self.current] and target is not self.bubble
                    and not self.bubble.isAncestorOf(target)):
                self.dismiss()
        return False
