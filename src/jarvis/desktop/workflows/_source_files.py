"""Read only the verified files of a workflow attempt, with a local approval comparison."""
from __future__ import annotations

from hashlib import sha256
from html import escape

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QFontDatabase, QTextOption
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem, QPlainTextEdit,
    QSizePolicy, QSplitter, QVBoxLayout, QWidget,
)

from .._selection import bind_selection, selected_item
from ..design import protect_ime
from ..i18n import bind, tr
from ..tasks._center_view import Caption
from ._flow_panel import arrows, combo, control
from ._flow_view import join


_LABELS = {"added": "新增", "modified": "已修改", "removed": "已移除", "same": "未变化"}
_PAGE = 24 * 1024


def compare(proposal):
    """Compare file hashes on the resource worker. No local project files are read."""
    prior = dict(proposal.baseline[2]) if proposal.baseline else {}
    result = {}
    for name, raw in proposal.review.files:
        digest = sha256(raw).hexdigest()
        old = prior.pop(name, "")
        status = ("" if not proposal.baseline else "same" if digest == old else
                  "modified" if old else "added")
        result[name] = status, digest, raw
    for name, digest in prior.items():
        result[name] = "removed", digest, None
    return dict(sorted(result.items(), key=lambda item: (item[1][0] == "same", item[0])))


def _line(label):
    field = QLineEdit()
    bind(field, "accessibleName", label)
    field.setReadOnly(True)
    field.setLayoutDirection(Qt.LeftToRight)
    field.setMinimumWidth(0)
    field.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
    return field


