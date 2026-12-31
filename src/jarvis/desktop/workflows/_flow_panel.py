"""The selected workflow and a separately selected historical run."""
from html import escape

from PySide6.QtCore import Qt, QSignalBlocker, Signal
from PySide6.QtWidgets import (
    QComboBox, QHBoxLayout, QSizePolicy, QStyledItemDelegate, QTabWidget, QVBoxLayout, QWidget,
)

from ..chat.attachments import _Click
from ..design import icon, tool
from ..i18n import bind, tr
from ..tasks._center_view import Button, Caption, Reader
from ._flow_model import FLOW, RUN, actions
from ._flow_view import evidence, run_label, source_link, summary


def control(glyph, label, callback=None):
    button = tool(glyph, tr(label), callback)
    for field in ("toolTip", "accessibleName"):
        bind(button, field, label)
    return button


def combo(label):
    menu = QComboBox()
    menu.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
    menu.setMinimumWidth(80)
    menu.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    menu.setItemDelegate(QStyledItemDelegate(menu))
    menu.setLabelDrawingMode(QComboBox.LabelDrawingMode.UseDelegate)
    menu.view().setMinimumWidth(265)
    menu.view().setProperty("wrapItemTips", True)
    menu.currentTextChanged.connect(menu.setToolTip)
    bind(menu, "accessibleName", label)
    return menu


def arrows(prev, next_, rtl):
    prev.setIcon(icon("right" if rtl else "left"))
    next_.setIcon(icon("left" if rtl else "right"))


