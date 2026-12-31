"""Invited screens occupy their own row, outside the office's workstations."""

from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QAbstractButton, QLabel, QToolButton, QToolTip, QWidget

from ..design import color
from ..i18n import bind, tr
from ..services.host_directory import host_status
from .hardware import _hardware


class _Screen(QAbstractButton):
    def __init__(self, shelf):
        super().__init__(shelf)
        self.shelf = shelf
        self.host = self._press = None
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.pressed.connect(self._begin)
        self.clicked.connect(self._request)

    def show_host(self, host):
        if self.host != host:
            self.cancel()
            self.host = host
        self.platform = "Windows" if host.platform == "windows" else "Mac"
        self.caption = (tr("正在更新列表") if self.shelf.updating else
                        tr("申请查看") if host.available else host_status(host.state))
        self.setAccessibleName(host.label + " · " + self.platform)
        self.setAccessibleDescription(self.caption + " · " + tr("仅可查看屏幕，每次都需对方同意"))
        self.setToolTip(self.accessibleName() + "\n" + self.accessibleDescription())
        if not host.available and self.hasFocus():
            # Disabling a focused button lets Qt select the next computer.
            # A subsequent Return must never request that unrelated screen.
            self.shelf._focus_pager()
        self.setEnabled(host.available)
        self.show()
        self.update()

    def cancel(self):
        self._press = None
        self.setDown(False)

    def _begin(self):
        if self._press is None:
            self._press = self.host, self.shelf.view._context

    def _request(self):
        press, self._press = self._press, None
        view = self.shelf.view
        if (press == (self.host, view._context) and self.isVisible() and self.isEnabled()
                and view._current() and view.s.hosts_status == "ready"
                and self.host.origin == view.s.host_origin and self.host.available and self.host in view.s.hosts):
            view.hostRequested.emit(self.host)

    def mouseMoveEvent(self, event):
        # QAbstractButton can emit pressed again on re-entry, even after
        # setDown(False). Moving a held pointer cannot renew a cancelled press.
        if self._press is not None:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self._press = None

    def mouseDoubleClickEvent(self, event):
        # A single release already requested the screen. A second press may
        # now be over a different enrollment or a freshly repaginated row.
        self.cancel()
        event.accept()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Right, Qt.Key_Left) and not event.modifiers():
            self.shelf.step(self.host, 1 if (event.key() == Qt.Key_Right) != self.isRightToLeft() else -1)
            return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and event.modifiers() in (
                Qt.NoModifier, Qt.KeypadModifier, Qt.ControlModifier):
            if not event.isAutoRepeat():
                self.click()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event):
        host = self.host
        focus = self.hasFocus() or self.isEnabled() and self.underMouse()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QPen(QColor("#ffe598" if focus else "#58506b"), 1.5 if focus else 1))
            painter.setBrush(QColor("#262036" if self.isDown() else "#423958" if focus else "#322e47"))
            painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 6, 6)
            machine = _hardware(host.platform, -1 if host.state == "offline" else 0)
            height = 34 if self.width() >= 190 else 24
            width = machine.width() * height / machine.height()
            left = int(height * 1.44)
            painter.drawImage(QRectF((left - width) / 2, (42 - height) / 2, width, height), machine)
            font = painter.font()
            font.setWeight(QFont.DemiBold)
            font.setPixelSize(12)
            painter.setFont(font)
            metrics = painter.fontMetrics()
            top = QRect(left, 4, self.width() - left - 9, 17)
            # Never elide the distinguishing code, even for identical or
            # right-to-left names. It has a separate text run and rectangle.
            code = metrics.horizontalAdvance(host.code) + 2
            painter.setPen(QColor("#ffe598"))
            painter.drawText(top, Qt.AlignRight | Qt.AlignVCenter | Qt.AlignAbsolute, host.code)
            top.adjust(0, 0, -code - 5, 0)
            painter.setPen(QColor("#fcfaff"))
            painter.drawText(top, Qt.AlignLeft | Qt.AlignVCenter | Qt.AlignAbsolute,
                             metrics.elidedText(host.name, Qt.ElideMiddle, top.width()))
            font.setPixelSize(11)
            painter.setFont(font)
            bottom = QRect(left, 21, self.width() - left - 9, 16)
            text = self.platform + " · " + self.caption
            metrics = painter.fontMetrics()
            if metrics.horizontalAdvance(text) > bottom.width():
                text = self.caption
            painter.setPen(QColor("#7bf3bd" if self.isEnabled() else "#d3cde2"))
            painter.drawText(bottom, Qt.AlignLeft | Qt.AlignVCenter | Qt.AlignAbsolute,
                             metrics.elidedText(text, Qt.ElideRight, bottom.width()))


