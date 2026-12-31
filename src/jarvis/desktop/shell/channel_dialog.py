"""Private phone enrollment on the currently connected Jarvis server."""

import re
from time import monotonic, time
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import uuid4

from PySide6.QtCore import QRect, QRegularExpression, QTimer, Qt
from PySide6.QtGui import QPainter, QRegularExpressionValidator
from PySide6.QtWidgets import QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QScrollArea, QVBoxLayout, QWidget
from shiboken6 import isValid

from ..i18n import bind, labels, tr
from ..design import tool
from ..services.browser import open_chrome_private as open_chrome
from ..services.channels import status_detail, status_kind, status_text, watch_expiry
from ..services.qr import matrix
from ._private_clip import PrivateCopy
from .actions import _ActionRow, _button, _label


_ERROR = labels({
    "busy": "另一台设备正在接入，请稍后重试。",
    "already_bound": "微信仍有其他绑定。请在手机上检查 ClawBot 的切换提示。",
    "incomplete": "微信没有返回完整的本人授权，请在手机上核对绑定。",
    "unsafe": "服务器无法保存授权，请检查配置目录权限。",
    "cancelled": "本次授权已取消。",
    "failed": "未能完成授权。请核对手机和服务器的连接。",
    "timeout": "本次授权已过期。",
    "offline": "服务器暂时连不上该服务。",
    "denied": "授权未通过，请检查账号权限。",
    "approval": "正在等待组织管理员审批。请在钉钉中查看进度。",
    "uncertain": "暂时无法确认创建结果。请在钉钉中查看应用，避免重复创建。",
    "missing_dependency": "服务器缺少接入组件，请更新 Jarvis 服务端。",
})
_POLL = {"starting", "qr", "scanned", "pin_sent", "login", "creating", "pair", "saved"}
_CLIP_TAG = "application/x-jarvis-pairing"


class _Text(QLabel):
    """Wrap long names and codes without inserting breaks in the original value."""

    def __init__(self, *, muted=False, heading=False):
        super().__init__()
        self.setTextFormat(Qt.PlainText)
        self.setWordWrap(True)
        self.setProperty("muted", muted)
        self.setProperty("heading", heading)

    def heightForWidth(self, width):
        if width <= 0 or self.minimumSizeHint().width() <= width:
            return super().heightForWidth(width)
        return self.fontMetrics().boundingRect(QRect(0, 0, width, 0), Qt.TextWrapAnywhere, self.text()).height()

    def paintEvent(self, event):
        if self.minimumSizeHint().width() <= self.width():
            return super().paintEvent(event)
        with QPainter(self) as painter:
            painter.setPen(self.palette().windowText().color())
            painter.drawText(self.contentsRect(), int(Qt.TextWrapAnywhere) | int(Qt.AlignVCenter), self.text())


class _Code(QWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName("channelQr")
        bind(self, 'accessibleName', "微信 ClawBot 绑定二维码")
        self.setFixedSize(280, 280)
        self.rows = ()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), Qt.white)
            step = self.width() // (len(self.rows) + 8)
            offset = (self.width() - step * len(self.rows)) // 2
            for y, row in enumerate(self.rows):
                for x, dark in enumerate(row):
                    if dark:
                        painter.fillRect(offset + x * step, offset + y * step, step, step, Qt.black)


def _valid_url(url, permission):
    if not isinstance(url, str) or not re.fullmatch(r"[!-~]{1,8192}", url) or "\\" in url:
        return False
    try:
        parsed = urlsplit(url)
        if not url.startswith("https://") or not re.fullmatch(
                r"(?:[a-zA-Z0-9-]+\.)*dingtalk\.com", parsed.netloc):
            return False
        if not permission:
            return True
        if parsed.netloc != "open-dev.dingtalk.com" or parsed.path != "/fe/old":
            return False
        route = unquote(parsed.fragment) if parsed.fragment.lower().startswith("%2f") else parsed.fragment
        query = parse_qsl(parsed.query, strict_parsing=True, keep_blank_values=True, max_num_fields=1)
        if (not route.startswith("/personalAuthorization?") or query and
                (query[0][0] != "hash" or unquote(query[0][1]).removeprefix("#") != unquote(route))):
            return False
        fields = parse_qsl(route.split("?", 1)[1], strict_parsing=True, keep_blank_values=True, max_num_fields=24)
    except ValueError:
        return False
    values = dict(fields)
    return bool(len(fields) == len(values) and values.get("flowId") and values.get("userCode")
                and all(re.fullmatch("[a-zA-Z0-9_]{1,64}", key)
                        and not re.search("redirect|url|callback|return|target|next|goto|jump", key, re.I)
                        and re.fullmatch("[a-zA-Z0-9_.~+=:/-]{0,1024}", value)
                        and "://" not in value for key, value in fields))


