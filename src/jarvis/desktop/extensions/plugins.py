"""Session-bound catalog, permissions and one explicitly invoked plugin action."""
from threading import Event, Thread

from PySide6.QtCore import QObject, QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem,
    QScrollArea, QSizePolicy, QSplitter, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from .._selection import bind_selection, selected_item
from ..chat.attachments import _Click
from ..design import color, confirm_action, icon, protect_ime
from ..i18n import bind, tr
from ..remote.access import scope_of
from ..tasks._center_view import Button, Caption
from ..workflows._flow_panel import combo, control
from .plugin_host import PluginError, PluginHost
from .plugin_view import Detail, action_name, choose_workbook, scope_name, state, tip, title, version
from .plugin_view_manifest import ManifestDialog


_FILTERS = {
    "": "全部", "installed": "已安装", "enabled": "已启用", "disabled": "已停用",
    "update_available": "有可用更新", "custom": "模板插件",
}
_STALE = "插件或版本已变化，请重新核对。"
_FAILURE = "插件操作失败，请刷新后重试。"


class _Run:
    """The worker holds no Qt objects. Late results cannot target a new session."""

    def __init__(self, generation):
        self.generation = generation
        self.cancel, self.done = Event(), Event()
        self.error = self.output = ""
        self.saved = False

    def perform(self, host, plugin, revision, action, values, save_to=None):
        try:
            if not self.cancel.is_set():
                options = {"save_to": save_to} if save_to is not None else {}
                self.output = host.run(plugin, action, values, revision=revision, cancel=self.cancel, **options)
                self.saved = save_to is not None
        except PluginError as exc:
            self.error = str(exc)
        except Exception:
            self.error = _FAILURE
        finally:
            self.done.set()


