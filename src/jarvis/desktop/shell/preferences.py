"""Local preferences and shared subagent settings."""

from PySide6.QtCore import QEvent, QObject, QRect, QSettings, Qt
from PySide6.QtWidgets import (
    QApplication, QBoxLayout, QButtonGroup, QFrame, QHBoxLayout, QLineEdit, QWidget,
)
from shiboken6 import isValid

from ..design import apply_theme, color, confirm_action, protect_ime, tool
from ..i18n import bind, labeled, selector, tr
from .actions import NewChatGuard, _button
from .agent_names import AgentNames
from .setting_controls import LanguageChoice, Page, SettingsButton, ThemeChoice, bind_choice
from .updates import UpdateControl


class _LimitField(QLineEdit):
    _from_button = False

    def focus_after_button(self):
        # At a bound Qt disables the step button and moves focus to the
        # next action (often Restore). Keep repeated Space on the stepper.
        self.setFocus(Qt.TabFocusReason)
        self._from_button = True

    def event(self, event):
        if self._from_button:
            if event.type() == QEvent.KeyPress and event.key() == Qt.Key_Space and not event.modifiers():
                event.accept()
                return True
            if event.type() in (QEvent.KeyPress, QEvent.InputMethod, QEvent.MouseButtonPress, QEvent.FocusOut):
                self._from_button = False
        return super().event(event)

    def keyPressEvent(self, event):
        # A held key can outlive a reconnect, a save or an IME confirmation.
        if event.isAutoRepeat() and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            event.accept()
            return
        if self._ime_guard.composing and event.key() in (Qt.Key_Up, Qt.Key_Down):
            event.accept()
            return
        if not event.modifiers() and event.key() in (Qt.Key_Up, Qt.Key_Down):
            (self.increase if event.key() == Qt.Key_Up else self.decrease).click()
            return
        super().keyPressEvent(event)


