"""Composer uploads and native, read-only previews of message attachments."""

import base64
import os
import re
from datetime import datetime
from html import escape
from pathlib import Path

from PySide6.QtCore import QBuffer, QEvent, QIODevice, QObject, QSaveFile, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontDatabase, QIcon, QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QFrame, QGraphicsScene, QGraphicsView,
    QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy,
    QVBoxLayout, QWidget,
)

from ..i18n import bind, tr
from ..design import color, icon, tool
from .answer_text import PromptTextEdit
from .media import _name, _raster, attachment, pictures

_MIB = 1024 * 1024
_LIMIT = 16 * _MIB
_LIMIT_MSG = "每次最多添加 8 个附件，合计不能超过 16 MB"
_PIXELS = 32_000_000


def _size(n):
    if n >= _MIB:
        return f"{n / _MIB:.1f} MB"
    return f"{(n + 1023) // 1024} KB" if n >= 1024 else f"{n} B"


def _encoded(name, data):
    return {"name": _name(name), "data": base64.b64encode(data).decode("ascii")}


def _thumbnail(data):
    image = _raster(data, thumb=True)
    return None if image is None else QIcon(QPixmap.fromImage(image))


class _ImageView(QGraphicsView):
    scaled = Signal(float)

    def __init__(self):
        super().__init__()
        self.setObjectName("attachmentImage")
        self.setScene(QGraphicsScene(self))
        self.setBackgroundBrush(QColor(color("side")))
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.fitting = False

    def display(self, image):
        self.scene().clear()
        self.fitting = image is not None
        if self.fitting:
            item = self.scene().addPixmap(QPixmap.fromImage(image))
            item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
            self.setSceneRect(item.boundingRect())
            self.fit()

    def fit(self):
        self.fitting = True
        self.fitInView(self.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)
        if self.transform().m11() > 1:
            self.resetTransform()
        self.scaled.emit(self.transform().m11())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.fitting:
            self.fit()

    def zoom(self, ratio=None):
        self.fitting = False
        old = self.transform().m11()
        if old > 0:
            scale = 1 if ratio is None else min(16, max(0.001, old * ratio))
            self.scale(scale / old, scale / old)
            self.scaled.emit(self.transform().m11())

    def wheelEvent(self, event):
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if delta:
            self.zoom(1.2 if delta > 0 else 1 / 1.2)
            event.accept()
        else:
            super().wheelEvent(event)


def _label(text="", muted=True):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setProperty("muted", muted)
    return label


class _Click(QObject):
    """A held mouse or key must never activate a replacement attachment."""

    def __init__(self, button, target, invoke):
        super().__init__(button)
        self.target, self.invoke = target, invoke
        self.held = self.pressed = None
        button.installEventFilter(self)
        button.pressed.connect(self._capture)
        button.clicked.connect(self._activate)

    def eventFilter(self, obj, event):
        # Re-entering a button during a drag emits a second pressed signal.
        if (event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                and event.button() == Qt.MouseButton.LeftButton):
            self.held = self.target()
        elif event.type() == QEvent.Type.MouseButtonRelease:
            self.held = None
        return super().eventFilter(obj, event)

    def _capture(self):
        self.pressed = self.held if self.held is not None else self.target()

    def _activate(self):
        if self.pressed is not None and self.pressed == self.target() and self.parent().isVisible():
            self.invoke()


