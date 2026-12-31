"""Project file tabs, path navigation and literal content search."""
from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass

from PySide6.QtCore import QEvent, QIODevice, QSaveFile, QSize, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QHBoxLayout, QLabel, QMenu, QMessageBox, QSizePolicy,
    QStackedLayout, QTabBar, QTabWidget, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from .._selection import bind_selection, selected_item
from ..i18n import bind, labeled, tr
from ..design import confirm_action, icon, tool
from . import SearchField
from .editor import Editor, _raw
from .transfer import _destination


_POSITION = re.compile(r":([1-9]\d{0,8})(?:[-–]([1-9]\d{0,8}))?$")
_ROLE = Qt.ItemDataRole.UserRole


@dataclass(frozen=True)
class _SearchHit:
    project: str
    line: int
    column: int
    snippet: str

    def active(self, w):
        return w.s.pid == self.project

    def locate(self, editor):
        block = editor.code.document().findBlockByNumber(self.line - 1)
        if not block.isValid():
            return False
        text = block.text()
        # Recreate catalog._snippet at the original one-based code-point column.
        if len(text) > 260:
            lo = min(max(0, self.column - 1 - 48), len(text) - 258)
            hi = lo + 258
            text = ("…" if lo else "") + text[lo:hi] + ("…" if hi < len(text) else "")
        if text != self.snippet:
            return False
        editor.code.select_lines(self.line)
        editor.code.centerCursor()
        return True


def _rank(path, query):
    key = path.casefold()
    name = key.rsplit("/", 1)[-1]
    return (key != query, name != query, not name.startswith(query),
            query not in name, not key.startswith(query), key)


