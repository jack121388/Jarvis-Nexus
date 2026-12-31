"""Qt dialog controls independent of workspace, deployment and desktop sessions."""
from __future__ import annotations

import threading

from PySide6.QtCore import QEvent, QObject, QRect, QSize, Qt, Signal, Slot
from PySide6.QtGui import QPainter, QTextLayout, QTextOption
from PySide6.QtWidgets import (
    QBoxLayout, QDialog, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)


def _keep_visible(dialog):
    screen = dialog.screen().availableGeometry()
    frame = dialog.frameGeometry()
    x = max(screen.left(), min(frame.left(), screen.right() - frame.width() + 1))
    y = max(screen.top(), min(frame.top(), screen.bottom() - frame.height() + 1))
    if (x, y) != (frame.left(), frame.top()):
        dialog.move(x, y)


class _ActionRow(QWidget):
    """Stack groups when translations or font scaling exhaust a row."""

    def __init__(self):
        super().__init__()
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(8)
        self.row.setSizeConstraint(QHBoxLayout.SetNoConstraint)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)

    def arrange(self, width):
        row = self.row
        required = sum(row.itemAt(i).sizeHint().width() for i in range(row.count()))
        stack = required + (row.count() - 1) * row.spacing() > width
        target = QBoxLayout.TopToBottom if stack else QBoxLayout.LeftToRight
        if target != row.direction():
            row.setDirection(target)
            self.updateGeometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.arrange(event.size().width())

    def event(self, event):
        if event.type() == QEvent.Type.LayoutRequest:
            self.arrange(self.width())
        return super().event(event)


class _Panel(QDialog):
    """Keep the footer in reach even on a scaled display or a long translation."""

    def __init__(self, parent, title, width):
        super().__init__(parent)
        self.setWindowTitle(title)
        root = QVBoxLayout(self)
        self.compact = parent.screen().availableGeometry().height() < 580
        inset = 10 if self.compact else 14
        root.setContentsMargins(18, inset, 18, inset)
        root.setSpacing(8 if self.compact else 12)
        self.area = QScrollArea()
        self.area.setFocusPolicy(Qt.NoFocus)
        self.area.setWidgetResizable(True)
        self.area.setFrameShape(QScrollArea.NoFrame)
        root.addWidget(self.area, 1)
        body = QWidget()
        self.content = QVBoxLayout(body)
        self.content.setContentsMargins(2, 2, 6, 2)
        self.content.setSpacing(9 if self.compact else 14)
        self.content.setAlignment(Qt.AlignTop)
        self.area.setWidget(body)
        body.setAutoFillBackground(False)
        self.preferred_width = width

    def fit(self):
        self.ensurePolished()
        available = self.screen().availableGeometry()
        margins = self.layout().contentsMargins()
        gutter = margins.left() + margins.right()
        minimum = self.content.minimumSize().width() + gutter + self.area.verticalScrollBar().sizeHint().width()
        self.setMinimumWidth(min(max(420, minimum), available.width() - 32))
        width = min(self.width() if self.isVisible() else self.preferred_width, available.width() - 32)
        width = max(width, self.minimumWidth())
        for row in self.findChildren(_ActionRow):
            inner = self.content.contentsMargins()
            row.arrange(width - gutter - inner.left() - inner.right())
        self.content.invalidate()
        height = self.content.totalHeightForWidth(width - gutter)
        height = max(height, self.content.minimumSize().height())
        height += self.layout().minimumSize().height() - self.area.minimumSizeHint().height()
        if self.isVisible():
            height = max(self.height(), height)
        self.resize(width, min(height, available.height() - 56))
        if self.isVisible():
            _keep_visible(self)

    def showEvent(self, event):
        super().showEvent(event)
        _keep_visible(self)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.isVisible():
            _keep_visible(self)


class NewChatGuard(QObject):
    """Cancel a held button if its project changed before release."""

    def __init__(self, button, project):
        super().__init__(button)
        self.project = project
        self.pressed = None
        button.installEventFilter(self)

    def eventFilter(self, button, event):
        kind = event.type()
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick, QEvent.Type.MouseButtonRelease):
            if event.button() != Qt.LeftButton:
                return False
        elif kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            if event.key() != Qt.Key_Space or event.isAutoRepeat():
                return False
        else:
            return False
        if kind in (QEvent.Type.MouseButtonRelease, QEvent.Type.KeyRelease):
            if self.pressed != self.project():
                button.setDown(False)
            self.pressed = None
        else:
            self.pressed = self.project()
        return False


