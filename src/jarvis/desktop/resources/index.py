"""Federated file search. Keep index configuration and file actions on the owning device."""
from __future__ import annotations

import re

from PySide6.QtCore import QDate, QPersistentModelIndex, QRect, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDateEdit, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMenu, QPushButton, QScrollArea, QSizePolicy, QStyle, QStyledItemDelegate,
    QStyleOptionButton, QVBoxLayout, QWidget,
)

from ...resources._index_query import outside_literals
from ...resources.protocol import ROLES, ResourceError
from .._selection import bind_selection, selected_item, selected_row
from ..chat.attachments import _Click
from ..design import color, icon, protect_ime, tool
from ..i18n import bind, labeled, tr
from .browser_data import absolute, display, load, path_module, read_page, same_path, validate_entry
from .browser_view import date_text, size_text
from .labels import error_text, role_name


_TYPES = {
    "all": "所有类型", "document": "文档", "presentation": "演示文稿",
    "spreadsheet": "电子表格", "pdf": "PDF", "image": "图片", "video": "视频",
    "audio": "音频", "archive": "压缩包", "code": "代码", "text": "纯文本",
}
_TAGS = {
    "dark": "深色", "light": "浅色", "black": "黑色", "white": "白色", "gray": "灰色",
    "red": "红色", "orange": "橙色", "yellow": "黄色", "green": "绿色", "cyan": "青色",
    "blue": "蓝色", "purple": "紫色", "pink": "粉色", "landscape": "横向", "portrait": "纵向",
    "square": "正方形",
}
_ACTIONS = {
    "preview": ("paper", "预览"), "browse": ("folderOpen", "打开所在位置"),
    "reveal": ("external", "在来源设备上定位"), "copy": ("copy", "复制文件"),
    "attach": ("attach", "添加到 AI 对话"),
}
_DEVICE = re.compile(
    r"(?<![a-z0-9_])(?:(?:在|从)\s*(?:我的?|这台)?\s*)?"
    r"(?:(?P<mac>mac(?:book|os)?|苹果电脑|M端)|(?P<windows>windows|win|W端)"
    r"|(?P<server>服务器|server|S端|linux(?:\s*服务器)?)|(?P<local>本机|这台电脑))"
    r"(?![a-z0-9_])(?:\s*(?:电脑|端))?\s*"
    r"(?:[上里中](?!个?月|周|星期)\s*的?|的|[：:]|(?=上(?:个?月|周|星期)|昨天|今天|本月|本周))", re.I)
_ENGLISH_DEVICE = re.compile(
    r"\bon\s+(?:(?:my|the)\s+)?(?:(?P<mac>mac(?:book|os)?)|(?P<windows>windows)"
    r"|(?P<server>server|linux(?:\s+server)?)|(?P<local>this computer))\b", re.I)
_SCAN_POLL = 1800
_IDLE_POLL = 60_000


def _scope(text, local, selected):
    """Only remove explicit location phrases. Never override a narrower device selection."""
    def replace(match):
        nonlocal selected
        role = local if match.lastgroup == "local" else match.lastgroup
        if selected and selected != role:
            raise ValueError
        selected = role
        return " "

    def extract(part):
        return _ENGLISH_DEVICE.sub(replace, _DEVICE.sub(replace, part))

    text = outside_literals(text, extract)
    return selected, text.strip()


def _error(code):
    return tr("离线") if code == "offline" else error_text(code)


def _state(call, role, action, params):
    value, _ = call(role, "index." + action, params)
    if not isinstance(value, dict):
        raise ResourceError("invalid")
    roots = value.get("roots")
    # Older hosts have neither field. A partial or malformed grant is unsafe to edit.
    if "ocrEnabled" in value or "ocrAvailable" in value:
        if (any(type(value.get(k)) is not bool for k in ("ocrEnabled", "ocrAvailable"))
                or value["ocrEnabled"] and value.get("content") is not True):
            raise ResourceError("invalid")
    if (not isinstance(roots, list) or len(roots) > 16 or not all(map(absolute, roots))
            or any(type(value.get(k)) is not bool for k in ("content", "running", "limited", "can_configure"))
            or any(type(value.get(k)) is not int or value[k] < 0 for k in ("revision", "count", "skipped"))
            or not isinstance(value.get("last_scan"), (float, int)) or not isinstance(value.get("error"), str)):
        raise ResourceError("invalid")
    return value


def _find(call, role, params):
    result, _ = call(role, "index.search", params)
    if not isinstance(result, dict):
        raise ResourceError("invalid")
    items, cursor = result.get("items"), result.get("next")
    if (not isinstance(items, list) or len(items) > params["limit"] or not isinstance(cursor, str) or len(cursor) > 128
            or cursor and cursor == params.get("cursor")):
        raise ResourceError("invalid")
    for item in items:
        validate_entry(item)
        if (item["kind"] != "file" or item["name"] in ("", ".", "..")
                or path_module(item["path"]).basename(item["path"]) != item["name"]
                or not isinstance(item.get("type"), str)
                or not isinstance(item.get("snippet"), str) or not isinstance(item.get("tags"), list)
                or not all(isinstance(tag, str) for tag in item["tags"])):
            raise ResourceError("invalid")
    return result


class _Action(QPushButton):
    """Keep the icon, tooltip and accessible name when a translated caption won't fit."""

    def __init__(self, glyph, caption, callback, *, primary=False, selection=None):
        super().__init__()
        self.setIcon(icon(glyph, 16, "bg" if primary else "fg"))
        self.setCursor(Qt.PointingHandCursor)
        self.setProperty("primary", primary)
        self.setAutoDefault(False)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        for field in ("text", "accessibleName", "toolTip"):
            bind(self, field, caption)
        if selection is None:
            self.clicked.connect(lambda: callback())
        else:
            # Never apply a held click to a replacement row, even after sorting.
            _Click(self, lambda: QPersistentModelIndex(selection.indexFromItem(selected_item(selection))), callback)

    def minimumSizeHint(self):
        return QSize(44, super().minimumSizeHint().height())

    def paintEvent(self, event):
        option = QStyleOptionButton()
        self.initStyleOption(option)
        if self.width() < self.sizeHint().width():
            option.text = ""
        with QPainter(self) as painter:
            self.style().drawControl(QStyle.CE_PushButton, option, painter, self)