class ChannelDialog(QDialog):
    def __init__(self, w, channel, *, parent=None):
        super().__init__(parent or w, Qt.Dialog | Qt.CustomizeWindowHint | Qt.WindowTitleHint)
        self.w, self.s, self.channel = w, w.s, channel
        self.scope = self._scope()
        self.epoch = self.s.connection_epoch
        self.state = self.flow = self.url = ""
        self._clipboard = PrivateCopy(self, _CLIP_TAG)
        self._until = self._wall_until = 0
        self._expiry = QTimer(self, interval=250)
        self._expiry.timeout.connect(self._expire_pair)
        self._heartbeat = QTimer(self, singleShot=True)
        self._heartbeat.timeout.connect(self._sync)
        self.closed = self.committed = False
        self.retries = 0
        self.saved_at = None
        self.waiting_since = None
        self.pending = None
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: self._request("poll"))

        self.name = {"weixin": tr("微信 ClawBot"), "dingtalk": tr("钉钉")}[channel]
        self.setObjectName("channelDialog")
        self.setWindowTitle(self.name)
        area = self.screen().availableGeometry()
        self.setMinimumSize(min(420, area.width() - 12), 208)
        layout = QVBoxLayout(self)
        if area.width() < 470:
            layout.setContentsMargins(10, 6, 10, 6)
            layout.setSpacing(4)
        else:
            compact = area.height() < 580
            layout.setContentsMargins(22, 10 if compact else 16, 22, 10 if compact else 18)
            layout.setSpacing(7 if compact else 12)
        header = QHBoxLayout()
        header.addWidget(_label(self.name, heading=True), 1)
        close = tool("close", tr("关闭"), self.reject)
        close.setObjectName("closeChannel")
        header.addWidget(close)
        layout.addLayout(header)
        self.heading = _Text(heading=True)
        self.heading.setObjectName("channelHeading")
        self.heading.setStyleSheet("font-size: 17px;")
        self.detail = _Text(muted=True)
        self.detail.setObjectName("channelDetail")
        self._details = QScrollArea()
        self._details.setFrameShape(QFrame.NoFrame)
        self._details.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._details.setWidgetResizable(True)
        self._details.setWidget(self.detail)
        self._details.viewport().setAutoFillBackground(False)
        self.detail.setAutoFillBackground(False)
        self.qr = _Code()
        self.value = _Text(heading=True)
        self.value.setObjectName("channelValue")
        self.value.setStyleSheet("font-size: 16px;")
        self.pin = QLineEdit()
        self.pin.setObjectName("channelPin")
        self.pin.setEchoMode(QLineEdit.Password)
        bind(self.pin, 'placeholderText', "手机上显示的数字")
        bind(self.pin, 'accessibleName', "微信验证码")
        self.pin.setValidator(QRegularExpressionValidator(QRegularExpression("[0-9]{1,16}"), self.pin))
        self.pin.returnPressed.connect(self._submit)
        self.pin.textChanged.connect(self._validate)
        layout.addWidget(self.heading)
        layout.addWidget(self._details)
        layout.addWidget(self.qr, 0, Qt.AlignCenter)
        layout.addWidget(self.pin)
        layout.addWidget(self.value)
        layout.addStretch()
        self._actions = _ActionRow()
        controls = self._actions.row
        controls.addStretch()
        self.secondary = _button("", self._open)
        self.secondary.setObjectName("channelSecondary")
        self.primary = _button("", self._submit, True)
        self.primary.setObjectName("channelPrimary")
        controls.addWidget(self.secondary)
        controls.addWidget(self.primary)
        layout.addWidget(self._actions)
        self.finished.connect(self._finish)
        self.s.changed.connect(self._sync)
        self._begin()

    def _scope(self):
        s = self.w.s
        return s, s.api, s.api.base, s.data.get("device"), s.data.get("initialProject")

    def _online(self):
        return (self.s.online and not self.s.authorization_lost and not getattr(self.s, "_closed", False)
                and not getattr(self.s.api, "_closed", False) and self._scope() == self.scope)

    def _begin(self):
        kind = status_kind(self.s, self.channel)
        if not self._online():
            self._show("lost", tr("Jarvis 服务器已断开"), tr("重新连接后再试。"))
        elif kind == "unknown":
            self._show("unsupported", tr("没有可用的连接状态"), tr("请确认 Jarvis 服务器已更新。"))
        elif kind == "online":
            self._connected()
        else:
            self.epoch = self.s.connection_epoch
            # A confirmed creation may still be running after this dialog
            # closes. Only remember its ID on this particular live session.
            prior = getattr(self.s, "_ding_enrollment", None)
            if self.channel == "dingtalk" and prior and prior[0] == self.scope[1:]:
                self.flow, self.committed = prior[1], True
            resume = bool(self.flow)
            self.flow = self.flow or uuid4().hex
            self.retries = 0
            self._show("starting", tr("正在检查连接…"))
            self._request("poll" if resume else "start")

    def _sync(self):
        if self.closed:
            return
        if self._scope() != self.scope:
            self.reject()
        elif self._online() and status_kind(self.s, self.channel) == "online":
            self.epoch = self.s.connection_epoch
            if self.state != "connected":
                self._connected()
            else:
                self._refresh_activity()
        elif self.epoch != self.s.connection_epoch or not self._online():
            self.timer.stop()
            self.pending = None
            self.epoch = self.s.connection_epoch
            self._show("lost", tr("连接已变更"), tr("请重新检查接入状态。"), tr("重新检查") if self._online() else "")
            if self._online() and self.flow and self.retries < 3:
                self._begin()
        elif self.state in ("occupied", "connected"):
            self._occupied()
        elif self.state == "lost" and not self.pending and not self.timer.isActive():
            if self.flow and self.retries < 3:
                self._begin()
            elif self.primary.isHidden():
                # Reconnecting must restore the manual action without
                # resetting an exhausted retry budget.
                self._show("lost", tr("服务器已恢复"), tr("请重新检查接入状态。"), tr("重新检查"))

    def _show(self, state, heading, detail="", action="", value="", link=""):
        self._heartbeat.stop()
        if state != "pair" or self.value.text() != value:
            self._forget_copy()
        self.state = state
        self.url = link
        self._link_detail = detail if link else ""
        self.heading.setText(heading)
        self.detail.setText(detail)
        self._details.setVisible(bool(detail))
        self._details.verticalScrollBar().setValue(0)
        self.value.setText(value)
        self.value.setVisible(bool(value))
        if state != "qr":
            self.qr.rows = ()
        self.qr.setVisible(state == "qr")
        if state != "pin":
            self.pin.clear()
        self.pin.setVisible(state == "pin")
        self.primary.setText(action)
        self.primary.setEnabled(True)
        self.primary.setVisible(bool(action))
        bind(self.secondary, 'text', "重新打开 Chrome")
        self.secondary.setVisible(bool(link))
        if state == "pin":
            self._validate()
            self.pin.setFocus()
        self._fit()

    def showEvent(self, event):
        super().showEvent(event)
        self._fit()

    def _fit(self):
        # Use the widest individual action before splitting long captions
        # across rows. Keep the QR code centered as the connection progresses.
        available = self.screen().availableGeometry()
        limit = available.width() - (12 if available.width() < 470 else 32)
        margins = self.layout().contentsMargins()
        padding = margins.left() + margins.right()
        actions = [b for b in (self.primary, self.secondary) if not b.isHidden()]
        for button in actions:
            text = button.text()
            if button.sizeHint().width() > limit - padding and " " in text and "\n" not in text:
                spaces = (i for i, char in enumerate(text) if char == " ")
                split = min(spaces, key=lambda i: abs(i - len(text) // 2))
                button.setText(text[:split] + "\n" + text[split + 1:])
        widest = max((b.sizeHint().width() for b in actions), default=0)
        width = min(limit, max(456, widest + padding))
        for label in (self.heading, self.value):
            if not label.isHidden():
                label.setMinimumHeight(label.heightForWidth(width - padding))
        if not self._details.isHidden():
            self._details.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            self.detail.setMinimumHeight(self.detail.heightForWidth(width - padding))
            self._details.setFixedHeight(self.detail.minimumHeight())
            self._details.setFocusPolicy(Qt.NoFocus)
        self._actions.arrange(width - padding)
        self.layout().activate()
        height = self.layout().totalHeightForWidth(width)
        if not self.isVisible():
            self.resize(width, height)
            return
        bounds = available.adjusted(4, 4, -4, -4)
        frame = self.frameGeometry()
        if self.state in ("connected", "occupied") and not self._details.isHidden():
            # Keep the actions reachable on a short display, including with
            # large fonts. Only the activity text needs to scroll.
            overhead = frame.height() - self.height() + height - self._details.height()
            room = max(32, bounds.height() - overhead)
            if self._details.height() > room:
                bar = self._details.verticalScrollBar().sizeHint().width()
                self.detail.setMinimumHeight(self.detail.heightForWidth(width - padding - bar))
                self._details.setFixedHeight(room)
                self._details.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
                self._details.setFocusPolicy(Qt.StrongFocus)
                self.layout().activate()
                height = self.layout().totalHeightForWidth(width)
        if self.state == "qr":
            # Account for the native title bar and keep the QR modules whole.
            overhead = frame.height() - self.height() + height - self.qr.height()
            side = max(len(self.qr.rows) + 8, min(280, bounds.height() - overhead))
            if side != self.qr.height():
                self.qr.setFixedSize(side, side)
                self.layout().activate()
                height = self.layout().totalHeightForWidth(width)
        self.resize(width, height)
        resized = self.frameGeometry()
        x = frame.left() + (frame.width() - resized.width()) // 2
        x = max(bounds.left(), min(x, bounds.right() + 1 - resized.width()))
        y = frame.top() + (frame.height() - resized.height()) // 2
        y = max(bounds.top(), min(y, bounds.bottom() + 1 - resized.height()))
        if x != resized.left() or y != resized.top():
            self.move(x, y)

    def _validate(self):
        if self.state == "pin":
            self.primary.setEnabled(self.pin.hasAcceptableInput())

    def _open(self):
        if self.closed or not self.url:
            return
        if not self._online() or self.epoch != self.s.connection_epoch:
            return self._sync()
        detail = self._link_detail if open_chrome(self.url) else tr("无法打开 Google Chrome，请检查安装后重试。")
        if self.detail.text() != detail:
            self.detail.setText(detail)
            self._details.setVisible(bool(detail))
            self._fit()

    def _forget_copy(self):
        self._expiry.stop()
        self._clipboard.clear()

    def _expire_pair(self):
        # A final poll may be stalled. Hide the phrase and end this copy,
        # but let the server still confirm an in-flight redemption.
        if (self.state == "pair" and self.value.text()
                and (monotonic() >= self._until or time() >= self._wall_until)):
            self._show("pair", tr("私聊绑定 Jarvis"), tr("本次授权已过期。"))

    def _copy(self):
        if not self._online() or self.epoch != self.s.connection_epoch:
            return self._sync()
        self._expire_pair()
        if self.state == "pair" and self.value.text():
            copied = self._clipboard.write(self.value.text())
            if copied is not None:
                bind(self.primary, 'text', "已复制" if copied else "点击重试")

    def _submit(self):
        if self.closed or self.primary.isHidden() or not self.primary.isEnabled():
            return
        if self.state == "pair":
            return self._copy()
        if self.pending:
            return
        if self.state == "pin":
            self._request("pin", pin=self.pin.text())
        elif self.state in ("permission", "confirm"):
            self._request(self.state)
        elif self.state == "connected":
            self.accept()
        else:
            self._begin()

    def _end(self, cancel=False):
        self.timer.stop()
        self.saved_at = None
        self.waiting_since = None
        self.pending = None
        flow, self.flow = self.flow, ""
        if not cancel and self.channel == "dingtalk":
            self.s._ding_enrollment = None
            self.committed = False
        if cancel and not self.committed and flow and self._online() and self.epoch == self.s.connection_epoch:
            self.s.api.post("channels", dict(channel=self.channel, id=flow, action="cancel"), None, lambda _: None)

    def _finish(self, result):
        self.closed = True
        self._end(cancel=True)
        self._forget_copy()
        self._heartbeat.stop()
        self.detail.clear()
        self.qr.rows = ()
        self.pin.clear()
        self.value.clear()
        self.url = ""

    def _connected(self):
        self._end()
        self._show("connected", tr("已连接"), tr("本人私聊已绑定到 Jarvis。"), tr("完成"))
        self._refresh_activity()

    def _refresh_activity(self):
        # Only use the current session snapshot. An enrollment response can
        # lose a race with an unbind or a newer watch event.
        note = tr("本人私聊已绑定到 Jarvis。")
        if status_kind(self.s, self.channel) == "online":
            detail = status_detail(self.s, self.channel)
            if detail:
                note += "\n\n" + detail
            watch_expiry(self._heartbeat, self.s, self.channel)
        if self.detail.text() != note:
            self.detail.setText(note)
            self._fit()

    def _occupied(self):
        self._end()
        channels = self.s.data.get("channels")
        info = channels.get(self.channel) if isinstance(channels, dict) else None
        configured = isinstance(info, dict) and info.get("configured") is True
        detail = status_detail(self.s, self.channel)
        if not detail:
            detail = tr("已保留原配置。") if configured else tr("请重新检查接入状态。")
        refresh = configured and info.get("state") == "auth_error"
        self._show("occupied", status_text(self.s, self.channel), detail, tr("刷新") if refresh else tr("重新检查"))

    def _request(self, action, **params):
        if self.closed or self.pending or not self.flow:
            return
        if not self._online() or self.epoch != self.s.connection_epoch:
            return self._sync()
        if action == "poll" and self.waiting_since is not None:
            # The previous login is closing. Retry this same start ID only.
            # A poll cannot create the replacement flow once the old one exits.
            action = "start"
        ticket = self.pending = object()
        if action == "confirm":
            self.s._ding_enrollment = self.scope[1:], self.flow
            self.committed = True
        if action == "pin":
            self._show("pin_sent", tr("正在核对验证码…"))
        if action in ("confirm", "permission"):
            self._show("creating", tr("正在接入 Jarvis…"))

        def received(data):
            if not isValid(self) or self.closed or self.pending is not ticket:
                return
            self.pending = None
            if not self._online() or self.epoch != self.s.connection_epoch:
                return self._sync()
            if data is None:
                self.retries += 1
                if self.retries < 3:
                    self._show("lost", tr("正在恢复连接…"))
                    self.timer.start(2000)
                else:
                    self._show("lost", tr("暂时无法确认接入进度"), tr("重新连接后可以继续检查。"), tr("重新检查"))
                return
            if not isinstance(data, dict) or data.get("channel") != self.channel:
                return self._invalid()
            self.retries = 0
            self._render(data, sent)
            if self.flow and self.state in _POLL:
                self.timer.start(1500)

        sent = monotonic(), time()
        self.s.api.post("channels", dict(channel=self.channel, id=self.flow, action=action, **params),
                        received, lambda _: received(None))

    def _render(self, data, sent=None):
        state = data.get("state")
        if state == "starting" and data.get("retryStart") is True:
            self.waiting_since = self.waiting_since or monotonic()
            if monotonic() - self.waiting_since >= 60:
                self._end()
                self._show("timeout", tr("暂时无法确认接入进度"), tr("重新连接后可以继续检查。"), tr("重新检查"))
                return
            self._show("starting", tr("正在恢复连接…"))
            return
        self.waiting_since = None
        if state == "connected":
            self._connected()
            self.s.refresh()
            return
        if state == "occupied":
            self._occupied()
            self.s.refresh()
            return
        if state == "saved":
            self.saved_at = self.saved_at or monotonic()
            if data.get("connection") in ("offline", "auth_error", "invalid_config", "missing_dependency",
                                          "storage_error", "worker_error") or monotonic() - self.saved_at >= 60:
                self._end()
                self._show("occupied", tr("授权已保存，暂未连接"), tr("请稍后重新检查连接状态。"), tr("重新检查"))
                self.s.refresh()
            else:
                self._show(state, tr("授权已保存，正在连接…"))
            return
        if state == "starting":
            self._show(state, tr("正在检查连接…"))
            return
        if self.channel == "weixin":
            if state == "qr":
                try:
                    text = data["qr"]
                    if not isinstance(text, str) or not re.fullmatch("[!-~]{1,2048}", text):
                        raise ValueError
                    self.qr.rows = matrix(text)
                except (ValueError, KeyError):
                    return self._invalid()
                self.qr.update()
                self._show(state, tr("用本人微信扫一扫"), tr("确认后可操作已连接的电脑，原助手可能断开。请勿转发二维码。"))
                return
            if state in ("scanned", "pin_sent"):
                self._show(state, tr("请在微信中确认") if state == "scanned" else tr("正在核对验证码…"))
                return
            if state == "pin":
                self._show(state, tr("输入微信验证码"), tr("仅在此处输入手机上显示的数字。"), tr("确认"))
                return
        else:
            if state in ("login", "permission"):
                link = data.get("url")
                permission = state == "permission"
                if not _valid_url(link, permission):
                    return self._invalid()
                same_link = self.url == link and self.state == state
                if same_link and (permission or "code" not in data):
                    return
                if permission:
                    self._show(state, tr("确认钉钉权限"), tr("请在钉钉官方页面确认授权。"), tr("已授权，继续"), link=link)
                else:
                    code = data.get("code")
                    if not isinstance(code, str) or not re.fullmatch("[A-Za-z0-9-]{4,64}", code):
                        return self._invalid()
                    if same_link:
                        if self.value.text() != code:
                            self.value.setText(code)
                            self._fit()
                        return
                    self._show(state, tr("用钉钉扫码登录"), tr("扫码后选择组织。仅在钉钉官方页面按提示输入授权码。"),
                               value=code, link=link)
                self._open()
                return
            if state == "confirm":
                org = data.get("organization")
                if not isinstance(org, str) or not org.isprintable() or not 0 < len(org.strip()) <= 72:
                    return self._invalid()
                self._show(state, tr("核对钉钉组织"), tr("将在以下组织创建 Jarvis 机器人。"), tr("确认创建 Jarvis"), org)
                return
            if state == "creating":
                self._show(state, tr("正在接入 Jarvis…"))
                return
            if state == "pair":
                phrase, seconds = data.get("phrase"), data.get("expiresIn")
                if (not isinstance(phrase, str) or not re.fullmatch("绑定 [A-Za-z0-9_-]{16}", phrase)
                        or type(seconds) is not int or not 0 < seconds <= 600):
                    return self._invalid()
                started, wall = sent or (monotonic(), time())
                until, wall_until = started + seconds, wall + seconds
                if self.state == "pair" and self.value.text() == phrase:
                    until = min(until, self._until)
                    wall_until = min(wall_until, self._wall_until)
                self._until, self._wall_until = until, wall_until
                if monotonic() >= until or time() >= wall_until:
                    return self._show("pair", tr("私聊绑定 Jarvis"), tr("本次授权已过期。"))
                self._show(state, tr("私聊绑定 Jarvis"), tr("在钉钉中搜索 Jarvis，仅在机器人单聊发送下面整行。绑定后可操作已连接的电脑。口令还剩 {} 秒。", seconds), tr("复制口令"), phrase)
                self._expiry.start()
                return
        if not isinstance(state, str) or state not in _ERROR:
            return self._invalid()
        self._end()
        retry = "" if state in ("uncertain", "approval", "unsafe", "missing_dependency") else tr("重试")
        self._show(state, tr("接入尚未完成"), _ERROR[state], retry)

    def _invalid(self):
        self._end(cancel=True)
        self._show("invalid", tr("无法识别授权信息"), tr("请检查 Jarvis 服务端版本。"))
