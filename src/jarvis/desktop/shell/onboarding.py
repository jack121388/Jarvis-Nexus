"""Mandatory first-run setup and verification of saved Jarvis connections."""
from __future__ import annotations

import re
import sys
import time
from urllib.parse import urlsplit

from PySide6.QtCore import QEventLoop, QRectF, QTimer, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QScrollArea, QStackedWidget, QVBoxLayout, QWidget,
)

from ..i18n import selector, bind, labeled, labels, tr
from ..design import color, icon, motion_curve, motion_enabled, on_motion_disabled
from ..services.browser import open_chrome
from ..services.connection import pending_server, remember_enrollment
from ..remote import access
from ..services.transport import Api, normalize_base
from .onboarding_deploy import Permissions, SelectableValue
from .onboarding_network import ActionRow, Connection, button as _button, heading, label as _label
from .setting_controls import LanguageChoice

_VERIFY = "https://auth.openai.com/codex/device"
_SECURITY = "https://chatgpt.com/#settings/Security"
_CHROME_ERROR = "未能打开 Google Chrome。请安装或启动 Chrome 后重试。"
_AUTH_ERROR = "未找到 Google Chrome，请在可信设备上用 Chrome 打开上方地址。"
_DEVICES = labels({"windows": "Windows", "mac": "Mac", "dev": "本机开发环境"})
_COMPANION = 2