def _label(caption="", muted=True):
    widget = QLabel()
    widget.setTextFormat(Qt.PlainText)
    widget.setWordWrap(True)
    widget.setProperty("muted", muted)
    widget.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    if caption:
        bind(widget, "text", caption)
    return widget


class _Option(QCheckBox):
    """A native checkbox whose translated caption can span more than one line."""

    def __init__(self, caption):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.setMinimumHeight(26)
        bind(self, "accessibleName", caption)
        text = _label(caption, muted=False)
        text.setAttribute(Qt.WA_TransparentForMouseEvents)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addSpacing(self.style().pixelMetric(QStyle.PM_IndicatorWidth) + 6)
        row.addWidget(text, 1)

    def hitButton(self, point):
        return self.rect().contains(point)


def _input(title, placeholder=""):
    field = QLineEdit()
    field.setClearButtonEnabled(True)
    field.setMaxLength(512)
    protect_ime(field)
    bind(field, "accessibleName", title)
    bind(field, "placeholderText", placeholder or title)
    return field


def _combo(title):
    combo = QComboBox()
    combo.setMinimumContentsLength(6)
    combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    bind(combo, "accessibleName", title)
    combo.currentTextChanged.connect(combo.setToolTip)
    return combo


def _tool(glyph, title, callback):
    button = tool(glyph, tr(title), callback)
    bind(button, "toolTip", title)
    bind(button, "accessibleName", title)
    return button


def _devices(combo, availability, preferred, multiple=False):
    with QSignalBlocker(combo):
        combo.clear()
        if multiple:
            combo.addItem(icon("devices"), tr("所有设备"), "")
            # Do not silently broaden a scoped query when that device disappears.
            if preferred in ROLES and preferred not in availability:
                availability = {**availability, preferred: "offline"}
        for role, reason in availability.items():
            label = role_name(role)
            if reason:
                label += " · " + _error(reason)
            combo.addItem(icon(role), label, role)
        combo.setCurrentIndex(max(0, combo.findData(preferred)))
        combo.setToolTip(combo.currentText())


class _Filters(QDialog):
    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.setAttribute(Qt.WA_DeleteOnClose)
        bind(self, "windowTitle", "筛选条件")
        self.resize(600, 340)
        box = QVBoxLayout(self)
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        box.addLayout(form)
        self.texts, self.dates = {}, {}
        for key, title, example in (
            ("name", "文件名", "文件名包含的文字"),
            ("content", "文件内容", "正文包含的文字"),
            ("tags", "图片特征", "例如黑色背景"),
        ):
            field = self.texts[key] = _input(title, example)
            field.setText(page.filters.get(key, ""))
            field.returnPressed.connect(self.apply)
            form.addRow(labeled(QLabel, title), field)
        for key, title in (("created", "创建时间"), ("modified", "修改时间")):
            row = QHBoxLayout()
            for suffix, caption in (("_from", "从"), ("_to", "至")):
                active = labeled(QCheckBox, caption)
                previous = page.filters.get(key + suffix)
                stamp = QDateEdit(previous or QDate.currentDate())
                stamp.setCalendarPopup(True)
                stamp.setDisplayFormat("yyyy-MM-dd")
                active.toggled.connect(stamp.setEnabled)
                active.setChecked(previous is not None)
                stamp.setEnabled(active.isChecked())
                self.dates[key + suffix] = active, stamp
                column = QVBoxLayout()
                column.addWidget(active)
                column.addWidget(stamp)
                row.addLayout(column, 1)
            form.addRow(labeled(QLabel, title), row)
        box.addWidget(_label("按本机时区筛选，包含首尾两天。部分设备不提供创建时间。"))
        box.addWidget(_label("搜索正文和图片特征需开启内容索引。搜索图片中的文字还需在来源设备上开启文字识别。"))
        self.note = _label(muted=False)
        box.addWidget(self.note)
        row = QHBoxLayout()
        row.addWidget(_Action("refresh", "重置", self.reset))
        row.addStretch()
        row.addWidget(_Action("x", "取消", self.reject))
        row.addWidget(_Action("search", "应用并搜索", self.apply, primary=True))
        box.addLayout(row)
        self.refresh_language()

    def refresh_language(self):
        for key, (box, stamp) in self.dates.items():
            title = tr("创建时间" if key.startswith("created") else "修改时间")
            stamp.setAccessibleName(title + " · " + box.text())
            box.setAccessibleName(stamp.accessibleName())
        self._fit()

    def _fit(self):
        self.resize(self.width(), max(self.height(), self.layout().heightForWidth(self.width())))

    def reset(self):
        self.note.clear()
        for field in self.texts.values():
            field.clear()
        for box, _ in self.dates.values():
            box.setChecked(False)

    def apply(self):
        filters = {key: f.text().strip() for key, f in self.texts.items() if f.text().strip()}
        for key, (box, stamp) in self.dates.items():
            if box.isChecked():
                filters[key] = stamp.date()
        for key in ("created", "modified"):
            start, end = filters.get(key + "_from"), filters.get(key + "_to")
            if start and end and end < start:
                self.note.setText(tr("结束日期不能早于开始日期。"))
                self._fit()
                return
        self.page.filters = filters
        self.accept()
        self.page.search()


