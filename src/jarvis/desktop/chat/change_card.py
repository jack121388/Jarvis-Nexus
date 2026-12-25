"""An expandable summary of one turn's captured changes."""

from collections import Counter
import re

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QAbstractButton, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from ..i18n import bind, labeled, labels, tr
from ..design import color, icon, tool
from ..workspace.diff import parse_patch, summarize_patch
from .attachments import _Click
from .patch_preview import PatchPreview


_PAGE = 6
_STATUS = labels({"M": "修改", "A": "新增", "D": "删除", "R": "改名", "C": "复制"})
# Joiners inside a word or emoji are part of its normal spelling.
_JOINERS = re.compile(r"(?<=[^\s\u200c\u200d])[\u200c\u200d](?=[^\s\u200c\u200d])")


class _Line(QAbstractButton):
    """Draw a single line without treating filenames as markup or shortcuts."""

    def __init__(self):
        super().__init__()
        self.expanded = False
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.describe(tr("本轮改动"), None)

    def describe(self, title, item, status=""):
        self.title, self.item, self.status = title, item, status
        parts = [status, title]
        if item and (item.additions or item.deletions):
            parts += [f"+{item.additions}", f"−{item.deletions}"]
        text = "  ".join(filter(None, parts))
        self.setToolTip(text)
        self.setAccessibleName(text)
        if status:
            bind(self, 'accessibleDescription', "审阅此文件")
        self.update()

    def sizeHint(self):
        return QSize(96, max(30 if self.status else 36, self.fontMetrics().height() + 10))

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.isEnabled() and (self.underMouse() or self.hasFocus() or self.isDown()):
            p.setBrush(QColor(color("active" if self.isDown() else "hover")))
            p.setPen(QColor(color("accent")) if self.hasFocus() else Qt.PenStyle.NoPen)
            p.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 7, 7)
        fm = self.fontMetrics()
        advance = fm.horizontalAdvance
        rect = self.rect().adjusted(6, 0, -9, 0)
        align = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft
        title = self.title
        if self.status:
            width = advance(self.status)
            if rect.width() > width + 68:
                p.setPen(QColor(color("muted")))
                p.drawText(rect, align, self.status)
                rect.adjust(width + 12, 0, 0, 0)
        else:
            y = (self.height() - 16) // 2
            if self.item is None or self.item.entries:
                icon("down" if self.expanded else "right", 16, "muted").paint(p, QRect(6, y, 16, 16))
                rect.adjust(20, 0, 0, 0)
            if rect.width() >= advance(title) + 104:
                icon("files", 16, "muted").paint(p, QRect(rect.left(), y, 16, 16))
                rect.adjust(23, 0, 0, 0)
        if self.item and (self.item.additions or self.item.deletions):
            added, removed = f"+{self.item.additions}", f"−{self.item.deletions}"
            space = advance(added) + advance(removed) + 9
            if not self.status and rect.width() < space + advance(title) + 12:
                title = (tr("部分 · ") if self.item.partial else "") + tr("{} 个文件", self.item.count)
            reserve = min(120, advance(title) + 10) if self.status else advance(title) + 12
            if rect.width() >= space + reserve:
                x = rect.right() - space if self.status else rect.left() + advance(title) + 12
                p.setPen(QColor(color("ok")))
                p.drawText(QRect(x, 0, advance(added) + 2, self.height()), align, added)
                p.setPen(QColor(color("error")))
                p.drawText(QRect(x + advance(added) + 9, 0, advance(removed) + 2, self.height()), align, removed)
                rect.setRight(x - 8)
        p.setPen(QColor(color("fg")))
        mode = Qt.TextElideMode.ElideMiddle
        if self.status and "/" in title and advance(title.rsplit("/", 1)[1]) + 32 < rect.width():
            mode = Qt.TextElideMode.ElideLeft
        p.drawText(rect, align, fm.elidedText(title, mode, max(0, rect.width())))