class WrappedLabel(QLabel):
    # Ordinary word wrap can clip identifiers that contain no spaces.
    _flags = int(Qt.TextWordWrap) | int(Qt.TextWrapAnywhere)

    def heightForWidth(self, width):
        rect = QRect(0, 0, width - 6, 10000)
        return self.fontMetrics().boundingRect(rect, self._flags, self.text()).height()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setPen(self.palette().windowText().color())
            painter.drawText(self.rect().adjusted(0, 0, -6, 0), self._flags, self.text())


def label(text="", muted=False):
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    item.setWordWrap(True)
    policy = item.sizePolicy()
    policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
    item.setSizePolicy(policy)
    item.setProperty("muted", muted)
    return item


class ActionRow(QHBoxLayout):
    """Stack actions only when their translated captions no longer fit."""

    def minimumSize(self):
        # Let the parent shrink far enough to trigger a change of direction.
        size = super().minimumSize()
        return QSize(0, size.height())

    def setGeometry(self, rect):
        items = [self.itemAt(i) for i in range(self.count())]
        for item in items:
            widget = item.widget()
            if isinstance(widget, _Action) and not item.isEmpty():
                widget.wrap(rect.width())
        widths = [item.sizeHint().width() for item in items if not item.isEmpty()]
        required = sum(widths) + self.spacing() * (len(widths) - 1)
        direction = (QBoxLayout.Direction.TopToBottom if required > rect.width()
                     else QBoxLayout.Direction.LeftToRight)
        if self.direction() != direction:
            self.setDirection(direction)
        super().setGeometry(rect)


class _Action(QPushButton):
    """Keep the original caption available to live language switching."""

    def setText(self, text):
        self._caption = text
        super().setText(text)

    def text(self):
        return self._caption

    def wrap(self, width):
        available = width - 28 - (0 if self.icon().isNull() else self.iconSize().width() + 5)
        metrics = self.fontMetrics()
        text = self._caption
        if available > 0 and metrics.horizontalAdvance(text) > available:
            # A translated word can exceed the entire viewport. Use Qt's line
            # breaks so even unspaced scripts and long words remain readable.
            layout = QTextLayout(text, self.font())
            option = QTextOption()
            option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
            layout.setTextOption(option)
            # QTextLine reports offsets in UTF-16 code units.
            encoded = text.encode("utf-16-le")
            lines = []
            layout.beginLayout()
            while (line := layout.createLine()).isValid():
                line.setLineWidth(available)
                start = 2 * line.textStart()
                lines.append(encoded[start:start + 2 * line.textLength()].decode("utf-16-le").strip())
            layout.endLayout()
            text = "\n".join(lines)
        if text != super().text():
            super().setText(text)


def button(text, action=None, primary=False):
    item = _Action()
    item.setText(text)
    item.setAutoDefault(False)
    item.setFocusPolicy(Qt.StrongFocus)
    item.setProperty("primary", primary)
    if action is not None:
        item.clicked.connect(action)
    item.setMinimumHeight(36)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    return item


class Job(QObject):
    """Only deliver results on the GUI thread while the originating page owns this job."""

    _event = Signal(object, bool, object)

    def __init__(self, parent):
        super().__init__(parent)
        self._cancel = None
        self._event.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    @property
    def running(self):
        return self._cancel is not None

    def stop(self):
        if self._cancel is not None:
            self._cancel.set()
            self._cancel = self._done = self._progress = None

    def run(self, task, done, progress=None, *, daemon=False):
        self.stop()
        cancel = self._cancel = threading.Event()
        self._done, self._progress = done, progress

        def send(value, final=False):
            if not cancel.is_set():
                try:
                    self._event.emit(cancel, final, value)
                except RuntimeError:
                    cancel.set()

        def work():
            try:
                result = task(send, cancel)
            except Exception:
                # Never include subprocess arguments, credentials or output in errors.
                result = None
            send(result, True)

        try:
            threading.Thread(target=work, name="Jarvis setup", daemon=daemon).start()
        except RuntimeError:
            send(None, True)

    @Slot(object, bool, object)
    def _deliver(self, ticket, final, value):
        if ticket is not self._cancel:
            return
        callback = self._done if final else self._progress
        if final:
            self.stop()
        if callback:
            callback(value)