class _ProjectFiles(QWidget):
    """Keep tabs and outstanding reads bound to their original project."""

    def __init__(self, w, pid):
        super().__init__()
        self.w, self.pid = w, pid
        self._unscoped = w.s.project().get("unscoped") is True
        self.revision = None
        self.docs = {}
        self._stale_tabs = set()
        self._paths = None
        self._restore = None
        self._limited = False
        self._folders = {}
        self._expanded = set()
        self._inventory_id = self._search_id = 0
        self._pending = self._ime = self._deferred = False
        self._last_query = ["", ""]
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._find)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.tabs.setStyleSheet("QTabBar::tab { min-width: 82px; max-width: 180px; }")
        self.tabs.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.tabCloseRequested.connect(self._close_tab)
        self.tabs.currentChanged.connect(self._check_tab)
        self.tabs.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        layout.addWidget(self.tabs)

        home = QWidget()
        self.tabs.addTab(home, icon("folder", 16), tr("文件树"))
        self.home_button = tool("folder", tr("返回文件列表"), lambda: self.tabs.setCurrentIndex(0))
        self.home_button.setFixedSize(22, 22)
        self.home_button.setIconSize(QSize(16, 16))
        self.tabs.setCornerWidget(self.home_button)
        self.home_button.hide()
        box = QVBoxLayout(home)
        box.setContentsMargins(10, 8, 10, 8)
        bar = QHBoxLayout()
        bar.setSpacing(2)
        self.query = SearchField()
        self.query.setMinimumWidth(48)
        self.query.installEventFilter(self)
        self.query.textChanged.connect(self._filter)
        self.query.returnPressed.connect(self._enter)
        self.search = tool("search", tr("切换文件名与文件内容搜索"), None)
        self.search.setCheckable(True)
        self.search.toggled.connect(self._switch)
        self.case = tool("code", tr("区分大小写"), None)
        self.case.setText("Aa")
        self.case.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.case.setCheckable(True)
        self.case.toggled.connect(self._filter)
        bar.addWidget(self.query, 1)
        bar.addWidget(self.search)
        bar.addWidget(self.case)
        bar.addWidget(tool("refresh", tr("刷新文件") if self._unscoped else tr("刷新项目文件"), self.reload))
        box.addLayout(bar)

        self.tree = QTreeWidget()
        bind_selection(self.tree, guard_click=True)
        self.tree.setAccessibleName(tr("文件") if self._unscoped else tr("项目文件"))
        self.tree.setHeaderHidden(True)
        self.tree.setProperty("wrapItemTips", True)
        self.tree.setUniformRowHeights(True)
        self.tree.setIndentation(14)
        self.tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.tree.setExpandsOnDoubleClick(False)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.tree.itemClicked.connect(self._choose)
        self.tree.itemExpanded.connect(self._expand)
        self.tree.itemCollapsed.connect(self._collapse)
        self.tree.installEventFilter(self)
        box.addWidget(self.tree, 1)

        footer = QHBoxLayout()
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setProperty("muted", True)
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        footer.addWidget(self.status, 1)
        if not self._unscoped:
            footer.addWidget(tool("download", tr("导出项目"), lambda: w.run("export")))
        box.addLayout(footer)
        self._switch(False)

    def active(self):
        return self.w.s.pid == self.pid

    def edits(self):
        for path, doc in self.docs.items():
            if doc._modified() or doc.code.composing or doc._saving:
                yield path, doc.code
            if doc.note.composing or not doc.note.document().isEmpty():
                yield tr("{} · 行评论", path), doc.note

    def dispose(self):
        self._timer.stop()
        self._inventory_id += 1
        self._search_id += 1
        self._restore = None
        for doc in self.docs.values():
            doc.dispose()
        # Let a nested exec() unwind before its editor is destroyed.
        for dialog in self.findChildren(QDialog):
            if dialog.isVisible():
                dialog.reject()

    def browse(self, mode=""):
        self.tabs.setCurrentIndex(0)
        self.search.setChecked(mode == "search")
        if not mode or mode == "tree":
            self.query.clear()
        self.query.setFocus()
        self.query.selectAll()

    def _switch(self, search):
        self._last_query[int(not search)] = self.query.text()
        self.case.setVisible(search)
        label = tr("搜索文件内容") if self._unscoped else tr("搜索项目内容")
        if not search:
            label = tr("查找文件或路径，可加 :行号")
        self.query.setPlaceholderText(label)
        self.query.setAccessibleName(label)
        self.query.blockSignals(True)
        self.query.setMaxLength(160 if search else 2068)
        self.query.setText(self._last_query[int(search)])
        self.query.blockSignals(False)
        self._filter()

    def reload(self):
        if not self.active() or not self.w.s.online:
            bind(self.status, 'text', "连接恢复后可刷新文件")
            return
        self._inventory_id += 1
        ticket = self._inventory_id
        bind(self.status, 'text', "正在加载文件…")

        def ready(data):
            if ticket != self._inventory_id:
                return
            self._paths = [entry["path"] for entry in data["files"]]
            self._limited = data["truncated"]
            folders = defaultdict(dict)
            for path in self._paths:
                parent = ""
                for component in path.split("/"):
                    full = parent + "/" + component if parent else component
                    folders[parent][component] = full
                    parent = full
            self._folders = folders
            self._expanded.intersection_update(folders)
            self._filter(refresh=True)

        def failed(message):
            if ticket == self._inventory_id:
                self.revision = None
                self.status.setText(message)

        self.w.s.api.get("inventory", {"project": self.pid}, ready, failed)
        # A project change may affect every tab. Re-read only the foreground
        # file now, so a large tab set cannot exhaust the connection pool.
        self._stale_tabs.update(self.docs.values())
        self._check_tab()

    def _check_tab(self):
        doc = self.tabs.currentWidget()
        if doc in self._stale_tabs:
            self._stale_tabs.remove(doc)
            doc.check_external()

    @staticmethod
    def _identity(item):
        return item.text(0), item.data(0, _ROLE), item.data(0, _ROLE + 1)

    def _restore_selection(self):
        saved, self._restore = self._restore, None
        if saved:
            identity, scroll = saved
            if identity:
                matches = self.tree.findItems(identity[0], Qt.MatchExactly | Qt.MatchRecursive)
                item = next((row for row in matches if self._identity(row) == identity), None)
                self.tree.setCurrentItem(item)
            if scroll:
                self.tree.doItemsLayout()
                self.tree.verticalScrollBar().setValue(scroll)

    def _filter(self, *_, refresh=False):
        # Inventory refreshes can arrive while the user is reading a result.
        # Preserve its path and exact hit, never the old row number.
        if not refresh:
            self._restore = None
        elif self.tree.topLevelItemCount():
            item = selected_item(self.tree)
            self._restore = (self._identity(item) if item else None, self.tree.verticalScrollBar().value())
        self._timer.stop()
        self._search_id += 1
        self._pending = self._deferred = False
        value = self.query.text()
        if not self.search.isChecked() or not value.strip():
            self._list(value if not self.search.isChecked() else "")
            self._restore_selection()
            return
        self.tree.clear()
        bind(self.status, 'text', "正在搜索…")
        self._pending = True
        self._timer.start(250)

    def _find(self):
        if not self.active():
            self._deferred = True
            return
        if not self.w.s.online:
            bind(self.status, 'text', "连接恢复后可搜索内容")
            self._pending = False
            self._deferred = True
            return
        ticket = self._search_id

        def ready(data):
            if self._search_id != ticket:
                return
            self._pending = False
            files = {}
            for hit in data["hits"]:
                path, line = hit["path"], hit["line"]
                if path not in files:
                    files[path] = self._add(self.tree, path, path, folder=True)
                item = self._add(files[path], f"{line}    {hit['snippet'].strip()}", path, line, line)
                item.setData(0, _ROLE + 1, _SearchHit(self.pid, line, hit.get("column", 1), hit["snippet"]))
            self.tree.expandAll()
            if files and not self._restore:
                self.tree.setCurrentItem(next(iter(files.values())).child(0))
            self._restore_selection()
            suffix = tr(" · 仅显示部分结果") if data["truncated"] else ""
            self.status.setText(tr("{} 个文件 · {} 处匹配", len(files), len(data['hits'])) + suffix)

        def failed(message):
            if self._search_id == ticket:
                self._pending = False
                self._restore = None
                self.status.setText(message)

        query = dict(project=self.pid, q=self.query.text(), case=int(self.case.isChecked()))
        self.w.s.api.get("find", query, ready, failed)

    def _add(self, parent, label, path, start=None, end=None, folder=False):
        item = QTreeWidgetItem(parent, [label])
        item.setData(0, _ROLE, (path, start, end, folder))
        item.setToolTip(0, path)
        item.setIcon(0, icon("folder" if folder else "paper", 16, "muted"))
        return item

    def _children(self, parent, key):
        children = self._folders.get(key, {})
        for name, path in sorted(children.items(), key=lambda p: (p[1] not in self._folders, p[0].casefold())):
            folder = path in self._folders
            node = self._add(parent, name, path, folder=folder)
            if folder:
                node.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
                if path in self._expanded:
                    node.setExpanded(True)

    def _expand(self, node):
        path = node.data(0, _ROLE)[0]
        if path in self._folders:
            self._expanded.add(path)
            if not node.childCount():
                self._children(node, path)

    def _collapse(self, node):
        self._expanded.discard(node.data(0, _ROLE)[0])

    def _list(self, query):
        if self._paths is None:
            self.tree.clear()
            if self.w.s.online:
                bind(self.status, 'text', "正在加载文件…")
            else:
                bind(self.status, 'text', "连接恢复后可刷新文件")
            return
        scroll = self.tree.verticalScrollBar().value()
        self.tree.clear()
        self.tree.setUpdatesEnabled(False)
        suffix = tr(" · 列表不完整") if self._limited else ""
        try:
            if not query.strip():
                self._children(self.tree, "")
                self.status.setText(tr("{} 个文件", len(self._paths)) + suffix)
                self.tree.verticalScrollBar().setValue(scroll)
                return
            query = query.strip().replace("\\", "/")
            pos = _POSITION.search(query)
            start = end = None
            if pos:
                start = int(pos[1])
                end = int(pos[2]) if pos[2] else start
                query = query[:pos.start()]
            key = query.casefold()
            paths = sorted((p for p in self._paths if key in p.casefold()), key=lambda p: _rank(p, key))
            for path in paths[:300]:
                self._add(self.tree, path, path, start, end)
            if paths and not self._restore:
                self.tree.setCurrentItem(self.tree.topLevelItem(0))
            if len(paths) > 300:
                suffix = tr(" · 显示前 300 个") + suffix
            self.status.setText(tr("{} 个匹配文件", len(paths)) + suffix)
        finally:
            self.tree.setUpdatesEnabled(True)

    def _menu(self, position):
        item = self.tree.itemAt(position)
        if not item or item is not selected_item(self.tree) or not self.active():
            return
        path, start, end, folder = item.data(0, _ROLE)
        expected = item.data(0, _ROLE + 1)
        s = self.w.s
        target = s.cid, s.navigation, s.connection_epoch
        menu = QMenu()
        show = add = None
        if not folder or path not in self._folders:
            show = menu.addAction(tr("打开文件"))
            add = menu.addAction(tr("引用文件路径"))
        copy = menu.addAction(tr("复制路径"))
        action = menu.exec(self.tree.viewport().mapToGlobal(position))
        if (action is None or not self.active() or item is not selected_item(self.tree)
                or target[2] != s.connection_epoch or getattr(self.w, "_locked", False)
                or getattr(s, "authorization_lost", False)):
            return
        if action == copy:
            QApplication.clipboard().setText(path)
        elif action == show:
            self.open(path, start, end, expected)
        elif action == add and not s.loading and target == (s.cid, s.navigation, s.connection_epoch):
            self.w.compose.append_text("@" + json.dumps(path, ensure_ascii=False) + " ")

    def _enter(self):
        if not self._pending and not self._ime:
            self._choose(selected_item(self.tree))

    def _choose(self, node):
        if node is None or node is not selected_item(self.tree) or not self.active():
            return
        path, start, end, folder = node.data(0, _ROLE)
        if folder:
            node.setExpanded(not node.isExpanded())
        else:
            self.open(path, start, end, node.data(0, _ROLE + 1))

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.InputMethod:
            self._ime = bool(event.preeditString())
        elif event.type() == QEvent.Type.FocusOut and obj is self.query:
            self._ime = False
        if event.type() == QEvent.Type.KeyPress and not self._ime:
            key = event.key()
            if obj is self.tree and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._enter()
                return True
            if obj is self.query and key == Qt.Key.Key_Down:
                if self.tree.topLevelItemCount():
                    self.tree.setFocus()
                    self.tree.setCurrentItem(selected_item(self.tree) or self.tree.topLevelItem(0))
                return True
            if obj is self.tree and key == Qt.Key.Key_Escape and self.query.text():
                self.query.setFocus()
                self.query.selectAll()
                return True
        return super().eventFilter(obj, event)

    def open(self, path, start=None, end=None, expected=None):
        if not path or not self.active():
            return
        doc = self.docs.get(path)
        if doc is None:
            doc = Editor(self.w, self.pid, path)
            self.docs[path] = doc
            doc.changed.connect(lambda: self._title(path))
            index = self.tabs.addTab(doc, "")
            close = tool("x", tr("关闭文件"), lambda: self._close_tab(self.tabs.indexOf(doc)))
            close.setFixedSize(20, 20)
            close.setIconSize(QSize(13, 13))
            self.tabs.tabBar().setTabButton(index, QTabBar.ButtonPosition.RightSide, close)
            self.home_button.show()
            self.tabs.setTabToolTip(index, path)
            self._retitle(path)
        self.tabs.setCurrentWidget(doc)
        doc.load(start, end, expected)

    def _title(self, path):
        doc = self.docs.get(path)
        if doc:
            index = self.tabs.indexOf(doc)
            label = self.tabs.tabBar().tabData(index) or path.replace("&", "&&")
            self.tabs.setTabText(index, ("● " if doc.dirty() else "") + label)

    def _retitle(self, path):
        name = path.rsplit("/", 1)[-1]
        matches = [p for p in self.docs if p.rsplit("/", 1)[-1] == name]
        for key in matches:
            parts = key.split("/")
            n = 1
            while n < len(parts) and any(
                    p != key and p.split("/")[-n:] == parts[-n:] for p in matches):
                n += 1
            title = "/".join(parts[-n:]).replace("&", "&&")
            self.tabs.tabBar().setTabData(self.tabs.indexOf(self.docs[key]), title)
            self._title(key)

    def _close_tab(self, index):
        if index <= 0:
            return
        doc = self.tabs.widget(index)
        if not doc or not doc.can_close():
            return
        doc.dispose()
        self._stale_tabs.discard(doc)
        self.tabs.removeTab(index)
        path = next(p for p, d in self.docs.items() if d is doc)
        self.docs.pop(path)
        self._retitle(path)
        self.home_button.setVisible(bool(self.docs))
        doc.deleteLater()