class _Preview(QDialog):
    """Keep only the selected original, cancel outstanding work on every switch."""

    def __init__(self, w, items, index, *, local=False):
        super().__init__(QApplication.activeModalWidget() or w)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setObjectName("attachmentPreview")
        room = self.screen().availableGeometry()
        self.resize(min(880, room.width() - 36, max(600, w.width())),
                    min(640, room.height() - 60, max(440, w.height())))
        self.w, self.items, self.index = w, tuple(items), index
        self.service = None if local else pictures(w)
        self.origin = (w.s.pid, w.s.cid, w.s.navigation)
        self.scope = self.service.scope() if self.service else None
        self._ticket = self._cancel = self.data = None
        self.name = ""
        self._closed = False
        self._first = True
        self.finished.connect(self._finished)
        self.destroyed.connect(lambda: self._stop())
        w.installEventFilter(self)
        w.s.changed.connect(self._check)
        if self.service:
            self.service.reset.connect(self.reject)
            self.service.revision_changed.connect(self._revision)
        else:
            w.compose.attachments.replaced.connect(self.reject)

        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(15, 10, 15, 12)
        self.box.setSpacing(8)
        header = QHBoxLayout()
        self.title = _label(muted=False)
        self.title.setProperty("heading", True)
        self.title.installEventFilter(self)
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        header.addWidget(self.title, 1)
        self.meta = _label()
        header.addWidget(self.meta)
        header.addWidget(tool("x", tr("关闭"), self.reject))
        self.box.addLayout(header)

        self.view = _ImageView()
        self.view.scaled.connect(self._scaled)
        self.box.addWidget(self.view, 1)
        self.info = _label()
        self.info.setWordWrap(True)
        self.info.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.box.addWidget(self.info, 1)

        controls = QHBoxLayout()
        controls.setSpacing(4)
        self.box.addLayout(controls)
        if len(items) > 1:
            self.previous = self._button("Previous", tr("上一张"), lambda: self._load(self.index - 1), "left")
            self.number = _label()
            self.number.setObjectName("attachmentIndex")
            self.next = self._button("Next", tr("下一张"), lambda: self._load(self.index + 1), "right")
            for item in (self.previous, self.number, self.next):
                controls.addWidget(item)
        controls.addStretch()
        self.scale = _label(muted=False)
        self.scale.setObjectName("attachmentScale")
        self.scale.setMinimumWidth(self.fontMetrics().horizontalAdvance("1600%"))
        self.scale.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.zoom = (
            self._button("ZoomOut", tr("缩小"), lambda: self.view.zoom(0.8), "minus"), self.scale,
            self._button("ZoomIn", tr("放大"), lambda: self.view.zoom(1.25), "plus"),
            self._button("Original", "1:1", self.view.zoom),
            self._button("Fit", tr("适应窗口"), self.view.fit),
        )
        bind(self.zoom[3], 'toolTip', "原始大小")
        bind(self.zoom[3], 'accessibleName', "原始大小")
        for item in self.zoom:
            controls.addWidget(item)

        self.status = _label()
        self.status.setWordWrap(True)
        self.status.hide()
        self.box.addWidget(self.status)
        self.retry = self._button("Retry", tr("重试"), lambda: self._load(self.index))
        self.copy = self._button("Copy", tr("复制图片"), self._copy)
        self.save = self._button("Save", tr("另存为"), self._save)
        self.quote = self._button("Quote", tr("引用选区"), self._quote)
        self.actions = QHBoxLayout()
        self.actions.addWidget(self.retry)
        self.actions.addStretch()
        for button in (self.quote, self.copy, self.save):
            self.actions.addWidget(button)
        if self.service:
            self.reuse = self._button("Reuse", tr("添加到输入框"), self._reuse)
            self.actions.addWidget(self.reuse)
        self.box.addLayout(self.actions)

    def _button(self, name, title, fn, glyph=""):
        button = tool(glyph, title, None) if glyph else QPushButton(title)
        button.setObjectName("attachment" + name)
        if not glyph:
            button.setAutoDefault(False)

        def activate():
            if self._check() and self.isVisible():
                fn()

        _Click(button, lambda: self._ticket, activate)
        return button

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Hide and obj is self.w and self.w._closed and not self._closed:
            self.reject()
        elif event.type() == QEvent.Type.Resize and obj is self.title:
            self._title()
        return super().eventFilter(obj, event)

    def _scaled(self, scale):
        self.scale.setText(f"{scale * 100:.1f}%" if scale < .1 else f"{scale:.0%}")
        self.zoom[0].setEnabled(scale > .001)
        self.zoom[2].setEnabled(scale < 16)

    def _title(self):
        self.title.setText(self.title.fontMetrics().elidedText(
            self.name, Qt.TextElideMode.ElideMiddle, self.title.width()))

    def _check(self):
        if self._closed:
            return False
        s = self.w.s
        ok = not (s.authorization_lost or s._closed or self.w._closed or self.w._locked)
        ok = ok and self.origin == (s.pid, s.cid, s.navigation)
        if self.service:
            ok = (ok and self.scope and self.scope == self.service.scope()
                  and self.service.present(self.items[self.index]))
        if not ok:
            self.reject()
            return False
        return True

    def _release(self):
        self._ticket = self.data = None
        if self._cancel:
            self._cancel()
            self._cancel = None

    def reject(self):
        if not self._closed:
            super().reject()

    def _stop(self):
        self._closed = True
        self._release()
        self.items = ()

    def _finished(self):
        self._stop()
        self.view.display(None)
        if hasattr(self, "editor"):
            self.editor.clear()

    def _revision(self):
        if not self._closed and self.items[self.index].path:
            if self.data is not None:
                self._ticket = object()
            self._status(tr("项目内容有更新，可重新载入当前图片"))
            bind(self.retry, 'text', "重新载入")
            self.retry.show()

    def _status(self, text):
        self.status.setText(text)
        self.status.setVisible(bool(text))

    def _load(self, index):
        if not 0 <= index < len(self.items) or not self._check():
            return
        self._release()
        self.index = index
        if not self._check():
            return
        ticket = self._ticket = object()
        current = self.items[index]
        self.name = current.name if self.service else current["name"]
        self.setWindowTitle(self.name + " · Jarvis")
        self.title.setToolTip(f"<qt>{escape(self.name)}</qt>")
        self.title.setAccessibleName(self.name)
        self.meta.clear()
        self.view.hide()
        self.view.display(None)
        bind(self.info, 'text', "正在载入…")
        self.info.show()
        bind(self.retry, 'text', "重试")
        self._status("")
        for item in (*self.zoom, self.copy, self.retry, self.quote):
            item.hide()
        self.save.setEnabled(False)
        if self.service:
            self.reuse.setEnabled(False)
        self._title()
        if len(self.items) > 1:
            self.previous.setEnabled(index > 0)
            self.next.setEnabled(index + 1 < len(self.items))
            self.number.setText(f"{index + 1} / {len(self.items)}")
        if self.service:
            def loaded(data, image, error):
                if self._ticket is ticket and self._check():
                    self._loaded(data, image, error)
            self._cancel = self.service.load(current, loaded)
        else:
            data = base64.b64decode(current["data"])
            self._loaded(data, _raster(data), "")

    def _loaded(self, data, image, error):
        self._cancel = None
        if data is None:
            self.info.setText(error or tr("暂时无法载入"))
            self.retry.show()
            return
        self.data = data
        self.meta.setText(_size(len(data)))
        self.save.setEnabled(True)
        if self.service:
            self.reuse.setEnabled(len(data) <= _LIMIT)
            self.reuse.setToolTip(tr("附件不能超过 16 MB") if len(data) > _LIMIT else "")
        if image is not None:
            self.info.hide()
            self.view.show()
            self.meta.setText(f"{image.width()} × {image.height()} · {_size(len(data))}")
            for button in (*self.zoom, self.copy):
                button.show()
            self.view.display(image)
            if self._first:
                self._first = False
                self.view.setFocus()
        elif len(self.items) == 1 and data and len(data) <= 2 * _MIB and b"\0" not in data:
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                pass
            else:
                self.info.hide()
                self.editor = PromptTextEdit()
                self.editor.setObjectName("attachmentText")
                self.editor.setReadOnly(True)
                self.editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
                self.editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
                self.editor.setPlainText(text)
                self.box.insertWidget(1, self.editor, 1)
                self.editor.show()
                self.editor.setFocus()
                self.quote.setEnabled(False)
                self.editor.copyAvailable.connect(self.quote.setEnabled)
                self.quote.show()
                return
        if image is None:
            self.info.setText(tr("文件内容为空") if not data else tr("此文件无法预览，可另存原件"))
        self._title()

    def _copy(self):
        QApplication.clipboard().setImage(self.view.scene().items()[0].pixmap().toImage())
        self._status(tr("图片已复制"))

    def _quote(self):
        cursor = self.editor.textCursor()
        if not cursor.hasSelection():
            return
        selected = cursor.selectedText().replace("\u2029", "\n").removesuffix("\n")
        if len(selected) > 30_000:
            self._status(tr("一次引用最多 30,000 字，请缩小选区"))
            return
        first = self.editor.document().findBlock(cursor.selectionStart()).blockNumber() + 1
        last = self.editor.document().findBlock(cursor.selectionEnd() - 1).blockNumber() + 1
        span = str(first) if first == last else f"{first}–{last}"
        note = tr("附件「{}」第 {} 行\n> ", self.name, span) + selected.replace("\n", "\n> ") + "\n\n"
        if self.w.compose.append_text(note) is False:
            self._status(tr("无法引用，请检查输入框长度与当前状态"))
            return
        self.accept()

    def _reuse(self):
        if not self.w.s.loading:
            bar = self.w.compose.attachments
            if bar.isEnabled() and bar._add([(self.name, self.data)]):
                self.accept()
            else:
                self._status(tr("无法添加，请检查输入框状态和附件数量、大小"))

    def _save(self):
        default = self.name
        if os.name == "nt" and (default.endswith(".") or
                               re.fullmatch(r"(?i)(con|aux|nul|prn|com\d|lpt\d)(\..*)?", default)):
            default = "_" + default.rstrip(".")
        ticket = self._ticket
        path, _ = QFileDialog.getSaveFileName(self, tr("另存附件"), default)
        if not path or ticket is not self._ticket or not self._check():
            return
        dest = QSaveFile(path)
        if (not Path(path).is_symlink() and dest.open(QIODevice.OpenModeFlag.WriteOnly)
                and dest.write(self.data) == len(self.data) and dest.commit()):
            self._status(tr("已保存附件"))
        else:
            self._status(tr("无法保存，请选择其他位置"))