class Files(QWidget):
    def __init__(self):
        super().__init__()
        self.rows = {}
        self._selected, self._body, self._page = "", "", 0
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 6, 0, 0)
        box.setSpacing(5)
        row = QHBoxLayout()
        self.find = QLineEdit()
        self.find.setMaxLength(256)
        self.find.setClearButtonEnabled(True)
        self.find.setMinimumWidth(60)
        self.find.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        for field in ("accessibleName", "placeholderText"):
            bind(self.find, field, "筛选源码文件")
        protect_ime(self.find)
        self.find.textChanged.connect(self._filter)
        row.addWidget(self.find, 3)
        self.mode = combo("文件变化")
        self.mode.currentIndexChanged.connect(self._filter)
        row.addWidget(self.mode, 2)
        self.total = Caption(muted=True)
        row.addWidget(self.total, 1)
        box.addLayout(row)

        self.splitter = QSplitter()
        self.splitter.setChildrenCollapsible(False)
        self.paths = QListWidget()
        self.paths.setUniformItemSizes(True)
        self.paths.setSelectionMode(QAbstractItemView.SingleSelection)
        self.paths.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.paths.setTextElideMode(Qt.ElideMiddle)
        self.paths.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.paths.setMinimumSize(100, 40)
        bind(self.paths, "accessibleName", "源码文件")
        bind_selection(self.paths, self._chosen, guard_click=True)
        self.find.returnPressed.connect(self._focus_results)
        self.splitter.addWidget(self.paths)
        pane = QWidget()
        pane.setMinimumSize(100, 132)
        panel = QVBoxLayout(pane)
        panel.setContentsMargins(0, 0, 0, 0)
        panel.setSpacing(4)
        self.path = _line("文件路径")
        self.hash = _line("SHA-256")
        panel.addWidget(self.path)
        panel.addWidget(self.hash)
        self.code = QPlainTextEdit()
        self.code.setReadOnly(True)
        self.code.setAcceptDrops(False)
        self.code.setUndoRedoEnabled(False)
        self.code.setLayoutDirection(Qt.LeftToRight)
        self.code.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.code.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.code.setWordWrapMode(QTextOption.WrapAnywhere)
        bind(self.code, "accessibleName", "源码内容")
        panel.addWidget(self.code, 1)
        navigation = QHBoxLayout()
        self.position = Caption(muted=True)
        self.back = control("left", "上一页", lambda: self._move(-1))
        self.next = control("right", "下一页", lambda: self._move(1))
        navigation.addWidget(self.position, 1)
        navigation.addWidget(self.back)
        navigation.addWidget(self.next)
        panel.addLayout(navigation)
        self.splitter.addWidget(pane)
        self.splitter.setStretchFactor(1, 1)
        box.addWidget(self.splitter, 1)
        self.refresh_language()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        direction = Qt.Vertical if self.width() < 510 and self.height() >= 300 else Qt.Horizontal
        if self.splitter.orientation() != direction:
            self.splitter.setOrientation(direction)
            self.splitter.setSizes([110, 360] if direction == Qt.Vertical else [235, 550])

    def display(self, rows):
        self.rows = rows
        self._selected = self._body = ""
        self._page = 0
        with QSignalBlocker(self.mode):
            self.mode.setCurrentIndex(0)
        with QSignalBlocker(self.find):
            self.find.clear()
        self.mode.setVisible(any(status for status, _, _ in rows.values()))
        self._filter()

    def refresh_language(self):
        previous = self.mode.currentData()
        with QSignalBlocker(self.mode):
            self.mode.clear()
            for key, label in (("", "全部文件"), *_LABELS.items()):
                self.mode.addItem(tr(label), key)
                self.mode.setItemData(self.mode.count() - 1, tr(label), Qt.ToolTipRole)
            self.mode.setCurrentIndex(max(0, self.mode.findData(previous)))
        arrows(self.back, self.next, self.isRightToLeft())
        self._filter()

    def _filter(self):
        wanted, needle = self.mode.currentData(), self.find.text().strip().casefold()
        selected = selected_item(self.paths)
        prior = selected.data(Qt.UserRole) if selected else None
        index = 0
        with QSignalBlocker(self.paths):
            self.paths.clear()
            for name, (status, _, _) in self.rows.items():
                if (wanted and status != wanted) or needle not in name.casefold():
                    continue
                if name == prior:
                    index = self.paths.count()
                text = join(tr(_LABELS[status]) if status else "", name)
                item = QListWidgetItem(text)
                item.setData(Qt.UserRole, name)
                item.setToolTip("<qt>" + escape(text) + "</qt>")
                self.paths.addItem(item)
            self.paths.setCurrentRow(index if self.paths.count() else -1)
        self.total.setText(f"{self.paths.count()} / {len(self.rows)}")
        self._chosen()

    def _focus_results(self):
        if self.paths.count():
            self.paths.setFocus(Qt.ShortcutFocusReason)

    def _chosen(self):
        item = selected_item(self.paths)
        name = item.data(Qt.UserRole) if item else ""
        status, digest, raw = self.rows.get(name, ("", "", None))
        if name != self._selected:
            self._selected, self._page = name, 0
            self._body = raw.decode("utf-8") if raw is not None else ""
        for field, value in ((self.path, name), (self.hash, "SHA-256  " + digest if digest else "")):
            field.setText(value)
            field.setCursorPosition(0)
            field.setToolTip("<qt>" + escape(value) + "</qt>")
        if not item:
            self._note = tr("没有匹配的文件")
        elif status == "removed":
            self._note = tr("此文件只在上次批准的版本中。显示的是旧文件的摘要。")
        else:
            self._note = join(tr(_LABELS[status]) if status else "", f"{len(raw):,} B")
        self._move(0)

    def _move(self, delta):
        pages = max(1, (len(self._body) + _PAGE - 1) // _PAGE)
        self._page = max(0, min(pages - 1, self._page + delta))
        start = self._page * _PAGE
        self.code.setPlainText(self._body[start:start + _PAGE])
        self.code.setPlaceholderText(self._note)
        self.position.setText(join(self._note, f"{self._page + 1} / {pages}" if pages > 1 else ""))
        self.back.setEnabled(self._page > 0)
        self.next.setEnabled(self._page + 1 < pages)
