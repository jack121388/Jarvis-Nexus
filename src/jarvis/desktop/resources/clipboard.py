"""Native controls for opt-in clipboard sharing and the local, ephemeral history."""
from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QPlainTextEdit, QPushButton, QSizePolicy, QSplitter, QStackedWidget, QStyle,
    QStyleOptionButton, QStylePainter, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from .._selection import bind_selection, selected_item
from ..design import MenuFilter, confirm_action, icon, tool
from ..i18n import tr
from .browser_data import display
from .browser_view import size_text
from .labels import choice_size, error_text, role_name


_KINDS = {"text": "文本", "html": "富文本", "image": "图片", "files": "文件"}
_ICONS = {"text": "paper", "html": "code", "image": "image", "files": "files"}
_MODES = ("关闭同步", "手动同步", "自动同步")


def _label(*, muted=False, heading=False):
    label = QLabel()
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setProperty("muted", muted)
    label.setProperty("heading", heading)
    label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    return label


def _name(widget, title):
    widget.setAccessibleName(title)
    widget.setToolTip(title)


class _Choice(QComboBox):
    def __init__(self):
        super().__init__()
        self.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.setMaximumWidth(215)
        self.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)

    def sizeHint(self):
        return choice_size(self, super().sizeHint())

    def minimumSizeHint(self):
        return self.sizeHint()

    # A stray scroll should never grant a permission or change the recipient.
    def wheelEvent(self, event):
        event.ignore()


class _Action(QPushButton):
    """Retain the action name for keyboard and screen reader users at narrow widths."""

    def __init__(self, glyph, callback, *, primary=False):
        super().__init__()
        self.setProperty("primary", primary)
        self.setIcon(icon(glyph, 16, "bg" if primary else "fg"))
        self.setIconSize(QSize(16, 16))
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAutoDefault(False)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.clicked.connect(lambda: callback())

    def caption(self, text):
        _name(self, text)
        self.setText(text.replace("&", "&&"))

    def minimumSizeHint(self):
        return QSize(42, self.sizeHint().height())

    def paintEvent(self, event):
        if self.width() >= self.sizeHint().width():
            return super().paintEvent(event)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        room = self.width() - 48
        option.text = self.fontMetrics().elidedText(option.text, Qt.ElideRight, room) if room > 40 else ""
        with QStylePainter(self) as painter:
            painter.drawControl(QStyle.CE_PushButton, option)


