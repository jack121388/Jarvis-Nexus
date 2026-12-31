"""A single locally selected file, reviewed on both desktops before transfer."""
from __future__ import annotations

from time import monotonic

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QProgressBar, QSizePolicy

from ...link.file_offer import Offer
from ...link.file_storage import Destination, Source
from ...resources.protocol import ResourceError
from ..design import color
from ..dialog_widgets import ActionRow, Job, NewChatGuard, WrappedLabel, _Panel, button, label
from ..i18n import tr
from ..services.host_file import Transfer


_ERRORS = {
    "too_large": "文件超过 1 GiB，请选择较小的文件。",
    "invalid": "请使用普通文件名，保存时保留原扩展名。",
    "exists": "已有同名文件，请换个名称或位置。",
    "io": "无法读写文件，请检查权限和磁盘空间。",
    "denied": "未获授权，请核对设备登记和文件权限。",
    "checksum": "文件校验失败，传输已停止。",
    "changed": "文件、保存位置或设备登记已变化，请重新核对。",
    "uncertain": "未能确认保存结果。请先在接收端核对文件，再决定是否重试。",
    "timeout": "等待超时，请在两台电脑上重新发起传输。",
    "expired": "本次传输已过期。",
    "cancelled": "传输已取消。",
    "busy": "设备正在传输其他文件，请稍后重试。",
    "declined": "本次接收已拒绝。",
    "offline": "对方未连接，请确认两端窗口都已打开。",
    "updated": "设备登记已变化，请重新检查。",
    "protocol": "无法核对传输信息，请检查两端版本。",
    "network": "连接中断，请检查两端网络。",
    "unsupported": "请将服务器和两端的 Jarvis 更新到支持单文件传输的版本。",
}
_STATES = {
    "connecting": "正在建立文件连接…",
    "direct": "直连传输中",
    "relay": "中继传输中",
    "connected": "文件传输中",
    "verifying": "正在核对文件和保存结果…",
}


def _error(code):
    return tr(_ERRORS.get(code, "未能完成文件传输，请重新核对。"))


class _Text(WrappedLabel):
    """Reserve all wrapped lines, including unbroken filenames and digests."""

    def __init__(self):
        super().__init__()
        self.setTextFormat(Qt.PlainText)
        self.setWordWrap(True)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def _measure(self):
        if self.width() > 12:
            self.setMinimumHeight(self.heightForWidth(self.width()))

    def setText(self, text):
        super().setText(text)
        self._measure()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._measure()


