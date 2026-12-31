from functools import partial
from math import cos, exp, sin, sqrt
from time import monotonic
from weakref import ref

from shiboken6 import isValid
from PySide6.QtCore import (QByteArray, QEasingCurve, QEvent, QObject, QPoint, QRect, QSettings, QSize, Qt,
                            QTimer, QVariantAnimation)
from PySide6.QtGui import QAccessible, QAccessibleAnnouncementEvent, QPainter, QPalette
from PySide6.QtWidgets import (
    QAccessibleWidget, QApplication, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMainWindow,
    QPlainTextEdit, QPushButton, QSizePolicy, QSplitter, QTextEdit, QVBoxLayout, QWidget,
)

from ..i18n import labeled, tr, translated
from . import actions
from ..services import changes
from ..chat.composer import Composer
from ..chat.conversation import Conversation
from ..design import icon, motion_curve, motion_enabled, on_motion_disabled, tool
from ..office.rail import ViewRail
from ..office.scenes import valid_scene
from ..office import ambience
from ..office import actions as office_actions
from ..office.sign import SceneSign
from ..office.view import OfficeView
from ..remote.controller import DesktopSharing
from .chat_groups import attention, project_chat
from .devices import DeviceBar
from .local_drafts import LocalDrafts
from .sidebar import Sidebar
from .updates import Updates
from ..workspace.agents import Agents
from ..workspace.panel import Workspace


# Qt sends every palette update, polish and paint here, including
# those of children that are never targets of window gestures.
_WINDOW_EVENTS = frozenset((
    QEvent.DragEnter, QEvent.FocusIn, QEvent.FocusOut, QEvent.Hide, QEvent.InputMethod,
    QEvent.KeyPress, QEvent.LayoutDirectionChange, QEvent.LayoutRequest, QEvent.MouseButtonDblClick,
    QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.MouseMove, QEvent.Move, QEvent.NativeGesture,
    QEvent.Quit, QEvent.Resize, QEvent.Shortcut, QEvent.Show, QEvent.TouchBegin, QEvent.TouchCancel,
    QEvent.TouchEnd, QEvent.UngrabMouse, QEvent.Wheel, QEvent.WindowDeactivate,
    QEvent.WindowActivate, QEvent.ApplicationStateChange, QEvent.ShortcutOverride, QEvent.KeyRelease,
))


def _inside(parent):
    child = QApplication.focusWidget()
    return child is not None and (child is parent or parent.isAncestorOf(child))


def _line_state(edit):
    # QLineEdit can select all on focus-in. Keep only positions and a change check.
    return hash(edit.text()), edit.cursorPosition(), edit.selectionStart(), edit.selectionEnd()


def _focus_widget(widget, selection):
    widget.setFocus()
    if selection and isValid(widget) and widget.hasFocus() and hash(widget.text()) == selection[0]:
        _, pos, start, end = selection
        if start < 0:
            widget.setCursorPosition(pos)
        else:
            anchor = end if pos == start else start
            widget.setSelection(anchor, pos - anchor)


_COPIED = {"已复制", "代码已复制", "已复制代码", "已复制文件路径"}


class _Notice(QLabel):
    inline = None
    # Plain QLabel word wrapping alone can clip long paths and identifiers.
    _flags = int(Qt.AlignCenter) | int(Qt.TextWordWrap) | int(Qt.TextWrapAnywhere)

    def minimumSizeHint(self):
        return QSize(1, self.fontMetrics().height() + 16)

    def heightForWidth(self, width):
        bounds = QRect(0, 0, max(1, width - 26), 10000)
        return self.fontMetrics().boundingRect(bounds, self._flags, self.text()).height() + 16

    def paintEvent(self, event):
        QFrame.paintEvent(self, event)
        with QPainter(self) as painter:
            painter.setPen(self.palette().windowText().color())
            if self.inline is not None:
                if self.inline:
                    painter.drawText(self.rect(), Qt.AlignCenter, self.inline)
                else:
                    icon("check", 18, "ok").paint(painter, self.rect())
                return
            rect = self.rect().adjusted(13, 7, -13, -7)
            font = painter.font()
            for size in range(painter.fontInfo().pixelSize() - 1, 9, -1):
                if painter.fontMetrics().boundingRect(rect, self._flags, self.text()).height() <= rect.height():
                    break
                font.setPixelSize(size)
                painter.setFont(font)
            painter.drawText(rect, self._flags, self.text())


class _MessageRow(QWidget):
    def __init__(self, name, text, label):
        super().__init__()
        self.setObjectName(name)
        self.setAutoFillBackground(True)
        self.setBackgroundRole(QPalette.ColorRole.AlternateBase)
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 7, 12, 7)
        row.setSpacing(8)
        self.text = QLabel()
        self.text.setTextFormat(Qt.TextFormat.PlainText)
        self.text.setText(text)
        self.text.setWordWrap(True)
        self.text.setMinimumWidth(0)
        row.addWidget(self.text, 1)
        self.button = QPushButton(label)
        self.button.setProperty("primary", True)
        row.addWidget(self.button)