class _Folders(QDialog):
    """Read-only picker for both local and remote folders, using the same device permissions."""

    def __init__(self, editor, role):
        super().__init__(editor)
        self.editor, self.role, self.hub = editor, role, editor.page.hub
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.refresh_language()
        self.resize(510, 380)
        self.roots = self.path = None
        self.parent_path = self.cursor = ""
        box = QVBoxLayout(self)
        row = QHBoxLayout()
        self.up = _tool("up", "上一级", lambda: self.go(self.parent_path))
        self.location = _input("文件夹路径")
        self.location.setMaxLength(32767)
        self.location.returnPressed.connect(lambda: self.go(self.location.text()))
        self.location.textEdited.connect(lambda text: self.choose.setEnabled(bool(text and text == self.path)))
        row.addWidget(_tool("desktop", "所有位置", lambda: self.go("")))
        row.addWidget(self.up)
        row.addWidget(self.location, 1)
        row.addWidget(_tool("forward", "前往", lambda: self.go(self.location.text())))
        box.addLayout(row)
        self.list = QListWidget()
        self.list.setProperty("wrapItemTips", True)
        self.list.setTextElideMode(Qt.ElideMiddle)
        bind_selection(self.list, guard_click=True)
        self.list.itemActivated.connect(self._open)
        bind(self.list, "accessibleName", "文件夹")
        box.addWidget(self.list, 1)
        self.note = _label()
        box.addWidget(self.note)
        row = QHBoxLayout()
        self.more = _Action("down", "加载更多", lambda: self.go(self.path, self.cursor))
        self.choose = _Action("folderPlus", "添加当前文件夹", self.add, primary=True)
        row.addWidget(self.more)
        row.addStretch()
        row.addWidget(_Action("x", "取消", self.reject))
        row.addWidget(self.choose)
        box.addLayout(row)
        self.loading = False
        self.go(None)

    def refresh_language(self):
        self.setWindowTitle(tr("选择文件夹") + " · " + role_name(self.role))

    def _open(self, item):
        if item and item is selected_item(self.list):
            self.go(item.data(Qt.UserRole))

    def go(self, path, cursor=""):
        if self.loading or self.editor.page.closed or self.editor.binding != self.hub.binding(self.role):
            return
        self.loading = True
        self.up.setEnabled(False)
        self.more.setVisible(False)
        self.choose.setEnabled(False)
        self.note.setText(tr("正在读取文件夹…"))
        self.list.setEnabled(False)
        self.location.setEnabled(False)
        role, roots, call = self.role, self.roots, self.hub.call

        def work():
            if cursor:
                return roots, read_page(call, role, path, cursor), ""
            return load(call, role, roots, path, False)

        def finish(error="", data=None):
            self.loading = False
            if self.editor.page.closed or self.editor.binding != self.hub.binding(role):
                self.reject()
                return
            if data:
                self.roots, result, _ = data
                if cursor and (not same_path(result["path"], self.path) or result.get("identity") != self.identity):
                    self.go(self.path)
                    return
                self.path, self.parent_path, self.cursor = result["path"], result["parent"], result["next"]
                self.identity = result.get("identity")
                if not cursor:
                    self.list.clear()
                for entry in result["items"]:
                    if entry["kind"] == "dir":
                        item = QListWidgetItem(icon("folder"), display(entry["name"] or entry["path"]), self.list)
                        item.setData(Qt.UserRole, entry["path"])
                        item.setToolTip(display(entry["path"]))
            self.up.setEnabled(bool(self.path))
            self.more.setVisible(bool(self.cursor))
            self.location.setEnabled(True)
            self.location.setText(self.path or "")
            self.location.end(False)
            self.list.setEnabled(True)
            self.choose.setEnabled(bool(self.path and not error))
            self.note.setText(_error(error) if error else "" if self.list.count() or self.cursor
                              else tr("没有可选的子文件夹。"))

        self.hub.submit(self, work, lambda data: finish(data=data), finish)

    def add(self):
        if (self.path and self.location.text() == self.path and self.editor.device.currentData() == self.role
                and self.editor.binding == self.hub.binding(self.role)):
            self.editor.add(self.path)
            self.accept()


def _describe(state, detail=False):
    if not state.get("roots"):
        return tr("未设置索引目录")
    parts = [tr("已索引 {} 个文件", state["count"])]
    if state["running"]:
        parts.append(tr("正在扫描…"))
    elif state["error"]:
        parts.append(_error(state["error"]))
    elif not state["last_scan"]:
        parts.append(tr("尚未扫描"))
    elif detail:
        parts.append(tr("上次扫描 {}", date_text(state["last_scan"])))
    if state["limited"]:
        parts.append(tr("达到索引上限"))
    if detail:
        if state["skipped"]:
            parts.append(tr("跳过 {} 项", state["skipped"]))
    elif not state["content"]:
        parts.append(tr("仅文件名"))
    return " · ".join(parts)


class _Roots(QListWidget):
    def sizeHint(self):
        # Yield space to wrapped permission text before scrolling the whole form.
        return QSize(super().sizeHint().width(), self.minimumHeight())