class FileDialog(_Panel):
    """One visible registration, one transfer. No automatic retries or file opening."""

    def __init__(self, parent, peer_name, acquire, current, *, interactive, viewer_pair=False):
        super().__init__(parent, tr("收发文件"), 520)
        self.setObjectName("hostFile")
        self._acquire, self._current = acquire, current
        # The viewer file grant is single-use. Require a foreground action
        # and discard its registration snapshot on cancel.
        self._interactive, self._viewer_pair = interactive, viewer_pair
        self._closed = self._finishing = False
        self._phase = ""
        self._picker = self._transfer = self._source = self._offer = None
        self._job = Job(self)
        self._timer = QTimer(self, timerType=Qt.PreciseTimer, interval=200)
        self._timer.timeout.connect(self._tick)
        self._peer = _Text()
        self._peer.setProperty("heading", True)
        self._peer.setText(tr("对方设备　{}", peer_name))
        self._note = label(tr("每次只能收发一个文件，最大 1 GiB。双方都需确认。关闭窗口或锁屏会停止传输。"), muted=True)
        self._details = _Text()
        self._status = _Text()
        self._meter = QProgressBar()
        self._meter.setObjectName("hostFileProgress")
        self._meter.setAccessibleName(tr("文件进度"))
        self._amount = label(muted=True)
        for item in (self._peer, self._note, self._details, self._status, self._meter, self._amount):
            self.content.addWidget(item)

        self._send = button(tr("选择发送文件…"), self._choose, True)
        self._receive = button(tr("等待接收"), self._listen)
        self._approve = button("", self._confirm, True)
        self._close = button("", self._cancel)
        NewChatGuard(self._close, lambda: self._phase)
        NewChatGuard(self._approve, self._approval)
        self._approve.pressed.connect(self._press)
        row = ActionRow()
        row.addStretch()
        for key, control in (("hostFileCancel", self._close), ("hostFileReceive", self._receive),
                             ("hostFileChoose", self._send), ("hostFileConfirm", self._approve)):
            control.setObjectName(key)
            row.addWidget(control)
        self.layout().addLayout(row)
        self._step("choice", tr("请选择发送或接收。请在另一台电脑上同时打开“收发文件”。"))
        self._close.setFocus()

    def _step(self, phase, note, *, error=False):
        self._phase = phase
        self._status.setText(note)
        self._status.setStyleSheet("color: " + color("error" if error else "fg"))
        self._details.setVisible(bool(self._offer))
        self._send.setVisible(phase == "choice")
        self._receive.setVisible(phase == "choice")
        self._approve.setVisible(phase in ("send", "review"))
        self._approve.setEnabled(False)
        self._pressed = None
        self._arm_at = monotonic() + QApplication.doubleClickInterval() / 1000
        self._approve.setText(tr("确认发送") if phase == "send" else tr("接受并另存为…"))
        self._close.setText(tr("关闭") if phase == "ended" else tr("拒绝") if phase == "review" else tr("取消"))
        self._close.setEnabled(phase != "stopping")
        self._close.setFocus()
        self._meter.hide()
        self._amount.hide()
        self.fit()

    def _show_offer(self, item):
        self._offer = item
        self._details.setText(f"{item.name}\n{item.size:,} B\nSHA-256\n{item.sha256}")
        self._approve.setAccessibleDescription(self._peer.text() + "\n" + self._details.text())

    def _live(self):
        parent = self.parentWidget()
        return (not self._closed and self.isVisible() and not self.isMinimized()
                and parent and parent.isVisible() and not parent.isMinimized()
                and self._current() and self._interactive() is True
                and QApplication.activeModalWidget() in (None, self, self._picker)
                and QApplication.screenAt(self._close.mapToGlobal(self._close.rect().center())) is not None)

    def _tick(self):
        if not self._live():
            self.reject()
        elif self._phase in ("send", "review") and monotonic() >= self._arm_at:
            self._approve.setEnabled(self._picker is None)

    def _approval(self):
        if (self._phase in ("send", "review") and self._offer and not self._picker
                and monotonic() >= self._arm_at):
            return self._phase, self._offer

    def _press(self):
        self._pressed = self._approval()

    def _confirm(self):
        pressed, self._pressed = self._pressed, None
        if not self._live() or (self._viewer_pair and not self.isActiveWindow()):
            return self.reject()
        if (not pressed or pressed != self._approval() or not self._approve.isVisible()
                or not self._approve.isEnabled()):
            return
        if self._phase == "send":
            self._start()
        else:
            self._choose(approval=pressed)

    def _choose(self, *, approval=None):
        if self._viewer_pair and not self.isActiveWindow():
            return self.reject()
        if self._picker or self._phase not in ("choice", "review") or not self._live():
            return
        receiving = self._phase == "review"
        # A queued activation of the original Send button must never turn
        # into approval of a newly arrived offer.
        if receiving and (approval is None or approval != self._approval()):
            return
        if not receiving and (approval is not None or not self._send.isVisible()):
            return
        picker = self._picker = QFileDialog(self, tr("选择新的保存位置") if receiving else tr("选择要发送的文件"))
        picker.setSupportedSchemes(["file"])
        picker.setOption(QFileDialog.DontResolveSymlinks)
        picker.setFileMode(QFileDialog.AnyFile if receiving else QFileDialog.ExistingFile)
        if receiving:
            picker.setAcceptMode(QFileDialog.AcceptSave)
            # A peer may supply a validated basename only. Never authorize replacement.
            picker.setOption(QFileDialog.DontConfirmOverwrite)
            picker.selectFile(self._offer.name)
            self._approve.setEnabled(False)
        picker.finished.connect(self._chosen)
        picker.open()

    def _chosen(self, result):
        picker = self.sender()
        if not self._picker or picker is not self._picker:
            return
        self._picker = None
        picker.deleteLater()
        if not self._live():
            return self.reject()
        if result != QDialog.Accepted:
            if self._viewer_pair:
                self._cancel()
            return
        if self._phase not in ("choice", "review"):
            return
        urls = picker.selectedUrls()
        if len(urls) != 1 or not urls[0].isLocalFile() or urls[0].authority():
            self._step(self._phase, _error("invalid"), error=True)
            return
        path = urls[0].toLocalFile()
        offer = self._offer
        self._step("saving" if offer else "preparing", tr("正在检查保存位置…") if offer else tr("正在校验所选文件…"))
        if not self._live():
            return self.reject()

        def prepare(send, cancel):
            next_report = 0.

            def progress(done, total):
                nonlocal next_report
                now = monotonic()
                if now >= next_report or done == total:
                    next_report = now + .12
                    send((done, total))

            try:
                if offer:
                    return Destination(path, offer), ""
                return Source(path, cancel.is_set, progress), ""
            except ResourceError as exc:
                return None, exc.code
            except ValueError:
                return None, "invalid"
            except OSError:
                return None, "io"

        self._job.run(prepare, self._prepared, lambda pair: self._progress(*pair), daemon=True)

    def _prepared(self, result):
        if not self._live():
            return self.reject()
        value, code = result or (None, "failed")
        if code:
            return self._step("review" if self._offer else "choice", _error(code), error=True)
        if self._phase == "preparing":
            self._source = value
            self._show_offer(value.offer)
            self._step("send", tr("确认后，服务器会用文件名、大小和校验值与对方匹配。对方接受后才发送内容。"))
        elif self._phase == "saving":
            transfer = self._transfer
            self._step("active", tr("正在建立文件连接…"))
            if not transfer or transfer is not self._transfer or not self._live():
                value.close()
                return self.reject()
            if not transfer.accept(value):
                value.close()
                transfer.stop()

    def _listen(self):
        if self._viewer_pair and not self.isActiveWindow():
            return self.reject()
        if self._phase == "choice" and not self._picker and self._live():
            self._start()

    def _start(self):
        self._step("active", tr("正在建立文件连接…"))
        if not self._live():
            return self.reject()
        try:
            peer = self._acquire()
            if not self._live():
                return self.reject()
            transfer = self._transfer = Transfer(peer, source=self._source, parent=self)
            transfer.offered.connect(self._offered)
            transfer.status.connect(self._state)
            transfer.progress.connect(self._progress)
            transfer.finished.connect(self._finished)
            transfer.start()
        except (OSError, RuntimeError, ValueError):
            if self._transfer:
                self._transfer.stop()
                self._transfer = None
            self._step("ended", _error("changed"), error=True)

    def _offered(self, item):
        if self._transfer is None or self.sender() is not self._transfer or self._phase != "active":
            return
        if not self._live() or self._source or self._offer or not isinstance(item, Offer):
            return self.reject()
        self._show_offer(item)
        self._step("review", tr("请在 2 分钟内核对文件并选择新位置保存。保留原扩展名，不会覆盖或自动打开文件。"))
        QApplication.alert(self, 5000)

    def _state(self, state):
        if self._transfer is None or self.sender() is not self._transfer or self._phase != "active":
            return
        if state == "waiting":
            note = (tr("请在 90 秒内让对方打开“收发文件”，点“等待接收”。") if self._source else
                    tr("请在 90 秒内让对方打开“收发文件”，选择文件并确认发送。"))
        elif state == "pending":
            note = tr("正在等待对方确认，最长 2 分钟。") if self._source else tr("正在核对文件信息…")
        else:
            note = tr(_STATES.get(state, "正在建立文件连接…"))
        self._status.setText(note)
        self.fit()

    def _progress(self, done, total):
        if self._phase not in ("preparing", "active") or not 0 <= done <= total:
            return
        self._meter.setMaximum(total or 1)
        self._meter.setValue(done if total else 1)
        self._amount.setText(f"{done:,} / {total:,} B")
        if not self._meter.isVisible():
            self._meter.show()
            self._amount.show()
            self.fit()

    def _finished(self, code):
        if self._transfer is None or self.sender() is not self._transfer or self._closed:
            return
        self._transfer = None
        self._job.stop()
        self._discard_picker()
        if not self._live():
            return self.reject()
        if code == "done":
            self._step("ended", tr("对方已校验并保存文件。") if self._source else tr("文件已通过校验并保存。"))
        else:
            self._step("ended", _error(code), error=code not in ("cancelled", "declined"))

    def _cancel(self):
        if not self._transfer:
            return self.reject()
        if self._phase != "stopping":
            code = "declined" if self._phase == "review" else "cancelled"
            self._job.stop()
            if self._viewer_pair:
                transfer, self._transfer = self._transfer, None
                transfer.stop(code)
                return self.reject()
            self._step("stopping", tr("正在停止传输…"))
            self._transfer.stop(code)

    def _discard_picker(self):
        picker, self._picker = self._picker, None
        if picker:
            picker.reject()
            picker.deleteLater()

    def showEvent(self, event):
        super().showEvent(event)
        self._timer.start()

    def done(self, result):
        if not self._finishing:
            self._finishing = True
            super().done(result)

    def hideEvent(self, event):
        self._closed = True
        self._timer.stop()
        self._job.stop()
        self._discard_picker()
        if self._transfer:
            self._transfer.stop()
            self._transfer = None
        super().hideEvent(event)
        # A platform hide can bypass done(). Release the owner's modal slot
        # as well as the transfer, so a new explicit action opens a fresh dialog.
        if not self._finishing:
            self.reject()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and self.isMinimized():
            self.reject()