class Panel(QWidget):
    action = Signal(str)
    artifacts = Signal(str)
    source = Signal(str)
    link = Signal(str)
    page = Signal(int)
    selected = Signal(str)

    def __init__(self, target):
        super().__init__()
        self.device = self._source_device = ""
        self.flow = self.run = None
        self._builds = ()
        self._items = []
        self._total = self._offset = 0
        self._loaded = False
        box = QVBoxLayout(self)
        box.setSpacing(7)
        self.title = Caption()
        self.title.setStyleSheet("font-size:17px; font-weight:600")
        box.addWidget(self.title)
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.ElideRight)
        self.tabs.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.info = Reader("工作流配置")
        self.tabs.addTab(self.info, "")
        history = QWidget()
        content = QVBoxLayout(history)
        content.setContentsMargins(0, 6, 0, 0)
        content.setSpacing(5)
        pager = QHBoxLayout()
        self.runs = combo("选择运行记录")
        self.runs.view().setMinimumWidth(335)
        self.runs.currentIndexChanged.connect(lambda: self.selected.emit(self.runs.currentData() or ""))
        pager.addWidget(self.runs, 1)
        self.latest = control("history", "查看最近一次运行", lambda: self.link.emit("latest"))
        self.prev = control("left", "上一页运行记录", lambda: self.page.emit(-1))
        self.next = control("right", "下一页运行记录", lambda: self.page.emit(1))
        for button in (self.latest, self.prev, self.next):
            pager.addWidget(button)
        content.addLayout(pager)
        self.record = Reader("运行详情与日志")
        content.addWidget(self.record, 1)
        for reader in (self.info, self.record):
            reader.anchorClicked.connect(self._link)
        self.tabs.addTab(history, "")
        box.addWidget(self.tabs, 1)
        self.buttons = {}
        actions = QHBoxLayout()
        actions.setSpacing(4)
        self.manage = Button("管理运行", "history")
        _Click(self.manage, target, lambda: self.link.emit("latest"))
        actions.addWidget(self.manage)
        for key, (label, glyph) in (*FLOW.items(), *RUN.items()):
            if key in ("delete", "save"):
                button = control(glyph, label)
            else:
                button = Button(label, glyph, "error" if key == "cancel" else "fg")
            _Click(button, target, lambda k=key: self.action.emit(k))
            self.buttons[key] = button
            actions.addWidget(button)
        actions.addStretch()
        self.outputs = Button("产物与报告", "download")
        self.outputs.hide()
        _Click(self.outputs, target, lambda: self.artifacts.emit(""))
        actions.addWidget(self.outputs)
        box.addLayout(actions)
        self.refresh_language()

    def _link(self, url):
        if (self.sender() is self.record and self.tabs.currentIndex() == 1
                and any(url.toString() == "flow:" + build.link for build in self._builds)):
            self.artifacts.emit(url.path())
            return
        if (self.sender() is self.record and self.tabs.currentIndex() == 1 and self.run
                and self._source_device and any(url.toString() == "flow:" + source_link(self.run, row)
                                                for row in self.run["steps"])):
            self.source.emit(url.path())
            return
        if url.scheme() == "flow" and url.path() in (
                "latest", "task", "placement", "maintenance", "recipes", "notifications"):
            self.link.emit(url.path())

    def refresh_language(self):
        rtl = self.isRightToLeft()
        self.layout().setContentsMargins(0 if rtl else 10, 3, 10 if rtl else 0, 0)
        arrows(self.prev, self.next, rtl)
        self.tabs.setTabText(0, tr("工作流配置"))
        self.tabs.setTabToolTip(0, tr("工作流配置"))
        self.tabs.setTabToolTip(1, tr("运行历史"))
        self._menu(self.runs.currentData() or "")
        self.refresh_theme()

    def refresh_theme(self):
        if self.flow:
            self.display(self.flow)
        if self.run:
            self.inspect(self.run)

    def clear(self):
        with QSignalBlocker(self.tabs):
            self.tabs.setCurrentIndex(0)
        self.flow = None
        self.title.clear()
        self.info.show_text("", "")
        self.clear_history()

    def clear_history(self):
        self._loaded = False
        self._total = self._offset = 0
        self._items = []
        self._menu("")
        self.clear_run()

    def clear_run(self):
        self.run = None
        self._source_device = ""
        self._builds = ()
        self.outputs.hide()
        self.record.show_text("", "")

    def display(self, row):
        self.flow = row
        self.title.setText(row["name"])
        self.title.setToolTip("<qt>" + escape(row["name"]) + "</qt>")
        self.info.show_text(row["id"], summary(row, self.device), formatted=True)

    def inspect(self, row):
        self.run = row
        text = evidence(row, self.device, self._builds, self._source_device)
        self.record.show_text(row["id"], text, formatted=True)

    def history(self, reply, rid):
        self._loaded = True
        self._total, self._offset = reply["total"], reply["offset"]
        if reply["items"] != self._items or self.runs.currentData() != rid:
            self._items = reply["items"]
            self._menu(rid)

    def _menu(self, rid):
        with QSignalBlocker(self.runs):
            self.runs.clear()
            for row in self._items:
                label = run_label(row)
                self.runs.addItem(label, row["id"])
                self.runs.setItemData(self.runs.count() - 1, label, Qt.ToolTipRole)
            self.runs.setCurrentIndex(self.runs.findData(rid))
            self.runs.setToolTip(self.runs.currentText())

    def render(self, ready, has_target, error, fetch_supported=False, builds=(), source_device="",
               *, large_supported=False):
        history = self.tabs.currentIndex() == 1
        self.outputs.setVisible(bool(builds))
        if builds != self._builds or self._source_device != source_device:
            self._builds, self._source_device = builds, source_device
            if self.run:
                self.inspect(self.run)
        subject = self.run if history else self.flow
        current = self.flow.get("latest") if self.flow else None
        self.manage.setVisible(bool(not history and current and current["actions"]))
        self.manage.setEnabled(has_target)
        allowed = actions(subject, fetch_supported, large_supported) if subject else ()
        for key, button in self.buttons.items():
            button.setVisible(key in allowed)
            button.setEnabled(has_target)
        self.runs.setEnabled(ready and bool(self._items))
        self.latest.setEnabled(ready and bool(self.flow and self.flow.get("latest")))
        self.prev.setEnabled(ready and self._offset > 0)
        self.next.setEnabled(ready and self._offset + len(self._items) < self._total)
        caption = tr("运行历史")
        if self._loaded and self._total:
            caption += f"  ·  {self._offset + 1}–{self._offset + len(self._items)} / {self._total}"
        self.tabs.setTabText(1, caption)
        if not self.run:
            if error:
                text = ""
            elif self._loaded and not self._items:
                text = tr("尚未运行")
            elif self._items and not self.runs.currentData():
                text = tr("找不到指定的运行记录，请重新选择。")
            else:
                text = tr("正在读取运行记录…")
            self.record.setPlaceholderText(text)
