"""Native conversation pictures. Reserve the same space before and after a download."""

from weakref import WeakSet

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QAbstractButton, QHBoxLayout, QLabel, QSizePolicy, QStyle, QWidget
from shiboken6 import isValid

from ..i18n import bind, labeled, tr
from ..design import color, icon, tool
from .attachments import open_pictures
from .media import PreviewSkipped, pictures


_PAGE = 8
_GAP = 6
_CENTER = Qt.AlignmentFlag.AlignCenter


def _grid(available, count):
    columns = min((1, 2, 3, 2, 3, 3, 4, 4)[count - 1], max(2, (available + _GAP) // 101))
    width = min((324, 214, 172, 149)[columns - 1], max(1, (available + _GAP) // columns - _GAP))
    height = round(width * (2 / 3 if count == 1 else .75))
    rows = (count + columns - 1) // columns
    return columns, width, height, rows * (height + _GAP) - _GAP


class _Viewport(QTimer):
    """One debounce timer for the entire history, including paged turns."""

    def __init__(self, w, viewport):
        super().__init__(viewport, singleShot=True, interval=110)
        self.viewport = viewport
        self.loader = pictures(w)
        self.groups = WeakSet()
        self.active = WeakSet()
        self.generation = 0
        self.timeout.connect(self._load)
        self.loader.reset.connect(self._reset)
        self.loader.revision_changed.connect(self._revision)
        self.loader.updated.connect(self._updated)
        viewport.installEventFilter(self)
        page = viewport.parentWidget().widget()
        if page is not None:
            page.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.Hide):
            self.schedule()
        elif event.type() == QEvent.Type.LayoutRequest and not self.isActive():
            self.schedule()
        return False

    def _reset(self):
        self.generation += 1
        for tile in tuple(self.active):
            if isValid(tile):
                tile.release()
        self.start()

    def _revision(self):
        for tile in tuple(self.active):
            if isValid(tile) and tile.ref.path:
                tile.release()
        self.start()

    def _updated(self, ref, image):
        for tile in tuple(self.active):
            if isValid(tile) and tile.ref == ref and tile.in_view():
                tile.display(image)

    def _trim(self):
        for tile in tuple(self.active):
            if isValid(tile) and not tile.in_view():
                tile.release()

    def schedule(self):
        self._trim()
        if self.groups:
            self.start()

    def _load(self):
        # A LayoutRequest arrives before the final child positions are applied.
        self._trim()
        if self.loader.scope() is None:
            return
        for group in self.groups:
            if isValid(group) and group.in_view():
                for tile in group.tiles:
                    if tile not in self.active and tile.in_view():
                        self.active.add(tile)
                        tile.fetch()


class _Tile(QAbstractButton):
    def __init__(self, group, index):
        super().__init__(group)
        self.group, self.index = group, index
        self.ref = group.refs[index]
        self._cancel = self._ticket = self._held = None
        self.image = None
        self._hint = ""
        self._version = 0
        self.setObjectName("pictureTile")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.refresh_language()
        self.setToolTip(self.ref.path or self.ref.name)
        self.pressed.connect(self._capture)
        self.clicked.connect(self._open)

    def refresh_language(self):
        self.setAccessibleName(tr("查看图片 {}/{}  {}", self.index + 1, len(self.group.refs), self.ref.name))
        self.setAccessibleDescription(tr(self._hint))
        self.update()

    def in_view(self):
        viewport = self.group.watch.viewport
        return (self.isVisible() and self.group.in_view() and
                QRect(self.mapTo(viewport, QPoint()), self.size()).intersects(viewport.rect()))

    def fetch(self):
        loader = self.group.watch.loader
        scope = loader.scope()
        self._ticket = ticket = object()

        def loaded(_data, image, error):
            if not isValid(self) or self._ticket is not ticket:
                return
            self._cancel = None
            if scope == loader.scope() and self.in_view():
                self.display(image, error)
            else:
                self.release()

        self._cancel = loader.load(self.ref, loaded, preview=True)

    def display(self, image, error=""):
        self._ticket = None
        self._version += 1
        if self._cancel:
            self._cancel()
            self._cancel = None
        self.image = image
        self._hint = ""
        if image is None and self in self.group.watch.active:
            self._hint = "查看原图" if isinstance(error, PreviewSkipped) else "点击重试"
        self.setAccessibleDescription(tr(self._hint))
        self.update()

    def release(self):
        self.group.watch.active.discard(self)
        self.display(None)

    def _target(self):
        watch = self.group.watch
        revision = self.group.w.s.project().get("fileRevision") if self.ref.path else None
        return watch.loader.scope(), watch.generation, revision, self._version

    def mousePressEvent(self, event):
        # A held pointer can leave the button and generate another pressed().
        if event.button() == Qt.MouseButton.LeftButton:
            self._held = self._target()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self._held = None

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not event.modifiers():
            if not event.isAutoRepeat():
                self.click()
            event.accept()
            return
        super().keyPressEvent(event)

    def _capture(self):
        self._pressed = self._held or self._target()

    def _open(self):
        if self._pressed != self._target() or self not in self.group.tiles or not self.in_view():
            return
        if self._pressed[0] is None:
            self.group.w.notify(tr("连接恢复后可查看图片"))
            return
        open_pictures(self.group.w, self.group.refs, self.index)

    def enterEvent(self, event):
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        box = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        frame = QPainterPath()
        frame.addRoundedRect(box, 10, 10)
        p.fillPath(frame, QColor(color("soft")))
        if self.image is not None:
            p.save()
            p.setClipPath(frame)
            size = self.image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
            dest = QRect(QPoint(), size.expandedTo(QSize(1, 1)))
            dest.moveCenter(self.rect().center())
            p.drawImage(dest, self.image)
            p.restore()
        else:
            hint = tr(self._hint) if self._hint else self.ref.name
            symbol = "expand" if self._hint else "image"
            icon(symbol, 20, "muted").paint(p, self.width() // 2 - 10, self.height() // 2 - 22, 20, 20)
            text = self.fontMetrics().elidedText(hint, Qt.TextElideMode.ElideMiddle, self.width() - 12)
            p.setPen(QColor(color("muted")))
            p.drawText(self.rect().translated(0, 13), _CENTER, text)
        p.setPen(QPen(QColor(color("accent" if self.hasFocus() or self.underMouse() else "line")),
                      2 if self.hasFocus() else 1))
        p.drawPath(frame)
        p.end()


class Gallery(QWidget):
    def __init__(self, w, viewport, *, project=False):
        super().__init__()
        self.w, self.project = w, project
        self.origin = w.s.pid, w.s.cid
        if not hasattr(viewport, "_picture_watch"):
            viewport._picture_watch = _Viewport(w, viewport)
        self.watch = viewport._picture_watch
        self.refs, self.tiles = (), []
        self.offset = 0
        self.setObjectName("pictureGallery")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        if project:
            self.title = labeled(QLabel, "项目图片 · 当前版本", self)
            self.title.setProperty("muted", True)
            self.title.setWordWrap(True)
            bind(self.title, 'toolTip', "显示项目中当前的文件，文件修改后图片也会更新")
            self.header = QWidget(self)
            row = QHBoxLayout(self.header)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            self.previous = tool("right" if self.isRightToLeft() else "left", tr("上一组图片"),
                                 lambda: self._page(self.offset - _PAGE))
            self.counter = QLabel()
            self.counter.setProperty("muted", True)
            self.counter.setAlignment(_CENTER)
            self.next = tool("left" if self.isRightToLeft() else "right", tr("下一组图片"),
                             lambda: self._page(self.offset + _PAGE))
            for widget in (self.previous, self.counter, self.next):
                row.addWidget(widget)

    def refresh_language(self):
        if self.project:
            self.previous.setIcon(icon("right" if self.isRightToLeft() else "left"))
            self.next.setIcon(icon("left" if self.isRightToLeft() else "right"))
        for tile in self.tiles:
            tile.refresh_language()
        self._arrange()
        self.watch.schedule()

    def set_pictures(self, refs):
        refs = tuple(refs)
        if self.refs != refs:
            self.refs = refs
            self._page(0)
        self.setVisible(bool(refs))

    def _page(self, offset):
        for tile in self.tiles:
            tile.release()
            tile.hide()
            tile.deleteLater()
        self.offset = offset
        self.tiles = [_Tile(self, i) for i in range(offset, min(offset + _PAGE, len(self.refs)))]
        if self.project:
            self.header.setVisible(len(self.refs) > _PAGE)
            self.previous.setDown(False)
            self.next.setDown(False)
            pages = (len(self.refs) + _PAGE - 1) // _PAGE
            self.counter.setMinimumWidth(self.counter.fontMetrics().horizontalAdvance(f"{pages} / {pages}") + 4)
            self.counter.setText(f"{offset // _PAGE + 1} / {pages}")
            self.previous.setEnabled(offset > 0)
            self.next.setEnabled(offset + _PAGE < len(self.refs))
        self._arrange()
        for tile in self.tiles:
            tile.show()
        self.watch.schedule()

    def _arrange(self):
        if not self.tiles:
            return
        top = 0
        if self.project:
            title_width = self.width()
            if len(self.refs) > _PAGE:
                width = self.header.sizeHint().width()
                if self.title.fontMetrics().horizontalAdvance(self.title.text()) + width + _GAP <= self.width():
                    title_width -= width + _GAP
            height = max(30, self.title.heightForWidth(max(1, title_width)))
            self.title.setGeometry(self._visual(0, 0, title_width, height))
            top = height + 4
            if len(self.refs) > _PAGE:
                y = height if title_width == self.width() else 0
                self.header.setGeometry(self._visual(self.width() - width, y, width, 30))
                top += 30 if y else 0
        available = max(1, self.width() if self.project else int(self.width() * .84))
        count = len(self.tiles)
        columns, width, height, total = _grid(available, count)
        if len(self.refs) > _PAGE:
            # Paging should not push the next message or disturb a selection.
            last = len(self.refs) % _PAGE or _PAGE
            total = max(_grid(available, _PAGE)[3], _grid(available, last)[3])
        for i, tile in enumerate(self.tiles):
            row, col = divmod(i, columns)
            size = min(count - row * columns, columns)
            start = 0 if self.project else self.width() + _GAP - size * (width + _GAP)
            tile.setGeometry(self._visual(start + col * (width + _GAP), top + row * (height + _GAP),
                                          width, height))
        if self.minimumHeight() != top + total:
            self.setFixedHeight(top + total)

    def _visual(self, x, y, width, height):
        return QStyle.visualRect(self.layoutDirection(), self.rect(), QRect(x, y, width, height))

    def in_view(self):
        viewport = self.watch.viewport
        return (self.origin == (self.w.s.pid, self.w.s.cid) and self.isVisible() and
                viewport.isAncestorOf(self) and
                QRect(self.mapTo(viewport, QPoint()), self.size()).intersects(viewport.rect()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange()
        self.watch.schedule()

    def showEvent(self, event):
        super().showEvent(event)
        self.watch.groups.add(self)
        self.watch.schedule()

    def hideEvent(self, event):
        self.watch.groups.discard(self)
        for tile in self.tiles:
            tile.release()
        super().hideEvent(event)
