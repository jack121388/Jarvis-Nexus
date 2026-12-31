"""A native two-pane file manager for paired Jarvis devices."""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QSplitter, QToolButton, QVBoxLayout, QWidget

from ...resources.protocol import ResourceError
from ..chat.attachments import _Click
from ..design import icon
from ..i18n import tr
from .browser_actions import Places
from .browser_data import path_module, same_path
from .browser_pane import Pane
from .labels import error_text


_ACTIONS = (
    ("mkdir", "folderPlus", "新建文件夹"),
    ("create", "file", "新建文件"),
    ("copy_other", "arrowRight", "复制到另一栏"),
    ("move_other", "transfer", "移动到另一栏"),
    ("attach", "attach", "添加到对话"),
    ("rename", "edit", "重命名"),
    ("delete", "trash", "移入回收站"),
    ("transfers", "queue", "传输队列"),
)


class Page(QWidget):
    def __init__(self, hub, parent=None):
        super().__init__(parent)
        self.hub = hub
        self.started = self.closed = self.mutating = False
        self.writing = None
        self.places = Places(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.bar = QHBoxLayout()
        self.bar.setSpacing(4)
        layout.addLayout(self.bar)
        self.tools = {}
        for key, glyph, _ in _ACTIONS:
            if key == "transfers":
                self.bar.addStretch()
            button = QToolButton()
            button.setIcon(icon(glyph, 18, "error" if key == "delete" else "fg"))
            button.setIconSize(QSize(18, 18))
            button.setMinimumSize(30, 32)
            button.setCursor(Qt.PointingHandCursor)
            button.setFocusPolicy(Qt.StrongFocus)
            if key == "transfers":
                button.clicked.connect(lambda: self._command("transfers"))
            else:
                _Click(button, lambda name=key: self._target(name), lambda name=key: self._command(name))
            self.bar.addWidget(button)
            self.tools[key] = button
        split = QSplitter(Qt.Horizontal)
        split.setHandleWidth(7)
        split.setChildrenCollapsible(False)
        self.panes = Pane(self), Pane(self)
        for pane in self.panes:
            split.addWidget(pane)
        split.setSizes([450, 450])
        layout.addWidget(split, 1)
        self.active = self.panes[0]
        self.places.changed.connect(self._changed_places)
        self.hub.changed.connect(self._devices)
        self.hub.files.changed.connect(self._queue)
        self.hub.files.completed.connect(self._completed)
        self.hub.files.failed.connect(self._transfer_failed)
        self.refresh_language()

    def _start(self, role, path=None):
        roles = self.hub.roles()
        local = self.hub.role
        alternatives = [key for key in roles if key != local]
        remote = next((key for key in alternatives if roles[key]), alternatives[0] if alternatives else local)
        targets = (local, role if role and role != local else remote)
        self.started = True
        chosen = 0 if role == local else 1
        for index, pane in enumerate(self.panes):
            pane.device(targets[index], path if index == chosen else None)
        return self.panes[chosen]

    def select(self, role):
        self.browse(role, None)

    def browse(self, role, path):
        if self.closed:
            return
        if not self.started:
            pane = self._start(role, path)
        else:
            pane = next((p for p in (self.active, self.other(self.active)) if p.role == role), None)
            if pane is None:
                pane = self.panes[0 if role == self.hub.role else 1] if role else self.active
                if role:
                    pane.device(role, path)
            elif path is not None:
                pane.navigate(path, locate=True)
            elif not pane.loaded and not pane.loading:
                pane.reload()
        self.activate(pane)
        pane.view.setFocus()

    def showEvent(self, event):
        super().showEvent(event)
        if not self.started:
            QTimer.singleShot(0, self, self._initial)

    def _initial(self):
        if not self.started and not self.closed:
            self.select("")

    def _devices(self):
        if self.started and not self.closed:
            for pane in self.panes:
                pane.devices_changed()
            self.controls()

    def _changed_places(self):
        if self.started and not self.closed:
            for pane in self.panes:
                pane.update_pin()

    def activate(self, pane):
        if self.active is not pane:
            self.active = pane
            self.controls()
            for item in self.panes:
                item.update()

    def other(self, pane):
        return self.panes[1] if pane is self.panes[0] else self.panes[0]

    def _target(self, key):
        # A selection or destination can change while a toolbar press is held.
        # Compare revisions instead of retaining a potentially large file list.
        pane = self.active
        destination = self.other(pane).context() if key in ("copy_other", "move_other") else None
        return pane, pane.context(), pane.view.selection_revision, destination

    def _command(self, key):
        if not self.closed:
            if key == "transfers":
                self.hub.open("transfers")
            else:
                self.active.command(key)

    def controls(self):
        if not self.closed:
            enabled = self.active.available()
            for key, button in self.tools.items():
                button.setEnabled(key == "transfers" or key in enabled)
            points_right = (self.active is self.panes[0]) != self.isRightToLeft()
            self.tools["copy_other"].setIcon(icon("arrowRight" if points_right else "arrowLeft"))

    def refresh_language(self):
        for key, _, source in _ACTIONS:
            button = self.tools[key]
            button.setText(tr(source))
            button.setToolTip(tr(source))
            button.setAccessibleName(tr(source))
        self._count = None
        self._queue()
        for pane in self.panes:
            pane.refresh_language()
        self.controls()

    def _queue(self):
        if self.closed:
            return
        count = self.hub.files.active_count()
        if count != self._count:
            self._count = count
            button = self.tools["transfers"]
            title = tr("传输队列") + (f"  {count}" if count else "")
            button.setText(title)
            button.setToolTip(title)
            button.setAccessibleName(title)
            self._fit()

    def _fit(self):
        # Keep the full label available through the tooltip and screen reader.
        room = self.width() - len(self.tools) * 36 - 18
        for key in ("transfers", "copy_other", "move_other", "mkdir", "attach", "rename", "delete", "create"):
            button = self.tools[key]
            extra = button.fontMetrics().horizontalAdvance(button.text()) + 16
            text = room >= extra
            if text:
                room -= extra
            button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon if text else Qt.ToolButtonIconOnly)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def mutate(self, pane, work, result_path):
        if self.closed or self.mutating or not pane.ready():
            return
        origin = pane.context()
        binding, folder = pane.binding, pane.path
        self.mutating = True
        self.writing = (binding, folder)
        pane.update_status()

        def finish(result=None, code=""):
            self.mutating = False
            self.writing = None
            if self.closed:
                return
            if code:
                self.hub.notify(error_text(code))
            focus = result_path(result) if not code else ""
            for item in self.panes:
                if item.binding == binding and item.path == folder and not item.loading:
                    # Refresh the data, but never select a previous session's result.
                    item.reload(focus if item is pane and pane.current(origin) else "")
            self.controls()

        self.hub.submit(self, work, finish, lambda code: finish(code=code))

    def transfer(self, source, paths, target, folder, move=False, versions=None, *,
                 source_id, target_id, parent_id):
        # Bind the queue to the actual folder shown in the pane. A new folder
        # at the same path must not receive a pending copy or move.
        if not parent_id or (source == target and source_id != target_id):
            self.hub.notify(error_text("changed"))
            return False
        if source == target:
            # Reject a folder copied into itself or a descendant before the
            # queue scans the whole tree. Ordinary name collisions still ask.
            module = path_module(folder)
            destination = module.normcase(module.normpath(folder))
            for path in paths:
                origin = module.normcase(module.normpath(path))
                if destination == origin or destination.startswith(origin.rstrip(module.sep) + module.sep):
                    self.hub.notify(tr("源路径和目标路径不能重叠"))
                    return False
        try:
            group = self.hub.files.enqueue(source, paths, target, folder, move=move, conflict="ask",
                                           versions=versions, parent_id=parent_id,
                                           expected_pins={source: source_id, target: target_id})
        except ResourceError as exc:
            self.hub.notify(error_text(exc.code))
            return False
        if group:
            self.hub.notify(tr("已添加到传输队列"))
        return bool(group)

    def _refresh_transfer(self, group):
        if self.closed:
            return
        job = getattr(self.hub.files, "jobs", {}).get(group)
        for pane in self.panes:
            if not pane.loaded or not pane.path:
                continue
            if not job:
                pane.changed_later(350)
            elif pane.role == job["target"] and same_path(pane.path, job["directory"]):
                pane.changed_later(160)
            elif (job["move"] and pane.role == job["source"]
                  and any(same_path(pane.path, path_module(path).dirname(path)) for path in job["paths"])):
                pane.changed_later(350)

    def _completed(self, group, paths):
        self._refresh_transfer(group)

    def _transfer_failed(self, group, code):
        # Cancellation can leave already verified files on the destination.
        self._refresh_transfer(group)

    def shutdown(self):
        self.closed = True
        for pane in self.panes:
            pane.shutdown()