class ChangeCard(QWidget):
    def __init__(self, w, turn_id, on_resize):
        super().__init__()
        self.w, self.tid, self._resize = w, turn_id, on_resize
        self._origin = w.s.pid, w.s.cid
        self._generation = 0
        self._patch = ""
        self._stats = None
        self._defer = QTimer(self, singleShot=True)
        self._defer.timeout.connect(self._visible_summary)
        self._page = self._opened = self._preview = None
        self._header = self._rows = None
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(5, 5, 5, 5)
        self._layout.setSpacing(3)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.hide()

    def paintEvent(self, event):
        if self._stats is None and self._patch and not self._defer.isActive():
            self._defer.start(0)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QColor(color("line")))
        p.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 11, 11)
        if self._rows:
            y = self._rows.y() - 2
            p.drawLine(9, y, self.width() - 9, y)

    def _current(self):
        s = self.w.s
        return (self.isVisible() and self._origin == (s.pid, s.cid)
                and not s.loading and not getattr(s, "authorization_lost", False)
                and not getattr(self.w, "_locked", False) and not getattr(self.w, "_closed", False)
                and any(t["id"] == self.tid and t.get("diff") == self._patch for t in s.data.get("turns", ())))

    def _bind(self, button, name, callback, index=None):
        button.setObjectName(name)
        if index is not None:
            button.setProperty("index", index)
        button.setCursor(Qt.CursorShape.PointingHandCursor)

        def target():
            if self._current():
                return self._generation, self.w.s.navigation, button.mapToGlobal(QPoint())

        _Click(button, target, callback)
        return button

    def _drop(self, widget):
        if widget:
            widget.hide()
            self._layout.removeWidget(widget)
            widget.deleteLater()

    def set_patch(self, patch):
        if not isinstance(patch, str) or patch.isspace():
            patch = ""
        if patch == self._patch:
            return
        self._generation += 1
        self._defer.stop()
        self._drop(self._header)
        self._drop(self._rows)
        self._page = self._opened = self._preview = None
        self._header = self._rows = self.summary = self._stats = None
        self._buttons = {}
        self._patch = patch
        if not patch:
            self.hide()
            return
        self._header = QWidget()
        bar = QHBoxLayout(self._header)
        bar.setContentsMargins(0, 0, 4, 0)
        bar.setSpacing(6)
        self.summary = self._bind(_Line(), "changeSummary", self._toggle)
        bind(self.summary, 'accessibleDescription', "展开文件列表")
        bar.addWidget(self.summary, 1)
        review = labeled(QPushButton, "审阅")
        bind(review, 'accessibleName', "审阅本轮改动")
        bar.addWidget(self._bind(review, "changeReview", lambda: self.w.show_panel("review", self.tid)))
        self._layout.addWidget(self._header)
        # Keep long histories cheap. A large patch gets the same height and
        # review action immediately; summarize only the ones a user sees.
        if len(patch) <= 16_384:
            self._summarize()
        self.show()

    def _visible_summary(self):
        if self.isVisible() and not self.visibleRegion().isEmpty():
            self._summarize()

    def _summarize(self):
        if self._stats is not None:
            return
        self._stats = stat = summarize_patch(self._patch)
        if stat.hidden:
            title = tr("改动内容已隐藏")
        elif not stat.entries:
            title = tr("无法解析本轮改动")
        else:
            title = (tr("部分改动 · ") if stat.partial else tr("已更改 ")) + tr("{} 个文件", stat.count)
        self.summary.describe(title, stat)
        self.summary.setEnabled(bool(stat.entries))
        if not stat.entries:
            self.summary.setAccessibleDescription("")
            self.summary.unsetCursor()

    def state(self):
        if self._page is not None:
            return hash(self._patch), self._page, self._opened

    def restore_state(self, state):
        if state and state[0] == hash(self._patch) and state != self.state():
            self._summarize()
            self._show_page(state[1])
            if state[2] is not None:
                self._show_file(state[2])

    def _toggle(self):
        self._summarize()
        if self._stats.entries:
            self._page_to(0 if self._page is None else None)

    def _page_to(self, page):
        self._resize(True, self.summary)
        self._show_page(page)
        self._resize(False, self.summary)

    def _show_page(self, page):
        self._generation += 1
        self._drop(self._rows)
        self._buttons = {}
        self._rows = self._opened = self._preview = None
        self._page = page
        self.summary.expanded = page is not None
        self.summary.setAccessibleDescription(tr("收起文件列表") if self.summary.expanded else tr("展开文件列表"))
        self.summary.update()
        self.update()
        if page is None:
            return
        self._rows = QWidget()
        box = QVBoxLayout(self._rows)
        box.setContentsMargins(1, 2, 0, 0)
        box.setSpacing(1)
        entries = self._stats.entries
        counts = Counter(e.path for e in entries)
        start = page * _PAGE
        for i, entry in enumerate(entries[start:start + _PAGE], start):
            name = entry.path or tr("未命名文件")
            if entry.status in ("R", "C") and entry.old_path:
                name = entry.old_path + " → " + name
            # Preserve the exact path for review, but expose embedded line
            # breaks and direction controls rather than interpreting them.
            if not name.isprintable() and not _JOINERS.sub("", name).isprintable():
                name = repr(name)
            if counts[entry.path] > 1:
                name += f" · {entry.occurrence}"
            status = _STATUS.get(entry.status, tr("修改"))
            if entry.binary:
                status += tr(" · 二进制")
            if entry.partial:
                status += tr(" · 部分")
            row = QHBoxLayout()
            row.setSpacing(0)
            button = tool("right", tr("展开改动 ") + name, None)
            button.setProperty("fileLabel", name)
            self._buttons[i] = self._bind(button, "changeExpand", lambda n=i: self._toggle_file(n), i)
            row.addWidget(button)
            line = _Line()
            line.describe(name, entry, status)
            row.addWidget(self._bind(line, "changeFile", lambda n=i: self._review(n), i), 1)
            box.addLayout(row)
        if len(entries) > _PAGE:
            total = (len(entries) + _PAGE - 1) // _PAGE
            nav = QHBoxLayout()
            nav.addStretch()
            prev = tool("left", tr("上一页"), None)
            prev.setEnabled(page > 0)
            nav.addWidget(self._bind(prev, "changePrevious", lambda: self._page_to(page - 1)))
            nav.addWidget(QLabel(f"{page + 1} / {total}"))
            following = tool("right", tr("下一页"), None)
            following.setEnabled(page + 1 < total)
            nav.addWidget(self._bind(following, "changeNext", lambda: self._page_to(page + 1)))
            box.addLayout(nav)
        self._layout.addWidget(self._rows)

    def _review(self, index):
        item = self._stats.entries[index]
        self.w.show_panel("review", self.tid, (item.path, item.occurrence))

    def _toggle_file(self, index):
        anchor = self._buttons[index]
        self._resize(True, anchor)
        self._show_file(index)
        self._resize(False, anchor)

    def _disclose(self, index, expanded):
        button = self._buttons[index]
        title = (tr("收起改动 ") if expanded else tr("展开改动 ")) + button.property("fileLabel")
        button.setToolTip(title)
        button.setAccessibleName(title)
        button.setIcon(icon("down" if expanded else "right"))

    def _show_file(self, index):
        self._generation += 1
        layout = self._rows.layout()
        if self._preview:
            self._disclose(self._opened, False)
            self._preview.hide()
            layout.removeWidget(self._preview)
            self._preview.deleteLater()
            self._preview = None
        self._opened = None if self._opened == index else index
        if self._opened is None:
            return
        self._disclose(index, True)
        generation = self._generation

        def review():
            if self._generation == generation and self._current():
                self._review(index)

        self._preview = PatchPreview(self.w, review)
        self._preview.show_file(parse_patch(self._patch)[index])
        layout.insertWidget(index % _PAGE + 1, self._preview)