def _open(w, items, index, *, local=False):
    if type(index) is not int or not 0 <= index < len(items):
        w.notify(tr("附件信息无效"))
        return
    if not local and not pictures(w).scope():
        w.notify(tr("连接恢复后可查看附件"))
        return
    old = QApplication.activeModalWidget()
    if isinstance(old, _Preview) and old.w is w:
        old.reject()
    dialog = _Preview(w, items, index, local=local)
    dialog.open()
    dialog._load(index)


def open_pictures(w, pictures, index):
    _open(w, pictures, index)


def open_attachment(w, turn, index, queued_chat=None):
    try:
        if queued_chat is not None and (not queued_chat or queued_chat != w.s.cid):
            raise ValueError
        ref = attachment(turn, index, queued_chat=queued_chat)
        if turn["files"][index].get("image"):
            indices = [i for i, part in enumerate(turn["files"]) if part.get("image")]
            items = [attachment(turn, i, queued_chat=queued_chat) for i in indices]
            _open(w, items, indices.index(index))
        else:
            _open(w, [ref], 0)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        w.notify(tr("附件信息无效"))


class AttachmentBar(QScrollArea):
    changed = Signal()
    rejected = Signal(str)
    replaced = Signal()

    def __init__(self, w):
        super().__init__()
        self.w = w
        self._files = []
        self._draft_generation = 0
        self._info = []
        self._read_only = False
        self._scroll = 0
        self.setObjectName("attachments")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFixedHeight(58)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.hide()

    def files(self):
        return [dict(item) for item in self._files]

    def set_read_only(self, value):
        if self._read_only != value:
            self._read_only = value
            for button in self.findChildren(QWidget, "attachmentRemove"):
                button.setEnabled(not value)

    def set_files(self, files):
        """Replace a restored draft atomically, without firing a user edit."""
        if not isinstance(files, list) or len(files) > 8:
            self.w.notify(tr(_LIMIT_MSG))
            return False
        items, info = [], []
        total = 0
        try:
            for file in files:
                name, data = _name(file["name"]), file["data"]
                if not isinstance(data, str) or len(data) > ((_LIMIT + 2) // 3) * 4:
                    raise ValueError
                raw = base64.b64decode(data, validate=True)
                total += len(raw)
                if total > _LIMIT:
                    self.w.notify(tr(_LIMIT_MSG))
                    return False
                items.append({"name": name, "data": data})
                info.append((len(raw), _thumbnail(raw)))
        except (KeyError, TypeError, ValueError):
            self.w.notify(tr("附件无效，请重新选择文件"))
            return False
        self._files, self._info = items, info
        self._draft_generation += 1
        self._render()
        return True

    def clear(self):
        if self._files and not self._read_only:
            self.set_files([])
            self.changed.emit()

    def choose(self):
        if self._read_only:
            return
        origin = self._target()
        paths, _ = QFileDialog.getOpenFileNames(self, tr("添加附件"))
        if paths and not self._read_only and origin == self._target():
            self._paths([Path(p) for p in paths])

    def draft_context(self):
        # Both the outgoing editor and a restored draft can have no attachment widget.
        s = self.w.s
        return (s.api, getattr(s, "_binding", None), getattr(s, "connection_epoch", 0),
                s.pid, s.cid, s.navigation, self._draft_generation)

    def _target(self):
        return self.draft_context(), self.widget(), self._read_only, self.w.s.authorization_lost

    @staticmethod
    def can_accept(mime):
        return mime.hasImage() or (mime.hasUrls() and any(u.isLocalFile() for u in mime.urls()))

    def _reject(self, message):
        self.rejected.emit(message)
        self.w.notify(message)

    def add_mime(self, mime):
        if self._read_only or not self.can_accept(mime):
            return False
        if mime.hasUrls() and any(u.isLocalFile() for u in mime.urls()):
            urls = mime.urls()
            if any(not u.isLocalFile() or u.host() or u.toLocalFile().startswith(("//", "\\\\"))
                   for u in urls):
                self._reject(tr("请仅拖入本机文件"))
                return True
            self._paths([Path(u.toLocalFile()) for u in urls])
        else:
            image = mime.imageData()
            if isinstance(image, QPixmap):
                image = image.toImage()
            buf = QBuffer()
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            if (not isinstance(image, QImage) or image.isNull() or image.width() * image.height() > _PIXELS
                    or not image.save(buf, "PNG")):
                self._reject(tr("无法添加此图片，请另存后选择原文件"))
            else:
                self._add([(datetime.now().strftime(tr("截图-%Y%m%d-%H%M%S.png")), bytes(buf.data()))])
        return True

    def _paths(self, paths):
        if len(paths) + len(self._files) > 8:
            self._reject(tr(_LIMIT_MSG))
            return
        remaining = _LIMIT - sum(size for size, _ in self._info)
        batch = []
        try:
            for path in paths:
                if not path.is_absolute() or path.is_symlink() or not path.is_file():
                    raise ValueError(tr("附件只支持普通文件，请勿选择文件夹或链接"))
                if path.stat().st_size > remaining:
                    raise ValueError(tr(_LIMIT_MSG))
                with path.open("rb") as handle:
                    data = handle.read(remaining + 1)
                remaining -= len(data)
                if remaining < 0:
                    raise ValueError(tr(_LIMIT_MSG))
                batch.append((path.name, data))
        except OSError:
            self._reject(tr("无法读取附件，请检查文件是否存在并允许访问"))
            return
        except ValueError as exc:
            self._reject(str(exc))
            return
        self._add(batch)

    def _add(self, batch):
        if self._read_only:
            return False
        size = sum(len(data) for _, data in batch) + sum(n for n, _ in self._info)
        if len(batch) + len(self._files) > 8 or size > _LIMIT:
            self._reject(tr(_LIMIT_MSG))
            return False
        try:
            items = [_encoded(name, data) for name, data in batch]
        except ValueError as exc:
            self._reject(str(exc))
            return False
        self._files.extend(items)
        self._info.extend((len(data), _thumbnail(data)) for _, data in batch)
        self._render()
        self.changed.emit()
        return True

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        self._scroll += 1
        row = self.widget()
        if row:
            for button in row.findChildren(QWidget, "attachmentRemove"):
                # Keep enough of the filename visible to identify the file.
                rect = button.geometry().translated(row.pos())
                visible = self.style().visualRect(self.layoutDirection(), self.viewport().rect(), rect).x() >= 48
                if not visible and button.hasFocus():
                    self.setFocus()
                button.setVisible(visible)

    def focusNextPrevChild(self, forward):
        focus = QApplication.focusWidget()
        if focus and not forward:
            previous = focus.previousInFocusChain()
            if (previous.parent() is self.widget() and previous.objectName() == "attachmentRemove"
                    and previous.isHidden() and previous.isEnabled()):
                rect = self.style().visualRect(self.layoutDirection(), self.widget().rect(), previous.geometry())
                self.horizontalScrollBar().setValue(rect.x() - 60)
        return super().focusNextPrevChild(forward)

    def _remove(self, index):
        if self._read_only:
            return
        self._files.pop(index)
        self._info.pop(index)
        self._render()
        self.changed.emit()

    def _preview(self, index):
        if self._info[index][1]:
            indices = [i for i, (_, thumb) in enumerate(self._info) if thumb]
            _open(self.w, [self._files[i] for i in indices], indices.index(index), local=True)
        else:
            _open(self.w, [self._files[index]], 0, local=True)

    def _render(self):
        self.replaced.emit()
        if not self._files:
            old = self.takeWidget()
            if old:
                old.deleteLater()
            self.hide()
            return
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        for i, (file, (size, thumb)) in enumerate(zip(self._files, self._info)):
            name = file["name"]
            label = self.fontMetrics().elidedText(name, Qt.TextElideMode.ElideMiddle, 140)
            open_button = QPushButton(thumb or icon("paper", 16), " " + label.replace("&", "&&"))
            if thumb:
                open_button.setIconSize(QSize(36, 36))
                open_button.setMinimumWidth(open_button.sizeHint().width() + 8)
            open_button.setObjectName("attachmentOpen")
            open_button.setAccessibleName(tr("预览 ") + name)
            open_button.setToolTip(name + " · " + _size(size))
            _Click(open_button, self._target, lambda n=i: self.widget() is row and self._preview(n))
            remove = tool("x", tr("移除 ") + name, None)
            policy = remove.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            remove.setSizePolicy(policy)
            _Click(remove, lambda: (self._target(), self._scroll),
                   lambda n=i: self.widget() is row and self._remove(n))
            remove.setObjectName("attachmentRemove")
            remove.setEnabled(not self._read_only)
            remove.setFixedSize(QSize(24, 24))
            layout.addWidget(open_button)
            layout.addWidget(remove)
        row.adjustSize()
        old = self.takeWidget()
        self.setWidget(row)
        row.setAutoFillBackground(False)
        if old:
            old.deleteLater()
        self.show()
        self.ensureWidgetVisible(remove)