class Files(QWidget):
    def __init__(self, w):
        super().__init__()
        self.w = w
        self._views = {}
        self._unclaimed = []
        self.recovery_revision = 0
        self._prompt = None
        self.pane = None
        self._stack = QStackedLayout(self)
        self._empty = labeled(QLabel, "选择或新建项目后即可查看文件")
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty.setWordWrap(True)
        self._empty.setProperty("muted", True)
        self._stack.addWidget(self._empty)
        w.s.projects_removed.connect(self._projects_removed)
        w.s.changed.connect(self._protect_recovery)

    def has_edits(self, pid):
        pane = self._views.get(pid)
        return bool(pane and any(pane.edits()))

    def _projects_removed(self, projects, _chats):
        for pid in projects:
            pane = self._views.pop(pid, None)
            if not pane:
                continue
            for label, edit in pane.edits():
                self.keep_removed_edit(label, edit)
            pane.dispose()
            if self.pane is pane:
                self.pane = None
                self._stack.setCurrentWidget(self._empty)
            self._stack.removeWidget(pane)
            pane.deleteLater()

    def keep_removed_edit(self, label, edit):
        """Retain only local text, with no link to a new project or file."""
        if edit.composing and edit.hasFocus():
            QApplication.inputMethod().commit()
        text = _raw(edit)
        if edit.composing:
            cursor = edit.textCursor()
            pending = cursor.block().layout().preeditAreaText()
            cursor.movePosition(cursor.MoveOperation.Start, cursor.MoveMode.KeepAnchor)
            pos = len(cursor.selectedText())
            text = text[:pos] + pending + text[pos:]
        self._unclaimed.append((label, text))
        self.recovery_revision += 1
        QTimer.singleShot(0, self, self._recover)

    def recovery_locked(self):
        return getattr(self.w, "_locked", False) or getattr(self.w.s, "authorization_lost", False)

    def _protect_recovery(self):
        # Dismiss the preview before the window covers existing dialogs.
        if self._prompt and self.recovery_locked() and self._prompt.isVisible():
            self._prompt.reject()

    def _save_recovery(self, text):
        name, _ = QFileDialog.getSaveFileName(self.w, tr("另存为文本…"), "Jarvis-Recovery.txt")
        if not name or self.recovery_locked():
            return False
        try:
            original = _destination(name)
            data = text.encode("utf-8")
            output = QSaveFile(name)
            output.setDirectWriteFallback(False)
            if output.open(QIODevice.OpenModeFlag.WriteOnly):
                if output.write(data) != len(data) or _destination(name) != original or self.recovery_locked():
                    output.cancelWriting()
                elif output.commit():
                    self.w.notify(tr("文件已保存"))
                    return True
        except (OSError, ValueError, MemoryError, OverflowError):
            pass
        self.w.notify(tr("未能安全写入，请检查目标位置和磁盘空间"))
        return False

    def _recover(self, *, exiting=False):
        if not self._unclaimed or self._prompt or self.recovery_locked() or getattr(self.w, "_closed", False):
            return False
        if not exiting and getattr(getattr(self.w, "local_drafts", None), "closing", False):
            return False
        # Keep a fixed batch while another project may disappear in a nested file picker.
        count = len(self._unclaimed)
        text = self._unclaimed[0][1] if count == 1 else "\n\n".join(
            f"===== {index} / {count} · {label} =====\n{body}"
            for index, (label, body) in enumerate(self._unclaimed, 1))
        box = self._prompt = QMessageBox(self.w)
        bind(box, 'windowTitle', "项目已删除")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(tr("原项目已删除，{} 份修改尚未保存。可将全部内容另存为一个文本文件。", count))
        if count == 1:
            box.setInformativeText(self._unclaimed[0][0])
        box.setDetailedText(text)
        save = box.addButton(tr("另存为文本…"), QMessageBox.ButtonRole.AcceptRole)
        copy = box.addButton(tr("复制全部") if count > 1 else tr("复制"), QMessageBox.ButtonRole.ActionRole)
        discard = box.addButton(tr("放弃并退出") if exiting else tr("放弃修改"), QMessageBox.ButtonRole.DestructiveRole)
        later = box.addButton(tr("取消") if exiting else tr("稍后处理"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(later)
        box.setEscapeButton(later)

        def finish():
            try:
                if self.recovery_locked() or getattr(self.w, "_closed", False):
                    return False
                choice = box.clickedButton()
                if choice is copy:  # A clipboard write is not a durable save.
                    QApplication.clipboard().setText(text)
                    self.w.notify(tr("已复制"))
                    return False
                if choice is discard:
                    if exiting:
                        # A later Git or answer prompt may still cancel the entire quit.
                        return len(self._unclaimed) == count
                    confirmed = confirm_action(self.w, tr("放弃修改"),
                                               tr("放弃这 {} 份未保存的修改？此操作无法撤销。", count), tr("放弃修改"))
                    if not confirmed or self.recovery_locked():
                        return False
                elif choice is not save or not self._save_recovery(text):
                    return False
                del self._unclaimed[:count]
                if self._unclaimed:
                    QTimer.singleShot(0, self, self._recover)
                return not self._unclaimed
            finally:
                self._prompt = None
                box.deleteLater()

        if exiting:
            box.exec()
            return finish()
        box.finished.connect(finish)
        box.open()
        return False

    def refresh(self):
        pid = self.w.s.pid
        if not pid:
            self.pane = None
            self._stack.setCurrentWidget(self._empty)
            return
        if pid not in self._views:
            self._views[pid] = _ProjectFiles(self.w, pid)
            self._stack.addWidget(self._views[pid])
        self.pane = self._views[pid]
        self._stack.setCurrentWidget(self.pane)
        # Failed reads and unconfirmed saves may need verifying even if no
        # project revision changed while the connection was down.
        revision = self.w.s.project().get("fileRevision", 0), getattr(self.w.s, "connection_epoch", 0)
        if not self.w.s.online:
            self.pane.revision = None
        elif self.pane.revision != revision:
            self.pane.revision = revision
            self.pane.reload()
        elif self.pane._deferred:
            self.pane._filter()

    def activate(self, path=None, start=None, end=None, expected=None):
        self._recover()
        self.refresh()
        if self.pane:
            if path:
                self.pane.open(path, start, end, expected)
            elif start:
                self.pane.browse(start)

    def _current(self):
        if self.pane and self.pane.active() and self.pane.tabs.currentIndex() > 0:
            return self.pane.tabs.currentWidget()
        return None

    def save_current(self):
        doc = self._current()
        return bool(doc and doc.save_current())

    def find_in_panel(self):
        doc = self._current()
        if doc:
            return doc.find_in_panel()
        self.activate(None, "search")
        return bool(self.pane)

    def saving(self):
        return any(doc._saving for pane in self._views.values() for doc in pane.docs.values())

    def can_close(self, *, locked_comments=0):
        if self._prompt:
            return False
        revision = self.recovery_revision
        if self.recovery_locked():
            # Do not open editor prompts containing project names or paths while locked.
            if self.saving():
                self.w.notify(tr("正在保存，请稍候"))
                return False
            count = len(self._unclaimed) + locked_comments
            count += sum(1 for pane in self._views.values() for _ in pane.edits())
            if not count:
                return True
            # Grant permission for this quit attempt only. Keep the queue until window destruction.
            return (confirm_action(self.w, tr("退出 Jarvis"),
                                   tr("工作区已锁定，无法查看或另存 {} 份未保存的修改。放弃这些修改并退出？", count),
                                   tr("放弃并退出"))
                    and self.recovery_locked() and self.recovery_revision == revision)
        if self._unclaimed and not self._recover(exiting=True):
            return False
        for pane in list(self._views.values()):
            for doc in list(pane.docs.values()):
                if self.recovery_locked() or self.recovery_revision != revision or not doc.can_close():
                    return False
        return not self.recovery_locked() and self.recovery_revision == revision
