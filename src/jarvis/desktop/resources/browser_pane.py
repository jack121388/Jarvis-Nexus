"""Navigation and command routing for one independent browser pane."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QComboBox, QHBoxLayout, QLabel, QLineEdit, QMenu,
                               QPushButton, QSizePolicy, QVBoxLayout, QWidget)
from shiboken6 import isValid

from ...resources.protocol import MAX_JSON, pinned
from ..design import color, confirm_action, icon, protect_ime, tool
from ..i18n import bind, tr
from . import browser_actions as actions, browser_data as data
from .browser_view import FileView, size_text
from .labels import error_text, role_name


def _row(parent):
    layout = QHBoxLayout()
    layout.setSpacing(2)
    parent.addLayout(layout)
    return layout


def _button(layout, glyph, title, callback, toggle=False):
    button = tool(glyph, tr(title), callback)
    bind(button, "toolTip", title)
    bind(button, "accessibleName", title)
    button.setCheckable(toggle)
    layout.addWidget(button)
    return button


def _caption(menu, text):
    value = menu.fontMetrics().elidedText(data.display(text), Qt.ElideMiddle, max(140, min(440, menu.width() + 180)))
    return value.replace("&", "&&")


class _PathEdit(QLineEdit):
    def keyPressEvent(self, event):
        super().keyPressEvent(event)
        # QLineEdit emits returnPressed but leaves Return for the dialog's
        # default button, which can belong to the other device.
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            event.accept()


class _DevicePicker(QComboBox):
    def __init__(self):
        super().__init__()
        self._pending = None
        selection = self.view().selectionModel()
        selection.selectionChanged.connect(self._selected)
        selection.currentChanged.connect(self._highlighted)

    def _selected(self, selected, deselected):
        # UI Automation's SelectionItem.Select changes only the popup's
        # selection, leaving both the combo and its current row untouched.
        rows = selected.indexes()
        self._pending = (rows[0].data(Qt.UserRole) if len(rows) == 1 and self.view().isVisible()
                         and not self.signalsBlocked() and deselected.isEmpty() else None)

    def _highlighted(self):
        # Hover and arrow keys move the current row. Escape must cancel them.
        self._pending = None

    def hidePopup(self):
        role, self._pending = self._pending, None
        super().hidePopup()
        if role and (index := self.findData(role)) >= 0:
            self.setCurrentIndex(index)


class Pane(QWidget):
    def __init__(self, page):
        super().__init__(page)
        self.page, self.hub = page, page.hub
        self.role = self.binding = self.path = self.parent_path = ""
        self.cursor = self.error = self.focus_path = ""
        self.identity, self.omitted = "", False
        self.loaded = self.loading = self.online = self.paging = False
        self.roots = {}
        self.back, self.forward = [], []
        self._resume = None
        self._device_choices = None
        self._pending_refresh = False
        self.ticket = 0
        self._changed = QTimer(self, singleShot=True)
        self._changed.timeout.connect(self._refresh_when_idle)
        self.setMinimumWidth(264)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 6)
        layout.setSpacing(5)
        head = _row(layout)
        self.devices = _DevicePicker()
        self.devices.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.devices.setMinimumWidth(74)
        bind(self.devices, "accessibleName", "选择设备")
        self.devices.currentIndexChanged.connect(self._select_device)
        head.addWidget(self.devices, 1)
        self.places = _button(head, "folderOpen", "磁盘、收藏和最近路径", self.locations)
        self.pin = _button(head, "pin", "收藏文件夹", self.toggle_pin, True)
        self.refresh = _button(head, "reload", "刷新", lambda: self.reload(roots=True))
        self.search = _button(head, "search", "筛选当前文件夹", self.toggle_filter, True)
        self.more = _button(head, "more", "更多操作", self.menu)
        nav = _row(layout)
        self.previous = _button(nav, "back", "后退", lambda: self.history(-1))
        self.next = _button(nav, "forward", "前进", lambda: self.history(1))
        self.up = _button(nav, "up", "上一级", self.ascend)
        self.address = _PathEdit()
        self.address.setLayoutDirection(Qt.LeftToRight)
        self.address.setMinimumWidth(100)
        self.address.setMaxLength(32767)
        bind(self.address, "accessibleName", "输入完整路径")
        bind(self.address, "placeholderText", "磁盘与位置")
        self.address.returnPressed.connect(self.go)
        self.address.editingFinished.connect(self._after_edit)
        self.go_action = self.address.addAction(icon("arrowRight", 16, "muted"), QLineEdit.TrailingPosition)
        self.go_action.triggered.connect(self.go)
        protect_ime(self.address)
        nav.addWidget(self.address, 1)
        self.query = _PathEdit()
        self.query.setClearButtonEnabled(True)
        self.query.addAction(icon("search", 16, "muted"), QLineEdit.LeadingPosition)
        bind(self.query, "accessibleName", "筛选当前文件夹")
        bind(self.query, "placeholderText", "按名称筛选已加载的项目")
        protect_ime(self.query)
        self.query.hide()
        layout.addWidget(self.query)
        self.view = FileView(self)
        layout.addWidget(self.view, 1)
        foot = _row(layout)
        self.status = QLabel()
        self._summary = ""
        self.status.setProperty("muted", True)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.status.setMinimumHeight(25)
        foot.addWidget(self.status, 1)
        self.fetch = QPushButton()
        self.fetch.setAutoDefault(False)
        self.fetch.setFlat(True)
        self.fetch.setCursor(Qt.PointingHandCursor)
        self.fetch.clicked.connect(self.more_items)
        self.fetch.hide()
        foot.addWidget(self.fetch)
        self.query.textChanged.connect(self.filter)
        self.query.returnPressed.connect(self._focus_results)
        self.view.selectionModel().selectionChanged.connect(self.update_status)
        self.setFocusProxy(self.view)
        for widget in (self.view, self.view.viewport(), self.devices, self.address, self.query,
                       self.places, self.pin, self.refresh, self.search, self.more,
                       self.previous, self.next, self.up, self.fetch):
            widget.installEventFilter(self)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            active = getattr(self.page, "active", None) is self
            painter.setPen(QPen(QColor(color("focus" if active else "border")), 1))
            painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 10, 10)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._footer()

    def _footer(self):
        room = self.width() - 18
        if not self.fetch.isHidden():
            label = tr("加载中…") if self.paging else tr("加载更多")
            limit = max(70, room * 2 // 5)
            self.fetch.setMaximumWidth(limit)
            self.fetch.setAccessibleName(label)
            self.fetch.setToolTip(label)
            self.fetch.setText(self.fetch.fontMetrics().elidedText(label, Qt.ElideRight, limit - 26))
            room -= min(limit, self.fetch.sizeHint().width())
        self.status.setText(self.status.fontMetrics().elidedText(self._summary, Qt.ElideRight, room))

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.FocusIn, QEvent.MouseButtonPress):
            self.page.activate(self)
        if event.type() == QEvent.MouseButtonPress:
            if event.button() in (Qt.BackButton, Qt.ForwardButton):
                self.history(-1 if event.button() == Qt.BackButton else 1)
                return True
        if event.type() == QEvent.KeyPress:
            editing = obj in (self.address, self.query)
            if editing and obj._ime_guard.composing:
                return False
            if obj is self.fetch and event.key() in (Qt.Key_Return, Qt.Key_Enter):
                if not event.isAutoRepeat():
                    self.fetch.click()
                return True
            if event.key() == Qt.Key_F6 and not event.modifiers():
                if not event.isAutoRepeat():
                    self.command("switch")
                return True
            if editing and event.key() == Qt.Key_Escape:
                if obj is self.query:
                    self.show_filter(False)
                else:
                    self._address()
                    self.view.setFocus()
                return True
            if editing and event.key() == Qt.Key_Down:
                self._focus_results()
                return True
        return super().eventFilter(obj, event)

    def refresh_language(self):
        self._roles()
        self.go_action.setText(tr("转到路径"))
        self.view.items.headerDataChanged.emit(Qt.Horizontal, 0, self.view.items.columnCount() - 1)
        self.view.viewport().update()
        self.view.setAccessibleName(tr("{} 的文件列表", role_name(self.role)) if self.role else tr("文件列表"))
        self.update_status()

    def _select_device(self, index):
        role = self.devices.itemData(index)
        if role and role != self.role and not self.page.closed:
            self.page.activate(self)
            self.device(role)

    def _roles(self):
        roles = self.hub.roles()
        if self.role and self.role not in roles:
            roles = {**roles, self.role: False}
        choices = []
        for role, online in roles.items():
            name = role_name(role)
            if role == self.hub.role:
                name += tr(" · 本机")
            if not online:
                reason = self._unavailable(role)
                name += " · " + tr({"denied": "未授权", "unsupported": "不可用"}.get(reason, "离线"))
            choices.append((role, online, name))
        if self._device_choices == (self.role, choices):
            return
        self._device_choices = self.role, choices
        with QSignalBlocker(self.devices):
            self.devices.clear()
            for role, online, name in choices:
                self.devices.addItem(icon(role, 17, "ok" if online else "disabled"), name, role)
            self.devices.setCurrentIndex(self.devices.findData(self.role))
            self.devices.setToolTip(self.devices.currentText())

    def _unavailable(self, role):
        route = self.hub.route(role)
        return route if route in ("denied", "unsupported") else "offline"

    def devices_changed(self):
        binding = self.hub.binding(self.role)
        online = bool(binding and self.hub.roles().get(self.role))
        if binding != self.binding or online != self.online:
            self.device(self.role, reconnect=True)
        else:
            self._roles()
            if not online:
                self.error = self._unavailable(self.role)
                self.update_status()

    def device(self, role, target=None, *, reconnect=False):
        if not role or self.page.closed:
            return
        self.ticket += 1
        self._changed.stop()
        self._pending_refresh = False
        self.role, self.binding = role, self.hub.binding(role)
        # A disconnected sibling temporarily has no binding. Keep only the
        # last confirmed directory until the roster identifies it again.
        if not reconnect or (self._resume and self.binding and self._resume[:2] != (role, self.binding)):
            self._resume = None
        self.online = bool(self.binding and self.hub.roles().get(role))
        self.path = self.parent_path = self.cursor = self.error = self.focus_path = ""
        self.identity, self.omitted = "", False
        self.roots = {}
        self.loaded = self.loading = self.paging = False
        self.back.clear()
        self.forward.clear()
        self.view.items.replace([])
        self.show_filter(False, focus=False)
        self._address()
        self.refresh_language()
        if not self.online or (reconnect and not self._resume):
            self.error = self._unavailable(role) if not self.online else "changed"
            self.update_status()
            return
        if reconnect:
            self.reload()
        else:
            self.navigate(target, locate=bool(target))

    def context(self):
        return self.role, self.binding, self.path, self.ticket

    def current(self, context):
        return (not self.page.closed and context == self.context()
                and self.binding == self.hub.binding(self.role))

    def ready(self):
        return bool(self.path and self.loaded and self.online and not self.loading
                    and self.binding and self.current(self.context()))

    def _address(self):
        self.address.setText(self.path)
        self.address.setCursorPosition(len(self.path.encode("utf-16-le")) // 2)
        self.address.setToolTip(data.display(self.path))

    def go(self):
        path = self.address.text()
        if path == "~":
            path = self.roots.get("home") or ""
        self.navigate(path, locate=True)
        self.view.setFocus()

    def ascend(self):
        if self.path and self.loaded:
            self.navigate(self.parent_path, focus=self.path)

    def history(self, step):
        items = self.back if step < 0 else self.forward
        if items:
            target = items[-1]
            self.navigate(target, step=step, focus=self.path if data.same_path(target, self.parent_path) else "")

    def changed_later(self, delay):
        if self.loaded and self.path and not self.page.closed:
            self._pending_refresh = True
            self._changed.start(delay)

    def _after_edit(self):
        if self._pending_refresh:
            self._changed.start(150)

    def _refresh_when_idle(self):
        if self.page.closed or not self._pending_refresh:
            return
        if self.address.hasFocus() and self.address.isModified():
            return
        if (self.loading or self.paging or self.view.drag_active() or self.page.mutating
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()):
            self._changed.start(350)
            return
        self.reload()

    def _read(self, context, work, done, failed):
        # The transport can change between choosing a path and submit.
        def load():
            with pinned({context[0]: context[1]}):
                return work()

        self.hub.submit(self, load, done, failed)

    def reload(self, focus="", *, roots=False):
        if self.page.closed:
            return
        if not self.online or not self.current(self.context()):
            self.devices_changed()
            return
        # Never fall back to Home (None) or locate a replacement file in
        # its parent. Without a confirmed folder refresh only the volumes.
        target, identity = self._resume[2:] if self._resume else ("", "")
        self.navigate(target, focus=focus, refresh_roots=roots, expected_identity=identity)

    def navigate(self, target, *, locate=False, step=0, focus="", refresh_roots=False, expected_identity=""):
        if not self.online or not self.binding or not self.current(self.context()):
            return
        self.ticket += 1
        self._changed.stop()
        self._pending_refresh = False
        self.loading, self.paging, self.error = True, False, ""
        context, role, call = self.context(), self.role, self.hub.call
        roots = {} if refresh_roots else self.roots
        self.update_status()

        def ready(response):
            if not self.current(context):
                return
            self.roots, result, located = response
            if expected_identity and result.get("identity") != expected_identity:
                failed("changed")
                return
            changed = not self.loaded or self.path != result["path"]
            if self.loaded and changed:
                if step:
                    (self.back if step < 0 else self.forward).pop()
                    (self.forward if step < 0 else self.back).append(self.path)
                else:
                    self.back = (self.back + [self.path])[-64:]
                    self.forward.clear()
            selected, current = self.view.selection_paths() if not changed else (set(), "")
            scroll = self.view.verticalScrollBar().value() if not changed else 0
            self.path = result["path"]
            self.parent_path = result["parent"]
            self.identity = result.get("identity", "")
            self._resume = role, self.binding, self.path, self.identity
            self.omitted = bool(result.get("omitted"))
            self.cursor = result["next"]
            self.focus_path = located or focus
            self.loading, self.loaded = False, True
            if changed or not (self.address.hasFocus() and self.address.isModified()):
                self._address()
            if changed or self.focus_path:
                self.show_filter(False, focus=False)
            self.view.items.replace(result["items"])
            if not self.focus_path:
                self.view.focus_paths(selected, current=current, scroll=False)
                self.view.verticalScrollBar().setValue(scroll)
            if self.path and changed:
                self.page.places.update(self.binding, "recent", self.path)
            self._locate()

        def failed(code):
            if not self.current(context):
                return
            self.loading = False
            self._address()
            if self.loaded and target != self.path:
                self.hub.notify(error_text(code))
            else:
                self.loaded = False
                self.error = code
                self.cursor = ""
                self.view.items.replace([])
            self.update_status()

        self._read(context, lambda: data.load(call, role, roots, target, locate), ready, failed)

    def _locate(self):
        # Never let a late page replace a manual selection or a new filter.
        if self.view.selectionModel().hasSelection() or self.query.text():
            self.focus_path = ""
        if self.focus_path:
            if self.view.focus_paths({self.focus_path}):
                self.focus_path = ""
            elif self.cursor:
                # A search hit can lie beyond the first page of a large directory.
                QTimer.singleShot(0, self, self._continue)
            else:
                self.focus_path = ""
        self.update_status()

    def _continue(self):
        if self.focus_path and not self.loading:
            self.more_items()

    def more_items(self):
        if not self.cursor or self.paging or not self.ready():
            return
        if self.fetch.hasFocus():
            self.view.setFocus()
        self.paging = True
        self.update_status()
        context, role, call = self.context(), self.role, self.hub.call
        folder, cursor = self.path, self.cursor

        def done(result):
            if not self.current(context):
                return
            self.paging = False
            if not data.same_path(result["path"], folder) or self.identity != result.get("identity", ""):
                failed("changed")
                return
            self.cursor = result["next"]
            self.omitted = self.omitted or bool(result.get("omitted"))
            self.view.items.extend(result["items"])
            self._locate()

        def failed(code):
            if self.current(context):
                self.paging = False
                self.focus_path = ""
                if code == "changed":
                    self.reload()
                self.hub.notify(error_text(code))
                self.update_status()

        self._read(context, lambda: data.read_page(call, role, folder, cursor), done, failed)

    def update_pin(self):
        favorites = self.page.places.paths(self.binding, "favorites")
        pinned = bool(self.path) and any(data.same_path(self.path, path) for path in favorites)
        self.pin.setChecked(pinned)
        caption = "取消收藏" if pinned else "收藏文件夹"
        bind(self.pin, "toolTip", caption)
        bind(self.pin, "accessibleName", caption)
        self.pin.setIcon(icon("pin", 18, "accent" if pinned else "fg"))

    def toggle_pin(self):
        if self.ready():
            self.page.places.update(self.binding, "favorites", self.path)
            self.update_pin()

    def toggle_filter(self):
        self.show_filter(self.search.isChecked())

    def show_filter(self, visible, *, focus=True):
        self.query.setVisible(visible)
        self.search.setChecked(visible)
        if visible:
            self.query.setFocus()
            self.query.selectAll()
        else:
            self.query.clear()
            if focus:
                self.view.setFocus()

    def _focus_results(self):
        self.view.setFocus()
        if self.view.items.rowCount() and not self.view.selected():
            self.view.setCurrentIndex(self.view.items.index(0, 0))

    def filter(self, text):
        self.view.items.filter(text)
        self.update_status()

    def update_status(self):
        enabled = self.loaded and not self.loading
        self.previous.setEnabled(bool(self.back) and not self.loading)
        self.next.setEnabled(bool(self.forward) and not self.loading)
        self.up.setEnabled(enabled and bool(self.path))
        self.pin.setEnabled(enabled and bool(self.path))
        self.places.setEnabled(bool(self.roots) and not self.loading)
        self.search.setEnabled(enabled)
        self.more.setEnabled(enabled)
        self.address.setEnabled(self.online)
        # Keep keyboard focus on the active pane while its asynchronous
        # request runs. The command and drag dispatchers check readiness.
        self.view.viewport().setCursor(Qt.BusyCursor if self.loading else Qt.ArrowCursor)
        self.update_pin()
        self.fetch.setVisible(bool(self.cursor) and enabled)
        self.fetch.setEnabled(not self.paging)
        count, selected = self.view.items.rowCount(), self.view.selected()
        if self.loading:
            summary = tr("正在加载文件…")
        elif self.error:
            summary = error_text(self.error)
        elif self.page.writing == (self.binding, self.path):
            summary = tr("正在处理文件…")
        elif selected:
            summary = tr("已选择 {} 项", len(selected))
            if all(item["kind"] == "file" for item in selected):
                summary += " · " + size_text(sum(item["size"] for item in selected))
        elif self.query.text():
            summary = tr("已匹配 {} / {} 项", count, len(self.view.items.rows))
        elif self.cursor:
            summary = tr("已加载 {} 项", count)
        else:
            summary = tr("{} 项", count)
        if self.omitted and enabled:
            summary += tr(" · 部分项目不可见")
        self._summary = summary
        self.status.setAccessibleName(summary)
        self.status.setToolTip(summary)
        self._footer()
        if not count:
            if self.loading or self.error:
                note = summary
            elif self.query.text():
                note = tr("没有匹配的项目")
            elif self.omitted:
                note = tr("部分项目不可见")
            else:
                note = tr("此文件夹为空") if self.path else tr("没有可用的磁盘")
            self.view.note.setText(note)
        self.view.note.setVisible(not count)
        self.page.controls()

    def shutdown(self):
        self.ticket += 1
        self._resume = None
        self._changed.stop()

    def locations(self):
        context = self.context()
        menu = QMenu(self)
        paths = {}

        def add(parent, title, path, glyph="folder"):
            action = parent.addAction(icon(glyph, 16, "muted"), title)
            action.setToolTip(data.display(path))
            paths[action] = path

        add(menu, tr("磁盘与位置"), "", "devices")
        for item in self.roots.get("items", []):
            add(menu, _caption(menu, item["path"]), item["path"], "server")
        menu.addSeparator()
        for key, caption, glyph in (("home", "主目录", "folderOpen"), ("desktop", "桌面", "desktop"),
                                    ("downloads", "下载", "download")):
            if self.roots.get(key):
                add(menu, tr(caption), self.roots[key], glyph)
        if self.parent_path:
            parents = menu.addMenu(icon("up"), tr("上级文件夹"))
            current = self.parent_path
            for _ in range(32):
                add(parents, _caption(parents, current), current)
                parent = data.path_module(current).dirname(current)
                if not parent or parent == current:
                    break
                current = parent
        menu.addSeparator()
        favorites = menu.addMenu(icon("pin"), tr("收藏"))
        recent = menu.addMenu(icon("history"), tr("最近路径"))
        for group, key in ((favorites, "favorites"), (recent, "recent")):
            items = self.page.places.paths(self.binding, key)
            group.setEnabled(bool(items))
            for path in items:
                add(group, _caption(group, path), path)
        recent.addSeparator()
        clear = recent.addAction(tr("清除最近路径"))
        remove = {}
        pinned = self.page.places.paths(self.binding, "favorites")
        if pinned:
            favorites.addSeparator()
            unpin = favorites.addMenu(icon("minus"), tr("取消收藏"))
            for path in pinned:
                remove[unpin.addAction(_caption(unpin, path))] = path
        choice = menu.exec(self.places.mapToGlobal(QPoint(0, self.places.height())))
        if isValid(self) and self.current(context):
            if choice is clear:
                self.page.places.update(self.binding, "recent", "")
            elif choice in remove and remove[choice] in self.page.places.paths(self.binding, "favorites"):
                self.page.places.update(self.binding, "favorites", remove[choice])
            elif choice in paths:
                self.navigate(paths[choice])
        if isValid(menu):
            menu.deleteLater()

    def available(self):
        if not self.loaded or self.loading or not self.binding or self.page.closed:
            return set()
        entries = self.view.selected()
        items = {"refresh", "filter"}
        editable = not self.page.mutating
        if self.path:
            items.add("pin")
            if self.role != "server":
                items.add("native_folder")
            if editable:
                items.update(("mkdir", "create", "paste"))
        if self.view.items.rowCount():
            items.add("all")
        if entries:
            items.add("copy_path")
        if len(entries) == 1:
            kind = entries[0]["kind"]
            items.add("properties")
            if kind in ("dir", "file"):
                items.add("open")
                if self.role != "server":
                    items.add("reveal")
                if self.path and editable:
                    items.add("rename")
            if kind == "dir":
                items.add("open_other")
        if self.path and entries and all(item["kind"] in ("dir", "file") for item in entries):
            items.add("copy")
            if all(item["kind"] == "file" for item in entries):
                items.add("attach")
            if editable:
                items.update(("cut", "delete"))
            other = self.page.other(self)
            if other.ready():
                items.add("copy_other")
                if editable and (self.role != other.role or not data.same_path(self.path, other.path)):
                    items.add("move_other")
        return items

    def can_transfer(self):
        return self.ready() and "copy" in self.available()

    def check_batch(self, paths):
        # A batch rejected by the queue must not replace the clipboard.
        if len(paths) > 4096 or sum(len(path.encode("utf-8")) for path in paths) > MAX_JSON:
            self.hub.notify(tr("选择的项目过多，请分批操作"))
            return False
        return True

    def _peer_files(self):
        bridge = getattr(self.hub, "clipboard", None)
        if (bridge and self.role == self.hub.role and self.identity and self.ready()
                and not self.page.mutating):
            return bridge.file_offer()
        return None

    def _paste_peer(self, offer):
        if self.role != self.hub.role or not self.ready() or not self.identity:
            self.hub.notify(tr("请先在本机打开目标文件夹。"))
        elif self.page.mutating or self.hub.clipboard.busy():
            self.hub.notify(error_text("busy"))
        elif offer is None:
            self.hub.notify(tr("请先从另一台电脑同步文件到剪贴板。"))
        elif offer is not self._peer_files():
            self.hub.notify(error_text("changed"))
        else:
            self.hub.clipboard.paste_files(offer, self.role, self.path, self.identity)

    def menu(self, point=None):
        if not self.loaded or self.loading:
            return
        context = self.context()
        other = self.page.other(self)
        destination = other.context()
        selected = self.view.selected()
        enabled = self.available()
        offer, folder_id = self._peer_files(), self.identity
        menu = QMenu(self)
        choices = {}

        def add(key, title, glyph="", shortcut="", *values):
            label = tr(title, *values)
            if shortcut:
                label += "\t" + QKeySequence(shortcut).toString(QKeySequence.NativeText)
            action = menu.addAction(label)
            if glyph:
                action.setIcon(icon(glyph, 16, "error" if key == "delete" else "muted"))
            action.setEnabled(key in enabled)
            choices[action] = key

        if len(selected) == 1:
            if selected[0]["kind"] == "dir":
                add("open", "打开文件夹", "folderOpen", "Return")
                add("open_other", "在另一栏打开", "panel")
            else:
                add("open", "预览", "file", "Space")
            if self.role != "server":
                add("reveal", "在设备的文件管理器中显示", "external")
        elif self.path and not selected and self.role != "server":
            add("native_folder", "在设备的文件管理器中打开", "external")
        if selected and self.path:
            add("attach", "添加到对话", "attach")
            menu.addSeparator()
            add("copy_other", "复制到另一栏", "copy")
            add("move_other", "移动到另一栏", "transfer")
            menu.addSeparator()
            add("cut", "剪切", "", "Ctrl+X")
            add("copy", "复制", "copy", "Ctrl+C")
        if self.path:
            add("paste", "粘贴", "", "Ctrl+V")
            if offer:
                enabled.add("paste_peer")
                add("paste_peer", "粘贴来自 {} 的 {} 个文件", "download", "Ctrl+Shift+V",
                    role_name(offer.grant.peer), offer.count)
        if selected:
            add("copy_path", "复制路径", "link", "Ctrl+Shift+C")
        if self.path:
            menu.addSeparator()
            if selected:
                if len(selected) == 1:
                    add("rename", "重命名", "edit", "F2")
                add("delete", "移入回收站", "trash", "Del")
            else:
                add("mkdir", "新建文件夹", "folderPlus", "Ctrl+Shift+N")
                add("create", "新建文件", "file")
        menu.addSeparator()
        add("all", "全选", "", "Ctrl+A")
        add("filter", "筛选当前文件夹", "search", "Ctrl+F")
        add("refresh", "刷新", "refresh", "F5")
        if len(selected) == 1:
            add("properties", "属性", "info", "Alt+Return")
        choice = menu.exec(point or self.more.mapToGlobal(QPoint(0, self.more.height())))
        if isValid(self) and self.current(context) and choice in choices and self.view.selected() == selected:
            if choices[choice] in ("copy_other", "move_other") and not other.current(destination):
                self.hub.notify(error_text("changed"))
            elif choices[choice] == "paste_peer":
                # A newer selection may arrive while the menu is open.
                if folder_id == self.identity:
                    self._paste_peer(offer)
                else:
                    self.hub.notify(error_text("changed"))
            else:
                self.command(choices[choice])
        if isValid(menu):
            menu.deleteLater()

    def command(self, command):
        if self.page.closed:
            return
        if command == "switch":
            other = self.page.other(self)
            self.page.activate(other)
            other.view.setFocus()
        elif command == "address":
            self.address.setFocus()
            self.address.selectAll()
        elif command == "escape":
            self.focus_path = ""
            if not self.query.isHidden():
                self.show_filter(False)
            else:
                self.view.clearSelection()
        elif command == "up":
            self.ascend()
        elif command in ("back", "forward"):
            self.history(-1 if command == "back" else 1)
        elif command == "refresh":
            self.reload(roots=True)
        elif command == "paste_peer":
            self._paste_peer(self._peer_files())
        elif command in self.available() and self.current(self.context()):
            self._selected_command(command, self.view.selected())

    def _selected_command(self, command, entries):
        paths = [item["path"] for item in entries]
        if command in ("copy", "cut", "copy_other", "move_other") and not self.check_batch(paths):
            return
        versions = {item["path"]: item["version"] for item in entries}
        other = self.page.other(self)
        if command == "filter":
            self.show_filter(True)
        elif command == "all":
            self.view.selectAll()
        elif command == "pin":
            self.toggle_pin()
        elif command == "open":
            self.open_item(entries[0])
        elif command == "open_other":
            other.device(self.role, paths[0])
            self.command("switch")
        elif command in ("mkdir", "create", "rename"):
            actions.edit(self, command, entries[0] if command == "rename" else None)
        elif command == "delete":
            actions.delete(self, entries)
        elif command == "properties":
            actions.properties(self, entries[0])
        elif command == "attach":
            self.hub.attach(self.role, paths, versions=versions)
        elif command == "copy_path":
            QApplication.clipboard().setText("\n".join(paths))
            self.hub.notify(tr("已复制路径"))
        elif command in ("copy", "cut"):
            self.hub.copy_paths(self.role, paths, move=command == "cut", versions=versions)
        elif command == "paste":
            self.hub.paste_paths(self.role, self.path, self.binding, self.identity)
        elif command in ("copy_other", "move_other"):
            self.page.transfer(self.role, paths, other.role, other.path, command == "move_other", versions,
                               source_id=self.binding, target_id=other.binding, parent_id=other.identity)
        elif command in ("native_folder", "reveal"):
            role, folder, call = self.role, self.path, self.hub.call

            def work():
                item = entries[0] if command == "reveal" else call(role, "files.stat", {"path": folder})[0]
                action = "files.reveal" if command == "reveal" else "files.open"
                return call(role, action, {"path": item["path"], "version": item["version"]})

            self.hub.submit(self, work, lambda _: None, lambda code: self.hub.notify(error_text(code)))

    def open_item(self, item):
        if not item or not self.current(self.context()) or self.loading:
            return
        if item["kind"] == "dir":
            self.navigate(item["path"])
        elif item["kind"] == "file":
            self.hub.preview(self.role, item["path"])
        else:
            self.hub.notify(tr("不支持打开链接或特殊文件"))

    def drop(self, role, paths, directory, versions, untrusted, *, source_id, parent_id):
        if untrusted:
            context = self.context()
            text = tr("将 {} 上的 {} 项复制到 {}？", role_name(role), len(paths), role_name(self.role))
            detail = "\n".join(data.display(p) for p in paths[:3]) + "\n→ " + data.display(directory)
            if not confirm_action(self, tr("复制文件"), text, tr("复制"), detail=detail):
                return False
            if not isValid(self) or not self.current(context) or source_id != self.hub.binding(role):
                return False
        return self.page.transfer(role, paths, self.role, directory, versions=versions,
                                  source_id=source_id, target_id=self.binding, parent_id=parent_id)