class _Progress(QWidget):
    """Only the active step moves. Page content and keyboard focus change immediately."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(4)
        self.step = 0
        self.position = 0.
        self.waiting = False
        self.slide = QVariantAnimation(self)
        self.slide.setDuration(180)
        self.slide.setEasingCurve(motion_curve())
        self.slide.valueChanged.connect(self._move)
        self.pulse = QVariantAnimation(self)
        self.pulse.setDuration(1500)
        self.pulse.setLoopCount(-1)
        self.pulse.setStartValue(1.)
        self.pulse.setKeyValueAt(.5, .48)
        self.pulse.setEndValue(1.)
        self.pulse.valueChanged.connect(self.update)
        on_motion_disabled(self._finish)

    def select(self, step):
        self.step = step
        self.slide.stop()
        self.busy(False)
        if self.isVisible() and motion_enabled() and self.position != step:
            self.slide.setStartValue(self.position)
            self.slide.setEndValue(float(step))
            self.slide.start()
        else:
            self._move(float(step))

    def _move(self, value):
        self.position = value
        self.update()

    def busy(self, active):
        self.waiting = active
        if active and self.isVisible() and motion_enabled():
            self.pulse.start()
        else:
            self.pulse.stop()
        self.update()

    def _finish(self):
        self.slide.stop()
        self.pulse.stop()
        self._move(float(self.step))

    def showEvent(self, event):
        super().showEvent(event)
        self.busy(self.waiting)

    def hideEvent(self, event):
        self._finish()
        super().hideEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            if self.isRightToLeft():
                painter.translate(self.width(), 0)
                painter.scale(-1, 1)
            span = (self.width() + 8) / 3
            for index in range(3):
                painter.setBrush(QColor(color("ok" if index < self.step else "line")))
                painter.drawRoundedRect(QRectF(index * span, 0, span - 8, 4), 2, 2)
            if self.pulse.state() == self.pulse.State.Running:
                painter.setOpacity(self.pulse.currentValue())
            painter.setBrush(QColor(color("accent" if self.waiting else "fg")))
            painter.drawRoundedRect(QRectF(self.position * span, 0, span - 8, 4), 2, 2)


class SetupDialog(QDialog):
    def __init__(self, parent=None, base="", *, startup=False):
        super().__init__(parent)
        bind(self, 'windowTitle', "设置 Jarvis")
        screen = self.screen().availableGeometry()
        self.resize(min(604, screen.width() - 32), min(540, screen.height() - 56))
        self.setMinimumSize(min(350, self.width()), min(320, self.height()))
        self.base = self._consent = ""
        self.desktop_scope = ""
        self._restoring = bool(startup and base)
        # A partially completed first run can suggest the enrolled endpoint,
        # but it must still go through connection, consent and account checks.
        self._pending_base = pending_server() if startup and not base else None
        self._first = True
        self.step = 0
        self.api = None
        self._serial = 0
        self._active = self._ready = self._opened = False
        self._after_cancel = None
        self._deadline = 0
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._poll)
        self._clock = QTimer(self)
        self._clock.timeout.connect(self._countdown)
        self._focus_timer = QTimer(self, singleShot=True)
        self._focus_timer.timeout.connect(self._reveal_focus)
        self.finished.connect(self._disconnect)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        header = QHBoxLayout()
        mark = QLabel()
        mark.setPixmap(icon("mark", 28).pixmap(28, 28))
        header.addWidget(mark)
        brand = QLabel("Jarvis")
        brand.setMinimumWidth(60)
        brand.setStyleSheet("font-size: 17px; font-weight: 600")
        header.addWidget(brand)
        header.addStretch()
        self.language = selector(self, self._language_changed, factory=LanguageChoice)
        header.addWidget(self.language)
        layout.addLayout(header)
        progress = QVBoxLayout()
        progress.setSpacing(6)
        captions = QHBoxLayout()
        captions.setSpacing(8)
        self.steps = []
        for _ in range(3):
            item = _label()
            item.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.steps.append(item)
            captions.addWidget(item, 1)
        progress.addLayout(captions)
        self.progress = _Progress()
        progress.addWidget(self.progress)
        layout.addLayout(progress)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages, 1)
        self.connection = Connection(self, base or self._pending_base or "")
        if startup and parent is None and sys.platform in ("win32", "darwin"):
            share = labeled(_button, "受邀共享屏幕", self._companion)
            share.setIcon(icon("desktop", 16))
            row = ActionRow()
            row.addWidget(share)
            row.addStretch()
            self.connection.layout().insertLayout(self.connection.layout().count() - 1, row)
        self.server = self.connection.server
        self._add_page(self.connection)
        self.permissions = Permissions(self)
        self.permission = self.permissions.permission
        self.trust = self.permissions.trust
        self._add_page(self.permissions)

        account = self._page("连接 Codex")
        self.account = _label()
        self.account.setProperty("heading", True)
        account.addWidget(self.account)
        self.detail = _label(muted=True)
        account.addWidget(self.detail)
        access = ActionRow()
        self.login_button = labeled(_button, "使用 ChatGPT 登录", self._start_login, True)
        self.security_button = labeled(_button, "打开安全设置", lambda: self.browse(_SECURITY))
        self.security_button.setIcon(icon("newTab", 16))
        access.addWidget(self.login_button)
        access.addWidget(self.security_button)
        access.addStretch()
        account.addLayout(access)
        self.url = _label(_VERIFY)
        self.url.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        account.addWidget(self.url)
        self.code = SelectableValue("登录设备码")
        account.addWidget(self.code)
        self.countdown = _label(muted=True)
        account.addWidget(self.countdown)
        actions = ActionRow()
        self.open_button = labeled(_button, "重新打开授权页", self._authorize, True)
        self.retry_login = labeled(_button, "核对登录状态", self._poll, True)
        self.cancel_login = labeled(_button, "取消登录", self._cancel)
        actions.addWidget(self.open_button)
        actions.addWidget(self.retry_login)
        actions.addWidget(self.cancel_login)
        actions.addStretch()
        account.addLayout(actions)
        account.addStretch()

        self.status = _label()
        bind(self.status, 'accessibleName', "设置状态")
        layout.addWidget(self.status)
        footer = ActionRow()
        self.back_button = labeled(_button, "取消", self._back)
        self.back_button.setProperty("flat", True)
        self.edit_button = labeled(_button, "重新配置", self._choose_server)
        self.next_button = labeled(_button, "检查连接", self._forward, True)
        footer.addWidget(self.back_button)
        footer.addStretch()
        footer.addWidget(self.edit_button)
        footer.addWidget(self.next_button)
        layout.addLayout(footer)
        self._show_step(0)
        self.connection.show_mode(self.connection.mode)

    def _companion(self):
        if (self.step == 0 and not self._restoring and self.connection.isVisible()
                and self.connection.isEnabled()):
            self.done(_COMPANION)

    def _language_changed(self):
        self._step_labels()
        if self.step == 0:
            self.connection.show_mode(self.connection.mode, translate=True)
            if self._notice:
                self._localized_message(*self._notice)

    def _step_labels(self):
        names = (tr("设备"), tr("权限"), tr("登录"))
        width = (self.width() - self.layout().contentsMargins().left() * 2 - 16) // 3
        compact = any(item.fontMetrics().horizontalAdvance(f"{i + 1}  {names[i]}") > width
                      for i, item in enumerate(self.steps))
        for i, item in enumerate(self.steps):
            prefix = f"{i + 1} / 3" if compact else str(i + 1)
            item.setText(f"{prefix}  {names[i]}")
            item.setVisible(not compact or i == self.step)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        x = 8 if self.width() < 370 else 16 if self.width() < 490 else 28
        y = 12 if self.height() < 450 else 22
        self.layout().setContentsMargins(x, y, x, y)
        self.layout().setSpacing(8 if self.height() < 450 else 12)
        self._step_labels()
        self._fit_message()
        self._focus_timer.start()

    def _add_page(self, page):
        scroll = QScrollArea()
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(page)
        self.pages.addWidget(scroll)

    def _page(self, title):
        page = QWidget()
        box = QVBoxLayout(page)
        box.setContentsMargins(0, 4, 0, 0)
        box.setSpacing(12)
        box.addWidget(labeled(heading, title))
        self._add_page(page)
        return box

    def _message(self, text="", error=False):
        self._notice = None
        self._status_tone = "error" if error else "muted"
        self.status.setStyleSheet("color: " + color(self._status_tone))
        self._status_text = " ".join(text.splitlines())
        self.status.setAccessibleDescription(self._status_text)
        self._fit_message()
        self.status.setVisible(bool(self._status_text))

    def _fit_message(self):
        # Keep complete instructions whenever they fit, including after resizing.
        text = self._status_text
        metrics = self.status.fontMetrics()
        margins = self.layout().contentsMargins()
        width = max(1, self.width() - margins.left() - margins.right() - 2)
        height = max(metrics.height(), self.height() // 6)

        def fits(value):
            rect = metrics.boundingRect(0, 0, width, 10000, int(Qt.TextWordWrap), value)
            return rect.width() <= width and rect.height() <= height

        if not text or fits(text):
            self.status.setText(text)
            self.status.setToolTip("")
            return
        low, high = 0, len(text)
        while low + 1 < high:
            mid = (low + high) // 2
            if fits(text[:mid] + "…"):
                low = mid
            else:
                high = mid
        self.status.setText(text[:low].rstrip() + "…")
        self.status.setToolTip(text)  # The shared tooltip filter escapes plain text.

    def _localized_message(self, source, error=False):
        # Only fixed notices and local validation are re-evaluated on language changes.
        self._message(source() if callable(source) else tr(source), error)
        self._notice = (source, error)

    def browse(self, url, error=_CHROME_ERROR):
        if open_chrome(url):
            if self._notice and self._notice[0] in (_CHROME_ERROR, _AUTH_ERROR):
                self._message()
            return True
        self._localized_message(error, True)
        return False

    def showEvent(self, event):
        super().showEvent(event)
        self._begin()
        self._focus_timer.start()

    def focus_action(self, widget):
        if QApplication.activePopupWidget():
            return  # A network result can arrive while the user searches for a language.
        widget.setFocus()
        # The scroll range changes after the new controls have been laid out.
        self._focus_timer.start()

    def _reveal_focus(self):
        focus = self.focusWidget()
        scroll = self.pages.currentWidget()
        if focus and focus.isVisible() and scroll.widget().isAncestorOf(focus):
            self.layout().activate()  # Wrapped footer actions can shrink the viewport.
            # ensureWidgetVisible may reveal only the caret in an editable field.
            y = focus.mapTo(scroll.widget(), focus.rect().center()).y()
            margin = min(focus.height() // 2 + 12, scroll.viewport().height() // 2)
            scroll.ensureVisible(0, y, 0, margin)

    def _begin(self):
        if self._first:
            self._first = False
            if self._restoring:
                self._connect()
            else:
                self.connection.begin()

    def refresh_theme(self):
        self._style_steps()
        self.status.setStyleSheet("color: " + color(self._status_tone))
        for widget in (self.permission, self.trust, self.permissions.device, self.permissions.fingerprint):
            widget.refresh_theme()

    def _style_steps(self):
        for number, item in enumerate(self.steps):
            item.setStyleSheet(
                "font-weight: 600; color: " + color("fg") if number == self.step else
                "color: " + color("ok" if number < self.step else "muted"))

    def _show_step(self, step):
        self._serial += 1
        self._focus_timer.stop()
        self.step = step
        self.language.setVisible(step == 0)
        self.pages.setCurrentIndex(step)
        self.pages.currentWidget().verticalScrollBar().setValue(0)
        self.progress.select(step)
        self._style_steps()
        self._step_labels()
        self._message()
        self._clear_code()
        self._ready = False
        bind(self.back_button, "text", "上一步" if step and not self._restoring else "取消")
        self.back_button.setEnabled(True)
        self.edit_button.setVisible(self._restoring)
        self._primary_next(True)
        self.next_button.show()
        if step == 2:
            self._profile()

    def _forward(self):
        if not self.next_button.isEnabled() or self.next_button.isHidden():
            return
        if self.step == 0:
            self.connection.forward()
        elif self.step == 1:
            self.permissions.forward()
        elif self._ready:
            self.accept()
        else:
            self._profile()

    def _back(self):
        if self.step == 0 or self._restoring:
            self.reject()
        elif self._active:
            self._cancel_then(self._choose_server)
        elif self.permissions.job.running:
            if self.permissions.pairing:
                self.connection_error("已停止等待配对。如果配对码已使用，请重新生成。", pair=True)
            else:
                self.connection_error(tr("已请求停止部署。服务器上已完成的步骤会保留。"))
        else:
            self._choose_server()

    def done(self, result):
        if result == QDialog.DialogCode.Accepted and not (
                self.step == 2 and self._ready and self.base and self._consent == self.base):
            return
        # A saved address is not a grant. Only a local permissions step that
        # explicitly described sharing can enable it for a verified group.
        if (result == QDialog.DialogCode.Accepted and self.desktop_scope
                and not self._restoring and self.permission.isChecked()):
            try:
                access.save(self.base, self.desktop_scope, True)
            except (OSError, ValueError):
                self._localized_message("未能保存连接设置，请检查本机配置目录的写入权限。", True)
                return
        super().done(result)

    def reject(self):
        if self._cancelling:
            # A close request outranks returning to the previous page. Let
            # the original cancellation finish without sending another one.
            self._after_cancel = super().reject
        elif self._active:
            self._cancel_then(super().reject)
        else:
            super().reject()

    def _close_api(self):
        self._serial += 1
        self._clear_code()
        if self.api is not None:
            self.api.close()
            self.api = None

    def _disconnect(self):
        self._focus_timer.stop()
        self.connection.pause()
        self.permissions.reset()
        self._close_api()

    def _choose_server(self):
        self._disconnect()
        self._consent = ""
        self.desktop_scope = ""
        self._restoring = False
        self._show_step(0)
        self.connection.begin()

    def connection_error(self, text, *, pair=False):
        self._active = False
        if pair:
            self.connection.mode = "pair"
        elif self._restoring:
            self.connection.mode = "manual"
        self._choose_server()
        if pair:
            self._localized_message(text, True)
        else:
            self._message(text, True)

    def _request(self, path, done, failed, body=None):
        # Callbacks from an earlier step must never validate a different address.
        self._serial += 1
        ticket = self._serial
        # Silent checks for an existing code should not flash on each poll.
        self.progress.busy(path != "login" or not self.code.text())

        def current(fn):
            def deliver(value):
                if ticket == self._serial:
                    self.progress.busy(False)
                    if (fn is failed and not self._cancelling
                            and (getattr(value, "status", None) == 403 or
                                 (isinstance(value, str) and ("设备未获授权" in value or tr("设备未获授权或连接已更新，请重新连接") == value)))):
                        self.connection_error("这台电脑尚未获准访问。请使用配对码或部署服务器。",
                                              pair=True)
                        return
                    fn(value)
            return deliver

        run = self.api.get if body is None else self.api.post
        run(path, body or {}, current(done), current(failed))

    def confirm_deployment(self, target, local, key_file):
        self.connection.pause()
        self._show_step(1)
        self.permissions.show_consent(f"{_DEVICES[local]}   →   {target}", (target, local, key_file))

    def confirm_pairing(self, base, code):
        self.connection.pause()
        self._show_step(1)
        self.permissions.show_consent(base, code=code)

    def _remember_enrollment(self):
        if self._pending_base is None or self._pending_base == self.base:
            return
        try:
            remember_enrollment(self.base)
        except (OSError, ValueError):
            return  # An optional prefill must not prevent finishing setup.
        self._pending_base = self.base

    def _connect(self, *, deployed=""):
        self._close_api()
        self.connection.pause()
        if deployed:
            self.connection.mode = "manual"
            self.server.setText(deployed)
        try:
            self.base = normalize_base(deployed or self.server.text())
        except ValueError as exc:
            self.connection_error(str(exc))
            return
        if deployed:
            # The credential is already installed, even if /connect fails.
            self._remember_enrollment()
        self.connection.setEnabled(False)
        self.next_button.setEnabled(False)
        self._localized_message("正在检查连接和设备登记…")
        self.api = Api(self.base, self)

        def connected(data):
            name = data.get("device") if isinstance(data, dict) else None
            address = urlsplit(self.base)
            dev = address.scheme == "http" and address.hostname in ("127.0.0.1", "::1")
            expected = "dev" if dev else {"win32": "windows", "darwin": "mac"}.get(sys.platform)
            if (not isinstance(name, str) or name != expected or
                    type(data.get("api")) is not int or data["api"] != 1):
                self.connection_error(tr("未能验证本机身份，请核对服务器和设备登记。"))
                return
            self._identity = name
            self.desktop_scope = access.scope_of(data) if name in ("mac", "windows") else ""
            if self._restoring or deployed:
                self.approved()
            else:
                self._show_step(1)
                self.permissions.show_consent(f"{_DEVICES[name]}   ·   {self.base}")

        self._request("connect", connected, self.connection_error)

    def approved(self):
        if self._restoring or self.permission.isChecked():
            self._remember_enrollment()
            self._consent = self.base
            self._show_step(2)

    def _profile(self):
        self._clear_code()
        self._message()
        self._active = self._ready = False
        bind(self.account, 'text', "正在检查服务器上的登录状态…")
        self.detail.clear()
        self.login_button.hide()
        self.security_button.hide()
        self.next_button.show()
        bind(self.next_button, 'text', "重新检查")
        self.next_button.setEnabled(False)

        def failed(message):
            # Only resume a saved workspace after /connect verified this device.
            # Session obtains fresh credentials and retries the profile separately.
            if (self._restoring and self._consent == self.base and getattr(message, "status", None) == 503
                    and message == tr("暂时无法确认 Codex 登录状态，请稍后重新检查。")):
                self._ready = True
                self.accept()
                return
            bind(self.account, 'text', "暂时无法确认登录状态")
            self._message(message, True)
            self.next_button.setEnabled(True)

        def received(data):
            account = data.get("account") if isinstance(data, dict) else None
            if not isinstance(account, dict) or type(account.get("loggedIn")) is not bool:
                return failed(tr("请检查服务器的 Codex 配置。"))
            if not account["loggedIn"]:
                return self._signed_out()
            self._ready = True
            if self._restoring:
                self.accept()
                return
            method = {"chatgpt": "ChatGPT", "apiKey": tr("API 密钥")}.get(str(account.get("method")), "Codex")
            self.account.setText(tr("服务器已通过 {} 登录", method))
            bind(self.detail, 'text', "将沿用这份登录。已授权的设备共用服务器上的账号和额度。")
            if data.get("modelsUnavailable") is True:
                self._message(tr("模型列表暂不可用，进入 Jarvis 后会自动重试。"))
            bind(self.next_button, 'text', "进入 Jarvis")
            self._primary_next(True)
            self.next_button.setEnabled(True)
            self.next_button.setFocus()

        self._request("profile", received, failed)

    def _primary_next(self, primary):
        self.next_button.setProperty("primary", primary)
        self.next_button.style().unpolish(self.next_button)
        self.next_button.style().polish(self.next_button)

    def _clear_code(self):
        self._timer.stop()
        self._clock.stop()
        self.code.clear()
        self.countdown.clear()
        for widget in (self.code, self.countdown, self.url, self.open_button, self.retry_login, self.cancel_login):
            widget.hide()

    def _signed_out(self, message="", error=False):
        self._clear_code()
        self._active = False
        bind(self.account, 'text', "服务器上的 Codex 尚未登录")
        self._restoring = False
        self.edit_button.hide()
        bind(self.back_button, 'text', "上一步")
        bind(self.detail, 'text', "登录后，已登记的设备将共用服务器上的账号。若尚未启用设备码登录，请在 ChatGPT 设置的「安全」中开启。")
        self.security_button.show()
        self.login_button.show()
        self._primary_next(False)
        self.next_button.setEnabled(True)
        self.next_button.show()
        self._message(message, error)
        self.focus_action(self.login_button)

    def _start_login(self):
        if self.login_button.isHidden() or self._active or self._ready or self.step != 2:
            return
        self._message()
        self._opened = False
        bind(self.account, 'text', "正在申请设备码…")
        self.detail.clear()
        self.login_button.hide()
        self.security_button.hide()
        self.next_button.hide()

        def start(data):
            if not isinstance(data, dict) or data.get("device") != self._identity or not self.api.token:
                self.connection_error(tr("设备身份已变更，请重新验证连接。"))
                return
            self._active = True
            self.cancel_login.show()
            self._request("login", self._progress, self._failure, {"action": "start"})

        # A device token is only needed for the user's explicit sign-in request.
        self._request("state", start, self._failure)

    def _poll(self):
        if self._active and not self._cancelling:
            self._timer.stop()
            self.retry_login.setEnabled(False)
            self._request("login", self._progress, self._failure)

    def _failure(self, message):
        if not self._active:
            self._signed_out(message + tr("。请先重新检查登录状态。"), True)
            return
        # The server may still own a live device code even if the start reply
        # was lost. Only query the existing attempt until its state is known.
        first_failure = self.retry_login.isHidden()
        if first_failure:
            self._clear_code()
        bind(self.account, 'text', "暂时无法确认登录状态")
        bind(self.detail, 'text', "服务器可能仍在等待授权。连接恢复后会自动核对，不会重复申请设备码。")
        self._message(message, True)
        self.retry_login.setEnabled(True)
        self.retry_login.show()
        self.cancel_login.show()
        if first_failure:
            self.focus_action(self.retry_login)
        self._timer.start(3000)

    def _progress(self, result):
        state = result.get("state") if isinstance(result, dict) else None
        if not isinstance(state, str):
            return self._failure(tr("无法验证登录响应"))
        if not self.retry_login.isHidden():
            self.retry_login.hide()
            bind(self.account, 'text', "正在确认登录结果…")
            self.detail.clear()
            self._message()
        if state in ("done", "authenticated", "idle"):
            self._profile()
        elif state in ("starting", "cancelling"):
            self.progress.busy(True)
            if self.code.text():
                self._clear_code()
                self.cancel_login.show()
                self.detail.clear()
                bind(self.account, 'text', "正在确认登录结果…")
            self._timer.start(1800)
        elif state == "pending":
            code, ttl = result.get("userCode"), result.get("expiresIn")
            if (result.get("verificationUrl") != _VERIFY
                    or not isinstance(code, str) or not 6 <= len(code) <= 32
                    or not re.fullmatch(r"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*", code)
                    or type(ttl) is not int or not 0 < ttl <= 900):
                self._cancel_then(lambda: self._signed_out(tr("登录信息无效或已过期，请重新申请。"), True))
                return
            bind(self.account, 'text', "在 OpenAI 官方授权页输入设备码")
            bind(self.detail, 'text', "只在下方地址输入此码，请勿分享给他人。授权完成后会自动检测。")
            self.url.show()
            new_code = self.code.text() != code
            if new_code:
                size = "24px; letter-spacing: 2px" if len(code) <= 16 else "14px"
                self.code.setStyleSheet("QTextEdit { padding: 5px 0; border: none; font-size: "
                                        + size + "; font-weight: 600 }")
                self.code.setPlainText(code)
            self.code.show()
            self.open_button.show()
            self.countdown.show()
            if new_code:
                self.focus_action(self.code)
            self._deadline = time.monotonic() + ttl
            self._clock.start(1000)
            self._countdown()
            if not self._opened:
                self._opened = True
                self._authorize()
            self._timer.start(1800)
        else:
            errors = {"busy": tr("另一台设备正在登录，请稍后重新检查。"),
                      "expired": tr("设备码已过期，请重新申请。"), "cancelled": tr("已取消登录。")}
            self._signed_out(errors.get(state, tr("登录未完成，请检查 Codex 连接和设备码登录设置。")),
                             state != "cancelled")

    def _countdown(self):
        remaining = int(self._deadline - time.monotonic() + .999)
        if remaining <= 0:
            # A scheduled poll may already have started. Keep its response
            # valid instead of replacing it with a second concurrent request.
            scheduled = self._timer.isActive()
            self._clear_code()
            self.cancel_login.setVisible(self._active and not self._cancelling)
            bind(self.account, 'text', "设备码已过期，正在确认登录状态…")
            if scheduled:
                self._poll()
            else:
                self.progress.busy(True)
        else:
            self.countdown.setText(tr("剩余 {}:{}", remaining // 60, f'{remaining % 60:02d}'))

    def _authorize(self):
        if self._active and self.code.text() and time.monotonic() < self._deadline:
            self.browse(_VERIFY, _AUTH_ERROR)

    def _cancel(self):
        self._cancel_then(lambda: self._signed_out(tr("已停止本机等待。如果连接中断，服务器可能仍在等待授权，请重新检查。")))

    @property
    def _cancelling(self):
        return self._after_cancel is not None

    def _cancel_then(self, finished):
        if self._cancelling:
            return
        self._after_cancel = finished
        self._clear_code()
        self.back_button.setEnabled(False)
        bind(self.account, 'text', "正在取消登录…")
        self.detail.clear()

        def finish(_):
            self._serial += 1
            self.progress.busy(False)
            callback, self._after_cancel = self._after_cancel, None
            self._active = False
            self.back_button.setEnabled(True)
            callback()

        self._request("login", finish, finish, {"action": "cancel"})
        ticket = self._serial
        QTimer.singleShot(2500, self, lambda: finish(None) if self._cancelling and ticket == self._serial else None)


def setup(parent=None, base="", *, startup=False) -> str:
    dialog = SetupDialog(parent, base, startup=startup)
    try:
        if dialog._restoring:
            # Avoid flashing a setup window on a healthy, already-approved connection.
            wait = QEventLoop()
            ended = []
            dialog.finished.connect(ended.append)
            dialog.finished.connect(wait.quit)
            QTimer.singleShot(500, wait, wait.quit)
            dialog._begin()
            if not ended:
                wait.exec()
            dialog.finished.disconnect(wait.quit)
            if ended:
                return dialog.base if ended[0] == QDialog.DialogCode.Accepted else ""
        result = dialog.exec()
        if result == _COMPANION and startup and parent is None:
            # End the modal setup before exposing the host's stop control.
            # This path never saves a workspace address or creates a Session.
            from .companion import run_companion
            run_companion()
        return dialog.base if result == QDialog.DialogCode.Accepted else ""
    finally:
        dialog.deleteLater()