class _Limit(QWidget):
    """Stage one explicit server write, retaining the local edit across refreshes."""

    def __init__(self, session):
        super().__init__()
        self.s, self.api = session, session.api
        self.current = self.pending = None
        self.edit_revision = self.recheck_after = None
        self.notice = ()
        self.closed = False
        bar = QHBoxLayout(self)
        bar.setDirection(QBoxLayout.RightToLeft)
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(6)
        self.stepper = QFrame()
        self.stepper.setObjectName("limitStepper")
        step = QHBoxLayout(self.stepper)
        step.setContentsMargins(3, 3, 3, 3)
        step.setSpacing(1)
        self.field = _LimitField()
        protect_ime(self.field)
        self.field.setObjectName("agentLimit")
        bind(self.field, "accessibleName", "子 Agent 并行上限")
        self.field.setFixedSize(55, 28)
        self.field.setAlignment(Qt.AlignCenter)
        self.field.setPlaceholderText("—")
        self.field.decrease = tool("minus", "−1", lambda: self._step(-1))
        self.field.increase = tool("plus", "+1", lambda: self._step(1))
        for widget in (self.field.decrease, self.field, self.field.increase):
            if widget is not self.field:
                widget.setFixedSize(28, 28)
            step.addWidget(widget)
        bar.addWidget(self.stepper)
        self.undo = tool("restore", "", self._undo)
        self.undo.setObjectName("resetAgentLimit")
        bar.addWidget(self.undo)
        self.save = labeled(_button, "保存", self._submit, True)
        self.save.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        self.save.setObjectName("saveAgentLimit")
        bar.addWidget(self.save)
        for action in (self.field.decrease, self.field.increase, self.undo, self.save):
            bind(action, "accessibleDescription", "子 Agent 并行上限")
        # Reserve the actions even while hidden. Otherwise the next click
        # on + can land on Save as the row grows toward the leading edge.
        for button in (self.undo, self.save):
            policy = button.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            button.setSizePolicy(policy)
        # A pressed Save may not adopt a new revision on mouse-up.
        NewChatGuard(self.save, lambda: (session.connection_epoch, self.current, self.field.text()))
        self.field.textChanged.connect(self._edited)
        self.field.returnPressed.connect(self._submit)
        self.connection = session.changed.connect(self.sync)

    def set_stacked(self, stacked):
        # Keep the stepper flush with its row in either layout direction.
        self.layout().setDirection(QBoxLayout.LeftToRight if stacked else QBoxLayout.RightToLeft)

    @staticmethod
    def _valid(data):
        return (isinstance(data, dict) and type(data.get("revision")) is int and 0 <= data["revision"] < 2**53
                and type(data.get("maximum")) is int and type(data.get("value")) is int
                and 1 <= data["value"] <= data["maximum"])

    def _dirty(self):
        return self.current is not None and self._number() != self.current["value"]

    def _number(self):
        text = self.field.text()
        # Accept localized decimal digits including full-width input. Reject
        # leading zeros, separators, signs and other numeric-looking symbols.
        if (self.current and 1 <= len(text) <= 9 and text.isdecimal() and int(text[0])
                and int(text) <= self.current["maximum"]):
            return int(text)
        return None

    def _step(self, delta):
        number = self._number()
        if number is not None and 1 <= number + delta <= self.current["maximum"]:
            button = self.field.increase if delta > 0 else self.field.decrease
            if button.hasFocus() and number + delta in (1, self.current["maximum"]):
                self.field.focus_after_button()
            self.field.setText(str(number + delta))

    def _undo(self):
        self.sync()
        if self.current and not self.closed and self.undo.isEnabled():
            self.edit_revision = self.current["revision"]
            self.notice = ()
            self.field.setText(str(self.current["value"]))
            self.field.focus_after_button()

    def render(self):
        bound = self.s.api is self.api and not self.closed and not self.s.authorization_lost
        online = bound and self.s.online
        supported = self.current is not None and self._valid(self.s.data.get("agentLimit"))
        # Keep the local edit and selection through a transient timeout.
        # Only an explicit save while connected may change the server value.
        enabled = bound and supported and self.pending is None
        number = self._number()
        dirty = self._dirty()
        self.field.setEnabled(enabled)
        self.field.decrease.setEnabled(enabled and number is not None and number > 1)
        self.field.increase.setEnabled(enabled and number is not None and number < self.current["maximum"])
        self.save.setVisible(dirty or self.pending is not None)
        self.save.setEnabled(online and enabled and number is not None and dirty and self.recheck_after is None)
        self.undo.setVisible(dirty and self.pending is None)
        self.undo.setEnabled(bound and self.pending is None and self.recheck_after is None)
        restore = (tr("还原为服务器上的值（{}）", self.current["value"])
                   if online and supported and self.recheck_after is None else tr("还原"))
        self.undo.setToolTip(restore)
        self.undo.setAccessibleName(restore)
        invalid = enabled and number is None
        if self.field.property("invalid") != invalid:
            self.field.setProperty("invalid", invalid)
            self.stepper.setProperty("invalid", invalid)
            self.stepper.style().polish(self.stepper)
        tone = "muted"
        if not online:
            message = tr("等待服务器连接")
        elif self.pending:
            message = tr("正在保存…")
        elif not supported:
            message = tr("请更新 Jarvis 服务器")
        elif self.recheck_after is not None:
            message = tr("正在确认上一次操作")
        elif invalid:
            message = tr("请输入 1 到 {} 的整数", self.current["maximum"])
            tone = "error"
        elif self.notice:
            message = tr(*self.notice)
            tone = "ok" if self.notice[0] == "已保存，下一轮生效" else "permission"
        else:
            message = tr("每会话 1–{} 个", self.current["maximum"])
        if (enabled and online and dirty and self.recheck_after is None
                and self.edit_revision != self.current["revision"]):
            update = tr("已更新为 {}，请核对", self.current["value"])
            message = update + "\n" + message if invalid or self.notice else update
            if not invalid:
                tone = "permission"
        if getattr(self, "_tone", None) != color(tone):
            self._tone = color(tone)
            self.tip.setStyleSheet("color: " + self._tone + "; font-size: 13px;")
        self.tip.setText(message)
        self.field.setAccessibleDescription(message)

    def sync(self):
        if self.closed:
            return
        if self.pending and self.pending["epoch"] != self.s.connection_epoch:
            self.pending = None
            self.notice = ("未能保存，请核对后重试",)
        if self.recheck_after is not None and self.s.state_applied > self.recheck_after:
            self.recheck_after = None
        data = self.s.data.get("agentLimit")
        if self._valid(data) and (self.current is None or data["revision"] > self.current["revision"]):
            dirty = self._dirty()
            self.current = data
            self.recheck_after = None
            self.notice = ()
            # An intermediate digit can match the new value while the user
            # is still typing. Only a previously clean field may auto-adopt it.
            if not self.pending and not dirty:
                self.edit_revision = data["revision"]
                self.field.setText(str(data["value"]))
        self.render()

    def _edited(self):
        self.notice = ()
        self.render()

    def _submit(self):
        if self.closed or self.pending:
            return
        previous = self.current
        self.sync()
        if previous is not self.current or not self.save.isEnabled():
            return
        number, epoch = self._number(), self.s.connection_epoch
        revision = self.edit_revision
        if revision != previous["revision"]:
            if not confirm_action(self.window(), tr("子 Agent 并行上限"),
                                  tr("服务器上的并行上限已更新为 {}。要改为 {} 吗？", previous["value"], number),
                                  tr("保存我的版本"), cancel=tr("继续编辑")):
                return
            # Confirmation runs a nested event loop. It applies only to the
            # two displayed values and the exact version the user reviewed.
            if not isValid(self) or self.closed or self.pending:
                return
            self.sync()
            if (previous is not self.current or epoch != self.s.connection_epoch
                    or number != self._number() or not self.save.isEnabled()):
                return
            revision = previous["revision"]
        self.notice = ()
        self.pending = ticket = dict(epoch=epoch)
        body = dict(value=number, revision=revision)
        focus = QApplication.focusWidget()
        editing = focus is not None and self.isAncestorOf(focus)
        self.render()
        fallback = QApplication.focusWidget()

        def received(data, error=None):
            if not isValid(self) or self.closed or self.pending is not ticket:
                return
            self.pending = None
            if self.s.api is not self.api or ticket["epoch"] != self.s.connection_epoch:
                self.notice = ("未能保存，请核对后重试",)
                return self.sync()
            if (self._valid(data) and data["value"] == body["value"] and data["revision"] > body["revision"]
                    and data["revision"] >= self.current["revision"]):
                self.current = data
                self.edit_revision = data["revision"]
                self.field.setText(str(data["value"]))
                self.notice = ("已保存，下一轮生效",)
            elif not self._dirty():
                # State already confirms the requested value, even if the
                # receipt was lost or another device saved the same limit.
                self.edit_revision = self.current["revision"]
                self.notice = ("已更新为 {}，请核对", self.current["value"])
            elif self.current["revision"] == revision:
                # A conflict or missing receipt can leave the previous value
                # stale. Wait for a fresh snapshot before offering Restore.
                status = getattr(error, "status", None)
                if status == 409 or error is None or (not status and getattr(error, "sent", False)):
                    self.recheck_after = self.s.state_started
                self.notice = ("未能保存，请核对后重试",)
            self.render()
            if (editing and self.isVisible() and self.field.isEnabled()
                    and self.window().isActiveWindow() and QApplication.focusWidget() is fallback):
                self.field.setFocus(Qt.OtherFocusReason)
            self.s.refresh()

        self.api.post("agents/limit", body, received, lambda error: received(None, error))

    def can_close(self):
        if not self._dirty():
            return True
        checking = self.pending or self.recheck_after is not None
        note = tr("保存结果尚未确认，关闭后请重新打开核对。") if checking else tr("并行上限尚未保存。")
        return confirm_action(self.window(), tr("子 Agent 并行上限"), note,
                              tr("关闭") if checking else tr("放弃更改"), cancel=tr("继续编辑"))

    def detach(self):
        self.closed = True
        QObject.disconnect(self.connection)