class _Settings(QDialog):
    def __init__(self, page):
        super().__init__(page)
        self.setAttribute(Qt.WA_DeleteOnClose)
        bind(self, "windowTitle", "管理索引")
        self.resize(640, 560)
        self.page = page
        self.revision, self.dirty = None, False
        outer = QVBoxLayout(self)
        head = QHBoxLayout()
        self.device = _combo("设备")
        _devices(self.device, page.availability, page.device.currentData() or page.preferred)
        head.addWidget(self.device, 1)
        head.addWidget(_tool("refresh", "刷新", self.refresh))
        self.scan = _Action("history", "立即扫描", lambda: page.request(self.device.currentData(), "scan"))
        head.addWidget(self.scan)
        outer.addLayout(head)
        # Keep device and save controls reachable with long translations or a small window.
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        box = QVBoxLayout(body)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(4)
        self.scroll.setWidget(body)
        outer.addWidget(self.scroll, 1)
        self.status = _label(muted=False)
        box.addWidget(self.status)
        box.addWidget(_label("最多添加 16 个互不重叠的文件夹。隐藏目录和系统目录会被跳过。"))
        self.folders = _Roots()
        self.folders.setMinimumHeight(68)
        self.folders.setProperty("wrapItemTips", True)
        self.folders.setTextElideMode(Qt.ElideMiddle)
        bind(self.folders, "accessibleName", "索引目录")
        box.addWidget(self.folders, 1)
        row = QHBoxLayout()
        self.browse = _Action("folderPlus", "添加文件夹", self.pick)
        self.remove = _Action("minus", "移除", self.drop, selection=self.folders)
        row.addWidget(self.browse)
        row.addWidget(self.remove)
        row.addStretch()
        box.addLayout(row)
        self.content = _Option("索引正文和图片特征")
        box.addWidget(self.content)
        self.ocr = _Option("离线识别 PNG 和 JPEG 图片中的文字")
        box.addWidget(self.ocr)
        self.ocr_note = _label()
        box.addWidget(self.ocr_note)
        self.privacy = _label()
        box.addWidget(self.privacy)
        self.message = _label(muted=False)
        outer.addWidget(self.message)
        row = QHBoxLayout()
        self.revert = _Action("refresh", "撤销更改", self.reload)
        self.save = _Action("save", "保存并扫描", self.apply, primary=True)
        row.addWidget(self.revert)
        row.addStretch()
        row.addWidget(_Action("x", "关闭", self.reject))
        row.addWidget(self.save)
        outer.addLayout(row)
        self.content.toggled.connect(self.edited)
        self.ocr.toggled.connect(self.edited)
        bind_selection(self.folders, self.controls, guard_click=True)
        self.device.currentIndexChanged.connect(self.reload)
        self.device.currentIndexChanged.connect(self.refresh)
        page.updated.connect(self.updated)
        self.reload()
        self.refresh()

    def pick(self):
        _Folders(self, self.device.currentData()).open()

    def add(self, path):
        for i in range(self.folders.count()):
            if same_path(path, self.folders.item(i).data(Qt.UserRole)):
                self.folders.setCurrentRow(i)
                return
        if self.folders.count() < 16:
            self._insert(path)
            self.edited()

    def _insert(self, path):
        item = QListWidgetItem(icon("folder"), display(path), self.folders)
        item.setToolTip(display(path))
        item.setData(Qt.UserRole, path)
        self.folders.setCurrentItem(item)

    def drop(self):
        self.controls()
        row = selected_row(self.folders)
        if row < 0 or not self.remove.isEnabled() or self.binding != self.page.hub.binding(self.device.currentData()):
            return
        self.folders.takeItem(row)
        self.edited()

    def edited(self):
        if not self.content.isChecked():
            with QSignalBlocker(self.ocr):
                self.ocr.setChecked(False)
        self.dirty = True
        self.message.clear()
        self.controls()
        if self.sender() is self.ocr and self.ocr.isChecked():
            self.scroll.ensureWidgetVisible(self.privacy, 0, 0)

    def refresh(self):
        self.page.request(self.device.currentData())

    def refresh_language(self):
        _devices(self.device, self.page.availability, self.device.currentData())
        self.controls()

    def updated(self, role, action, error):
        current = self.device.currentData()
        if not role:
            _devices(self.device, self.page.availability, current)
            if (current != self.device.currentData() or self.binding != self.page.bindings.get(current)
                    or self.page.availability.get(current)):
                for picker in self.findChildren(_Folders):
                    picker.reject()
                self.reload()
            self.controls()
        elif role == current:
            if error:
                if action == "status" and error in ("denied", "unauthorized", "changed"):
                    for picker in self.findChildren(_Folders):
                        picker.reject()
                    self.reload()
                invalid_root = action == "configure" and error in ("invalid", "denied")
                self.message.setText(tr("请检查目录是否可读且互不重叠。") if invalid_root else _error(error))
            elif action == "configure" or (not self.dirty and action != "start"):
                self.reload()
            self.controls()

    @staticmethod
    def _settings(state):
        # A capability or a grant can change across a host upgrade, even at the same revision.
        return (state.get("revision"), tuple(state.get("roots", ())), state.get("content"),
                state.get("ocrEnabled"), state.get("ocrAvailable"), state.get("can_configure"))

    def reload(self):
        role = self.device.currentData()
        state = self.page.states.get(role, {})
        self.binding = self.page.bindings.get(role)
        same_source = getattr(self, "_source", None) == (role, self.binding)
        self._source = (role, self.binding)
        self.loaded = self._settings(state)
        self.stale = False
        self.message.clear()
        self.dirty = False
        self.revision = state.get("revision")
        roots = state.get("roots", [])
        if not same_source or roots != self._paths():
            item = selected_item(self.folders) if same_source else None
            wanted = item.data(Qt.UserRole) if item else None
            scroll = self.folders.verticalScrollBar().value()
            with QSignalBlocker(self.folders):
                self.folders.clear()
                for path in roots:
                    self._insert(path)
                if same_source:
                    self.folders.setCurrentRow(roots.index(wanted) if wanted in roots else -1)
                    self.folders.verticalScrollBar().setValue(scroll)
        with QSignalBlocker(self.content), QSignalBlocker(self.ocr):
            self.content.setChecked(state.get("content", False))
            self.ocr.setChecked(state.get("ocrEnabled", False))
        self.controls()

    def _ocr_help(self, state):
        supported = state and "ocrEnabled" in state
        if not supported:
            note = "来源设备的当前版本不支持图片文字识别。"
        elif not state["ocrAvailable"]:
            note = "来源设备的文字识别功能暂不可用，请检查系统组件和语言包。"
        elif not self.content.isChecked():
            note = "请先开启正文和图片特征索引。"
        else:
            note = "可识别的语言取决于来源设备上安装的语言包。"
        self.ocr.setVisible(bool(state))
        self.ocr_note.setVisible(bool(state))
        self.ocr_note.setText(tr(note))
        self.privacy.setText(tr("索引和识别出的文字保存在来源设备。获准搜索的设备可查看文件路径和匹配片段。" if supported
                                else "索引保存在来源设备。获准搜索的设备可以看到文件路径和匹配的内容片段。"))
        self.ocr.setAccessibleDescription(self.ocr_note.text() + " " + self.privacy.text())

    def controls(self):
        role = self.device.currentData()
        state = self.page.states.get(role)
        busy = self.page.busy.get(role, "")
        reason = self.page.availability.get(role, "offline") or self.page.errors.get(role)
        if reason:
            text = _error(reason)
        elif state:
            text = _describe(state, True)
            if not state["can_configure"]:
                text += " · " + tr("请在来源设备上修改设置。")
        else:
            text = tr("正在读取索引…")
        self.status.setText(text)
        if state and self.loaded != self._settings(state):
            self.stale = True
        editable = bool(state and state["can_configure"] and not reason and not self.stale
                        and busy not in ("scan", "configure"))
        if self.stale:
            self.message.setText(tr("索引设置已变化，请撤销更改后重试。"))
        self.message.setVisible(bool(self.message.text()))
        self.device.setEnabled(not self.dirty and busy not in ("scan", "configure"))
        self.scan.setEnabled(bool(editable and state["roots"] and not state["running"] and not self.dirty and not busy))
        self.content.setEnabled(editable)
        self._ocr_help(state)
        available = bool(state and state.get("ocrAvailable"))
        # A previously granted permission can still be revoked if the reader is missing.
        self.ocr.setEnabled(editable and self.content.isChecked()
                            and (available or state.get("ocrEnabled") is True and self.ocr.isChecked()))
        self.browse.setEnabled(editable and self.folders.count() < 16 and (available or not self.ocr.isChecked()))
        self.remove.setEnabled(editable and selected_row(self.folders) >= 0)
        self.revert.setEnabled(self.dirty and busy != "configure")
        self.save.setEnabled(editable and self.dirty and not busy)

    def _paths(self):
        return [self.folders.item(i).data(Qt.UserRole) for i in range(self.folders.count())]

    def apply(self):
        role = self.device.currentData()
        if self.binding != self.page.hub.binding(role):
            self.page.devices_changed()
            return
        self.controls()
        if not self.save.isEnabled():
            return
        roots = self._paths()
        params = dict(roots=roots, content=self.content.isChecked(), revision=self.revision)
        state = self.page.states[role]
        if "ocrEnabled" in state:
            params["ocrEnabled"] = self.content.isChecked() and self.ocr.isChecked()
            if params["ocrEnabled"] and not state["ocrAvailable"]:
                if not state["ocrEnabled"] or not set(roots).issubset(state["roots"]):
                    return
        self.page.request(role, "configure", params)