class _Departure(QWidget):
    """Fade out one old surface while the new layout is already interactive."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.hide()
        self.frame = None
        self.motion = QVariantAnimation(self)
        self.motion.setDuration(155)
        self.motion.setStartValue(0.)
        self.motion.setEndValue(1.)
        self.motion.setEasingCurve(motion_curve("ease"))
        self.motion.valueChanged.connect(self.update_frame)
        self.motion.finished.connect(self.finish)
        on_motion_disabled(self.finish)

    def leave(self, source, dx=0, dy=0, *, bounds=None):
        self.finish()
        if not source.isVisible() or not motion_enabled() or self.window().isMinimized():
            return
        # A single frame, never the screen. Skip huge surfaces on HiDPI displays.
        bounds = source.rect() if bounds is None else bounds
        if bounds.isEmpty() or bounds.width() * bounds.height() * source.devicePixelRatioF() ** 2 > 6_000_000:
            return
        self.setGeometry(QRect(source.mapTo(self.parentWidget(), bounds.topLeft()), bounds.size()))
        self.frame = source.grab(bounds)
        self.delta = QPoint(dx, dy)
        self.progress = 0.
        self.show()
        self.raise_()
        self.motion.start()

    def finish(self):
        self.motion.stop()
        self.hide()
        self.frame = None

    def update_frame(self, progress):
        self.progress = progress
        self.update()

    def paintEvent(self, event):
        if self.frame is not None:
            with QPainter(self) as painter:
                painter.setOpacity(1 - self.progress)
                painter.drawPixmap(self.delta * self.progress, self.frame)


class _PanelMotion(QVariantAnimation):
    """Translate the revealed pane once the live splitter has its final widths."""

    def __init__(self, parent):
        super().__init__(parent)
        self.target = None
        self.panes = {}
        self.setStartValue(0.0)
        self.setEndValue(1.0)
        self.valueChanged.connect(self._move)
        self.finished.connect(self.finish)
        on_motion_disabled(self.finish)

    def finish(self):
        self.stop()
        self.target = None
        panes, self.panes = self.panes, {}
        for widget, (origin, _) in panes.items():
            if isValid(widget):
                widget.move(origin)

    def reveal(self, target, distance, *, sidebar=False, shift=0):
        self.finish()
        if not target.isVisible() or not motion_enabled():
            return
        self.setEasingCurve(QEasingCurve() if sidebar else motion_curve("enter"))
        self.setDuration(235 if sidebar else 180)
        self.sidebar = sidebar
        w = self.parent()
        direction = -1 if w.isRightToLeft() else 1
        distance *= direction
        c = w.conversation
        # Allow for the 750 px composer, its gutters and the full travel on either side.
        if (shift and w.compose.isVisible() and c.width() >= 810 + 2 * abs(shift)
                and not c.find_bar.isVisible() and not w.compose.input.composing):
            # Shift just the reading column and its editor. The scroll area,
            # text widths and splitter are already in their final layout.
            for item in (c.page, c.home, c.first, c.bottom, c.tray, c.queue_strip, w.compose):
                if item.isVisible():
                    self.panes[item] = (item.pos(), shift)
            if target is w.sidebar:
                # Keep navigation button centers in the window from the first frame.
                distance = direction * max(8 - target.width() // 2, direction * shift)
                handle = w.splitter.handle(1)
                self.panes[handle] = (handle.pos(), distance)
            elif target is c:
                target, distance = w.compose, shift
        self.target = target
        self.panes[target] = (target.pos(), distance)
        self._move(0)
        self.start()

    def _place(self, widget):
        origin, distance = self.panes[widget]
        destination = origin + QPoint(round(distance * self.remaining), 0)
        widget.move(destination)

    def moved(self, widget):
        # A pending layout can settle the pane after show()/hide().
        origin, distance = self.panes[widget]
        origin.setY(widget.y())
        if widget.x() != origin.x() + round(distance * self.remaining):
            origin.setX(widget.x())
            self._place(widget)

    def _move(self, progress):
        if self.target is None:
            return
        remaining = 1 - progress
        if self.sidebar:
            # Damped spring, bounce 0.1. Land on whole pixels without overshoot.
            damping = 1 - .1
            frequency = sqrt(1 - damping ** 2)
            t = progress * 8.5
            remaining = exp(-damping * t) * (cos(frequency * t) + damping / frequency * sin(frequency * t))
        self.remaining = max(0, remaining)
        for item in self.panes:
            self._place(item)


class _Reconnect(QWidget):
    """Cover existing dialogs without ending their event loops or losing edits."""

    def __init__(self, window, dialog=None):
        super().__init__(dialog)
        self.setObjectName("reconnect")
        self.setAutoFillBackground(True)
        layout = QVBoxLayout(self)
        layout.addStretch()
        self._session = window.s
        self._reason = labeled(QLabel, "设备授权已失效，请重新验证")
        self._reason.setTextFormat(Qt.PlainText)
        self._reason.setWordWrap(True)
        self._reason.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._reason.setProperty("heading", True)
        layout.addWidget(self._reason)
        row = self._buttons = QHBoxLayout()
        row.addStretch()
        self.retry = labeled(QPushButton, "重新验证")
        self.retry.setProperty("primary", True)
        self.retry.clicked.connect(window.s.refresh)
        row.addWidget(self.retry, 0, Qt.AlignHCenter)
        self._setup = labeled(QPushButton, "更改连接")
        self._setup.clicked.connect(lambda: window.run("connection", dialog))
        row.addWidget(self._setup, 0, Qt.AlignHCenter)
        row.addStretch()
        layout.addLayout(row)
        layout.addStretch()
        self._session.changed.connect(self._refresh)
        self._refresh()
        if dialog:
            self._title = dialog.windowTitle()
            dialog.setWindowTitle("Jarvis")
            dialog.installEventFilter(self)
            self.setGeometry(dialog.rect())
            self.show()
            self.raise_()
            self.retry.setFocus()

    def _refresh(self):
        if not getattr(self._session, "authorization_lost", False):
            return
        # Keep the workspace protected across retries, including a timeout
        # after a credential failure. Show the reason for the current failure.
        issue = getattr(self._session, "connection_issue", "") or tr("设备授权已失效，请重新验证")
        self._reason.setText(" ".join(issue.split())[:300])
        self.retry.setText(tr("正在重新连接") if self._session.loading else tr("重新验证"))
        # A repeated key press during retry must not open connection setup.
        if self._session.loading and self.retry.hasFocus():
            self._reason.setFocus()
        self.retry.setEnabled(not self._session.loading)
        if not self._session.loading and self._reason.hasFocus():
            self.retry.setFocus()
        self._fit_buttons()

    def _fit_buttons(self):
        # Reserve both captions so a retry doesn't move the action under the pointer.
        measure = self.retry.fontMetrics().horizontalAdvance
        caption = max(measure(tr("正在重新连接")), measure(tr("重新验证")))
        width = self.retry.sizeHint().width() + caption - measure(self.retry.text())
        self.retry.setMinimumWidth(width)
        needed = width + self._setup.sizeHint().width() + self._buttons.spacing()
        vertical = self.contentsRect().marginsRemoved(self.layout().contentsMargins()).width() < needed
        self._buttons.setDirection(QHBoxLayout.TopToBottom if vertical else QHBoxLayout.LeftToRight)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_buttons()

    def eventFilter(self, target, event):
        if event.type() == QEvent.Type.Resize:
            self.setGeometry(target.rect())
        return super().eventFilter(target, event)

    def dismiss(self):
        # Hiding a focused retry button can transfer the first key to a new field.
        if focus := self.focusWidget():
            focus.clearFocus()
        self.hide()

    def release(self):
        dialog = self.parentWidget()
        dialog.removeEventFilter(self)
        dialog.setWindowTitle(self._title)
        self.dismiss()
        self.deleteLater()


class _StageAccessibility(QAccessibleWidget):
    """Use the same stacking order as mouse clicks for UI Automation."""

    def childAt(self, x, y):
        # The room extends behind the editor and view rail. A rectangle-only
        # search can find the room first, even over a visible button.
        if not self.isValid():
            return None
        stage = self.widget()
        child = stage.childAt(stage.mapFromGlobal(QPoint(x, y)))
        # Qt descends the accessible tree one level at a time.
        while child is not None and child.parentWidget() is not stage:
            child = child.parentWidget()
        if child is not None:
            interface = QAccessible.queryAccessibleInterface(child)
            if interface is not None and interface.isValid():
                return interface
        return super().childAt(x, y)


class Window(QMainWindow):
    """One chat session and its project tools, sharing a native window."""

    def __init__(self, session):
        super().__init__()
        self.s = session
        self.setWindowTitle("Jarvis")
        self._screen_signal = self._area_signal = None
        available = self._usable_size(self.screen().availableGeometry())
        self.setMinimumSize(520, min(470, available.height()))
        self.resize(QSize(1240, 800).boundedTo(available))
        prefs = QSettings()
        self._prefer_side = prefs.value("window/sidebar", True, type=bool)
        self._left = min(400, max(206, prefs.value("window/left", 260, type=int)))
        self._right = min(880, max(350, prefs.value("window/right", 370, type=int)))
        # Older clients wrote both widths even when the splitters never moved.
        if (self._left, self._right) == (248, 438) and not prefs.contains("window/layoutVersion"):
            self._left, self._right = 260, 370
        self._drawer = False
        self._panel = False
        self._panel_find = None
        self._find_revision = 0
        self._closed = False
        self._active_overlay = None
        self.resource_hub = self._resource_failed = None
        self.tool_windows = {}
        self.notifications = None
        self._sheet = self._sheet_scope = self._sheet_return = None
        self._sheet_wait = False
        self._repeat_owners = {}
        if QApplication.platformName() == "cocoa":
            self._sheet_return = QTimer(self, singleShot=True)
            self._sheet_return.timeout.connect(self._resume_from_sheet)
        self._action_notice = self._archive_row = self._resume = None
        self._place = None
        self._opened_navigation = 0
        self._trail = []
        self._position = -1
        self._jump = None
        self._last_loaded = None
        self._title = ""
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(1)
        root = QWidget()
        self.setCentralWidget(root)
        body = QVBoxLayout(root)
        body.setSpacing(0)
        body.setContentsMargins(0, 0, 0, 0)
        self.center = QWidget()
        if QApplication.platformName() == "windows":
            self._stage_accessibility = _StageAccessibility(self.center)
            QAccessible.registerAccessibleInterface(self._stage_accessibility)
        self.center.setMinimumWidth(430)
        self.center.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(self.center)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.header = self._header()
        layout.addWidget(self.header)
        self._notice = _Notice(root)
        self._notice.setObjectName("notice")
        self._notice.setTextFormat(Qt.TextFormat.PlainText)
        self._notice.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._notice.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._notice.setWordWrap(True)
        self._notice.hide()
        self._pending_notice = None
        self._pending_token = self._visible_token = None
        self._notice_until = 0
        self._notice_scope = None
        self._timer = QTimer(self, singleShot=True)
        self._timer.timeout.connect(self._connection_notice)
        self._notice_layout = QTimer(self, singleShot=True)
        self._notice_layout.timeout.connect(self._place_notice)
        body.addWidget(self.splitter, 1)
        self._locked = False
        self._focus = self._focus_state = None
        self.changes = changes.ChangeRequests(self._change_api)
        self.destroyed.connect(self.changes.close)
        self._reconnect = _Reconnect(self)
        self._reconnect.hide()
        body.addWidget(self._reconnect, 1)

        self.sidebar = Sidebar(self)
        self.sidebar.setObjectName("sidebar")
        self.sidebar.setMinimumWidth(206)
        self.sidebar.setMaximumWidth(400)
        # Keep the splitter slots stable when navigation floats above a narrow chat.
        self._side_slot = QWidget()
        self._side_slot.setMinimumWidth(self.sidebar.minimumWidth())
        self._side_slot.setMaximumWidth(self.sidebar.maximumWidth())
        side_layout = QVBoxLayout(self._side_slot)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.addWidget(self.sidebar)
        self.compose = Composer(self)
        self.local_drafts = LocalDrafts(self)
        # Reveal a confirmed destination before Conversation locates its text.
        self.s.focused.connect(self._show_target)
        self.conversation = Conversation(self, gutter=ViewRail.gutter)
        self.conversation.search.textChanged.connect(self._find_changed)
        self._selection_bar = self.conversation.quotes.bar
        self._chat = QVBoxLayout()
        self._chat.setSpacing(0)
        layout.addLayout(self._chat, 1)
        # The scene spans the open floor, pending messages and the editor.
        # Empty layout space beside the editor passes input to the room.
        self._stage = QGridLayout()
        self._stage.setSpacing(0)
        self._chat.addLayout(self._stage, 1)
        self._stage.addWidget(self.conversation, 1, 0)
        self._dock = QHBoxLayout()
        # Six pixels inside the composer on each side are reserved for shadow.
        self._dock.setContentsMargins(26, 0, 26, 9)
        self.compose.setMaximumWidth(750)
        self._dock.addStretch()
        self._dock.addWidget(self.compose, 1)
        self._dock.addStretch()
        self._stage.addLayout(self._dock, 2, 0)
        self.workspace = Workspace(self)
        self._workspace_spacing = self.workspace.layout().spacing()
        self.agents = Agents(self)
        self.agents.setParent(root)
        self.agents.hide()
        self.agents.geometry_changed.connect(self._place_agents)
        self.workspace.attach_agents(self.agents)
        self._office = False
        self.office = OfficeView(session, self.agents.feed, self.center)
        self.office.hide()
        self._stage.addWidget(self.office, 0, 0, 3, 1)
        self.office.lower()
        self.office.replyVisibilityChanged.connect(self.conversation.office_visibility_changed)
        self.view_rail = ViewRail(self.center)
        self.view_rail.requested.connect(self.set_office)
        self._motion = _PanelMotion(self)
        self._departure = _Departure(root)
        self._shade = QWidget(root)
        self._shade.setStyleSheet("background: rgba(0, 0, 0, 36)")
        self._shade.hide()
        self.workspace.mode_changed.connect(self._panel_buttons)
        self.workspace.tabs.currentChanged.connect(self._switch_workspace)
        self.workspace.setMinimumWidth(350)
        self.workspace.hide()
        for index, child in enumerate((self._side_slot, self.center, self.workspace)):
            self.splitter.addWidget(child)
            self.splitter.setStretchFactor(index, int(child is self.center))
        self.splitter.splitterMoved.connect(self._remember_width)
        self._bind_keys()
        self.s.changed.connect(self.refresh)
        self.s.notice.connect(self.notify)
        self.remote = DesktopSharing(self)
        self._office_actions = office_actions.connect(self)
        banner = _MessageRow("updateNotice", "", "")
        body.insertWidget(0, banner)
        self.updates = Updates(self, banner)
        geometry = prefs.value("window/geometry")
        if isinstance(geometry, (QByteArray, bytes)):
            self.restoreGeometry(geometry)
        self.set_office(True)
        self.refresh()

    def set_office(self, enabled):
        if self._closed or self._locked or enabled == self._office:
            return
        self._motion.finish()
        c = self.conversation
        if enabled:
            self._departure.leave(c.reader, dy=-8)
        else:
            # Only fade the exposed room, never paint over the live draft.
            self._departure.leave(self.office, dy=8, bounds=self.office.contentsRect())
        self._office = enabled
        self.view_rail.select(enabled)
        if (_inside(c.reader if enabled else self.office)
                or (not enabled and _inside(self.scene_sign))
                or (enabled and (_inside(self.agents) or _inside(self.presence)))):
            (self.view_rail.office if enabled else self.view_rail.dialog).setFocus()
        c.quotes.hide()
        self.presence.dismiss()
        self.presence.setVisible(not enabled)
        if enabled:
            self._refresh_scene()
        self.scene_sign.setVisible(enabled)
        self._stage.setRowStretch(0, int(enabled))
        self._stage.setRowStretch(1, int(not enabled))
        c.reader.setVisible(not enabled)
        self.office.setVisible(enabled)
        if not enabled and c._pending_rows:
            c.refresh()
        self._fit_header()
        if enabled:
            self.view_rail.raise_()
            self.office.refresh()
        else:
            c._refresh_find()
            c._restore()

    def visible_office_reply(self):
        if (self._office and not self._closed and not self._locked and not self._drawer
                and self.office.isVisible() and self.office.isEnabled() and not self._active_overlay
                and not self.office.device_popup.isVisible() and not self._departure.isVisible()
                and QApplication.applicationState() == Qt.ApplicationActive and QApplication.activeWindow() is self):
            return self.office.visible_reply
        return None

    def _place_overlays(self):
        rail = self.view_rail
        # Stay by the splitter even when the agent card narrows the reader.
        # Lift the track out of the way of an expanded queue or tall draft.
        bottom = self.conversation.y() - 1
        if self._office:
            # The editor can grow without resizing the full-bleed background.
            # Keep the camera, speech and phone targets above the first overlay.
            floor = max(0, self.office.geometry().bottom() - bottom)
            if floor != self.office.contentsMargins().bottom():
                self.office.setContentsMargins(0, 0, 0, floor)
        else:
            bottom += self.conversation.reader.height()
        middle = (self.center.height() - rail.height()) // 2
        x = self.center.width() - rail.width() - 4 if self.isRightToLeft() else 4
        rail.move(x, max(46, min(middle, bottom - rail.height() - 3)))

    def _header(self):
        bar = QWidget()
        bar.setObjectName("chatHeader")
        bar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        bar.setFixedHeight(45)
        layout = QVBoxLayout(bar)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        # Both views share the center slot between the title and the tools.
        line = QHBoxLayout()
        line.setSpacing(0)
        left = self._header_left = QHBoxLayout()
        left.setContentsMargins(7, 0, 4, 0)
        right = self._header_right = QHBoxLayout()
        right.setContentsMargins(4, 0, 14, 0)
        line.addLayout(left, 1)
        layout.addLayout(line)
        rule = QWidget()
        rule.setObjectName("chatHeaderRule")
        rule.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        rule.setFixedHeight(1)
        layout.addWidget(rule)
        self.expand = tool("panel", tr("打开侧栏"), self.toggle_sidebar)
        self.expand.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.new_chat = tool("write", tr("新对话"), lambda: self.run("new"))
        self.title = QPushButton()
        self.title.setObjectName("chatTitle")
        self.title.setCursor(Qt.CursorShape.PointingHandCursor)
        self.title.setProperty("flat", True)
        self.title.setIcon(icon("down", 12, "muted"))
        self.title.setIconSize(QSize(12, 12))
        self.title.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.title.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.title.clicked.connect(self._title_menu)
        self.outline = tool("outline", tr("对话目录"), lambda: self.run("outline"))
        for item in (self.expand, self.new_chat, self.title):
            left.addWidget(item)
        self._notice_slot = QWidget()
        self._notice_slot.setMinimumHeight(bar.height() - rule.height())
        left.addWidget(self._notice_slot, 1)
        self.presence = DeviceBar(self)
        line.addWidget(self.presence)
        self._scene_preview = None
        self.scene_sign = SceneSign(bar)
        self.scene_sign.before_open = self._can_change_scene
        self.scene_sign.selected.connect(self._choose_scene)
        self.scene_sign.ambienceRequested.connect(lambda: ambience.edit(self))
        line.addWidget(self.scene_sign)
        line.addLayout(right, 1)
        right.addStretch()
        right.addWidget(self.outline)
        self.tools = {}
        for mode, glyph, label in (("files", "files", tr("侧边栏")), ("review", "diff", tr("审阅改动")),
                                   ("tasks", "terminal", tr("任务详情"))):
            button = tool(glyph, label, partial(self._toggle_panel, mode))
            button.setCheckable(True)
            self.tools[mode] = button
            right.addWidget(button)
        for button in (self.expand, self.new_chat, self.outline, *self.tools.values()):
            button.setIconSize(QSize(16, 16))
        return bar

    def _scene_context(self, chat):
        s = self.s
        return (s.api, s.connection_epoch, s.pid, s.cid, s.navigation, s.online, s.loading,
                bool(chat.get("archived")), changes.version(chat, "scene"))

    def _refresh_scene(self):
        context = self._scene_key = self._scene_context(self.s.chat())
        # Keep the local preview through reads started before the write.
        # A new server version or a different destination supersedes it.
        if self._scene_preview and self._scene_preview[0] != context:
            self._scene_preview = None
        index = self._scene_preview[1] if self._scene_preview else self.s.current_scene()
        ambience.apply(self, index, context)

    def _can_change_scene(self):
        if self._closed or self._locked or not self._office:
            return False
        s, chat = self.s, self.s.chat()
        if self._change_api() is None:
            reason = tr("请等待服务器重新连接")
        elif s.loading or s.switching_editor or self._scene_context(chat) != self._scene_key:
            reason = tr("对话已变化，请重新选择场景")
        elif not s.pid or s.missing_project or (s.cid and chat.get("project") != s.pid):
            reason = tr("请先选择项目或对话")
        elif chat.get("archived"):
            reason = tr("请先恢复已归档的对话")
        elif not changes.supports_scene(s.data) or (s.cid and not changes.version(chat, "scene")):
            reason = tr("请先升级 Jarvis 服务器以切换场景")
        elif not s.cid and (self.compose.delivery.busy or self.compose.delivery.uncertain):
            reason = tr("正在确认首条消息，请稍后再切换场景")
        elif self._scene_preview or (s.cid and self.changes.busy(s.cid)):
            reason = tr("正在确认上一次操作")
        else:
            return True
        self.notify(reason)
        return False

    def _choose_scene(self, index):
        if not self._can_change_scene() or ambience.choose(self, index):
            return
        if not valid_scene(index) or index == self.s.current_scene():
            return
        if not self.s.cid:
            self.s.set_new_scene(index)
            return

        api, record = self.s.api, self.s.chat()
        context = self._scene_key
        self._scene_preview = context, index
        self._refresh_scene()

        def finish(error=None):
            if self._closed or self._locked or api is not self.s.api:
                return
            if error is not None and context == self._scene_key:
                self._scene_preview = None
                self._refresh_scene()
                if context == self._scene_key:
                    self.notify(str(error))
            self.s.refresh()

        self.submit_change(record, "scene", index, lambda _: finish(), finish)

    def _title_menu(self):
        chat = self.s.chat()
        if chat:
            self.sidebar.show_chat_menu(chat, self.title.mapToGlobal(self.title.rect().bottomLeft()))
        else:
            self.run("projects", self.title)

    def run(self, action, *args):
        if self._locked and action != "connection":
            return
        if action == "resources":
            return self.open_resources()
        if action == "taskCenter":
            return self.open_tasks()
        if action == "workflows":
            return self.open_workflows()
        if action == "extensions":
            return self.open_extensions()
        if action in ("new", "recall", "plan", "default", "find", "outline"):
            self.reveal_chat()
        if action in ("find", "outline") and self.s.cid:
            self.set_office(False)
        return actions.dispatch(self, action, *args)

    def open_workflows(self, kind="dashboard", workflow=""):
        from ..workflows.shell import open_workflows
        return open_workflows(self, kind, workflow)

    def open_extensions(self, kind="teach"):
        from ..extensions.shell import open_extensions
        return open_extensions(self, kind)

    def open_tasks(self, kind="center", task=""):
        from ..tasks.shell import open_tasks
        return open_tasks(self, kind, task)

    def open_resources(self, kind="files", target=""):
        if self._closed or self._locked:
            return
        if not self.resource_hub:
            from ..resources.hub import sync
            self._resource_failed = None
            sync(self)
        if self.resource_hub:
            self.resource_hub.open(kind, target)
        elif not self._resource_failed:
            self.notify(tr("请确认已连接支持设备资源的服务器"))

    def reveal_chat(self):
        """Expose a requested conversation without closing a side-by-side workspace."""
        self._dismiss_drawer()
        # A same-project or same-chat selection won't trigger a location change.
        # Never transfer keyboard focus to an editor behind a full-width panel.
        if self._panel and self.center.isHidden():
            self.close_panel(animate=False)

    def _change_api(self):
        if (self._closed or self._locked or not self.s.online or getattr(self.s, "authorization_lost", False)
                or getattr(self.s, "_closed", False) or getattr(self.s.api, "_closed", False)):
            return None
        return self.s.api

    def submit_change(self, record, field, value, done, failed, *, project=False):
        # Navigation blocks new edits, not receipt lookups for earlier ones.
        snapshot = None if self.s.loading else self.s.data
        return self.changes.submit(snapshot, record, field, value, done, failed, project=project)

    @property
    def can_show_feedback(self):
        """Brief feedback must not replace a warning or a reconnect banner."""
        return (self.s.online and (not self._pending_notice or self._pending_notice in translated(_COPIED))
                and (not self._notice.isVisible() or self._notice.text() in translated(_COPIED)))

    def notify(self, text):
        if self._locked or self._closed or getattr(self.s, "authorization_lost", False):
            return
        if str(text) in translated(_COPIED) and not self.can_show_feedback:
            return
        scope = self.local_drafts._identity()
        if self._visible_token is not None and scope != self._notice_scope:
            self._clear_notice()
        self._notice_scope = scope
        token = self._pending_token = object()
        self._pending_notice = " ".join(str(text).split())[:240]
        self._timer.stop()
        self._connection_notice()
        return token

    def dismiss_notice(self, token):
        """Withdraw only the requested notice, even during a mouse drag."""
        if token is None:
            return
        if token is self._pending_token:
            self._pending_notice = self._pending_token = None
            self._timer.stop()
            # The previous notice may still be on screen. Keep its own expiry.
            remaining = int((self._notice_until - monotonic()) * 1000)
            if self._visible_token is not None and remaining > 0:
                self._timer.start(remaining)
        elif token is self._visible_token:
            self._visible_token = None
            self._timer.stop()
            self._notice_layout.stop()
            self._notice.hide()
            self._notice.clear()
        else:
            return
        self._connection_notice()

    def _place_notice(self, pointer=None):
        # Transient notices float in the header gap or over unused space
        # near an edge. They never change the height of the conversation.
        root, slot, label = self.centralWidget(), self._notice_slot, self._notice
        label.inline = None
        metrics = label.fontMetrics()
        width, height = metrics.horizontalAdvance(label.text()) + 28, metrics.height() + 16
        if slot.isVisible() and width <= slot.width() and height <= slot.height():
            origin = slot.mapTo(root, QPoint())
            x = origin.x() + (slot.width() - width) // 2
            y = origin.y() + (slot.height() - height) // 2
            label.setGeometry(x, y, width, height)
            return

        def bounds(widget):
            return widget.rect().translated(widget.mapTo(root, QPoint()))

        # Put a short acknowledgement in an existing gap. Showing it must
        # never move a button, change the document width or steal focus.
        if label.text() in translated(_COPIED):
            spans = [bounds(slot)] if slot.isVisible() else []
            if self.sidebar.notice_slot.isVisible():
                # The brand row leaves nine extra pixels on each side.
                spans.append(bounds(self.sidebar.notice_slot).adjusted(-4, -4, 4, 4))
            if self.workspace.notice_slot.isVisible():
                spans.append(bounds(self.workspace.notice_slot))
            if self.compose.notice_slot.isVisible():
                spans.append(bounds(self.compose.notice_slot))
            # Keep the complete announcement even where only a check fits.
            for text in (label.text(), tr("已复制"), ""):
                needed = metrics.horizontalAdvance(text) + 10 if text else 16
                h = metrics.height() if text else 16
                for span in spans:
                    if span.width() >= needed and span.height() >= h:
                        rect = QRect(0, 0, min(needed + 12, span.width()), min(h + 10, span.height()))
                        rect.moveCenter(span.center())
                        label.inline = text
                        label.setGeometry(rect)
                        return

        bar = self._selection_bar
        avoid = [bounds(bar)] if bar.isVisible() else []
        if self.agents.isVisible():
            avoid.append(bounds(self.agents))
        if self.view_rail.isVisible():
            avoid.append(bounds(self.view_rail))
        if pointer is not None:
            avoid.append(QRect(pointer, QSize(1, 1)))
        else:
            # A drag can generate hundreds of moves. Inspect selections
            # only when placing a message or reacting to layout changes.
            for text in self.conversation.findChildren(QTextEdit):
                cursor = text.textCursor()
                if text.isVisible() and cursor.hasSelection():
                    end = text.cursorRect(cursor)
                    cursor.setPosition(cursor.anchor())
                    avoid.append(end.united(text.cursorRect(cursor)).translated(text.viewport().mapTo(root, QPoint())))

        if self.office.isVisible():
            column = self.office.contentsRect().translated(self.office.mapTo(root, QPoint()))
        else:
            column = bounds(self.conversation) if self.conversation.isVisible() else root.rect()
        if self.compose.isVisible():
            column.setBottom(min(column.bottom(), bounds(self.compose).top() - 1))
        if self.conversation.home.isVisible():
            for item in (self.conversation.mark, self.conversation.title, self.conversation.project):
                if item.isVisible():
                    avoid.append(bounds(item))
        for area in (column, root.rect()):
            w = min(width, area.width() - 24, 860)
            h = label.heightForWidth(w)
            left = area.x() + (area.width() - w) // 2
            for top in (column.bottom() - h - 7, column.top() + 4):
                rect = QRect(left, top, w, h)
                if (column.top() <= top and rect.bottom() <= column.bottom()
                        and not any(rect.intersects(r) for r in avoid)):
                    label.setGeometry(rect)
                    return
        label.setGeometry(left, 4, w, min(h, column.bottom() - 7))

    def _connection_notice(self):
        # Transient messages own the banner until their timer expires.
        if self._notice_scope is not None and self._notice_scope != self.local_drafts._identity():
            self._clear_notice()
        issue = "" if self.s.online else getattr(self.s, "connection_issue", "")
        if issue and self._pending_notice in translated(_COPIED):
            self._pending_notice = self._pending_token = None
        if issue and self._notice.text() in translated(_COPIED):
            self._timer.stop()
        if self._locked or self._closed or self._timer.isActive():
            return
        if getattr(self.s, "authorization_lost", False):
            self._clear_notice()
            return
        if self._pending_notice is None and not issue and self._notice.isHidden():
            return
        # In particular, an expiring banner must not move the line beneath
        # an active drag, even when the pointer is already outside the text.
        if QApplication.mouseButtons() & Qt.LeftButton:
            self._timer.start(50)
            return
        if self._pending_notice is not None:
            repeated = self._notice.isVisible() and self._notice.text() == self._pending_notice
            self._notice.setText(self._pending_notice)
            self._visible_token = self._pending_token
            self._pending_notice = self._pending_token = None
            copied = self._notice.text() in translated(_COPIED)
            self._timer.start(1800 if copied else 4200)
            self._notice_until = monotonic() + self._timer.interval() / 1000
            layout = self.centralWidget().layout()
            if layout.indexOf(self._notice) >= 0:
                layout.removeWidget(self._notice)
            self._place_notice()
            self._notice.show()
            self._notice.raise_()
            if copied and not repeated and QAccessible.isActive():
                QAccessible.updateAccessibility(QAccessibleAnnouncementEvent(self._notice, self._notice.text()))
            return
        if not issue:
            self._clear_notice()
            return
        text = " ".join(issue.split())[:240]
        if tr("正在重新连接") not in text and tr("正在自动重连") not in text:
            text += tr(" · 正在重新连接…")
        self._visible_token = self._notice_scope = None
        self._notice.inline = None
        self._notice.setText(text)
        self._notice_layout.stop()
        layout = self.centralWidget().layout()
        if layout.indexOf(self._notice) == -1:
            layout.insertWidget(0, self._notice)
        self._notice.show()

    def _clear_notice(self):
        self._timer.stop()
        self._notice_layout.stop()
        self._pending_notice = None
        self._pending_token = self._visible_token = None
        self._notice_scope = None
        self._notice.hide()
        self._notice.clear()

    def _dismiss_action(self):
        row, self._action_notice = self._action_notice, None
        if row:
            row.hide()
            row.deleteLater()

    def _refresh_action(self):
        row = self._action_notice
        if row:
            message, label = row.captions
            row.text.setText(" ".join(tr(*message).split())[:120])
            row.button.setText(tr(label))

    def show_action(self, text, label, callback):
        if self._locked or self._closed:
            return
        self._dismiss_action()
        row = self._action_notice = _MessageRow("actionNotice", "", "")
        row.captions = text, label
        self._refresh_action()

        def finish(activate=False):
            if row is self._action_notice:
                self._dismiss_action()
                if activate and not self._locked and not self._closed:
                    callback()

        row.button.setObjectName("noticeAction")
        row.button.clicked.connect(lambda: finish(True))
        dismiss = tool("close", tr("关闭提示"), finish)
        dismiss.setObjectName("noticeDismiss")
        row.layout().addWidget(dismiss)
        layout = self.centralWidget().layout()
        layout.insertWidget(layout.indexOf(self.splitter), row)
        row.show()
        def expire():
            if QApplication.mouseButtons() & Qt.LeftButton:
                QTimer.singleShot(50, row, expire)
            else:
                finish()

        QTimer.singleShot(10000, row, expire)

    def _archive_banner(self, chat):
        row = self._archive_row
        key = (chat.get("id"), changes.version(chat, "archived")) if chat.get("archived") else None
        if self._resume and (self.s.loading or not self.s.online or self.focusWidget() is not self._resume[0]):
            self._resume = None
        if row and row.key != key:
            resume, self._resume = self._resume, None
            row.hide()
            row.deleteLater()
            self._archive_row = row = None
            if (resume and not key and self.s.cid == chat.get("id") == resume[1]
                    and (not resume[2] or changes.version(chat, "archived") == resume[2])
                    and self.isActiveWindow() and self.center.isVisible()
                    and not QApplication.activeModalWidget() and not QApplication.activePopupWidget()):
                self.compose.focus_input()
        if not key:
            return
        if not row:
            # A press started on a previous revision must not restore the new one.
            row = self._archive_row = _MessageRow("archiveBanner", "", "")
            row.key = key
            row.button.setObjectName("archiveRestore")
            row.button.clicked.connect(lambda: row is self._archive_row and
                                       self.restore_archived(chat, revisit=True))
            row.new = labeled(QPushButton, "新对话")
            row.new.setObjectName("archiveNew")
            row.new.clicked.connect(lambda: row is self._archive_row and self.run("new"))
            row.layout().addWidget(row.new)
            self._chat.insertWidget(0, row)
            row.show()
        draft = self.compose.text() or self.compose.attachments.files()
        row.button.setText(tr("恢复并继续"))
        row.text.setText(tr("这段对话已归档") + (tr("，已保留本机草稿") if draft else ""))
        row.new.setEnabled(self.s.online and not self.s.loading)
        row.button.setEnabled(row.new.isEnabled() and not self.changes.busy(chat["id"]))

    def restore_archived(self, record, *, revisit=False):
        cid = record["id"]
        if self._closed or self._locked or not record.get("archived") or self.changes.busy(cid):
            return
        origin = self._archive_row if revisit and self.s.cid == cid else None
        if origin:
            origin.button.setEnabled(False)
            focus = self.focusWidget()

        def done(result):
            if self._closed or self._locked:
                return
            if origin and origin is self._archive_row and not self.s.loading:
                self._resume = (focus, cid, result.get("version"))
            elif self.s.cid != cid:
                self.notify(tr("已恢复对话"))
            self.s.refresh()

        def failed(message):
            if not self._closed and not self._locked:
                self.notify(str(message))
                self.s.refresh()

        self.submit_change(record, "archived", False, done, failed)

    def refresh_language(self):
        """Apply the same language change from Settings or the connection wizard."""
        for tool in list(self.tool_windows.values()):
            tool.refresh_language()
        if self.resource_hub:
            self.resource_hub.refresh_language()
        from ..chat.gallery import Gallery

        self.scene_sign.index = -1
        self.workspace.refresh_language()
        self.refresh()
        self.refresh_theme()
        self.compose.attachments.refresh_language()
        for gallery in self.conversation.findChildren(Gallery):
            gallery.refresh_language()
        self._refresh_shortcuts()
        self.sidebar.refresh_shortcuts()

    def refresh_theme(self):
        for tool in list(self.tool_windows.values()):
            tool.refresh_theme()
        if self.resource_hub:
            self.resource_hub.refresh_theme()
        self._motion.finish()
        self._departure.finish()
        if self._locked:
            return
        self._refresh_action()
        self.updates.refresh_ui()
        for widget in (self.sidebar, self.compose, self.conversation, self.workspace, self.agents, self.office):
            if hasattr(widget, "refresh_theme"):
                widget.refresh_theme()
            else:
                widget.refresh()
        self._fit_header()
        self.update()

    def refresh(self):
        lost = getattr(self.s, "authorization_lost", False)
        unlocked = self._locked and not lost
        self.workspace.review.git.refresh_dialog()
        if self._locked != lost:
            self._set_locked(lost)
        from ..tasks.shell import sync as sync_tools
        sync_tools(self)
        from ..resources.hub import sync
        sync(self)
        if self._locked:
            self.presence.refresh()
            return
        place = self.s.pid, self.s.cid
        changed = self._place is not None and self._place != place
        if changed or self.s.loading or self.s.switching_editor or not self.s.online:
            self._motion.finish()
            self._departure.finish()
        if changed:
            self._clear_notice()
        self._connection_notice()
        self._place = place
        self._title = self.s.chat().get("title") or tr("新对话")
        if self.s.cid:
            self.title.setToolTip(self._title)
            self.title.setAccessibleName(self._title)
            self.title.setAccessibleDescription("")
        count = sum(attention(project_chat(self.s, c))
                    for c in self.s.data.get("chats", ()) if not c.get("archived"))
        self.setWindowTitle(f"({count}) Jarvis" if count else "Jarvis")
        for widget in (self.compose, self.local_drafts, self.sidebar, self.conversation, self.workspace, self.agents):
            widget.refresh()
        if self._office:
            self._refresh_scene()
            self.office.refresh()
        # Let the navigation tree confirm the requested chat and its input
        # focus before hiding it, including when reopening the same chat.
        if self._drawer and (changed or (not self.s.loading and self.s.navigation != self._drawer_navigation)):
            self._dismiss_drawer()
        self._archive_banner(self.s.chat())
        self._record_location(place)
        # Number and recent-chat shortcuts can explicitly reopen the same chat.
        # Only a confirmed navigation may displace a full-width file panel.
        opened = getattr(self.s, "opened_chat_navigation", 0)
        reopened = self._opened_navigation != opened
        self._opened_navigation = opened
        if (changed or reopened) and self.center.isHidden() and not self.s.focus:
            self.close_panel(animate=False)
        self._fit_header()
        if unlocked:
            self._restore_focus()

    def _show_target(self, turn_id):
        if self._change_api() is None or self.s.focus != turn_id:
            return
        self.set_office(False)
        if self._panel and self.center.isHidden() and not self.s.chat().get("archived"):
            self._focus_reader()

    def _focus_reader(self):
        # Reveal the destination without handing Return to Find or a draft.
        self.set_office(False)
        if not self.conversation.find_bar.isHidden():
            self.conversation._close_find()
        self._panel_find = None
        if self.center.isHidden():
            self._panel = False
            self._arrange()
        self.conversation.scroll.setFocus()

    def _owns_dialog(self, dialog):
        if not isinstance(dialog, QDialog):
            return False
        parent = dialog.parentWidget()
        while parent is not None and parent is not self:
            parent = parent.parentWidget()
        return parent is self

    def _track_sheet(self, target, event, kind):
        if kind == QEvent.Hide and target is self._sheet:
            self._sheet = None
            if event.spontaneous():
                self._sheet_scope = None
            else:
                self._sheet_wait = True
                self._sheet_return.start(0)
            return
        if kind in (QEvent.WindowActivate, QEvent.Show):
            if not isinstance(target, QWidget) or not target.isWindow():
                return
            if kind == QEvent.Show and not self._sheet_return.isActive():
                return
        elif kind == QEvent.ApplicationStateChange:
            if QApplication.applicationState() == Qt.ApplicationActive:
                return
        elif target is not self:
            return

        self._sheet_return.stop()
        self._sheet = self._sheet_scope = None
        if (kind == QEvent.WindowActivate and isinstance(target, QDialog)
                and target.windowModality() == Qt.WindowModal and target.parentWidget()
                and target.parentWidget().window() is self):
            self._sheet = target
            self._sheet_scope = self._focus_context(), self.s.connection_epoch

    def _resume_from_sheet(self):
        # A visible window may have queued activation from a finished slot.
        # Yield to that request even when a busy callback delayed this timer.
        if self._sheet_wait:
            self._sheet_wait = False
            self._sheet_return.start(0)
            return
        # AppKit may detach a sheet and leave the app without a key window.
        # Never redirect a key from a new window, conversation or connection.
        scope, self._sheet_scope = self._sheet_scope, None
        focus = QApplication.focusWindow()
        if (not self._closed and not self._locked and not self.local_drafts.closing
                and self.isVisible() and self.isEnabled() and not self.isMinimized()
                and scope == (self._focus_context(), self.s.connection_epoch)
                and self._active_overlay is None and QApplication.applicationState() == Qt.ApplicationActive
                and QApplication.activeWindow() is None and QApplication.focusWidget() is None
                and not (focus and focus.isVisible())
                and not QApplication.activeModalWidget() and not QApplication.activePopupWidget()):
            self.activateWindow()

    def _focus_context(self):
        return self.s, self.s.api, self.local_drafts.scope, self.s.pid, self.s.cid, self.s.navigation

    def _remember_focus(self):
        # Disabling the splitter or covering a dialog moves focus immediately.
        active = QApplication.activeWindow()
        owner = active if self._owns_dialog(active) else self
        focus = owner.focusWidget()
        self._focus = self._focus_state = None
        if (focus is None or not focus.isVisible() or not focus.isEnabled()
                or focus.window() is not owner or QApplication.activePopupWidget()):
            return
        selection = None
        if isinstance(focus, QLineEdit) and focus.echoMode() == QLineEdit.Normal:
            selection = _line_state(focus)
        self._focus = focus
        self._focus_state = owner, self._focus_context(), selection

    def _restore_focus(self, deferred=None):
        if deferred is None:
            focus, state = self._focus, self._focus_state
            self._focus = self._focus_state = None
        else:
            focus, state, epoch = deferred
            if epoch != self.s.connection_epoch or QApplication.focusWidget() is not None:
                return
        if state is None or not isValid(focus):
            return
        owner, context, selection = state
        # Settings re-enable their editors later in the same session signal.
        # Retry once after those slots, without taking over a new focus.
        if (deferred is None and owner is not self and isinstance(focus, (QLineEdit, QPlainTextEdit))
                and (not focus.isEnabled() or not focus.isVisible())):
            pending = focus, state, self.s.connection_epoch
            QTimer.singleShot(0, self, partial(self._restore_focus, pending))
            return
        active = QApplication.activeWindow()
        if (context != self._focus_context() or self._change_api() is None or not self.local_drafts._online()
                or self.s.switching_editor or focus.window() is not owner or not focus.isEnabled()
                or (owner is not self and not self._owns_dialog(owner))
                or not focus.isVisible() or QApplication.activePopupWidget()
                or QApplication.activeModalWidget() not in (None, owner)
                or (active is not owner and (owner is not self or self._owns_dialog(active)))
                or (selection and hash(focus.text()) != selection[0])):
            return
        # For a background window Qt only queues its own next focus candidate.
        _focus_widget(focus, selection)

    def _set_locked(self, lost):
        self._motion.finish()
        self._departure.finish()
        if lost:
            self._remember_focus()
            self._dismiss_drawer()
        self._locked = lost
        self.splitter.setEnabled(not lost)
        for action in self.actions():
            action.setEnabled(not lost)
        if lost:
            self.setWindowTitle("Jarvis")
            self._dismiss_action()
            self._resume = None
            self._clear_notice()
            popup = QApplication.activePopupWidget()
            if popup:
                parent = popup.parentWidget()
                owner = parent.window() if parent else QApplication.activeWindow()
                if owner is self or self._owns_dialog(owner):
                    popup.close()
            self.agents.hide()
            self.splitter.hide()
            self._reconnect.show()
            self._reconnect.retry.setFocus()
            for dialog in QApplication.topLevelWidgets():
                if self._owns_dialog(dialog) and dialog.isVisible():
                    _Reconnect(self, dialog)
        else:
            for dialog in QApplication.topLevelWidgets():
                if not self._owns_dialog(dialog):
                    continue
                for cover in dialog.findChildren(_Reconnect, options=Qt.FindChildOption.FindDirectChildrenOnly):
                    cover.release()
            self._reconnect.dismiss()
            self.splitter.show()
            self._arrange()
        self.agents.sync_views()

    def _redirected_repeat(self, target, event, kind):
        # A shortcut may consume the press after a scanless ShortcutOverride.
        # Remember both the native and Qt keys, never the text or the widget.
        owners = self._repeat_owners
        logical = -event.key()
        physical = event.nativeScanCode() or event.nativeVirtualKey()
        shifted = bool(event.modifiers() & Qt.ShiftModifier)
        if not event.isAutoRepeat() and kind != QEvent.KeyRelease:
            owners[logical] = ref(target.window()), shifted, physical
            if physical:
                owners[physical] = owners[logical]
            return False

        held = owners.get(physical) or owners.get(logical)
        if not held and not physical and 32 <= event.key() < Qt.Key_Escape:
            # A popup can receive keys while focus stays in the old editor.
            # Only infer a release at the first receiver, never its parents.
            focus = QApplication.focusWidget()
            popup = QApplication.activePopupWidget()
            if popup and (not focus or focus.window() is not popup):
                focus = popup
            if target is focus:
                # Releasing Shift can change the reported symbol. A repeat is
                # safe here if any matching key came from this window.
                candidates = [v for k, v in owners.items() if 32 <= -k < Qt.Key_Escape and v[1] != shifted]
                if len(candidates) == 1 and (event.isAutoRepeat() or not candidates[0][2]):
                    held = candidates[0]
                    # Qt can probe a shortcut without sending the key.
                    if event.isAutoRepeat() and kind == QEvent.KeyPress:
                        owners[logical] = held
                elif event.isAutoRepeat():
                    return bool(candidates) and all(v[0]() is not target.window() for v in candidates)
        if event.isAutoRepeat():
            return held is not None and held[0]() is not target.window()
        if held:
            for key, value in tuple(owners.items()):
                if value is held:
                    del owners[key]
        return False

    def eventFilter(self, target, event):
        kind = event.type()
        if kind not in _WINDOW_EVENTS:
            return super().eventFilter(target, event)
        if kind in (QEvent.KeyPress, QEvent.ShortcutOverride, QEvent.KeyRelease) and isinstance(target, QWidget):
            if self._redirected_repeat(target, event, kind):
                event.accept()
                return True
        elif kind == QEvent.ApplicationStateChange and QApplication.applicationState() != Qt.ApplicationActive:
            self._repeat_owners.clear()
        if self._sheet_return is not None and kind in (
                QEvent.Hide, QEvent.Show, QEvent.WindowActivate, QEvent.ApplicationStateChange):
            self._track_sheet(target, event, kind)
        if kind == QEvent.Quit and self._active_overlay and target is QApplication.instance():
            # Ask about edits before Qt closes the topmost dialog and clears
            # its input-method composition. A cancelled quit leaves it open.
            if self.keys._confirming_quit() or not self.close():
                event.ignore()
                return True
        if self._departure.frame is not None and kind in (
                QEvent.MouseButtonPress, QEvent.KeyPress, QEvent.Wheel, QEvent.TouchBegin,
                QEvent.WindowDeactivate, QEvent.InputMethod, QEvent.NativeGesture, QEvent.DragEnter):
            self._departure.finish()
        if target is self and kind == QEvent.LayoutDirectionChange:
            self._departure.finish()
            self._arrange()
        if target is self and kind == QEvent.WindowDeactivate:
            self.view_rail.finish()
        if self._office and (kind == QEvent.ApplicationStateChange
                or (target is self and kind in (QEvent.WindowActivate, QEvent.WindowDeactivate))
                or (kind in (QEvent.Show, QEvent.Hide) and isinstance(target, QWidget)
                    and (target.isWindow() or target in (self._shade, self._departure, self.office.device_popup)))):
            self.conversation.office_visibility_changed()
        if (kind == QEvent.FocusIn and self._panel and self.center.isHidden()
                and self.workspace.isVisible() and isinstance(target, QWidget)
                and target.window() is self and self.center.isAncestorOf(target)):
            # A popup can outlive a resize. Qt restores its former focus even
            # if the conversation was hidden while the menu had the keyboard.
            self.workspace.setFocus()
            return True
        if kind == QEvent.KeyPress and self.view_rail.dragging and event.key() == Qt.Key_Escape:
            self.view_rail.finish()
            return True
        if (kind == QEvent.MouseButtonDblClick and event.button() == Qt.LeftButton and not self._locked
                and target in (self.splitter.handle(1), self.splitter.handle(2))):
            if target is self.splitter.handle(1):
                self._left = 260
            else:
                self._right = 370
            self._arrange()
            return True
        if (kind in (QEvent.Move, QEvent.Resize, QEvent.Show)
                and target in (self.center, self.conversation, self.conversation.reader, self.office)):
            self._place_overlays()
        if target is self.view_rail and self._office and kind in (QEvent.Move, QEvent.Show, QEvent.Hide):
            # Scene labels avoid just the visible switch, even with motion disabled.
            self.office.update()
        # Qt can settle a splitter handle after setSizes() returns.
        if ((target is self.splitter and kind in (QEvent.Move, QEvent.Resize))
                or (target is self.center and kind in (QEvent.Resize, QEvent.LayoutRequest))
                or (target is self.conversation.find_bar and kind in (QEvent.Show, QEvent.Hide))):
            self._place_agents()
        if self._drawer:
            if target is self.splitter and kind in (QEvent.Move, QEvent.Resize):
                self._place_drawer()
            # Find and other shortcuts can focus the editor behind the shade
            # programmatically, without a mouse press or a Tab event.
            elif ((kind == QEvent.MouseButtonPress or
                   (kind == QEvent.FocusIn and event.reason() in (
                       Qt.TabFocusReason, Qt.BacktabFocusReason, Qt.ShortcutFocusReason, Qt.OtherFocusReason)))
                  and isinstance(target, QWidget)
                  and target.window() is self and target is not self.sidebar and not self.sidebar.isAncestorOf(target)):
                self._dismiss_drawer()
                if target is self._shade:
                    return True
        if self._motion.target is not None:
            paused = self._motion.state() == QVariantAnimation.State.Paused
            if kind == QEvent.Move and target in self._motion.panes:
                self._motion.moved(target)
            elif kind in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick, QEvent.TouchBegin):
                # Keep the visible control under the pointer until Qt resolves the click.
                if not paused:
                    self._motion.pause()
            # Tabs activate on press. Only finish a motion paused by that press.
            elif ((kind == QEvent.MouseButtonRelease and paused and isinstance(target, QWidget))
                  or (kind == QEvent.Wheel and isinstance(target, QWidget))
                  or (kind == QEvent.FocusIn and not paused)
                  or kind in (QEvent.KeyPress, QEvent.InputMethod, QEvent.WindowDeactivate,
                              QEvent.TouchEnd, QEvent.TouchCancel, QEvent.DragEnter, QEvent.NativeGesture,
                              QEvent.UngrabMouse)):
                self._motion.finish()
        # Mouse focus moves on press, before the panel button's clicked signal.
        if kind == QEvent.FocusOut and target is self.conversation.search:
            focus = QApplication.focusWidget()
            if focus in self.tools.values() or _inside(self.workspace):
                self._panel_find = self._panel_find_context(), _line_state(target)
            elif self._panel:
                self._panel_find = None, None
        elif (kind == QEvent.FocusIn and self._panel_find and isinstance(target, QWidget)
              and target.window() is self and target not in self.tools.values()
              and not self.workspace.isAncestorOf(target)):
            # The reconnect cover can take focus automatically. Discard the
            # selection but keep the cancelled return until the user enters the editor.
            if self._panel and target is not self.compose.input:
                self._panel_find = None, None
            else:
                self._panel_find = None
        # Scroll bars and other non-focusable controls do not emit focusOut.
        if (kind in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick, QEvent.Wheel)
                and isinstance(target, QWidget) and target.window() is self
                and (kind == QEvent.Wheel or target is not self.sidebar.tree.viewport())):
            self.sidebar.tree.cancel_input_focus()
        if kind == QEvent.MouseButtonRelease and self._pending_notice is not None:
            self._timer.start(0)
        if (kind in (QEvent.Resize, QEvent.Move, QEvent.Show, QEvent.Hide, QEvent.MouseButtonPress, QEvent.MouseMove)
                and self._timer.isActive() and self._notice.isVisible()
                and self.centralWidget().layout().indexOf(self._notice) < 0):
            if (kind not in (QEvent.MouseButtonPress, QEvent.MouseMove)
                    and target in (self._notice_slot, self.compose, self.conversation, self._selection_bar,
                                   self.sidebar.notice_slot, self.workspace.notice_slot, self.center, self.workspace,
                                   self.compose.notice_slot)):
                # A resize can reflow the composer before the next timer tick.
                if (self._notice.text() in translated(_COPIED)
                        or (target is self.compose
                            and self._notice.geometry().bottom() >= target.mapTo(self.centralWidget(), QPoint()).y())):
                    self._place_notice()
                else:
                    self._notice_layout.start(16)
            elif (kind in (QEvent.MouseButtonPress, QEvent.MouseMove) and event.buttons() & Qt.LeftButton
                    and isinstance(target, QWidget) and target.window() is self):
                point = self.centralWidget().mapFromGlobal(event.globalPosition().toPoint())
                if self._notice.geometry().contains(point):
                    self._place_notice(point)
        if (kind == QEvent.Type.MouseButtonPress and isinstance(target, QWidget)
                and target.window() is self and event.button() in (Qt.BackButton, Qt.ForwardButton)):
            self.go_history(-1 if event.button() == Qt.BackButton else 1)
            return True
        if self._locked and kind in (QEvent.Type.KeyPress, QEvent.Type.Shortcut,
                                             QEvent.Type.InputMethod, QEvent.Type.MouseButtonPress,
                                             QEvent.Type.FocusIn) and isinstance(target, QWidget):
            dialog = target.window()
            if self._owns_dialog(dialog):
                cover = dialog.findChild(_Reconnect, options=Qt.FindChildOption.FindDirectChildrenOnly)
                if cover and not (target is cover or cover.isAncestorOf(target)):
                    if event.type() == QEvent.Type.FocusIn:
                        cover.retry.setFocus()
                    return True
        return super().eventFilter(target, event)

    def _fit_header(self):
        width = self.center.width()
        self._place_agents()
        self._place_overlays()
        compact = width < 590
        spacing = 1 if compact else 4
        if self._header_left.spacing() != spacing:
            self._header_left.setSpacing(spacing)
            self._header_right.setSpacing(spacing)
        self.title.setVisible(bool(self.s.cid))
        self.outline.setVisible(bool(self.s.cid) and not compact)
        self._panel_buttons()
        self.presence.refresh()
        if self.s.cid:
            margins = self._header_left.contentsMargins()
            middle = self.scene_sign.width() if self._office else self.presence.sizeHint().width()
            room = (width - middle) // 2
            room -= margins.left() + margins.right() + spacing
            if not self.expand.isHidden():
                room -= self.expand.width() + self.new_chat.width() + 2 * spacing
            tight = room < 80
            if tight != bool(self.title.styleSheet()):
                self.title.setStyleSheet("padding: 4px 1px" if tight else "")
            self.title.setMaximumWidth(max(1, room))
            available = max(0, room - (20 if tight else 36))
            label = self.title.fontMetrics().elidedText(self._title, Qt.TextElideMode.ElideRight, available)
            self.title.setText(label.replace("&", "&&"))

    def _panel_buttons(self):
        current = self.workspace.mode
        visible = current if current in self.tools else "files"
        for mode, button in self.tools.items():
            button.setVisible(self._side_slot.isHidden() or mode == visible)
            button.setChecked(self._panel and mode == current)

    def _remember_width(self, _, index):
        self._motion.finish()
        left, center, right = self.splitter.sizes()
        if index == 1 and left:
            self._left = left
        elif index == 2 and right and center:
            self._right = right
        self._fit_header()

    def _place_agents(self):
        # Keep the card anchored to the window while the splitter and its
        # children move. An empty feed continues watching without taking space.
        visible = not self._locked and not self._office and self.agents.active_count > 0
        left = top = right = 0
        room = self.center.width()
        spacing = self._workspace_spacing
        # Let a tall draft scroll before losing the scene or the queue.
        # Count only fixed rows, independent of the previously active view.
        budget = self.center.height() - self.header.height() - self._dock.minimumSize().height()
        if self._archive_row:
            budget -= self._archive_row.sizeHint().height()
        for row in (self.conversation.tray, self.conversation.queue_strip):
            if not row.isHidden():
                budget -= row.sizeHint().height() + self.conversation.layout().spacing()
        if visible:
            width = self.agents.sizeHint().width()
            stacked = not self._panel and room < width + 22 + self.center.minimumWidth()
            # In a short window, keep Find and one result legible above the queue.
            if stacked and not self.conversation.find_bar.isHidden() and budget < self.agents.fitting_height(0) + 100:
                visible = False
        if visible:
            area = self.splitter.geometry()
            limit = max(100, area.height() // 3)
            height = self.agents.fitting_height(min(limit, budget - 80) if stacked else limit)
            x = area.x() + 14 if self.isRightToLeft() else area.right() + 1 - width - 14
            self.agents.setGeometry(x, area.y() + 55, width, height)
            if self._panel:
                # Tabs stay above the card and the active page begins below it.
                spacing = height + 20
            elif stacked:
                top = height + (12 if budget < height + 48 else 20)
            else:
                # Keep the entire scrollbar clear of the card. On wide screens
                # it fits at the outer edge and the reading column stays put.
                right = width + 22
                left = min(right, max(0, room - right - self.compose.maximumWidth() - 52))
                if left == right and not self._archive_row and self.conversation.find_bar.isHidden():
                    left = right = 0
        elif not self._locked and _inside(self.agents):
            self._focus_after_agent()
        self.agents.setVisible(visible)
        if self.workspace.layout().spacing() != spacing:
            self.workspace.layout().setSpacing(spacing)
        if self.isRightToLeft():
            left, right = right, left
        if self._chat.getContentsMargins() != (left, top, right, 0):
            self._chat.setContentsMargins(left, top, right, 0)
        minimum = max(0, min(148, budget - top))
        floor = minimum if self._office else 0
        if self._stage.rowMinimumHeight(0) != floor:
            self._stage.setRowMinimumHeight(0, floor)
        if not self._office and self.conversation.reader.minimumHeight() != minimum:
            self.conversation.reader.setMinimumHeight(minimum)
        # Grow the editor gutters only as its available width increases.
        inset = min(52, max(20, 38 + (room - left - right - 778) // 2))
        before, after = inset // 2, (inset + 1) // 2
        if self.center.height() < 470 and minimum < self.view_rail.height() + 5:
            # On a short display the rail and composer can share the last
            # few rows. Keep the device selector and caret out of its hit area.
            if self.isRightToLeft():
                after = ViewRail.gutter
            else:
                before = ViewRail.gutter
        margins = self._dock.contentsMargins()
        if (margins.left(), margins.right()) != (before, after):
            self._dock.setContentsMargins(before, 0, after, 9)

    def _focus_after_agent(self):
        if self.center.isHidden():
            self.workspace.tabs.setFocus()
        elif self._office:
            self.view_rail.office.setFocus()
        elif self.conversation.scroll.isVisible():
            self.conversation.scroll.setFocus()
        else:
            self.conversation.setFocus()

    def _place_drawer(self):
        rect = self.splitter.geometry()
        self._shade.setGeometry(rect)
        rect.setWidth(min(self._left, self.center.width() - 40))
        if self.isRightToLeft():
            rect.moveRight(self.splitter.geometry().right())
        self.sidebar.setGeometry(rect)

    def _dismiss_drawer(self):
        if self._drawer:
            self._drawer = False
            self._arrange()

    def _arrange(self):
        self._motion.finish()
        width = self.splitter.width()
        # If the chat and project tools no longer fit together, the tools
        # temporarily take the chat's place.
        grip = self.splitter.handleWidth()
        minimum = self.center.minimumWidth()
        joint = minimum + self.workspace.minimumWidth() + grip
        # The drawer floats over the chat only. Restore that column if the
        # user opens navigation while the workspace takes its place.
        navigating = self._drawer and self._panel and width < joint
        if navigating:
            self._panel = False
            self._panel_find = None
        if self._panel:
            minimum = joint
        center = width >= minimum or not self._panel
        left = self._prefer_side and width >= minimum + self.sidebar.minimumWidth() + grip
        if left:
            self._drawer = False
        resume = self._panel_find if center and self.center.isHidden() else None
        # Move focus before hiding the source column. Otherwise Qt tabs
        # through unrelated controls and discards the saved Find selection.
        hiding_nav = not (left or self._drawer) and _inside(self.sidebar)
        if self._panel and (hiding_nav or (not center and _inside(self.center))):
            self.workspace.show()
            self.workspace.setFocus()
        elif hiding_nav:
            self.conversation.setFocus()
        self._side_slot.setVisible(left)
        self._shade.setVisible(self._drawer)
        if self._drawer:
            self._shade.raise_()
            if self.sidebar.parentWidget() is self._side_slot:
                self.sidebar.setParent(self.centralWidget())
            self.sidebar.raise_()
        elif self.sidebar.parentWidget() is not self._side_slot:
            self._side_slot.layout().addWidget(self.sidebar)
        self.sidebar.setVisible(left or self._drawer)
        # Hiding a focused rail makes Qt tab into the page, which would
        # immediately dismiss the drawer as if the user had tabbed outside it.
        if self._drawer and (navigating or _inside(self.view_rail)) and not _inside(self.sidebar):
            self.sidebar.tree.setFocus()
        self.view_rail.setVisible(not self._drawer)
        self.center.setVisible(center)
        self.workspace.setVisible(self._panel)
        if not self._panel:
            self.workspace.leave_detail()
        self.expand.setVisible(not left)
        self.new_chat.setVisible(not left)
        spare = max(0, width - minimum - (self.sidebar.minimumWidth() + grip if left else 0))
        side = min(self._left, self.sidebar.minimumWidth() + spare) if left else 0
        room = width - side - grip * (left + (center and self._panel))
        right = min(self._right, room - self.center.minimumWidth()) if self._panel else 0
        sizes = [side, room - right if center else 0, right if center else room]
        if sizes != self.splitter.sizes():
            self.splitter.setSizes(sizes)
        if self._drawer:
            self._place_drawer()
        self._fit_header()
        # An older page can arrive while the narrow layout hides Find.
        if self._current_panel_find(resume):
            self.conversation._refresh_find()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_departure"):
            self._departure.finish()
            self._arrange()

    @staticmethod
    def _usable_size(area):
        # Reserve space for the native window frame in logical pixels.
        return (area.size() - QSize(32, 56)).expandedTo(QSize(520, 280))

    def _fit_screen(self, area):
        if area.isEmpty():
            return
        height = self._usable_size(area).height()
        self.setMinimumHeight(min(470, height))
        if (height >= 470 or self.isMaximized() or self.isFullScreen() or self.isMinimized()
                or not self.isVisible()):
            return
        # Keep manual placement and windows deliberately spanning two screens.
        # A wide frame extending past every display can put Send out of reach.
        frame = self.frameGeometry()
        desktop = self.screen().availableVirtualGeometry()
        offscreen = frame.left() < desktop.left() or frame.right() > desktop.right()
        dx = max(0, frame.width() - area.width()) if offscreen else 0
        dy = max(0, frame.height() - area.height())
        if dx or dy:
            self.resize(self.width() - dx, self.height() - dy)

    def _watch_screen(self, screen):
        if self._area_signal is not None:
            QObject.disconnect(self._area_signal)
            self._area_signal = None
        if screen is not None:
            self._area_signal = screen.availableGeometryChanged.connect(self._fit_screen)
            self._fit_screen(screen.availableGeometry())

    def showEvent(self, event):
        super().showEvent(event)
        if self._screen_signal is None and self.windowHandle():
            self._screen_signal = self.windowHandle().screenChanged.connect(self._watch_screen)
            self._watch_screen(self.screen())
        # Item views can consume mouse side buttons before they reach the window.
        QApplication.instance().installEventFilter(self)
        self._arrange()
        self.agents.sync_views()
        if not self._panel and not self._locked and not event.spontaneous():
            if self._drawer:
                self.sidebar.tree.setFocus()
            else:
                self.compose.focus_input()

    def hideEvent(self, event):
        if self._screen_signal is not None:
            QObject.disconnect(self._screen_signal)
            self._screen_signal = None
            self._watch_screen(None)
        self._motion.finish()
        self._departure.finish()
        # Minimizing also hides the window. Intercept Quit before Qt can
        # close a pending answer and discard its input-method composition.
        if self._closed or not self._active_overlay:
            QApplication.instance().removeEventFilter(self)
        super().hideEvent(event)
        self.agents.sync_views()

    def toggle_sidebar(self):
        self._motion.finish()
        self._departure.finish()
        start = self.center.geometry().center().x()
        if self._drawer:
            return self._dismiss_drawer()
        self._prefer_side = self.sidebar.isHidden()
        if not self._prefer_side:
            self._departure.leave(self.sidebar, dx=52 if self.isRightToLeft() else -52)
        self._drawer = self._prefer_side
        self._drawer_navigation = self.s.navigation
        self._arrange()
        shift = start - self.center.geometry().center().x()
        if self._prefer_side:
            if self._drawer:
                self.sidebar.tree.setFocus()
            self._motion.reveal(self.sidebar, -54 if self._drawer else -16, sidebar=True, shift=shift)
        else:
            self._motion.reveal(self.conversation, 8, sidebar=True, shift=shift)

    def _switch_workspace(self):
        self._motion.reveal(self.workspace.stack, 8)

    def _toggle_panel(self, mode):
        if self._panel and self.workspace.mode == mode:
            self.close_panel()
        else:
            self.show_panel(mode)

    def show_panel(self, mode, *args):
        self._departure.finish()
        if mode == "agents" and (len(args) != 2 or not all(args)):
            self._dismiss_drawer()
            if self.agents.active_count:
                self.set_office(False)
            if self.agents.isVisible():
                self.agents.list.setFocus()
            else:
                self.notify(self.agents.feed.error or tr("暂无活跃的子 Agent"))
            return
        opening = not self._panel
        changed = mode != self.workspace.mode
        self._drawer = False
        self._panel = True
        self._arrange()
        self.workspace.show_mode(mode, *args, opening=opening)
        if mode == "agents":
            self.workspace.tabs.setFocus()
        self._panel_buttons()
        if opening:
            self._motion.reveal(self.workspace, min(96, self.workspace.width() // 4))
        elif changed:
            self._switch_workspace()

    def _find_changed(self):
        self._find_revision += 1

    def _panel_find_context(self):
        if self.s.cid and not self.s.loading and not self.s.switching_editor and self._change_api() is not None:
            return self._focus_context(), self.s.connection_epoch, self._find_revision

    def _current_panel_find(self, find):
        if not find or find[0] is None or find[0] != self._panel_find_context():
            return False
        search = self.conversation.search
        return search.isVisible() and search.isEnabled() and hash(search.text()) == find[1][0]

    def close_panel(self, *, animate=True):
        animate = animate and self._panel
        self._motion.finish()
        self._departure.finish()
        if animate:
            self._departure.leave(self.workspace, dx=-64 if self.isRightToLeft() else 64)
        focus = _inside(self.workspace) or self.center.isHidden()
        detail = self.workspace.mode == "agents"
        find = self._panel_find
        self._panel = False
        self._arrange()
        self._panel_find = None
        if find:
            # Even a cancelled return to Find must not redirect Enter to a draft.
            if (self._current_panel_find(find) and QApplication.activeWindow() is self
                    and not QApplication.activePopupWidget() and not QApplication.activeModalWidget()):
                _focus_widget(self.conversation.search, find[1])
        elif detail and focus:
            # Never redirect a closing keystroke into the message editor.
            if self.agents.isVisible():
                self.agents.list.setFocus()
            else:
                self._focus_after_agent()
        elif focus:
            self.compose.focus_input()
        if animate:
            self._motion.reveal(self.conversation, -8)

    def show_turn(self, turn_id):
        s = self.s
        if (self._closed or self._locked or s.loading or s.switching_editor or not s.cid
                or s.cid != self.conversation.cid or turn_id not in s.data["turnIds"]):
            return
        self._focus_reader()
        # A different page in flight can block load_older. Supersede it
        # explicitly, or let Session retry an offline request on reconnect.
        if turn_id not in self.conversation.rows and (s.paging or not s.online):
            s.select(s.cid, s.pid, turn_id)
        else:
            self.conversation.locate(turn_id)

    def _find(self):
        if self._panel and _inside(self.workspace) and self.workspace.find_in_panel():
            return
        if not self.center.isHidden():
            self.run("find")

    def _save(self):
        if self._panel and _inside(self.workspace):
            self.workspace.save_current()

    def _bind_keys(self):
        from .keymap import Keymap

        self.keys = Keymap(self)
        self.keys.changed.connect(self.sidebar.refresh_shortcuts)
        self.keys.changed.connect(self._refresh_shortcuts)
        self.sidebar.refresh_shortcuts()
        self._refresh_shortcuts()

    def _refresh_shortcuts(self):
        self.keys.refresh_labels()
        for button, command in ((self.expand, "sidebar"), (self.new_chat, "new"),
                                (self.outline, "outline"), (self.tools["review"], "review")):
            key = self.keys.display(command)
            button.setToolTip(button.accessibleName() + ("  " + key if key else ""))

    def _available(self, place):
        pid, cid = place
        return bool(pid and pid in self.sidebar.projects and
                    (not cid or self.sidebar.chats.get(cid, {}).get("project") == pid))

    def _record_location(self, place):
        # A selection is provisional until Session commits its state. A retry
        # may still finish the same jump after a temporary disconnection.
        if self.s.online and not self.s.loading and self._available(place):
            jump, self._jump = self._jump, None
            previous, self._last_loaded = self._last_loaded, place
            if jump is not None and self._trail[jump] == place:
                self._position = jump
            elif jump is not None and not place[1] and not self._available(self._trail[jump]):
                # Archived during the request. Leave the original entry on
                # the opposite side so the user can return to it.
                self._position = jump
            elif previous != place and not (previous and not place[1] and not self._available(previous)):
                self._trail = (self._trail[:self._position + 1] + [place])[-100:]
                self._position = len(self._trail) - 1

    def _history_index(self, step):
        if step not in (-1, 1) or self._locked or not self.s.online or self.s.loading:
            return None
        index = self._position + step
        while 0 <= index < len(self._trail):
            place = self._trail[index]
            if place != self._place and self._available(place):
                return index
            index += step
        return None

    def go_history(self, step):
        index = self._history_index(step)
        if (index is None or self.compose.input.composing
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()):
            return
        self._jump = index
        pid, cid = self._trail[index]
        self.s.select(cid, pid)

    def keyPressEvent(self, event):
        if not self._locked and event.key() == Qt.Key.Key_Escape and not event.isAutoRepeat():
            if self._drawer:
                self._dismiss_drawer()
            elif self._panel:
                self.close_panel()
            else:
                return super().keyPressEvent(event)
            return event.accept()
        super().keyPressEvent(event)

    def _confirm_close(self):
        # Modeless macOS preferences can still have unsaved edits.
        dialog = getattr(self, "_settings_dialog", None)
        if dialog and dialog.isVisible() and not dialog.isModal():
            if QApplication.activeModalWidget() or not dialog.close():
                return False
        return self.remote.can_close() and self.local_drafts.can_close()

    def closeEvent(self, event):
        overlay = self._active_overlay
        if overlay and (QApplication.activeModalWidget() or not overlay.can_quit()):
            event.ignore()
            return
        focus = overlay.focusWidget() if overlay else None
        if not self._confirm_close() or (self.updates.closing and not self.updates.can_close_for_update()):
            event.ignore()
            # If settings cancelled the quit, leave focus on its unsaved edit.
            settings = getattr(self, "_settings_dialog", None)
            if overlay and overlay is self._active_overlay and not (settings and settings.isVisible()):
                overlay.resume_editing(focus)
            return
        prefs = QSettings()
        prefs.setValue("window/geometry", self.saveGeometry())
        prefs.setValue("window/sidebar", self._prefer_side)
        prefs.setValue("window/left", self._left)
        prefs.setValue("window/right", self._right)
        if not prefs.contains("window/layoutVersion"):
            prefs.setValue("window/layoutVersion", 1)
        self._closed = True
        self.updates.stop()
        from ..tasks.shell import sync as sync_tools
        sync_tools(self)
        if self.resource_hub:
            self.resource_hub.shutdown()
            self.resource_hub = None
        self._office_actions.shutdown()
        self.remote.close()
        if overlay and overlay is self._active_overlay:
            overlay.reject()
        self._clear_notice()
        self.changes.close()
        self._dismiss_action()
        self._resume = None
        super().closeEvent(event)