class General(Page):
    def __init__(self, dialog):
        super().__init__()
        self.dialog = dialog
        self.w = dialog.w
        settings = QSettings()
        self.section("外观")
        options = QHBoxLayout()
        options.setSpacing(12)
        self.themes = QButtonGroup(self)
        theme = settings.value("theme", "system")
        if theme not in ("light", "dark"):
            theme = "system"
        for mode, source in (("system", "跟随系统"), ("light", "浅色"), ("dark", "深色")):
            choice = ThemeChoice(mode, source)
            choice.setChecked(mode == theme)
            self.themes.addButton(choice)
            bind_choice(choice, lambda choice=choice: self._theme(choice))
            options.addWidget(choice, 1)
        self.content.addLayout(options)
        self.content.addSpacing(16)
        self.language = selector(self, dialog.refresh_language, factory=LanguageChoice)
        self.row("语言", self.language, divider=False)
        self.update_control = UpdateControl(self)

        self.follow = QButtonGroup(self)
        self.segments = QFrame()
        self.segments.setObjectName("follow")
        segment = QHBoxLayout(self.segments)
        segment.setSpacing(2)
        segment.setContentsMargins(3, 3, 3, 3)
        current = "steer" if settings.value("follow") == "steer" else "queue"
        for value, source in (("queue", "加入队列"), ("steer", "引导当前任务")):
            option = labeled(SettingsButton, source)
            option.setObjectName("follow_" + value)
            bind(option, "accessibleDescription", "任务运行时按 Enter")
            option.setCheckable(True)
            option.setChecked(current == value)
            self.follow.addButton(option)
            bind_choice(option, lambda value=value: self._follow(value))
            segment.addWidget(option)
        self.enter = self.row("任务运行时按 Enter", self.segments)
        self.enter.note.show()
        self.limit = _Limit(self.w.s)
        self.limit.field.installEventFilter(self)
        line = self.row("子 Agent 并行上限", self.limit)
        line.title.setBuddy(self.limit.field)
        bind(line.title, "toolTip", "每个会话最多可同时运行的子 Agent 数量。修改后从下一轮生效。")
        self.limit.tip = line.note
        line.note.show()
        self.limit.sync()
        self.names = AgentNames(self)
        self.row("办公室环境", labeled(_button, "编辑", self._office))
        self.refresh_ui()

    def _office(self):
        from ..office import ambience
        ambience.edit(self.w, self.dialog)

    def _theme(self, button):
        if button.mode != QApplication.instance()._jarvis_theme:
            QSettings().setValue("theme", button.mode)
            apply_theme(QApplication.instance(), button.mode)
            self.w.refresh_theme()
            self.dialog.refresh_theme()

    def eventFilter(self, widget, event):
        if (event.type() in (QEvent.FocusIn, QEvent.KeyPress) and hasattr(self, "limit")
                and widget is self.limit.field and not widget.visibleRegion().contains(widget.rect().center())):
            # Scrolling a focused editor off-screen must not turn a blind
            # Return into a server write. Reveal its controls first.
            self.ensureWidgetVisible(self.limit, 0, 12)
            if event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter):
                event.accept()
                return True
        return super().eventFilter(widget, event)

    def _follow(self, mode):
        QSettings().setValue("follow", mode)
        self.w.compose.set_follow(mode)
        self._explain()

    def _explain(self):
        steer = self.follow.checkedButton().objectName() == "follow_steer"
        self.enter.note.setText(tr("立即发送，调整当前任务。") if steer else tr("等当前任务完成后再发送。"))

    def _arrange(self):
        if not hasattr(self, "segments"):
            return
        choices = self.themes.buttons()
        width = max(60, (self.viewport().width() - 27) // 3 - 28)
        compact = any(c.fontMetrics().horizontalAdvance(c.text()) + 22 > width for c in choices)
        height = max(c.fontMetrics().boundingRect(QRect(0, 0, width, 1000), c.wrap_flags(width), c.text()).height()
                     for c in choices)
        for choice in choices:
            choice.arrange(compact, height)
        required = sum(button.sizeHint().width() for button in self.follow.buttons()) + 8
        vertical = required > self.viewport().width() - 8
        layout = self.segments.layout()
        layout.setDirection(QBoxLayout.TopToBottom if vertical else QBoxLayout.LeftToRight)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange()

    def refresh_ui(self):
        self._explain()
        self._arrange()
        self.limit.render()
        self.names.refresh_ui()
        for choice in self.themes.buttons():
            choice.update()

    def can_close(self):
        return self.names.can_close() and self.limit.can_close()

    def detach(self):
        self.names.detach()
        self.limit.detach()