class Page(QWidget):
    """All clipboard I/O, filtering and transfer checks belong to the hub's bridge."""

    def __init__(self, hub, parent=None):
        super().__init__(parent)
        self.hub, self.bridge = hub, hub.clipboard
        self._check_cleanup = QTimer(self, interval=5500, singleShot=True)
        self._check_cleanup.timeout.connect(self._refresh)
        self._closed = self._reading = False
        self._records = {}
        self._shown = None
        self._state = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        bar = QHBoxLayout()
        self.target, self.mode = _Choice(), _Choice()
        self.target.currentIndexChanged.connect(self._refresh)
        self.mode.activated.connect(self._configure)
        self.pause = tool("pause", "", self._pause)
        self.read = _Action("download", self._read)
        self.send_now = _Action("send", self._send_now, primary=True)
        bar.addWidget(self.target)
        bar.addWidget(self.mode)
        bar.addWidget(self.pause)
        bar.addStretch()
        bar.addWidget(self.read)
        bar.addWidget(self.send_now)
        layout.addLayout(bar)
        self.status = _label(muted=True)
        layout.addWidget(self.status)

        self.history = QListWidget()
        self.history.setUniformItemSizes(True)
        self.history.setTextElideMode(Qt.ElideRight)
        self.history.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.history.setIconSize(QSize(20, 20))
        self.history.setMinimumWidth(145)
        bind_selection(self.history, self._preview)
        self.query = MenuFilter(self.history)
        self.query.addAction(icon("search", 16, "muted"), QLineEdit.LeadingPosition)
        self.query.setClearButtonEnabled(True)
        self.query.setMaxLength(200)
        self.query.textChanged.connect(self._filter)
        self.query.returnPressed.connect(self.history.setFocus)
        self.heading = _label(heading=True)
        self.clear = _Action("trash", self._clear)
        self.clear.setMaximumWidth(180)
        header = QHBoxLayout()
        header.addWidget(self.heading, 1)
        header.addWidget(self.query, 1)
        header.addWidget(self.clear)
        layout.addLayout(header)

        self.body = QStackedWidget()
        layout.addWidget(self.body, 1)
        self.empty = _label(muted=True)
        self.empty.setAlignment(Qt.AlignCenter)
        self.body.addWidget(self.empty)
        self.split = QSplitter(Qt.Horizontal)
        self.split.setContentsMargins(1, 0, 1, 0)
        self.split.setChildrenCollapsible(False)
        self.body.addWidget(self.split)
        self.split.addWidget(self.history)
        detail = QWidget()
        detail.setMinimumWidth(195)
        self.split.addWidget(detail)
        self.split.setSizes([340, 520])
        pane = QVBoxLayout(detail)
        pane.setContentsMargins(10, 0, 10, 0)
        title = QHBoxLayout()
        self.info = _label(muted=True)
        self.remove = tool("trash", "", self._remove)
        title.addWidget(self.info, 1)
        title.addWidget(self.remove)
        pane.addLayout(title)
        self.text = QPlainTextEdit(readOnly=True)
        self.text.setAcceptDrops(False)
        # The bridge tags copies to keep them from being automatically re-sent.
        self.text.setTextInteractionFlags(Qt.NoTextInteraction)
        self.text.setContextMenuPolicy(Qt.NoContextMenu)
        self.text.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.image = _label()
        self.image.setAlignment(Qt.AlignCenter)
        self.image.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        pane.addWidget(self.text, 1)
        pane.addWidget(self.image, 1)
        actions = QHBoxLayout()
        self.copy = _Action("copy", self._copy)
        self.download = _Action("download", self._download)
        self.send = _Action("send", self._send)
        actions.addWidget(self.copy)
        actions.addWidget(self.download)
        actions.addWidget(self.send)
        actions.addStretch()
        pane.addLayout(actions)

        footer = QHBoxLayout()
        self.privacy = tool("shield", "", self._privacy)
        self.note = _label(muted=True)
        footer.addWidget(self.privacy)
        footer.addWidget(self.note, 1)
        layout.addLayout(footer)
        find = QShortcut(QKeySequence.Find, self, context=Qt.WidgetWithChildrenShortcut)
        find.activated.connect(self.query.setFocus)
        find.activated.connect(self.query.selectAll)
        for key, action in ((QKeySequence.Copy, self._copy), (QKeySequence.Delete, self._remove)):
            shortcut = QShortcut(key, self.history, action, context=Qt.WidgetShortcut)
            shortcut.setAutoRepeat(False)

        self.refresh_language()
        hub.changed.connect(self._refresh)
        self.bridge.changed.connect(self._refresh)

    def refresh_language(self):
        if self._closed:
            return
        role = self.target.currentData()
        with QSignalBlocker(self.target), QSignalBlocker(self.mode):
            self.target.clear()
            for key in ("windows", "mac", "server"):
                if key != self.hub.role:
                    self.target.addItem(icon(key, 16), role_name(key), key)
            self.target.setCurrentIndex(max(0, self.target.findData(role)))
            self.mode.clear()
            self.mode.addItems([tr(text) for text in _MODES])
        _name(self.target, tr("目标设备"))
        _name(self.mode, tr("此设备的剪贴板同步方式"))
        self.read.caption(tr("读取本机剪贴板"))
        self.send_now.caption(tr("发送当前内容"))
        self.copy.caption(tr("复制到本机"))
        self.download.caption(tr("下载到本机…"))
        self.heading.setText(tr("剪贴板历史"))
        self.query.setPlaceholderText(tr("搜索历史记录"))
        self.query.setAccessibleName(self.query.placeholderText())
        self.history.setAccessibleName(self.heading.text())
        self.text.setAccessibleName(tr("内容预览"))
        _name(self.remove, tr("删除所选记录"))
        self.clear.caption(tr("清空历史记录"))
        _name(self.privacy, tr("敏感内容过滤与隐私"))
        self.note.setText(tr("已开启敏感内容过滤。历史记录仅保留在本机内存中，最长 30 分钟。"))
        self._shown = ""
        self._refresh(rebuild=True)

    def select(self, role):
        if self._closed:
            return
        if role:
            self.target.setCurrentIndex(max(0, self.target.findData(role)))
        self._refresh()

    def _refresh(self, *_args, rebuild=False):
        if self._closed:
            return
        role = self.target.currentData()
        state = self.bridge.settings(role)
        if self._state and self._state.get("identity") != state["identity"]:
            self.mode.hidePopup()
            self.send.setDown(False)
            self.send_now.setDown(False)
        self._state = state
        online, enabled = state["online"], state["enabled"]
        paused, busy = self.bridge.paused(), self.bridge.busy()
        self.mode.setCurrentIndex(2 if state["automatic"] else int(enabled))
        for choice in (self.mode, self.target):
            choice.setToolTip(choice.accessibleName() + " · " + choice.currentText())
        self.mode.setEnabled(enabled or state["supported"] and online)
        for index in (1, 2):
            self.mode.model().item(index).setEnabled(online)
        self.pause.setIcon(icon("play" if paused else "pause"))
        _name(self.pause, tr("恢复剪贴板") if paused else tr("暂停剪贴板"))
        self.read.setEnabled(not paused and not busy)
        self.send_now.setEnabled(self.read.isEnabled() and enabled and online)
        self.send.caption(tr("发送给 {}", role_name(role)))
        if state["supported"] and not enabled and self.bridge.service.legacy_pending():
            # The bridge retries file cleanup independently of page visibility.
            status = tr("当前版本已关闭剪贴板同步。旧授权可能尚未清除。请重启 Jarvis 重试，提示消失前请勿使用旧版。")
            if not self._check_cleanup.isActive():
                self._check_cleanup.start()
        elif paused:
            status = tr("已暂停读取和同步，重启应用后恢复。")
        elif busy:
            status = tr("正在处理剪贴板内容…")
        elif not state["supported"]:
            status = tr("仅支持在 Windows 和 Mac 之间同步剪贴板。")
        elif role not in self.hub.roles():
            status = tr("请先在“设备与权限”中配对另一台电脑。")
        elif not online:
            status = tr("目标设备离线或暂时无法使用剪贴板同步。")
        elif not enabled:
            status = tr("在两台电脑上分别开启同步，即可发送文本、富文本、图片和文件。")
        elif state["automatic"]:
            status = tr("两端都选择自动同步后，会发送新复制的内容。复制敏感内容前请暂停。")
        else:
            status = tr("仅在你操作时读取本机剪贴板。收到的内容可从历史记录复制到本机。")
        self.status.setText(status)
        records = {entry["id"]: entry for entry in self.bridge.history()}
        self.clear.setEnabled(bool(records))
        self.query.setEnabled(not paused)
        if paused:
            records = {}
            with QSignalBlocker(self.query):
                self.query.setText("")
        # Follow an explicit read, but don't steal the user's selection on background updates.
        recent = False
        if self._reading and not busy:
            self._reading = False
            first = next(iter(records), None)
            if first and first not in self._records and records[first]["source"] == self.hub.role:
                recent = True
                with QSignalBlocker(self.query):
                    self.query.clear()
        if rebuild or list(records) != list(self._records):
            self._records = records
            self._filter(recent=recent)
        else:
            self._preview()

    def _key(self):
        item = selected_item(self.history)
        return item.data(Qt.UserRole) if item else None

    def _filter(self, text=None, *, recent=False):
        selected = None if recent else self._key()
        query = self.query.text().strip().casefold()
        with QSignalBlocker(self.history):
            keep_empty = text is None and not recent and self.history.count() and selected is None
            row = -1 if keep_empty else 0
            self.history.clear()
            for key, entry in self._records.items():
                kind, source = entry["kind"], entry["source"]
                origin = tr("本机") if source == self.hub.role else role_name(source)
                stamp = datetime.fromtimestamp(entry["at"]).strftime("%H:%M:%S")
                heading = " · ".join((origin, tr(_KINDS[kind]), stamp))
                preview = display(" ".join(entry["preview"].split()))
                if kind == "image":
                    preview = f'{entry["width"]} × {entry["height"]}'
                if query and query not in "\n".join([heading, preview, *entry["paths"]]).casefold():
                    continue
                if key == selected:
                    row = self.history.count()
                item = QListWidgetItem(icon(_ICONS[kind], 20, "accent"), heading + "\n" + preview)
                # Fit both lines to the viewport even when a preview is an unbroken URL.
                item.setSizeHint(QSize(1, 2 * self.history.fontMetrics().lineSpacing() + 12))
                item.setData(Qt.UserRole, key)
                self.history.addItem(item)
            if self.history.count():
                self.history.setCurrentRow(row)
        self._preview()

    def _preview(self, *_args):
        key = self._key()
        entry = self._records.get(key)
        self.body.setCurrentWidget(self.split if self.history.count() else self.empty)
        self.remove.setEnabled(bool(entry))
        if not self.history.count():
            if self.bridge.paused():
                self.empty.setText(tr("剪贴板已暂停"))
            elif self.query.text().strip():
                self.empty.setText(tr("无匹配"))
            else:
                self.empty.setText(tr("暂无记录。读取本机剪贴板，或从另一台电脑发送内容。"))
        local = bool(entry and entry["source"] == self.hub.role)
        files = bool(entry and entry["kind"] == "files")
        remote_files = files and not local
        self.copy.setVisible(not remote_files)
        self.copy.setEnabled(bool(entry and not remote_files and self.read.isEnabled()))
        self.download.setVisible(remote_files)
        self.download.setEnabled(bool(remote_files and self.read.isEnabled()
                                      and self.bridge.settings(entry["source"])["online"]))
        self.send.setVisible(local)
        self.send.setEnabled(local and self.send_now.isEnabled())
        if self._shown == key:
            return
        for button in (self.remove, self.send, self.copy, self.download):
            button.setDown(False)
        self._shown = key
        self.text.clear()
        self.image.clear()
        self.image.setAccessibleName("")
        self.info.clear()
        if not entry:
            return
        kind = entry["kind"]
        self.text.setVisible(kind != "image")
        self.image.setVisible(kind == "image")
        self.text.setLineWrapMode(QPlainTextEdit.NoWrap if files else QPlainTextEdit.WidgetWidth)
        if files:
            self.info.setText(" · ".join((tr("{} 个文件", entry["count"]), size_text(entry["size"]))))
            self.text.setPlainText("\n".join(display(path) for path in entry["paths"]))
        else:
            self.info.setText(" · ".join((tr("内容预览"), tr(_KINDS[kind]), size_text(entry["size"]))))
            if kind == "image":
                image = self.bridge.thumbnail(key)
                self.image.setAccessibleName(f'{entry["width"]} × {entry["height"]}')
                if image and not image.isNull():
                    self.image.setPixmap(QPixmap.fromImage(image))
                else:
                    self.image.setText(tr("无法预览图片"))
            else:
                self.text.setPlainText(entry["preview"])

    def _configure(self, index):
        role, previous = self.target.currentData(), self._state
        old = 2 if previous["automatic"] else int(previous["enabled"])
        self.mode.setCurrentIndex(old)
        if index == old:
            return
        if index == 2:
            if not confirm_action(self, tr("自动同步"), tr("与 {} 自动同步剪贴板？", role_name(role)),
                                  tr("开启自动同步"), detail=tr(
                                      "新复制的内容会自动发送，收到的文本和图片会替换本机剪贴板。"
                                      "文件只发送路径、大小和版本信息，下载前需选择目录。过滤可能遗漏敏感内容。")):
                return
        elif index == 0 and self.bridge.history():
            if not confirm_action(self, tr("关闭同步"), tr("关闭与 {} 的同步并清空本机剪贴板历史记录？", role_name(role)),
                                  tr("关闭同步")):
                return
        if self._closed:
            return
        if self.target.currentData() == role and self.bridge.settings(role) == previous:
            self.bridge.configure(role, index != 0, index == 2)
        else:
            self.hub.notify(tr("设备状态已变化，请重试。"))
        self._refresh()

    def _pause(self):
        self.bridge.pause(not self.bridge.paused())

    def _read(self):
        self._reading = True
        self.bridge.capture()
        if not self.bridge.busy():
            self._reading = False

    def _send_now(self):
        self.bridge.capture(self.target.currentData())

    def _preview_key(self):
        key = self._key()
        return key if key == self._shown else None

    def _send(self):
        key = self._preview_key()
        if key and self.send.isEnabled():
            self.bridge.send(key, self.target.currentData())

    def _copy(self):
        key = self._preview_key()
        if key and self.copy.isEnabled():
            self.bridge.copy(key)

    def _download(self):
        key = self._preview_key()
        if key and self.download.isEnabled():
            directory = QFileDialog.getExistingDirectory(self, tr("选择文件保存位置"))
            if (directory and isValid(self) and not self._closed
                    and key == self._preview_key() and self.download.isEnabled()):
                self.bridge.download(key, directory)

    def _remove(self):
        key = self._preview_key()
        if key and confirm_action(self, tr("删除记录"), tr("从本机历史中删除所选记录？"), tr("删除")):
            if isValid(self) and not self._closed and key == self._preview_key() and key in self._records:
                self.bridge.remove(key)

    def _clear(self):
        previous = {entry["id"] for entry in self.bridge.history()}
        if confirm_action(self, tr("清空历史记录"), tr("清空本机的全部剪贴板历史记录？"), tr("清空")):
            if self._closed:
                return
            if any(entry["id"] not in previous for entry in self.bridge.history()):
                self.hub.notify(error_text("changed"))
            else:
                self.bridge.clear()

    def _privacy(self):
        QMessageBox.information(self, tr("敏感内容过滤与隐私"), "\n\n".join((
            tr("会跳过标为机密或临时的内容，以及疑似密码、验证码和私钥的内容。识别可能遗漏，请在复制敏感内容前暂停。"),
            tr("同步设置保存在本机。历史记录最多保留 30 条，退出应用后清除。"),
            tr("仅支持单个或多个文件，不支持文件夹。先发送路径、大小和版本信息，接收方选择保存目录后才会传输文件。"),
        )))

    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        self._check_cleanup.stop()
        self.hub.changed.disconnect(self._refresh)
        self.bridge.changed.disconnect(self._refresh)
        for dialog in self.findChildren(QDialog):
            dialog.reject()
        self._records.clear()
        self._state = {}
        self._shown = None
        with QSignalBlocker(self.history), QSignalBlocker(self.query):
            self.history.clear()
            self.query.setText("")
        self.text.clear()
        self.image.clear()
        self.image.setAccessibleName("")
        self.info.clear()
        self.setEnabled(False)