class _Hit(QListWidgetItem):
    def __init__(self, role, entry):
        super().__init__()
        self.role, self.entry = role, entry
        self.key = (-entry["mtime"], entry["name"].casefold(), role, entry["path"])
        self.path = display(entry["path"])
        self.setText(display(entry["name"]))
        self.refresh()

    def __lt__(self, other):
        return self.key < other.key

    def refresh(self):
        item = self.entry
        snippet = display(" ".join(item["snippet"][:1024].split()))
        tags = [tr(_TAGS[t]) for t in item["tags"][:16] if t in _TAGS]
        self.match = " · ".join(filter(None, (snippet, " / ".join(tags))))
        self.setData(Qt.UserRole, bool(self.match))
        self.meta = size_text(item["size"]) + " · " + date_text(item["mtime"])
        detail = [role_name(self.role), self.path, tr(_TYPES.get(item["type"], "文件")), size_text(item["size"]),
                  tr("修改时间") + " " + date_text(item["mtime"], True)]
        if item.get("created") is not None:
            detail.append(tr("创建时间") + " " + date_text(item["created"], True))
        if self.match:
            detail.append(self.match)
        self.setToolTip(" · ".join(detail))
        self.setData(Qt.AccessibleTextRole, self.toolTip())


class _Rows(QStyledItemDelegate):
    def sizeHint(self, option, index):
        lines = 3 if index.data(Qt.UserRole) else 2
        return QSize(1, (option.fontMetrics.height() + 3) * lines + 12)

    def paint(self, painter, option, index):
        item = self.parent().item(index.row())
        if not isinstance(item, _Hit):
            return
        rect = option.rect
        painter.save()
        painter.setClipRect(rect)
        painter.setRenderHint(QPainter.Antialiasing)
        if option.state & (QStyle.State_Selected | QStyle.State_MouseOver | QStyle.State_HasFocus):
            painter.setPen(QColor(color("focus")) if option.state & QStyle.State_HasFocus else Qt.NoPen)
            painter.setBrush(QColor(color("active" if option.state & QStyle.State_Selected else "hover")))
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 8, 8)
        line = option.fontMetrics.height() + 3
        glyph = {"image": "image", "audio": "play", "video": "play", "code": "code",
                 "archive": "archive"}.get(item.entry["type"], "paper")
        area = QRect(rect.x() + 9, rect.y() + 6 + (line - 18) // 2, 18, 18)
        icon(glyph, 18, "accent").paint(painter, QStyle.visualRect(option.direction, rect, area))
        region = QRect(rect.x() + 35, rect.y() + 6, max(1, rect.width() - 45), line)
        for number, (left, right) in enumerate(((item.text(), role_name(item.role)), (item.path, item.meta),
                                                (item.match, ""))):
            if not left:
                continue
            width = min(option.fontMetrics.horizontalAdvance(right) + 2, region.width() // 2) if right else 0
            if width:
                box = region.adjusted(region.width() - width, 0, 0, 0)
                painter.setPen(QColor(color("muted")))
                painter.drawText(QStyle.visualRect(option.direction, rect, box),
                                 QStyle.visualAlignment(option.direction, Qt.AlignRight | Qt.AlignVCenter),
                                 option.fontMetrics.elidedText(right, Qt.ElideRight, width))
            main = region.adjusted(0, 0, -width - (12 if width else 0), 0)
            painter.setPen(QColor(color(("fg", "muted", "accent")[number])))
            painter.drawText(QStyle.visualRect(option.direction, rect, main),
                             QStyle.visualAlignment(option.direction, Qt.AlignLeft | Qt.AlignVCenter),
                             option.fontMetrics.elidedText(left, Qt.ElideRight if number == 2 else Qt.ElideMiddle,
                                                           max(1, main.width())))
            region.translate(0, line)
        painter.restore()


class _Results(QListWidget):
    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.setMouseTracking(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setProperty("wrapItemTips", True)
        self.setItemDelegate(_Rows(self))
        bind(self, "accessibleName", "搜索结果")
        self.itemActivated.connect(self._activate)

    def _activate(self, item):
        if item and item is selected_item(self):
            self.page.act("preview")

    def contextMenuEvent(self, event):
        if event.reason() == event.Reason.Keyboard:
            item = selected_item(self)
            if not item:
                return
            point = self.visualItemRect(item).center()
        else:
            point = event.pos()
            item = self.itemAt(point)
            if not item:
                return
            self.setCurrentItem(item)
            if item is not selected_item(self):
                return
        target = QPersistentModelIndex(self.indexFromItem(item))

        def choose(key):
            if target.isValid() and target == self.indexFromItem(selected_item(self)):
                self.page.act(key)

        menu = QMenu(self)
        menu.setAttribute(Qt.WA_DeleteOnClose)
        for key, (glyph, title) in _ACTIONS.items():
            if self.page.actions[key].isHidden():
                continue
            action = menu.addAction(icon(glyph), tr(title))
            action.setEnabled(self.page.actions[key].isEnabled())
            action.triggered.connect(lambda checked=False, k=key: choose(k))
        menu.popup(self.viewport().mapToGlobal(point))

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.Copy):
            key = "copy"
        elif not (event.modifiers() & ~Qt.KeypadModifier) and event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            key = "preview"
        else:
            return super().keyPressEvent(event)
        if not event.isAutoRepeat():
            self.page.act(key)
        event.accept()


class Page(QWidget):
    updated = Signal(str, str, str)

    def __init__(self, hub, parent=None):
        super().__init__(parent)
        self.hub, self.preferred = hub, hub.role
        self.closed = False
        self.availability, self.busy, self.states, self.errors = {}, {}, {}, {}
        self.bindings, self.inflight = {}, set()
        self.tickets = {}
        self.filters = {}
        box = QVBoxLayout(self)
        box.setSpacing(9)
        top = QHBoxLayout()
        self.query = _input("搜索文件", "例如，上个月做的黑色背景的产品介绍 PPT")
        self.query.addAction(icon("search", 16, "muted"), QLineEdit.LeadingPosition)
        self.query.returnPressed.connect(self.search)
        self.submit = _Action("search", "搜索", self.search, primary=True)
        top.addWidget(self.query, 1)
        top.addWidget(self.submit)
        box.addLayout(top)

        bar = QHBoxLayout()
        self.device, self.kind = _combo("设备"), _combo("文件类型")
        self.advanced = _Action("compact", "筛选条件", lambda: _Filters(self).open())
        self.reset = _tool("x", "清除筛选条件", self.clear_filters)
        self.manage = _Action("gear", "管理索引", lambda: _Settings(self).open())
        bar.addWidget(self.device, 2)
        bar.addWidget(self.kind, 2)
        bar.addWidget(self.advanced)
        bar.addWidget(self.reset)
        bar.addWidget(self.manage)
        box.addLayout(bar)
        self.status = _label()
        box.addWidget(self.status)
        self.empty = _label()
        self.empty.setAlignment(Qt.AlignCenter)
        box.addWidget(self.empty, 1)
        self.list = _Results(self)
        box.addWidget(self.list, 1)
        self.footer = QWidget()
        row = QHBoxLayout(self.footer)
        row.setContentsMargins(0, 0, 0, 0)
        self.actions = {}
        for key, (glyph, title) in _ACTIONS.items():
            button = _Action(glyph, title, lambda k=key: self.act(k), selection=self.list)
            self.actions[key] = button
            row.addWidget(button)
        row.addStretch()
        self.more = _Action("down", "加载更多", self.load_more)
        row.addWidget(self.more)
        box.addWidget(self.footer)

        self.poll = QTimer(self, interval=_SCAN_POLL)
        self.poll.timeout.connect(self.poll_running)
        self.shortcut = QShortcut(QKeySequence.Find, self)
        self.shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.shortcut.activated.connect(self.focus_query)
        self.query.textChanged.connect(self.invalidate)
        self.device.currentIndexChanged.connect(self.invalidate)
        self.kind.currentIndexChanged.connect(self.invalidate)
        bind_selection(self.list, self._selected, guard_click=True)
        self.hub.changed.connect(self.devices_changed)
        self.invalidate()
        self.devices_changed()
        self.refresh_language()

    def focus_query(self):
        self.query.setFocus(Qt.ShortcutFocusReason)
        self.query.selectAll()

    def showEvent(self, event):
        super().showEvent(event)
        if not self.closed:
            self.devices_changed()
            for role in self.availability:
                self.request(role)

    def hideEvent(self, event):
        self.poll.stop()
        super().hideEvent(event)

    def select(self, role):
        # The resource shell supplies a preferred device for configuration. Search stays global.
        self.preferred = role if role in ROLES else self.hub.role
        self.devices_changed()
        self.focus_query()

    def devices_changed(self):
        if self.closed:
            return
        roles = self.hub.roles()
        bindings = {r: self.hub.binding(r) for r in roles if r in ROLES}
        availability = {r: "offline" if not roles[r] or not bindings[r] else
                        "" if "index" in self.hub.features(r) else "unsupported" for r in bindings}
        if self.availability == availability and self.bindings == bindings:
            self.selection()
            return
        previous, previous_bindings = self.availability, self.bindings
        self.availability, self.bindings = availability, bindings
        for role in ROLES:
            if previous.get(role) != availability.get(role) or previous_bindings.get(role) != bindings.get(role):
                for values in (self.states, self.errors, self.busy, self.tickets):
                    values.pop(role, None)
                self.discard(role)
        _devices(self.device, availability, self.device.currentData() or "", True)
        self.render()
        self.updated.emit("", "", "")
        if self.isVisible():
            for role in availability:
                if role not in self.states:
                    self.request(role)

    def poll_running(self):
        if self.closed or not self.isVisible():
            return
        for role, state in list(self.states.items()):
            if state["running"] or (self.poll.interval() == _IDLE_POLL and self._watch(role)):
                self.request(role)

    def _watch(self, role):
        # An existing, visible search can follow an index refresh. Never
        # send it to a device that appeared later or whose grant changed.
        return (self.isVisible() and role in self.targets and role not in self.failures
                and bool(self.states.get(role, {}).get("roots")))

    def request(self, role, action="status", params=None):
        if self.closed or self.availability.get(role, "offline"):
            return
        if self.hub.binding(role) != self.bindings.get(role):
            self.devices_changed()
            return
        if role in self.busy and (action == "status" or self.busy[role] != "status"):
            return
        ticket = self.tickets[role] = object()
        self.busy[role] = action
        call = self.hub.call
        self.updated.emit(role, "start", "")
        self.render()

        def finish(value=None, error=""):
            if self.closed or self.tickets.get(role) is not ticket:
                return
            if self.hub.binding(role) != self.bindings.get(role):
                self.devices_changed()
                return
            self.busy.pop(role, None)
            old = self.states.get(role)
            if value:
                self.states[role] = value
                self.errors.pop(role, None)
            elif action == "status":
                self.states.pop(role, None)
                self.errors[role] = error
            if (not value and action == "status") or (value and old and any(
                    old.get(key) != value.get(key) for key in ("revision", "roots", "content", "ocrEnabled"))):
                self.discard(role, error or "changed")
            elif value and old and role in self.targets:
                # The new timestamp can arrive just before the worker goes
                # idle, or while the page is hidden. Wait for both signals.
                if old["running"] or value["last_scan"] != old["last_scan"]:
                    self.pending_refresh.add(role)
                if (role in self.pending_refresh and not value["running"] and not value["error"]
                        and value["last_scan"] and self._watch(role)):
                    self.refresh_results(role)
            self.updated.emit(role, action, error)
            self.render()
            if error and action != "status":
                self.hub.notify(_error(error))
                self.request(role)

        self.hub.submit(self, lambda: _state(call, role, action, params or {}), finish,
                        lambda error: finish(error=error))

    def clear_filters(self):
        self.filters.clear()
        with QSignalBlocker(self.device), QSignalBlocker(self.kind):
            self.device.setCurrentIndex(0)
            self.kind.setCurrentIndex(0)
        self.invalidate()
        self.query.setFocus()

    def invalidate(self):
        self.lookups, self.restore = {}, None
        self.pending_refresh = set()
        self._initial_selection = True
        self.targets, self.waiting, self.seen = [], set(), set()
        self.params, self.cursors, self.failures = {}, {}, {}
        self.notice = ""
        with QSignalBlocker(self.list):
            self.list.clear()
        self.render()

    def discard(self, role, reason="changed"):
        """Drop results from a revoked or reconfigured device without losing other hits."""
        if role not in self.targets:
            return
        self.lookups.pop(role, None)
        self.pending_refresh.discard(role)
        if self.restore and self.restore[0] == role:
            self.restore = None
        self.waiting.discard(role)
        self.cursors.pop(role, None)
        self.failures[role] = reason
        with QSignalBlocker(self.list):
            current = selected_item(self.list)
            if not current or current.role == role:
                self.list.setCurrentRow(-1)
            for row in reversed(range(self.list.count())):
                item = self.list.item(row)
                if item.role == role:
                    self.seen.discard((role, item.entry["path"]))
                    self.list.takeItem(row)

    def refresh_results(self, role):
        """Replace one host's first page, invalidating its old cursor and in-flight response."""
        current = selected_item(self.list)
        keep = None
        if current and current.role == role:
            keep = role, current.entry["path"], current.entry["version"]
        self.discard(role)
        if keep:
            self.restore = keep
        self.failures.pop(role, None)
        self.cursors[role] = ""
        self.waiting.add(role)
        self.lookup(role)

    def search(self):
        if self.closed:
            return
        self.devices_changed()
        self.invalidate()
        try:
            scope, query = _scope(self.query.text().strip(), self.hub.role, self.device.currentData())
        except ValueError:
            self.notice = "设备条件冲突，请只指定一台设备或改为所有设备。"
            self.render()
            return
        self.targets = [scope] if scope else list(self.availability)
        self.params = {"query": query, "type": self.kind.currentData() or "all", "limit": 50}
        for key, value in self.filters.items():
            if isinstance(value, QDate):
                # Exclusive end at the next local midnight, including across DST changes.
                day = value.addDays(1) if key.endswith("_to") else value
                value = day.startOfDay().toSecsSinceEpoch()
            self.params[key] = value
        for role in self.targets:
            if not self.availability.get(role, "offline"):
                self.cursors[role] = ""
                if role not in self.states or role in self.errors:
                    self.request(role)
        self.load_more()

    def load_more(self):
        if self.closed or self.waiting:
            return
        self.waiting = set(self.cursors)
        for role in list(self.cursors):
            self.lookup(role)
        self.render()

    def lookup(self, role):
        # Bound rapid repeated searches to one live request and the latest intent per device.
        if role in self.inflight or role not in self.waiting:
            return
        if self.hub.binding(role) != self.bindings.get(role):
            self.devices_changed()
            return
        self.inflight.add(role)
        ticket = self.lookups[role] = object()
        call = self.hub.call
        params = dict(self.params, cursor=self.cursors[role])
        self.hub.submit(self, lambda: _find(call, role, params),
                        lambda result: self.received(ticket, role, result),
                        lambda code: self.received(ticket, role, None, code))

    def received(self, ticket, role, result, code=""):
        self.inflight.discard(role)
        if self.closed or role not in self.waiting:
            return
        if self.lookups.get(role) is not ticket:
            self.lookup(role)
            return
        if self.hub.binding(role) != self.bindings.get(role):
            self.devices_changed()
            return
        self.waiting.remove(role)
        self.cursors.pop(role, None)
        if code:
            self.failures[role] = code
        else:
            # A newly arrived device page can sort ahead of the visible rows.
            top = self.list.itemAt(1, 1) if self.list.verticalScrollBar().value() else None
            selected = None
            for item in result["items"]:
                key = role, item["path"]
                if key not in self.seen:
                    self.seen.add(key)
                    hit = _Hit(role, item)
                    self.list.addItem(hit)
                    if self.restore == (*key, item["version"]):
                        selected = hit
            if result["next"]:
                self.cursors[role] = result["next"]
            self.list.sortItems()
            if selected is not None:
                self.list.setCurrentItem(selected)
            if top:
                self.list.scrollToItem(top, QListWidget.PositionAtTop)
        if self.restore and self.restore[0] == role:
            self.restore = None
        if not self.waiting and self.list.count() and self._initial_selection:
            self.list.setCurrentRow(0)
        self.render()

    def render(self):
        if self.closed:
            return
        filtered = len(self.filters)
        self.advanced.setText(tr("筛选条件") + (f" ({filtered})" if filtered else ""))
        self.advanced.setAccessibleName(self.advanced.text())
        criteria = []
        for field, title in (("name", "文件名"), ("content", "文件内容"), ("tags", "图片特征")):
            if field in self.filters:
                criteria.append(tr(title) + " · " + display(self.filters[field]))
        for field, title in (("created", "创建时间"), ("modified", "修改时间")):
            for suffix, caption in (("_from", "从"), ("_to", "至")):
                day = self.filters.get(field + suffix)
                if day:
                    criteria.append(" · ".join((tr(title), tr(caption), day.toString(Qt.ISODate))))
        self.advanced.setToolTip("\n".join(criteria) or tr("筛选条件"))
        self.reset.setVisible(bool(filtered or self.device.currentData() or self.kind.currentIndex() > 0))
        scope = self.device.currentData()
        selected = self.targets or ([scope] if scope else list(self.availability))
        summary = []
        for role in selected:
            error = self.availability.get(role, "offline") or self.failures.get(role) or self.errors.get(role)
            if error:
                value = _error(error)
            elif role in self.waiting:
                value = tr("正在搜索…")
            elif role in self.states:
                value = _describe(self.states[role])
            else:
                value = tr("正在读取索引…")
            summary.append(role_name(role) + " · " + value)
        if self.list.count():
            summary.insert(0, tr("已显示 {} 项", self.list.count()))
        self.status.setText("    ".join(summary))
        self.manage.setEnabled(bool(self.availability))
        if self.notice:
            message = tr(self.notice)
        elif self.waiting:
            message = tr("正在搜索…")
        elif self.cursors:
            message = tr("加载更多")
        elif not any(not self.availability.get(r, "offline") for r in selected):
            message = tr("没有支持搜索的在线设备。请检查连接和设备权限。")
        elif any(self.failures.get(r) or self.errors.get(r) for r in selected):
            message = tr("部分设备未能返回结果。请检查连接和设备权限后重试。")
        elif any(r in self.busy and r not in self.states for r in selected):
            message = tr("正在读取索引…")
        elif not any(self.states.get(r, {}).get("roots") for r in selected):
            message = tr("在“管理索引”中添加文件夹，扫描完成后即可搜索。")
        elif self.targets and any(self.states.get(r, {}).get("running") for r in selected):
            message = tr("正在更新索引，扫描完成后会自动刷新搜索结果。")
        elif self.targets and not any(self.states.get(r, {}).get("content") for r in selected):
            message = tr("没有找到匹配的文件。当前仅索引文件名。要搜索正文或幻灯片背景，请在来源设备上开启内容索引。")
        elif self.targets:
            message = tr("没有找到匹配的文件。请尝试其他关键词，或检查索引目录和筛选条件。")
        else:
            message = tr("输入文件名或描述。留空搜索可查看最近修改的文件。")
        self.empty.setText(message)
        self.empty.setVisible(not self.list.count())
        self.list.setVisible(bool(self.list.count()))
        self.footer.setVisible(bool(self.list.count() or self.cursors and not self.waiting))
        self.more.setVisible(bool(self.cursors and not self.waiting))
        running = any(state["running"] for state in self.states.values())
        if self.isVisible() and (running or any(self._watch(role) for role in self.targets)):
            interval = _SCAN_POLL if running else _IDLE_POLL
            if not self.poll.isActive() or self.poll.interval() != interval:
                self.poll.start(interval)
        else:
            self.poll.stop()
        self.selection()

    def _selected(self):
        # Later pages must not replace a cleared or revoked selection.
        self.restore = None
        self._initial_selection = False
        self.selection()

    def selection(self):
        item = selected_item(self.list)
        ready = bool(item and not self.availability.get(item.role, "offline")
                     and self.bindings.get(item.role) == self.hub.binding(item.role)
                     and {"files", "index"}.issubset(self.hub.features(item.role)))
        # The service has no login desktop. Its private X11 viewer is a
        # separate process, so offer only the Jarvis location on the server.
        server = item is not None and item.role == "server"
        self.actions["reveal"].setVisible(not server)
        for key, button in self.actions.items():
            button.setEnabled(ready and not (server and key == "reveal"))
        return item if ready else None

    def _locate_server(self, item):
        path, version = item.entry["path"], item.entry["version"]
        binding, call = self.bindings["server"], self.hub.call

        def check():
            current = validate_entry(call("server", "files.stat", {"path": path})[0])
            if current["kind"] != "file" or current["path"] != path or current["version"] != version:
                raise ResourceError("changed")

        def finish(error=None):
            if (self.closed or not self.isVisible() or binding != self.hub.binding("server")
                    or self.selection() is not item):
                return
            if error:
                self.hub.notify(_error(error))
            else:
                self.hub.browse("server", path)

        self.hub.submit(self, check, finish, finish)

    def act(self, action):
        if self.closed:
            return
        item = self.selection()
        if item and item.role == "server" and action == "reveal":
            action = "browse"
        if not item or not self.actions[action].isEnabled():
            return
        role, path = item.role, item.entry["path"]
        if action == "preview":
            self.hub.preview(role, path)
        elif action == "browse" and role == "server":
            self._locate_server(item)
        elif action == "browse":
            self.hub.browse(role, path)
        elif action == "copy":
            self.hub.copy_paths(role, [path], versions={path: item.entry["version"]})
        elif action == "attach":
            self.hub.attach(role, [path], version=item.entry["version"])
        elif action == "reveal":
            # A normal file must never be launched as a program. Reveal through the versioned host.
            params = dict(path=path, version=item.entry["version"])
            call = self.hub.call
            self.hub.submit(self, lambda: call(role, "files.reveal", params), lambda _: None,
                            lambda code: None if self.closed else self.hub.notify(_error(code)))

    def refresh_language(self):
        if self.closed:
            return
        for widget in self.findChildren(QWidget):
            for field, source in getattr(widget, "_jarvis_labels", {}).items():
                bind(widget, field, source)
        for dialog in self.findChildren(QDialog):
            if isinstance(dialog, (_Filters, _Settings, _Folders)):
                dialog.refresh_language()
        _devices(self.device, self.availability, self.device.currentData() or "", True)
        with QSignalBlocker(self.kind):
            current = self.kind.currentData() or "all"
            self.kind.clear()
            for key, title in _TYPES.items():
                self.kind.addItem(tr(title), key)
            self.kind.setCurrentIndex(self.kind.findData(current))
            self.kind.setToolTip(self.kind.currentText())
        for i in range(self.list.count()):
            self.list.item(i).refresh()
        self.render()
        self.list.viewport().update()

    def shutdown(self):
        self.closed = True
        self.poll.stop()
        self.invalidate()
        self.states.clear()
        self.tickets.clear()
        for dialog in self.findChildren(QDialog):
            dialog.reject()