class HostShelf(QWidget):
    """Only instantiate visible screens. Keep every name and code readable."""

    depth = 0

    def __init__(self, view):
        super().__init__(view)
        self.view = view
        self.hosts = ()
        self.buttons = {}
        self.first = 0
        self.updating = False
        self._wheel = 0.
        self._layout = None
        self.setAttribute(Qt.WA_NoMousePropagation)
        self.title = QLabel(self)
        self.title.setAlignment(Qt.AlignCenter)
        self.title.setTextFormat(Qt.PlainText)
        self.title.setStyleSheet("font-size: 12px;")
        bind(self, "accessibleName", "受邀电脑")
        self.prev = self._arrow(-1, "上一组受邀主机")
        self.next = self._arrow(1, "下一组受邀主机")
        self.hide()

    def _arrow(self, step, name):
        button = QToolButton(self)
        bind(button, "accessibleName", name)
        bind(button, "toolTip", name)
        button.setFocusPolicy(Qt.StrongFocus)
        button.setCursor(Qt.PointingHandCursor)
        button.clicked.connect(lambda: self._page(step))
        return button

    def cancel(self):
        for button in self.buttons.values():
            button.cancel()

    def _focus_pager(self, step=1):
        arrows = (self.next, self.prev) if step > 0 else (self.prev, self.next)
        target = next((b for b in arrows if b.isVisible() and b.isEnabled()), self)
        target.setFocus(Qt.OtherFocusReason)

    def sync(self, hosts, *, updating=False, force=False):
        area = self.view.contentsRect()
        if area.width() < 240 or area.height() < 120:
            hosts = ()
        layout = (area.width(), self.isRightToLeft(), tr("受邀电脑"))
        if not force and self.hosts == hosts and self._layout == layout and self.updating == updating:
            return False
        previous = self.depth
        # Preserve the exact focused registration across resizes and insertions.
        # Explicit paging and arrow navigation choose their own destinations.
        for index, button in enumerate(self.buttons.values(), self.first):
            if button.hasFocus() and button.host in hosts:
                self.first = hosts.index(button.host)
                if self.first != index or layout != self._layout:
                    button.cancel()
                break
        if not hosts:
            self._wheel = 0.
        if updating != self.updating:
            self.cancel()
            self.updating = updating
            self.setEnabled(not updating)
        self.depth = 46 if hosts else 0  # The floating view switch begins at y=46.
        self.hosts, self._layout = hosts, layout
        self.setGeometry(area.left(), area.top(), area.width(), self.depth)
        self.title.setToolTip(layout[2])
        self._place()
        self.setVisible(bool(hosts))
        return previous != self.depth

    def _place(self):
        width, rtl, title = self._layout
        count = len(self.hosts)
        heading = 124 if width >= 390 else 96 if width >= 350 else 0
        paging = count * 198 > width - heading - 8
        edge = 26 if paging else 0
        space = width - heading - 8 - 2 * edge
        self.limit = max(1, space // 198)
        self.first = min(self.first, max(0, count - 1)) // self.limit * self.limit
        visible = self.hosts[self.first:self.first + self.limit]
        size = min(294, space // max(1, len(visible)))
        offset = 0 if paging else (space - len(visible) * size) // 2

        def place(widget, x, w):
            widget.setGeometry(width - x - w if rtl else x, 2, w, 42)

        place(self.title, offset, heading)
        caption = self.title.fontMetrics().elidedText(title, Qt.ElideRight, max(0, heading - 4))
        start, end = self.first + 1, self.first + len(visible)
        progress = f"{start}–{end} / {count}"
        if start == end or self.title.fontMetrics().horizontalAdvance(progress) > heading - 4:
            progress = f"{start}/{count}"
        self.title.setText(caption + "\n" + progress if count else "")
        self.title.setVisible(bool(heading))
        lost_arrow = False
        for button, left in ((self.prev, True), (self.next, False)):
            place(button, heading + 4 if left else width - edge - 4, edge)
            button.setArrowType(Qt.LeftArrow if left != rtl else Qt.RightArrow)
            enabled = self.first > 0 if left else self.first + len(visible) < count
            if button.hasFocus() and not (paging and enabled):
                # A directory update can remove the last page mid-keystroke.
                self.setFocus(Qt.OtherFocusReason)
                lost_arrow = True
            button.setVisible(paging)
            button.setEnabled(enabled)
        if lost_arrow:
            self._focus_pager()
        old, self.buttons = self.buttons, {}
        for index, host in enumerate(visible):
            previous = old.get(host.ref)
            button = old.pop(host.ref) if previous and previous.host.origin == host.origin else _Screen(self)
            self.buttons[host.ref] = button
            place(button, offset + heading + 4 + edge + index * size, size - 4)
            button.show_host(host)
        for button in old.values():
            button.cancel()
            if QToolTip.text() == button.toolTip():
                QToolTip.hideText()
            if button.hasFocus():
                self.view.setFocus(Qt.OtherFocusReason)
            button.hide()
            button.deleteLater()

    def _page(self, step):
        if not self.hosts or self.updating:
            return
        last = (len(self.hosts) - 1) // self.limit * self.limit
        target = max(0, min(last, self.first + self.limit * step))
        if target != self.first:
            if any(button.hasFocus() for button in self.buttons.values()):
                self._focus_pager(step)
            self.first = target
            self._place()

    def step(self, host, direction):
        if host not in self.hosts:
            return
        index = self.hosts.index(host) + direction
        while 0 <= index < len(self.hosts):
            target = self.hosts[index]
            if target.available:
                if target.ref not in self.buttons:
                    self.first = index
                    self._place()
                self.buttons[target.ref].setFocus(Qt.TabFocusReason)
                return
            index += direction

    def wheelEvent(self, event):
        pixels = event.pixelDelta()
        delta = pixels or event.angleDelta()
        self._wheel += (delta.y() or delta.x()) / (80 if pixels else 120)
        # Coalesced wheel events can span several pages. Rebuild only once
        # and retain any fractional trackpad motion for the next event.
        if steps := int(self._wheel):
            self._wheel -= steps
            self._page(-steps)
        event.accept()

    def keyPressEvent(self, event):
        jumps = {Qt.Key_PageUp: -1, Qt.Key_PageDown: 1, Qt.Key_Home: -len(self.hosts), Qt.Key_End: len(self.hosts)}
        if not event.modifiers() and event.key() in jumps:
            self._page(jumps[event.key()])
        elif event.key() in (Qt.Key_Left, Qt.Key_Right):
            self._page(1 if (event.key() == Qt.Key_Right) != self.isRightToLeft() else -1)
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), QColor(color("side")))