class Page(QWidget):
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.w, self.s = window, window.s
        self.closed = self._modal = False
        self._host = self._context = self._job = self.detail = None
        self._rows = {}
        self._selected = ""
        self._generation = 0
        self._status = ""
        self._tone = "muted"
        self._timer = QTimer(self, interval=60)
        self._timer.timeout.connect(self._finish)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)
        header = QHBoxLayout()
        header.setSpacing(6)
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setMaxLength(160)
        self.search.setMinimumWidth(85)
        self.search.addAction(icon("search", 16, "muted"), QLineEdit.LeadingPosition)
        protect_ime(self.search)
        for field in ("placeholderText", "accessibleName"):
            bind(self.search, field, "搜索插件")
        self.search.textChanged.connect(self._filter)
        self.search.returnPressed.connect(self._focus_results)
        self.filter = combo("筛选插件")
        self.filter.currentIndexChanged.connect(self._filter)
        self.reload = control("refresh", "刷新清单", self.refresh)
        self.add = Button("模板插件", "plus")
        self.add.setMaximumWidth(200)
        _Click(self.add, self._ready, self._manifest)
        header.addWidget(self.search, 4)
        header.addWidget(self.filter, 2)
        header.addWidget(self.reload)
        header.addWidget(self.add)
        layout.addLayout(header)

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.list_pane = QWidget()
        self.list_pane.setMinimumWidth(145)
        self.left = QVBoxLayout(self.list_pane)
        self.left.setSpacing(6)
        self.rows = QListWidget()
        self.rows.setUniformItemSizes(True)
        self.rows.setSelectionMode(QAbstractItemView.SingleSelection)
        self.rows.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.rows.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        bind_selection(self.rows, self._selection_changed)
        self.rows.itemActivated.connect(self._focus_detail)
        bind(self.rows, "accessibleName", "插件列表")
        self.left.addWidget(self.rows, 1)
        self.count = Caption(muted=True)
        self.left.addWidget(self.count)
        self.splitter.addWidget(self.list_pane)

        right = QWidget()
        right.setMinimumWidth(260)
        pane = QVBoxLayout(right)
        pane.setContentsMargins(0, 0, 0, 0)
        pane.setSpacing(4)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        bind(self.scroll, "accessibleName", "插件详情")
        pane.addWidget(self.scroll, 1)
        self.footer = QHBoxLayout()
        self.notice = Caption()
        self.notice.setObjectName("notice")
        self.notice.setMinimumWidth(95)
        self.footer.addWidget(self.notice, 1)
        self.run = Button("运行一次", "play", "bg")
        self.run.setProperty("primary", True)
        self.stop = Button("取消运行", "stop", "error")
        _Click(self.run, self._target, self._start)
        _Click(self.stop, lambda: self._job, self._cancel)
        self.footer.addWidget(self.run)
        self.footer.addWidget(self.stop)
        pane.addLayout(self.footer)
        self.splitter.addWidget(right)
        self.splitter.setSizes([295, 650])
        layout.addWidget(self.splitter, 1)

        for sequence, callback in ((QKeySequence.Find, self._find), (QKeySequence.Refresh, self.refresh)):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(callback)
        self._connection = self.s.changed.connect(self._changed)
        self.refresh_language()

    def _session(self):
        s = self.s
        scope = scope_of(s.data)
        if (self.closed or self.w.s is not s or s.authorization_lost or not s.online or not scope
                or s.data.get("extensions") != 1
                or not s.api.token or getattr(s.api, "_closed", False) or getattr(s, "_closed", False)
                or getattr(self.w, "_locked", False) or getattr(self.w, "_closed", False)):
            return None
        identity = s.api.base, s.data.get("device"), s.data.get("initialProject")
        if (all(identity) and identity[1] in ("windows", "mac")
                and getattr(s, "_binding", identity) == identity):
            return s.api, identity, scope, s.connection_epoch

    def _ready(self):
        if (self._host and self.isVisible() and not self._job and not self._modal
                and self._context and self._context == self._session()):
            return self._context, self._generation

    def _target(self):
        ready = self._ready()
        if ready and self.detail:
            row = self.detail.row
            return ready, row["id"], row["revision"], self.detail.menu.currentData()

    def _changed(self):
        if not self.closed and (self._context or self.isVisible()) and self._session() != self._context:
            self._forget()
            if self.isVisible():
                self.refresh()

    def _forget(self, *, retain=False):
        self._generation += 1
        self._timer.stop()
        if self._job:
            self._job.cancel.set()
            self._job = None
        if self._host:
            self._host.close()
        self._host = None
        if not retain:
            self._context = None
        for dialog in reversed(self.findChildren(QDialog)):
            if isValid(dialog) and dialog.isVisible():
                dialog.reject()
        self._modal = False
        self._selected = self.detail.row["id"] if retain and self.detail else ""
        self._rows = {}
        with QSignalBlocker(self.rows), QSignalBlocker(self.search), QSignalBlocker(self.filter):
            self.rows.clear()
            if not retain:
                self.search.clear()
                self.filter.setCurrentIndex(0)
                self.filter.setToolTip(self.filter.currentText())
        self._clear_detail()
        self.count.clear()
        self._message("等待服务器连接")

    def shutdown(self):
        if not self.closed:
            self.closed = True
            QObject.disconnect(self._connection)
            self._forget()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def hideEvent(self, event):
        if not self.closed:
            self._forget(retain=self._context == self._session())
        super().hideEvent(event)

    def refresh(self):
        if self.closed or not self.isVisible():
            return
        context = self._session()
        if self._context != context:
            self._forget()
            self._context = context
        if not context:
            return self._message("等待服务器连接")
        if not self._modal and not self._job:
            self._load(self._selected)
            self._selected = ""

    def _load(self, selected="", status="", tone="muted"):
        try:
            if self._host is None:
                self._host = PluginHost(scope=self._context[2])
            self._rows = {row["id"]: row for row in self._host.catalog()}
        except (OSError, PluginError) as exc:
            if self._host:
                self._host.close()
                self._host = None
            self._rows = {}
            status = str(exc) if isinstance(exc, PluginError) else _FAILURE
            tone = "error"
        if selected and selected in self._rows and not self._matches(self._rows[selected]):
            with QSignalBlocker(self.search), QSignalBlocker(self.filter):
                if not self._matches_text(self._rows[selected]):
                    self.search.clear()
                if not self._matches(self._rows[selected]):
                    self.filter.setCurrentIndex(0)
                    self.filter.setToolTip(self.filter.currentText())
        self._populate(selected)
        self._message(status, tone)

    def _matches(self, row):
        key = self.filter.currentData()
        if key == "disabled":
            if not row["installed"] or row["enabled"]:
                return False
        elif key and not row[key]:
            return False
        return self._matches_text(row)

    def _matches_text(self, row):
        query = self.search.text().strip().casefold()
        if not query:
            return True
        description = row["description"] if row["custom"] else tr(row["description"])
        # Use only the labels shown by Detail. Searching must never inspect
        # templates, form values or results, or change the chosen operation.
        actions = (action_name(row, action) for action in row["actions"])
        return query in " ".join((title(row), row["id"], description, *actions)).casefold()

    def _filter(self):
        self._populate()
        self._message("")

    def _populate(self, selected=""):
        wanted = selected or (self.detail.row["id"] if self.detail else "")
        entries = [row for row in self._rows.values() if self._matches(row)]
        index = 0
        with QSignalBlocker(self.rows):
            self.rows.clear()
            for i, row in enumerate(entries):
                status, glyph, tone = state(row)
                name = title(row)
                if row["custom"]:
                    status = tr("模板插件") + " · " + status
                item = QListWidgetItem(icon(glyph, 16, tone), name + "\n" + status, self.rows)
                item.setSizeHint(QSize(90, self.rows.fontMetrics().height() * 2 + 17))
                item.setData(Qt.UserRole, row["id"])
                text = " · ".join((name, status, version(row), row["id"]))
                item.setData(Qt.AccessibleTextRole, text)
                item.setToolTip(tip(text))
                if row["id"] == wanted:
                    index = i
            self.rows.setCurrentRow(index if entries else -1)
        self.count.setText(f"{len(entries)} / {len(self._rows)}" if self._rows else "")
        self._selection_changed()

    def _clear_detail(self):
        self._generation += 1
        if self.detail:
            self.detail.clear()
            self.scroll.takeWidget()
            self.detail.deleteLater()
            self.detail = None

    def _selection_changed(self):
        self._choose(selected_item(self.rows))

    def _choose(self, item):
        row = self._rows.get(item.data(Qt.UserRole)) if item else None
        if self.detail and row == self.detail.row:
            return
        # Keep the selected operation when installing or granting a permission.
        # Input values and output always belong to the previous revision.
        action = (self.detail.menu.currentData() if row and self.detail
                  and row["id"] == self.detail.row["id"] else None)
        self._clear_detail()
        if row:
            self.detail = Detail(row, self._target)
            if action:
                index = self.detail.menu.findData(action)
                if index > 0:
                    self.detail.menu.setCurrentIndex(index)
            self.detail.action.connect(self._action)
            self.detail.changed.connect(self._edited)
            self.scroll.setWidget(self.detail)
            self.scroll.verticalScrollBar().setValue(0)
        self._message("")

    def _edited(self):
        self._generation += 1
        self._message("")

    def _focus_detail(self):
        if self.detail:
            self.detail.focus_control()

    def _focus_results(self):
        if self.rows.count():
            self.rows.setFocus(Qt.ShortcutFocusReason)

    def _find(self):
        self.search.setFocus(Qt.ShortcutFocusReason)
        self.search.selectAll()

    def refresh_language(self):
        rtl = self.isRightToLeft()
        self.left.setContentsMargins(8 if rtl else 0, 0, 0 if rtl else 8, 0)
        self.footer.setContentsMargins(0 if rtl else 10, 0, 10 if rtl else 0, 0)
        with QSignalBlocker(self.filter):
            selected = self.filter.currentData()
            self.filter.clear()
            for key, label in _FILTERS.items():
                self.filter.addItem(tr(label), key)
                self.filter.setItemData(self.filter.count() - 1, tr(label), Qt.ToolTipRole)
            self.filter.setCurrentIndex(max(0, self.filter.findData(selected)))
            self.filter.setToolTip(self.filter.currentText())
        self._populate()
        if self.detail:
            self.detail.refresh_language()
        self._render()

    def refresh_theme(self):
        self.rows.viewport().update()
        if self.detail:
            self.detail.refresh_theme()
        self._render()

    def _message(self, text, tone="muted"):
        self._status, self._tone = text, tone
        self._render()

    def _render(self):
        busy = bool(self._job)
        available = bool(self._host and self._context and not busy)
        for widget in (self.search, self.filter, self.add, self.rows):
            widget.setEnabled(available)
        self.reload.setEnabled(not busy and bool(self._context))
        self.stop.setVisible(busy)
        self.stop.setEnabled(busy and not self._job.cancel.is_set())
        runnable = self.detail and self.detail.form and not self.detail.row.get("unavailable")
        export = runnable and self.detail.form.action.get("save") == ".xlsx"
        for field in ("text", "toolTip", "accessibleName"):
            bind(self.run, field, "另存为 Excel…" if export else "运行一次")
        self.run.setVisible(bool(runnable and not busy))
        ready = False
        message, tone = self._status, self._tone
        if self.detail:
            self.detail.setEnabled(available)
            ready = available and self.detail.allowed() and self.detail.form.complete()
            if not message and not self.detail.allowed():
                row = self.detail.row
                if row.get("unavailable") or not row["actions"]:
                    message = "不可用"
                elif row["update_available"]:
                    message = "安装或更新后默认停用，需要重新授权。"
                else:
                    message = "安装后请启用插件，并授予操作所需的权限。"
        elif not message and self.rows.count() and self._context:
            message = "请选择一项结果"
        elif not message:
            message = "未找到匹配的插件" if self._context else "等待服务器连接"
        self.run.setEnabled(ready)
        self.notice.setVisible(bool(message))
        self.notice.setText(tr(message))
        self.notice.setStyleSheet(f"color:{color(tone)}")

    def _manifest(self, current=None):
        ticket = self._ready()
        if not ticket:
            return

        def valid():
            return (isValid(self) and self.isVisible() and self._context == self._session()
                    and ticket == (self._context, self._generation))

        self._modal = True
        try:
            dialog = ManifestDialog(self, self._host, valid, current)
            accepted = dialog.exec() == QDialog.Accepted
            if not isValid(dialog):
                return
            installed = dialog.installed if accepted else ""
            dialog.deleteLater()
        except (PluginError, OSError) as exc:
            self._message(str(exc) if isinstance(exc, PluginError) else _FAILURE, "error")
            return
        finally:
            self._modal = False
        if installed and valid():
            self._load(installed, "安装或更新后默认停用，需要重新授权。")
            self._focus_detail()

    def _confirm(self, command, row, scope):
        prompt = {"grant": "授权", "uninstall": "卸载", "update": "更新"}[command]
        if command == "grant":
            note = scope_name(scope)
        elif command == "uninstall":
            note = tr("卸载会删除此插件及其权限设置。")
        else:
            note = tr("安装或更新后默认停用，需要重新授权。")
        subject = title(row) + "\n" + row["id"] + "  ·  " + version(row)
        if row["custom"]:
            subject = tr("模板插件") + "\n" + subject
        self._modal = True
        try:
            return confirm_action(self, tr(prompt), subject, tr(prompt), detail=note)
        finally:
            self._modal = False

    def _action(self, command, scope):
        target = self._target()
        if not target:
            return
        row = self.detail.row
        key, revision = row["id"], row["revision"]
        if command == "update" and row["custom"]:
            return self._manifest(row)
        if command in ("grant", "uninstall", "update"):
            if not self._confirm(command, row, scope) or not isValid(self) or target != self._target():
                return
        try:
            if command == "install":
                self._host.install(key, revision=revision)
            elif command == "update":
                self._host.update(key, revision=revision)
            elif command == "uninstall":
                self._host.uninstall(key, revision=revision)
            elif command in ("grant", "revoke"):
                grants = [item for item in row["grants"] if item != scope]
                if command == "grant":
                    grants.append(scope)
                self._host.set_grants(key, grants, revision=revision)
            elif command in ("enable", "disable"):
                self._host.set_enabled(key, command == "enable", revision=revision)
            else:
                return
        except (PluginError, OSError) as exc:
            return self._load(key, str(exc) if isinstance(exc, PluginError) else _FAILURE, "error")
        self._load(key if command != "uninstall" else "", "已卸载" if command == "uninstall" else "")
        if command == "uninstall":
            self._focus_results()
        else:
            self._focus_detail()

    def _foreground(self):
        return (QApplication.applicationState() == Qt.ApplicationActive
                and QApplication.activeWindow() is self.window()
                and not QApplication.activeModalWidget() and not QApplication.activePopupWidget())

    def _start(self):
        ticket = self._target()
        if not ticket or not self.detail.allowed() or not self.detail.form.complete():
            return
        values = self.detail.form.values()
        if any(len(value) > 4096 for value in values.values()):
            return self._message("每项输入最多 4096 个字符。", "error")
        save_to = None
        if self.detail.form.action.get("save") == ".xlsx":
            self._modal = True
            try:
                save_to = choose_workbook(self)
            finally:
                self._modal = False
            if not isValid(self) or not save_to or ticket != self._target():
                return
        row = self.detail.row
        job = self._job = _Run(self._generation)
        args = (self._host, row["id"], row["revision"], self.detail.menu.currentData(), values, save_to)
        self.detail.show_result("")
        self._message("运行中", "accent")
        if self._foreground():
            self.stop.setFocus(Qt.OtherFocusReason)
        try:
            Thread(target=job.perform, args=args, daemon=True).start()
        except RuntimeError:
            self._job = None
            return self._message(_FAILURE, "error")
        self._timer.start()

    def _cancel(self):
        if self._job:
            self._job.cancel.set()
            self._message("正在取消…")

    def _finish(self):
        if not self._job or not self._job.done.is_set():
            return
        self._timer.stop()
        job, self._job = self._job, None
        if self._context != self._session():
            return self._changed()
        if job.cancel.is_set() and not job.saved:
            return self._message("已取消")
        if not self.detail or job.generation != self._generation:
            return self._message(_STALE, "error")
        row = self.detail.row
        if job.error:
            return self._load(row["id"], job.error, "error")
        follow = self.stop.hasFocus()
        self._load(row["id"])
        if self.detail and self.detail.row == row:
            self.detail.show_result(job.output)
            self._message("已完成", "ok")
            # Only transfer focus from the disappearing Stop button. A queued
            # focus request could override a later choice in this or another window.
            if follow and self._foreground():
                self.detail.output.setFocus(Qt.OtherFocusReason)
            # Wait for the scroll area to account for the newly shown result.
            QTimer.singleShot(0, self, self._reveal_output)
        elif not self._status:
            self._message(_STALE, "error")

    def _reveal_output(self):
        if self.detail and self.detail.output.isVisible() and self._ready():
            self.scroll.verticalScrollBar().setValue(self.detail.output_title.y() - 8)
