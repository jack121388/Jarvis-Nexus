"""Explicit confirmation and cancellable progress for download-only receipts."""
from __future__ import annotations

from threading import Event

from PySide6.QtCore import Qt, QThreadPool, Signal
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QProgressBar, QVBoxLayout
from shiboken6 import isValid

from ..i18n import bind, tr
from ..resources.browser_view import size_text
from ..tasks._center_view import Button, Caption
from ._delivery_download import ERRORS, Transfer


class Download(QDialog):
    written = Signal(object)

    def __init__(self, owner, item, target):
        super().__init__(owner)
        self.owner, self.item, self.target = owner, item, target
        self.visit = owner.stop
        self.stop, self.transfer = Event(), None
        self.message = tr("已取消")
        self.setObjectName("deliveryDownload")
        self.setAttribute(Qt.WA_DeleteOnClose)
        bind(self, "windowTitle", "下载")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(11)
        title = Caption()
        title.setProperty("heading", True)
        title.setText(item.name)
        layout.addWidget(title)
        self.info = QLabel()
        self.info.setTextFormat(Qt.PlainText)
        self.info.setWordWrap(True)
        if item.kind == "installer":
            bind(self.info, "text", "运行安装包可能更改设备。请仅从可信来源下载，并在运行前核对发布者和数字签名。")
        else:
            bind(self.info, "text", "正在核对版本并下载…")
        layout.addWidget(self.info)
        self.progress = QProgressBar()
        bind(self.progress, "accessibleName", "下载")
        self.progress.setRange(0, item.size)
        self.progress.setValue(0)
        self.progress.hide()
        layout.addWidget(self.progress)
        row = QHBoxLayout()
        self.volume = Caption(muted=True)
        self.volume.setText(size_text(item.size))
        row.addWidget(self.volume, 1)
        cancel = Button("取消", "x")
        cancel.setDefault(True)
        cancel.clicked.connect(self.reject)
        row.addWidget(cancel)
        self.confirm = Button("下载", "download")
        self.confirm.setObjectName("confirmDelivery")
        self.confirm.setVisible(item.kind == "installer")
        self.confirm.clicked.connect(self.start)
        row.addWidget(self.confirm)
        layout.addLayout(row)
        width = min(445, owner.width())
        self.resize(width, max(self.sizeHint().height(), layout.totalHeightForWidth(width)))
        self.finished.connect(self._close)
        self.written.connect(self._written, Qt.QueuedConnection)
        cancel.setFocus()

    def _close(self):
        self.stop.set()
        if self.transfer:
            self.transfer.cancel()

    def _active(self):
        if not isValid(self) or self.stop.is_set():
            return False
        if not self.owner._check():
            return False
        if self.visit.is_set() or self.owner.picker is not self or self.owner.selected is not self.item:
            self.reject()
            return False
        return True

    def _fail(self, message):
        self.message = message
        self.reject()

    def start(self):
        if self.transfer or not self._active():
            return
        self.confirm.hide()
        self.progress.show()
        bind(self.info, "text", "正在核对版本并下载…")
        try:
            self.transfer = Transfer(self.item, *self.target, self.stop)
        except ERRORS:
            return self._fail(tr("无法保存，请选择其他位置"))
        self.destroyed.connect(self.transfer.cancel)
        self._next()

    def _next(self):
        if not self._active():
            return
        transfer = self.transfer
        offset = transfer.offset
        req = dict(action="chunk", chat=self.owner.cid, project=self.owner.pid, turn=self.item.turn,
                   id=self.item.id, offset=offset, confirm=True)

        def received(payload):
            if not self._active() or transfer.offset != offset:
                return
            if not isinstance(payload, bytes):
                return self._fail(tr("交付文件已更改或无法访问"))

            def write():
                try:
                    result = transfer.append(offset, payload)
                except ERRORS:
                    result = None
                if not transfer.stop.is_set() and isValid(self):
                    try:
                        self.written.emit(result)
                    except RuntimeError:
                        pass

            QThreadPool.globalInstance().start(write)

        self.owner.s.api.post("deliveries", req, received, lambda _: received(None), raw=True)

    def _written(self, result):
        if not self._active():
            return
        if result is False:
            return self._fail(tr("交付文件已更改或无法访问"))
        if result is None:
            return self._fail(tr("无法保存，请选择其他位置"))
        transfer = self.transfer
        self.progress.setValue(transfer.offset)
        self.volume.setText(size_text(transfer.offset) + " / " + size_text(self.item.size))
        if transfer.offset < self.item.size:
            return self._next()
        try:
            transfer.commit()
        except ERRORS:
            return self._fail(tr("无法保存，请选择其他位置"))
        self.message = tr("已保存交付文件")
        self.accept()
