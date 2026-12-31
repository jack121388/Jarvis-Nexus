"""Desktop conversation, history navigation and shared read receipts."""

import re
import time
from datetime import datetime

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QColor, QFont, QPainter, QTextBlockFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QDialog, QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMenu, QPushButton, QScrollArea, QSizePolicy, QSpacerItem,
    QVBoxLayout, QWidget,
)

from .. import i18n
from .._selection import bind_selection, selected_item
from ..i18n import bind, project_name, labels, tr
from ..design import ProjectLabels, color, icon, motion_curve, motion_enabled, on_motion_disabled, project_text, tool
from ..services.session import unread_target
from .activity import Activity
from .answer_copy import AnswerActions
from .attachments import _Click
from .change_card import ChangeCard
from .gallery import Gallery
from .markdown import MessageText, _copied, plain_text, prose_height
from .media import attachment
from .queue_strip import QueueStrip
from .reading import Anchor, ReadingLine
from .quotes import QuoteActions, excerpt_text, source_text


_DEVICES = labels({"mac": "Mac", "windows": "Windows", "server": "服务器"})
_RIGHT = Qt.AlignmentFlag.AlignRight
_CENTER = Qt.AlignmentFlag.AlignCenter
_READING_WIDTH = 736


def _reading_edges(width):
    # Ease from 12px in the narrowest split to 26px at 680px.
    gutter = max(12, min(33, 26 + round((width - 680) / 18)))
    extra = max(0, width - _READING_WIDTH - 2 * gutter)
    return gutter + (extra + 1) // 2, gutter + extra // 2


def _margins(layout, start, top, end, bottom):
    # Qt mirrors widget order, but layout margins stay physical.
    if layout.parentWidget().isRightToLeft():
        start, end = end, start
    layout.setContentsMargins(start, top, end, bottom)


def _layout(cls, parent=None, spacing=4):
    box = cls(parent)
    box.setContentsMargins(0, 0, 0, 0)
    box.setSpacing(spacing)
    return box


def _label(text="", muted=False, wrap=False):
    result = QLabel()
    result.setTextFormat(Qt.TextFormat.PlainText)
    result.setText(text)
    result.setWordWrap(wrap)
    if muted:
        result.setProperty("muted", True)
        font = result.font()
        font.setPixelSize(12)
        result.setFont(font)
    if wrap:
        result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        result.setMinimumWidth(0)
    return result


def _button(label, callback, glyph="", primary=False):
    b = QPushButton(label.replace("&", "&&"))
    b.setAutoDefault(False)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.setProperty("primary" if primary else "flat", True)
    if glyph:
        b.setIcon(icon(glyph, 15))
    b.clicked.connect(lambda: callback())
    return b


def _mini(name, title, callback):
    b = tool(name, title, callback)
    b.setFixedSize(27, 27)
    b.setIconSize(QSize(15, 15))
    return b


def _short(text, n=66):
    line = " ".join(text.split())
    return line if len(line) <= n else line[:n - 1] + "…"


def _preview(turn):
    files = turn.get("files") or []
    return _short(turn.get("text") or (files[0]["name"] if files else tr("未命名消息")), 120)


def _patch(turn):
    # A running task may send many cumulative snapshots of the same change.
    patch = turn.get("diff")
    return patch if turn.get("state") in ("done", "stopped", "error") and isinstance(patch, str) else ""


class _PlainText(MessageText):
    def _render(self, doc, text):
        doc.setPlainText(text)
        fmt = QTextBlockFormat()
        fmt.setLineHeight(prose_height(self), QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
        cursor = QTextCursor(doc)
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.mergeBlockFormat(fmt)


def _message_tool(name, title, callback):
    button = tool(name, title, callback)
    button.setIconSize(QSize(16, 16))
    button.setIcon(icon(name, 16, "subtle"))
    return button


class _FirstPrompt(QWidget):
    """A short local preview, separate from the transcript and its actions."""

    def __init__(self):
        super().__init__()
        self.preview = None
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        shell = _layout(QVBoxLayout, self, 3)
        self.file = QWidget()
        chip = _layout(QHBoxLayout, self.file, 3)
        chip.setContentsMargins(0, 6, 14, 6)
        self.paper, self.name = _label(), _label()
        chip.addWidget(self.paper)
        chip.addWidget(self.name)
        self.bubble = _label()
        self.bubble.setMinimumSize(42, prose_height(self.bubble) + 20)
        self.bubble.setContentsMargins(16, 10, 16, 10)
        shell.addWidget(self.file, 0, _RIGHT)
        shell.addWidget(self.bubble, 0, _RIGHT)
        shell.addStretch()
        self.hide()

    def theme(self):
        self.bubble.setStyleSheet("background: %s; color: %s; border-radius: 21px;"
                                  % (color("soft"), color("userText")))
        self.paper.setPixmap(icon("paper", 15).pixmap(QSize(15, 15)))

    def render_preview(self):
        text, file = self.preview or ("", "")
        left, right = _reading_edges(self.width())
        _margins(self.layout(), 0, 20, right, 0)
        limit = int((self.width() - left - right) * .70)
        self.name.setText(self.name.fontMetrics().elidedText(
            file, Qt.TextElideMode.ElideMiddle, max(1, limit - 48)))
        self.bubble.setText(self.bubble.fontMetrics().elidedText(
            text, Qt.TextElideMode.ElideRight, max(1, limit - 33)))
        self.name.setAccessibleName(file)
        self.bubble.setAccessibleName(text)
        self.file.setVisible(bool(file))
        self.bubble.setVisible(bool(text))

    def resizeEvent(self, event):
        self.render_preview()
        super().resizeEvent(event)


class _Prompt(QWidget):
    """Messages from a person are plain, selectable text, never rich content."""

    def __init__(self, row, record, part=None):
        super().__init__(row)
        self.row, self.record = row, record
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout = _layout(QVBoxLayout, self, 6)
        origin = _DEVICES.get(record.get("device"), "")
        if part is not None:
            heading = _layout(QHBoxLayout, spacing=1)
            self.supplement = _label(tr("补充指令") + ("  ·  " + origin if origin else ""), True)
            heading.addWidget(self.supplement)
            layout.addLayout(heading)
            layout.setAlignment(heading, _RIGHT)
        else:
            self.heading = None
            self.sync_heading(record)
        self.chips = []
        self.gallery = None
        self.text = record.get("text", "")
        self.frame = QFrame(self)
        self.frame.setObjectName("questionBubble")
        self.bubble = _PlainText(row.w, self.text, self.frame)
        self.bubble.horizontalScrollBar().actionTriggered.connect(row.owner._pan_message)
        actions = row.owner.quotes
        if part is None:
            actions.bind(self.bubble, row, "prompt")
        else:
            actions.bind(self.bubble, row, "steer", part)
        box = _layout(QVBoxLayout, self.frame)
        box.setContentsMargins(16, 9, 16, 9)
        box.addWidget(self.bubble)
        layout.addWidget(self.frame, 0, _RIGHT)
        self.frame.setVisible(bool(self.text))
        self.theme()
        self.sync_files(record)
        if part is not None:
            if self.text:
                heading.addWidget(row.copy_button(tr("复制补充指令"), lambda: self.text))
                heading.addWidget(row.quote_button(self.bubble, tr("引用补充指令")))
            return
        self.controls = QWidget()
        controls = _layout(QHBoxLayout, self.controls, 0)
        if self.text:
            controls.addWidget(row.copy_button(tr("复制消息"), lambda: self.text))
            controls.addWidget(row.quote_button(self.bubble))
        self.edit = _message_tool("write", tr("编辑并另起分支"), lambda: row.action("edit"))
        controls.addWidget(self.edit)
        policy = self.controls.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.controls.setSizePolicy(policy)
        self.controls.setVisible(not self.text)
        layout.addWidget(self.controls, 0, _RIGHT)
        self.bubble.installEventFilter(self)
        for i in range(controls.count()):
            controls.itemAt(i).widget().installEventFilter(self)

    def sync_heading(self, record):
        labels = [tr("计划模式")] if record.get("collaboration") == "plan" else []
        device, origin = record.get("device"), record.get("originDevice")
        if device in ("windows", "mac") and origin in ("windows", "mac") and device != origin:
            labels.extend((tr("{} 提交", _DEVICES[device]), tr("“本机”指 {}", _DEVICES[origin])))
        if labels and self.heading is None:
            self.heading = _label("", True)
            self.heading.setWordWrap(True)
            self.heading.setAlignment(_RIGHT)
            self.layout().insertWidget(0, self.heading)
        if self.heading is not None:
            self.heading.setText("  ·  ".join(labels))
            self.heading.setVisible(bool(labels))

    def sync_files(self, record):
        self.record = record
        layout = self.layout()
        for chip in self.chips:
            layout.removeWidget(chip)
            chip.hide()
            chip.deleteLater()
        self.chips.clear()
        pictures = []
        for i, part in enumerate(record.get("files", [])):
            if part.get("image") is True:
                try:
                    pictures.append(attachment(record, i))
                    continue
                except ValueError:
                    pass  # Keep the ordinary attachment route for legacy metadata.
            name = part["name"]
            chip = _button("", lambda n=i: self._open(n), "paper")
            chip.setToolTip(name)
            chip.setAccessibleName(name)
            self.chips.append(chip)
            layout.insertWidget(layout.indexOf(self.gallery or self.frame), chip, 0, _RIGHT)
        if pictures and not self.gallery:
            self.gallery = Gallery(self.row.w, self.row.owner.scroll.viewport())
            layout.insertWidget(layout.indexOf(self.frame), self.gallery)
        if self.gallery:
            self.gallery.set_pictures(tuple(pictures))
        self._measure(self.width())

    def theme(self, highlighted=False):
        self.frame.setStyleSheet("QFrame#questionBubble {background: %s; border-radius: 21px;}"
                                 % color("selection" if highlighted else "soft"))
        measure = self.bubble.fontMetrics().horizontalAdvance
        self.ideal_width = max((measure(part) for part in self.text.splitlines()), default=0) + 33
        self._measure(self.width())

    def _measure(self, available):
        width = max(70, int(available * .70))
        self.frame.setFixedWidth(min(max(42, self.ideal_width), width))
        for chip in self.chips:
            chip.setMaximumWidth(width)
            label = chip.fontMetrics().elidedText(chip.toolTip(), Qt.TextElideMode.ElideMiddle, max(1, width - 56))
            chip.setText(label.replace("&", "&&"))

    def resizeEvent(self, event):
        self._measure(event.size().width())
        super().resizeEvent(event)

    def _open(self, index):
        from .attachments import open_attachment
        open_attachment(self.row.w, self.record, index)

    def enterEvent(self, event):
        if hasattr(self, "controls"):
            self.controls.show()
        super().enterEvent(event)

    def leaveEvent(self, event):
        if hasattr(self, "controls"):
            self._show_controls()
        super().leaveEvent(event)

    def _show_controls(self):
        focus = QApplication.focusWidget()
        self.controls.setVisible(not self.text or self.underMouse() or bool(focus and self.isAncestorOf(focus)))

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.FocusIn:
            self.controls.show()
        elif event.type() == QEvent.Type.FocusOut:
            # Wait for Tab to move between buttons before hiding the strip.
            QTimer.singleShot(0, self, self._show_controls)
        return super().eventFilter(obj, event)


class _Turn(QWidget):
    def __init__(self, conversation, turn, ordinal):
        super().__init__(conversation.page)
        self.owner, self.w = conversation, conversation.w
        self.cid = self.w.s.cid
        self.tid, self.ordinal = turn["id"], ordinal
        self.setObjectName("turn_" + self.tid)
        self.record = {}
        self.language = i18n._active
        self._latest = False
        self._resume_follow = None
        self.changes = None
        self.delivered = None
        self._change_pin = self._change_follow = None
        shell = _layout(QVBoxLayout, self, 10)
        self.prompt = _Prompt(self, turn)
        shell.addWidget(self.prompt)
        self.extra = _layout(QVBoxLayout)
        shell.addLayout(self.extra)
        self.prompts = [self.prompt]
        self.activity = Activity(self)
        shell.addWidget(self.activity)
        self.body = QWidget(self)
        area = _layout(QVBoxLayout, self.body, 5)
        self.answer = MessageText(self.w, "", self.body)
        self.answer.horizontalScrollBar().actionTriggered.connect(conversation._pan_message)
        conversation.quotes.bind(self.answer, self, "answer")
        area.addWidget(self.answer)
        self.proposal = None
        self.answer_gallery = self.proposal_gallery = None
        self._picture_root = None
        self.plan = _layout(QVBoxLayout)
        area.addLayout(self.plan)
        area.addWidget(self.activity.live)
        self.issue = _label("", True, True)
        area.addWidget(self.issue)
        self.controls = QWidget()
        self.tools = _layout(QHBoxLayout, self.controls, 0)
        area.addWidget(self.controls)
        shell.addWidget(self.body)
        self.sync(turn)

    def action(self, name):
        if self.w.s.cid == self.cid and not self.w.s.loading:
            self.w.run(name, self.record)

    def panel(self, mode):
        self.w.show_panel(mode, self.tid)

    def copy_button(self, label, source, *, reply=False):
        button = _message_tool("copy", label, None)

        def target():
            s = self.w.s
            if (self.owner.rows.get(self.tid) is not self or self.cid != self.owner.cid or self.cid != s.cid
                    or s.loading or self.w._closed or self.w._locked
                    or (reply and self.record.get("state") == "running")):
                return None
            return s.navigation, s.connection_epoch, source()

        def copy():
            text = source()
            if not text or not text.strip():
                return
            QApplication.clipboard().setText(text)
            _copied(button, reply=reply)
            self.w.notify(tr("已复制"))

        _Click(button, target, copy)
        return button

    def quote_button(self, widget, label="引用追问"):
        label = tr(label)
        button = _message_tool("quote", label, None)
        self.owner.quotes.bind_button(button, widget, whole=True)
        return button

    def toggle_details(self, expanded):
        view = self.owner
        resume = view._follow or self._resume_follow == view._reading_revision
        view._reading_changed()
        view._pause_find()
        # Keep the disclosure in view as the timeline grows. Only resume
        # following on close if the user hasn't navigated away in between.
        delta = view.bar.value() - self.y()
        if expanded:
            view.expanded.add(self.tid)
            delta = max(delta, self.activity.y() - view.scroll.viewport().height() // 3)
        else:
            view.expanded.discard(self.tid)
        self._resume_follow = view._reading_revision if expanded and view._follow else None
        view._follow = not expanded and resume
        view._anchor = None if view._follow else Anchor(self.tid, delta)
        view._jump.start(0)

    def _sync_activity(self, turn):
        self.activity.sync()
        issue = tr(turn.get("error")) or ""
        if not issue and turn.get("state") == "stopped" and not self.activity.phase:
            issue = tr("任务已停止")
        self.issue.setText(issue)
        self.issue.setVisible(bool(issue))

    def sync(self, turn):
        state = turn.get("state")
        running = state == "running"
        latest = self.owner._latest_id == self.tid
        root = self.owner._picture_root if state == "done" else None
        translated = self.language != i18n._active
        if not translated and self.record == turn and latest == self._latest and self._picture_root == root:
            # A checkpoint can change even while its stopped body is unchanged.
            if running or latest:
                self._sync_activity(turn)
            return
        old, self.record, self._latest = self.record, turn, latest
        self.language = i18n._active
        self.prompt.edit.setEnabled(not running)
        if translated or old and old.get("originDevice") != turn.get("originDevice"):
            self.prompt.sync_heading(turn)
        if old.get("files") != turn.get("files") or old.get("steers") != turn.get("steers"):
            self._sync_prompts(turn)
        self._sync_activity(turn)
        text = turn.get("answer") or ""
        if text != old.get("answer"):
            if self.tools.count() and hasattr(self.reply_tools[0], "_copy_feedback"):
                self.reply_tools[0]._copy_feedback.clear()
            self.answer.set_text(text)
        self.answer.setVisible(bool(text))
        proposed = turn.get("proposed")
        if proposed and not self.proposal:
            self.proposal = MessageText(self.w, proposed)
            self.proposal.horizontalScrollBar().actionTriggered.connect(self.owner._pan_message)
            self.owner.quotes.bind(self.proposal, self, "proposal")
            self.plan_header = QWidget()
            heading = _layout(QHBoxLayout, self.plan_header, 1)
            title = _label("", True)
            bind(title, "text", "建议计划")
            heading.addWidget(title)
            heading.addStretch()
            self.copy_plan = self.copy_button(tr("复制计划"), lambda: self.record.get("proposed"))
            heading.addWidget(self.copy_plan)
            heading.addWidget(self.quote_button(self.proposal, tr("引用计划")))
            self.plan.addWidget(self.plan_header)
            self.plan.addWidget(self.proposal)
            self.plan_buttons = QWidget()
            line = _layout(QHBoxLayout, self.plan_buttons)
            modify = _button("", lambda: self.action("modify"))
            bind(modify, "text", "修改计划")
            line.addWidget(modify)
            self.implement = _button("", lambda: self.action("implement"), primary=True)
            bind(self.implement, "text", "实施计划")
            line.addWidget(self.implement)
            self.plan_target = _label("", True)
            line.addSpacing(6)
            line.addWidget(self.plan_target)
            line.addStretch()
            self.plan.addWidget(self.plan_buttons)
        elif self.proposal and proposed != old.get("proposed"):
            if hasattr(self.copy_plan, "_copy_feedback"):
                self.copy_plan._copy_feedback.clear()
            self.proposal.set_text(proposed or "")
        if self.proposal:
            target = turn.get("target") or "auto"
            hint = tr("自动选择设备") if target == "auto" else tr("默认设备 {}", _DEVICES.get(target, tr('未知')))
            self.plan_target.setText(hint)
            self.implement.setToolTip(tr("{}。实施时沿用计划的设备设置，输入框的选择只影响新消息。", hint))
            self.implement.setAccessibleDescription(self.implement.toolTip())
            self.plan_header.setVisible(bool(proposed))
            self.proposal.setVisible(bool(proposed))
            self.plan_buttons.setVisible(bool(proposed) and latest and state == "done")
        if (not old or translated
                or old.get("steers") != turn.get("steers") or bool(old.get("proposed")) != bool(proposed)):
            prefix = tr("第 {} 轮", self.ordinal) + " · "
            self.prompt.bubble.setAccessibleName(prefix + tr("提问"))
            self.answer.setAccessibleName(prefix + tr("回复"))
            if self.proposal:
                self.proposal.setAccessibleName(prefix + tr("建议计划"))
            for index, prompt in enumerate(self.prompts[1:], 1):
                prompt.bubble.setAccessibleName(prefix + tr("补充指令") + f" {index}")
                if translated:
                    device = _DEVICES.get(prompt.record.get("device"), "")
                    prompt.supplement.setText(tr("补充指令") + ("  ·  " + device if device else ""))
            if translated:
                self.answer.refresh_labels()
                if self.proposal:
                    self.proposal.refresh_labels()
        changed = text != old.get("answer") or proposed != old.get("proposed")
        if root != self._picture_root or (root is not None and changed):
            self._picture_root = root
            self._sync_pictures(root)
        patch = _patch(turn)
        if patch != _patch(old):
            self._sync_changes(patch)
        # A later snapshot can fill in an initially empty reply. Keep the
        # actions bound to the row, but show them only for the current text.
        if not running:
            if not self.tools.count():
                self._add_tools()
            has_text = bool(text.strip())
            for button in self.reply_tools:
                button.setVisible(has_text)
            self._sync_delivery()
        self.controls.setVisible(not running)

    def _sync_delivery(self):
        from ..office.delivery import display, row_count

        amount = row_count(self.record)
        if not amount:
            if self.delivered:
                self.delivered.hide()
            return
        if not self.delivered:
            from ..tasks._center_view import Button

            def target():
                s = self.w.s
                if (self.owner.rows.get(self.tid) is self and self.cid == self.owner.cid == s.cid
                        and not s.loading and not self.w._locked and not self.w._closed):
                    return s.api, s.navigation, s.connection_epoch, s.pid, row_count(self.record)

            self.delivered = Button("交付文件", "download", "accent")
            self.delivered.setObjectName("turnDeliveries")
            self.delivered.setProperty("flat", True)
            _Click(self.delivered, target, lambda: display(self.w, self.tid))
            self.tools.addWidget(self.delivered)
        title = tr("交付文件") + f" · {amount}"
        if self.record.get("workerDeliveries") is True:
            title = tr("员工任务") + " · " + title
        self.delivered.setText(title)
        self.delivered.setToolTip(title)
        self.delivered.setAccessibleName(title)
        self.delivered.show()

    def _sync_changes(self, patch):
        view = self.owner
        self._change_pin = self._change_follow = None
        previous = view.change_states.pop((self.cid, self.tid), None)
        if not self.changes:
            self.changes = ChangeCard(self.w, self.tid, self._resize_changes)
            layout = self.body.layout()
            layout.insertWidget(layout.indexOf(self.controls), self.changes)
        self.changes.set_patch(patch)
        if previous:
            self.changes.restore_state(previous)

    def _resize_changes(self, before, button):
        view = self.owner
        if before:
            resume = (view._follow if self.changes.state() is None else
                      self._change_follow == (view._reading_revision, view._latest_id))
            view._reading_changed()
            view._pause_find()
            self._change_follow = (view._reading_revision, view._latest_id) if resume else None
            viewport = view.scroll.viewport()
            self._pin_y = max(8, min(button.mapTo(viewport, QPoint()).y(), viewport.height() // 3))
            view._follow = False
            return
        if self.changes.state() is None:
            view._follow = self._change_follow is not None
            self._change_follow = None
        # Recompute the target after wrapping, loading history and changing width.
        self._change_pin = view._reading_revision, button, self._pin_y
        view._anchor = None if view._follow else Anchor(self.tid, 0, True)
        view._jump.start(0)

    def _sync_prompts(self, turn):
        # A full snapshot can replace a suffix of the supplemental messages.
        records = [turn, *turn.get("steers", [])]
        keep = 0
        for prompt, record in zip(self.prompts, records):
            if prompt.record.get("id") != record.get("id") or (keep and prompt.text != record.get("text", "")):
                break
            if prompt.record.get("files") != record.get("files"):
                prompt.sync_files(record)
            keep += 1
        while len(self.prompts) > keep:
            prompt = self.prompts.pop()
            if self.owner._tracking and self.owner._tracking[1] is prompt.bubble:
                self.owner._clear_match(keep_selection=True)
            if self.owner._result and self.owner._result[2] is prompt.bubble:
                self.owner._clear_result()
            self.extra.removeWidget(prompt)
            prompt.hide()
            prompt.deleteLater()
        for steer in records[keep:]:
            prompt = _Prompt(self, steer, len(self.prompts) - 1)
            self.prompts.append(prompt)
            self.extra.addWidget(prompt)

    def _sync_pictures(self, root):
        # Only completed replies may show project artifacts. Early chunks can
        # contain paths for files that are still being written.
        seen = set()
        for key, message, layout in (("answer", self.answer, self.body.layout()),
                                     ("proposed", self.proposal, self.plan)):
            gallery = self.answer_gallery if key == "answer" else self.proposal_gallery
            pictures = ()
            if root is not None and message and self.record.get(key):
                pictures = tuple(p for p in message.project_images(root) if p.path not in seen)
                seen.update(p.path for p in pictures)
            if pictures and not gallery:
                gallery = Gallery(self.w, self.owner.scroll.viewport(), project=True)
                layout.insertWidget(layout.indexOf(message) + 1, gallery)
                if key == "answer":
                    self.answer_gallery = gallery
                else:
                    self.proposal_gallery = gallery
            if gallery:
                gallery.set_pictures(pictures)

    def _add_tools(self):
        t = self.record
        self.reply_tools = (
            self.copy_button(tr("复制回复"), lambda: self.record.get("answer"), reply=True),
            self.quote_button(self.answer),
        )
        for button in self.reply_tools:
            self.tools.addWidget(button)
        self.more = _message_tool("more", tr("更多回复操作"), self._more_actions)
        self.tools.addWidget(self.more)
        self.tools.addSpacing(8)
        origin = _label(_DEVICES.get(t.get("device"), ""), True)
        if t.get("created"):
            origin.setToolTip(datetime.fromtimestamp(t["created"]).strftime("%Y-%m-%d %H:%M"))
        self.tools.addWidget(origin)
        self.tools.addStretch()

    def _more_actions(self):
        s, turn = self.w.s, self.record

        def context():
            return s.api, s.navigation, s.connection_epoch, s.pid, s.cid, s.online, getattr(s, "_binding", None)

        def available():
            return (self.w.s is s and self.isVisible() and self.owner.rows.get(self.tid) is self
                    and self.cid == s.cid == self.owner.cid and turn == self.record and turn.get("state") != "running"
                    and not s.loading and not s.authorization_lost and not s.switching_editor
                    and not s._closed and not s.api._closed
                    and not getattr(self.w, "_closed", False) and not getattr(self.w, "_locked", False))

        if not available():
            return
        origin = context()
        menu = QMenu(self.more)
        choices = {}
        if turn.get("state") == "done":
            choices[menu.addAction(icon("branch", 16), tr("另起分支"))] = "fork"
        choices[menu.addAction(icon("refresh", 16), tr("重新生成"))] = "retry"
        if turn.get("tools") or turn.get("progress") or turn.get("plan") or turn.get("replies"):
            choices[menu.addAction(icon("terminal", 16), tr("任务详情"))] = "tasks"
        if (turn.get("state") == "done" and turn.get("answer") and not turn.get("error")
                and s.online and s.data.get("extensions") == 1 and not s.chat().get("archived")):
            from ..extensions.model_review import offer
            offer(self, menu, choices)

        def selected(action):
            if available() and context() == origin:
                name = choices[action]
                if callable(name):
                    name()
                elif name == "tasks":
                    self.panel(name)
                else:
                    self.action(name)

        menu.triggered.connect(selected)
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(self.more.mapToGlobal(QPoint(0, self.more.height() + 3)))


class Conversation(QWidget):
    def __init__(self, w, *, gutter=0):
        super().__init__()
        self.w, self.s = w, w.s
        self._gutter = gutter
        self._project_labels = ProjectLabels()
        self.cid = ""
        self._latest_id = None
        self._pending_rows = False
        self._fill = QTimer(self, singleShot=True)
        self._fill.timeout.connect(self._fill_history)
        self._picture_root = None
        self.rows, self.gaps, self.positions = {}, {}, {}
        self.expanded = set()
        self.change_states = {}
        self._order = ()
        self._follow = True
        self._selection_hold = None
        self._reading_revision = 0
        self._sent_after = None
        self._moving = self._clamping = self._refreshing = self._was_loading = False
        self._anchor = self._wanted = self._manual = self._marked = None
        self._unread_anchor = None
        self._tracking = self._result = self._excerpt = None
        self._receipt = None
        self._retry_at = 0
        self._theme = ""
        self._jump = QTimer(self, singleShot=True)
        self._jump.timeout.connect(self._restore)
        # Only replace the reading surface. Questions, pending messages and
        # the composer stay live in both views, with one shared draft.
        shell = _layout(QVBoxLayout, self)
        self.reader = QWidget()
        shell.addWidget(self.reader, 1)
        layout = _layout(QVBoxLayout, self.reader)
        self._make_find(layout)
        self.home = QWidget()
        self.home.setMinimumSize(1, 1)
        welcome = _layout(QVBoxLayout, self.home, 24)
        welcome.setContentsMargins(0, 16, 0, 0)
        welcome.addStretch()
        self.mark = _label()
        tint = QGraphicsOpacityEffect(self.mark)
        tint.setOpacity(.64)
        self.mark.setGraphicsEffect(tint)
        welcome.addWidget(self.mark, 0, _CENTER)
        self.title = QWidget()
        heading = _layout(QHBoxLayout, self.title, 0)
        self._prefix, self._suffix = _label(), _label()
        self._prefix.setAlignment(_CENTER)
        self.project = _button("", lambda: self.w.run("projects", self.project))
        self.project.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        bind(self.project, 'accessibleDescription', "切换项目")
        heading.addWidget(self._prefix, 0, _CENTER)
        heading.addWidget(self.project, 0, _CENTER)
        heading.addWidget(self._suffix, 0, _CENTER)
        welcome.addWidget(self.title, 0, _CENTER)
        welcome.addStretch()
        self.title.setMinimumHeight(1)
        layout.addWidget(self.home, 1)
        self.first = _FirstPrompt()
        layout.addWidget(self.first, 1)
        self.scroll = QScrollArea()
        # Mouse presses on quote buttons otherwise focus the scroll area
        # before the composer can check for an active input method.
        self.scroll.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.page = QWidget()
        self.stack = _layout(QVBoxLayout, self.page, 25)
        self.stack.setContentsMargins(24, 20, 24, 20)
        self.stack.addStretch()
        self._selection_space = QSpacerItem(0, 0)
        self.stack.addItem(self._selection_space)
        # Grow the page before laying out a new prefix so wrapped replies
        # don't paint compressed into the old height for one frame.
        self.stack.setVerticalSizeConstraint(self.stack.SizeConstraint.SetMinimumSize)
        self.scroll.setWidget(self.page)
        self.bar = self.scroll.verticalScrollBar()
        self.bar.setSingleStep(34)
        self.bar.valueChanged.connect(self._scrolled)
        self.bar.rangeChanged.connect(self._range_changed)
        self.bar.actionTriggered.connect(self._resume_at_bottom)
        self.bar.sliderReleased.connect(self._resume_at_bottom)
        self.bottom = _mini("sendDown", tr("回到最新消息"), self._jump_to_latest)
        self.bottom.setParent(self.scroll.viewport())
        self.bottom.setObjectName("jumpToBottom")
        self.bottom.setFixedSize(32, 32)
        self.bottom.setIconSize(QSize(17, 17))
        self.bottom.hide()
        self._return = QVariantAnimation(self)
        self._return.setEasingCurve(motion_curve("ease"))
        self._return.setDuration(96)
        self._return.setStartValue(0.)
        self._return.setEndValue(1.)
        self._return.valueChanged.connect(self._return_frame)
        on_motion_disabled(self._finish_return)
        self.quotes = QuoteActions(self)
        layout.addWidget(self.scroll, 1)
        self.tray = QWidget()
        tray = _layout(QHBoxLayout, self.tray)
        self._answers = AnswerActions(self)
        self.question = self._answers.question
        self.answer_copy = self._answers.copy
        self.compact = _label(tr("正在压缩上下文…"), True)
        tray.addWidget(self.question)
        tray.addWidget(self.answer_copy)
        tray.addWidget(self.compact)
        tray.addStretch()
        shell.addWidget(self.tray)
        self.tray.hide()
        self.queue_strip = QueueStrip(w)
        shell.addWidget(self.queue_strip)
        self.scroll.hide()
        self.s.focused.connect(self._focus_turn)
        self._check = QTimer(self)
        self._check.timeout.connect(self._observe)
        QApplication.instance().focusChanged.connect(self._body_focused)
        self.home.installEventFilter(self)
        self.search.installEventFilter(self)
        self.scroll.installEventFilter(self)
        self.scroll.viewport().installEventFilter(self)
        w.installEventFilter(self)

    def _body_focused(self, _previous, current):
        if self._find_return and (current is None or not self.find_bar.isAncestorOf(current)):
            self._find_return = None
        if (self._selection_hold and current and current is not self._selection_hold
                and current.window() is self.w and not self._refreshing):
            self.finish_selection(self._selection_hold)
        if isinstance(current, MessageText) and self.page.isAncestorOf(current) and not self._refreshing:
            self._pause_find()

    def refresh_answers(self):
        compacting = (self.s.chat().get("compact") or {}).get("state") == "running"
        self.compact.setVisible(compacting)
        self.tray.setVisible(self._answers.refresh() or bool(self.cid and compacting))

    def eventFilter(self, obj, event):
        if obj is self.home and event.type() == QEvent.Type.Resize:
            self._greeting()
        if obj is self.scroll and event.type() == QEvent.Type.Hide:
            self._fill.stop()
            self._check.stop()
            self._receipt = None
            self._finish_return()
        if obj is self.scroll and event.type() == QEvent.Type.Show:
            if self._pending_rows:
                self._fill.start(16)
            QTimer.singleShot(0, self, self._observe)
        if obj is self.w and event.type() == QEvent.Type.UpdateRequest:
            self._before_paint()
        if obj is self.w and event.type() == QEvent.Type.WindowDeactivate:
            self._cancel_drag()
        if obj is self.search and event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self._close_find(explicit=True)
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._find_step(-1 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1)
                return True
        if (event.type() in (QEvent.Type.Resize, QEvent.Type.MouseButtonPress)
                and obj is self.scroll.viewport()):
            if event.type() == QEvent.Type.Resize:
                self._measure()
            elif event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self.scroll.setFocus(Qt.FocusReason.MouseFocusReason)
        if (event.type() == QEvent.Type.KeyPress and obj is self.scroll
                and event.key() == Qt.Key.Key_End and not event.modifiers()):
            self._reading_changed()
            self._to_end()
            return True
        return super().eventFilter(obj, event)

    def _before_paint(self):
        # The window may paint before the queued text and page layouts.
        # Settle just the pinned message and its ancestors before that frame.
        if self._moving or self._refreshing or not self.scroll.isVisible():
            return
        if self._tracking:
            _, text = self._tracking
        elif self._follow and self._latest_id in self.rows:
            row = self.rows[self._latest_id]
            text = row.proposal if row.proposal and row.proposal.isVisible() else row.answer
        elif self._anchor and self._anchor.turn in self.rows:
            row = self.rows[self._anchor.turn]
            if self._anchor.line:
                text = self._anchor.line.widget(row)
            else:
                text = row.answer if self._anchor.reply else row.prompt.bubble
        else:
            return
        if not text or not text.isVisible():
            return
        changed = self._jump.isActive()
        if text._relayout.isActive():
            text._relayout.stop()
            text._fit()
            changed = True
        parent = text.parentWidget()
        while parent:
            layout = parent.layout()
            if layout and layout.activate():
                changed = True
            if parent is self.page:
                break
            parent = parent.parentWidget()
        # Qt can shrink the previous turn one frame before the scroll
        # area recomputes its range, leaving the latest reply offscreen.
        if self._follow:
            height = max(self.page.minimumHeight(), self.scroll.viewport().height())
            if height < self.page.height():
                self.page.resize(self.page.width(), height)
                changed = True
        if changed:
            self._restore()

    def _measure(self):
        viewport = self.scroll.viewport()
        width = viewport.width()
        pane = self.width()
        left, right = _reading_edges(pane)
        # Keep the composer alignment when the scrollbar takes space at the trailing edge.
        right -= pane - width
        if width < pane or self.bar.isVisible():
            right = max(right, self.bottom.width() + 4)
        _margins(self.stack, max(left, self._gutter), 20, right, 20)
        inset = min(10, (right - self.bottom.width()) // 2)
        x = width - right + inset
        if viewport.isRightToLeft():
            x = width - self.bottom.width() - x
        self.bottom.move(x, max(0, viewport.height() - self.bottom.height() - 14))
        self._jump.start(0)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.LayoutDirectionChange and hasattr(self, "bottom"):
            self._measure()
            self._greeting()
            _margins(self.find_bar.layout(), max(20, self._gutter), 1, 20, 1)
            if self.first.preview:
                self.first.render_preview()

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.reader.isHidden():
            # Only pending messages and questions remain over the office.
            edge = max(0, self.tray.layout().contentsMargins().left() - 8)
            with QPainter(self) as painter:
                painter.setRenderHint(QPainter.Antialiasing)
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(color("bg")))
                painter.drawRoundedRect(self.rect().adjusted(edge, 0, -edge, 0), 10, 10)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # The hidden reader gets no viewport resizes in the office.
        left = max(self._gutter, _reading_edges(self.width())[0])
        self.tray.layout().setContentsMargins(left, 0, left, 0)
        self.queue_strip.set_edge(left)

    def _greeting(self):
        if self.home.isHidden():
            return
        project = self.s.project()
        name = project_name(project, self.s)
        connecting = self.s.loading and not getattr(self.s, "drafting_new", False)
        show_project = bool(name and not connecting and not project.get("unscoped"))
        width = min(_READING_WIDTH, max(1, self.width() - max(40, self._gutter + 12)))
        size = min(28, max(20, (self.width() - 40) // 18))
        if self._prefix.font().pixelSize() != size:
            font = QFont(self.title.font())
            font.setPixelSize(size)
            font.setWeight(QFont.Weight.Normal)
            for item in (self._prefix, self.project, self._suffix):
                item.setFont(font)
        # Only these translations form a sentence around an arbitrary name.
        # Elsewhere use the complete localized question and a separate button.
        line = self.title.layout()
        metrics = self._prefix.fontMetrics()
        prefix, suffix = tr("我们应该在"), tr("中做些什么？")
        gap = metrics.horizontalAdvance(" ") if i18n._active == "en-US" else 0
        room = width - metrics.horizontalAdvance(prefix + suffix) - gap - 8
        inline = (show_project and i18n._active in ("zh-CN", "zh-TW", "zh-HK", "en-US")
                  and room >= min(metrics.horizontalAdvance(name), size * 8))
        stacked = show_project and not inline
        line.setDirection(line.Direction.TopToBottom if stacked else line.Direction.LeftToRight)
        line.setSpacing(6 if stacked else 0)
        caption = prefix if inline else tr("正在连接 Jarvis…") if connecting else tr("今天想做些什么？")
        self._prefix.setText(caption)
        self._prefix.setContentsMargins(0, 0, gap if inline else 0, 0)
        # A centered, wrapping QLabel otherwise asks for a narrower width
        # than the one Qt used to compute its height.
        wrap = metrics.horizontalAdvance(caption) > width
        self._prefix.setWordWrap(wrap)
        self._prefix.setMinimumWidth(width if wrap else 0)
        self._prefix.setMaximumWidth(width)
        self._prefix.setMinimumHeight(self._prefix.heightForWidth(width) if wrap else 0)
        self._suffix.setText(suffix if inline else "")
        self._suffix.setVisible(inline)
        self.project.setVisible(show_project)
        if show_project:
            project_size = size - 3 if stacked else size
            if self.project.font().pixelSize() != project_size:
                font = self._prefix.font()
                font.setPixelSize(project_size)
                self.project.setFont(font)
            self._project_labels.update(p for p in self.s.data.get("projects", ()) if not p.get("unscoped"))
            label = project_text(name, self._project_labels, self.project.fontMetrics(), room if inline else width - 8)
            self.project.setText(label.replace("&", "&&"))
            self.project.setToolTip(name)
            self.project.setAccessibleName(name)
        # A long project title can use the space opposite the switch. Shift
        # only that line, and only when its centered position would overlap.
        text = width if wrap else self._prefix.sizeHint().width()
        if show_project:
            button = self.project.sizeHint().width()
            text = text + button + self._suffix.sizeHint().width() if inline else max(text, button)
        _margins(line, max(0, 2 * self._gutter + text - self.width()), 0, 0, 0)
        # Let the mark yield first so the project remains reachable above a tall draft.
        spare = self.home.height() - self.title.sizeHint().height() - 16
        self.mark.setVisible(spare >= self.mark.sizeHint().height() + self.home.layout().spacing())
        self.title.setVisible(spare >= 0)

    def _show_home(self):
        self.home.setVisible(not self.s.cid and self.first.isHidden())
        self._greeting()

    def preview_first(self, preview):
        if preview != self.first.preview:
            self.first.preview = preview
            self.first.render_preview()
            self.first.setVisible(bool(preview))
            self._show_home()

    def refresh_theme(self):
        if self._theme == color("bg"):
            return
        self._theme = color("bg")
        self.quotes.hide()
        self.queue_strip.refresh_theme()
        self.first.theme()
        self.mark.setPixmap(icon("mark", 48).pixmap(QSize(48, 48)))
        self.project.setStyleSheet(
            "QPushButton { padding: 0; border-radius: 3px; border-bottom: 1px dotted %s; }"
            " QPushButton[focusVisible=true]:focus { border: 1px solid %s; }" % (color("muted"), color("focus")))
        self.bottom.setStyleSheet("QToolButton { border: 1px solid %s; background: %s; border-radius:16px; }"
                                  " QToolButton:hover { background: %s; } QToolButton:pressed { background: %s; }"
                                  " QToolButton[focusVisible=true]:focus { border-color: %s; }"
                                  % (color("border"), color("bg"), color("hover"), color("pressed"), color("focus")))
        for row in self.rows.values():
            for prompt in row.prompts:
                prompt.theme()

    def refresh(self):
        self.refresh_theme()
        s, data = self.s, self.s.data
        c = s.chat()
        changed = s.cid != self.cid
        if changed or s.loading or not s.online:
            self.quotes.hide()
        if changed or s.loading:
            self.finish_selection(self._selection_hold)
            self._reading_changed()
            self._pause_find()
            self._clear_result()
        if changed:
            if self.cid:
                anchor = None if self._follow else self._anchor
                self.positions[self.cid] = anchor.prepare(self.rows.get(anchor.turn)) if anchor else None
                if len(self.positions) > 80:
                    del self.positions[next(iter(self.positions))]
            self.cid = s.cid
            self._receipt = self._manual = None
        if changed or (getattr(s, "focus_match", None) and not self.find_bar.isHidden()):
            self._close_find()
        if changed or (self._was_loading and not s.loading and s.online):
            self.opened()
        live = not (changed or self._was_loading or s.loading or s.focus or s.paging) and s.online
        self._was_loading = s.loading
        self._show_home()
        self.scroll.setVisible(bool(self.cid))
        project = s.project()
        self._picture_root = (project.get("path") or "") if project else None
        self._refreshing = True
        try:
            self._latest_id = c.get("latestTurn")
            self._sync_rows(data, live=live)
            self.refresh_answers()
            self.queue_strip.refresh()
        finally:
            self._refreshing = False
        if changed:
            self._anchor = self.positions.get(self.cid)
            self._follow = not self._anchor
        # An explicit destination is applied once, by Session.focused after
        # the rows have been mounted. Don't fetch an unrelated saved page.
        if changed and not s.focus:
            a = c.get("activity") or {}
            if not self._anchor and a.get("unread") and not a.get("manual") and a["turn"] in self.rows:
                self._anchor = self._unread_anchor = Anchor(a["turn"], -18, True)
                self._follow = False
            elif self._anchor and self._anchor.turn not in self.rows:
                if self._anchor.turn in data.get("earlier", []):
                    s.load_older(self._anchor.turn)
                else:
                    self._follow, self._anchor = True, None
        if self._wanted and not s.paging:
            tid, match = self._wanted
            self._wanted = None
            if tid in self.rows:
                self.locate(tid, match)
        self._refresh_find()
        self._follow_if_ready()
        self._jump.start(0)
        self._observe()
        self.quotes.refreshed()

    def _deferred(self, turns, *, batch=False, target=None):
        # Keep existing rows, the live exchange and any explicit destination.
        # The office shares questions and the composer but hides the reader.
        available = list(turns)
        offstage = self.reader.isHidden()
        keep = set(self.rows)
        keep.update(available[-1:] if offstage else available[-5:])
        keep.add(self._latest_id)
        keep.add((self.s.chat().get("activity") or {}).get("turn"))
        saved = self.positions.get(self.cid)
        for tid in (target, self.s.focus, saved and saved.turn,
                    self._wanted and self._wanted[0], self._pending_hit and self._pending_hit[0]):
            if tid and tid in turns:
                if offstage:
                    keep.add(tid)
                else:
                    i = available.index(tid)
                    keep.update(available[max(0, i-2):i+4])
        pending = [tid for tid in available if tid not in keep]
        if not offstage and (batch or len(pending) <= 2):
            del pending[-2:]
        self._pending_rows = bool(pending)
        if pending and self.scroll.isVisible() and not self.s.loading:
            if not self._fill.isActive():
                self._fill.start(12 if batch else 32)
        else:
            self._fill.stop()
        return set(pending)

    def _fill_history(self):
        # Re-read the current page on every tick. A navigation or background
        # refresh can supersede the entire page between two frames.
        if (not self._pending_rows or not self.scroll.isVisible() or self.w.isMinimized()
                or self.w._closed or self.s.loading or self.cid != self.s.cid):
            return
        if self._refreshing:
            self._fill.start(24)
            return
        self._refreshing = True
        try:
            self._sync_rows(self.s.data, batch=True)
        finally:
            self._refreshing = False
        self._jump.start(0)

    def _sync_rows(self, data, *, live=False, batch=False, target=None):
        turns = {t["id"]: t for t in data.get("turns", [])}
        ids = data.get("turnIds") or list(turns)
        deferred = self._deferred(turns, batch=batch, target=target)
        order = []
        gap = []
        for i, tid in enumerate(ids):
            if tid not in turns:
                gap.append(tid)
                continue
            if gap:
                order.append((gap[-1], len(gap)))
                gap = []
            if tid in deferred:
                continue
            order.append(tid)
            if batch and tid in self.rows:
                continue
            if tid not in self.rows:
                self.rows[tid] = _Turn(self, turns[tid], i + 1)
            else:
                row = self.rows[tid]
                previous = row.record
                if (self._anchor and self._anchor.turn == tid and not self._tracking
                        and (previous.get("answer") != turns[tid].get("answer")
                             or previous.get("proposed") != turns[tid].get("proposed"))):
                    self._anchor = self._anchor.prepare(row, turns[tid])
                row.sync(turns[tid])
                # Only the first fragment of an already mounted, running turn.
                # Never fade restored history or an incremental text replacement.
                if (live and tid == self._latest_id and previous.get("state") == "running"
                        and not previous.get("answer") and row.record.get("answer")
                        and self._follow and not self._selection_hold and not self._tracking
                        and not self._result and self.find_bar.isHidden()):
                    row.answer.reveal_first()
                if self._result and self._result[0] == tid and previous is not row.record:
                    _, match, widget = self._result
                    if (source_text(previous, *match[:2]) != source_text(row.record, *match[:2])
                            and (self._excerpt or not widget.extraSelections())):
                        self._show_result(row, match, track=bool(self._tracking))
        if gap:
            order.append((gap[-1], len(gap)))
        if order != self._order:
            for key in list(self.rows):
                if key not in turns:
                    if self._tracking and self._tracking[0] == key:
                        self._clear_match(keep_selection=True)
                    if self._result and self._result[0] == key:
                        self._clear_result()
                    old = self.rows.pop(key)
                    state = old.changes.state() if old.changes else None
                    if state is not None:
                        self.change_states[old.cid, key] = state
                        if len(self.change_states) > 80:
                            del self.change_states[next(iter(self.change_states))]
                    self.stack.removeWidget(old)
                    old.hide()
                    old.deleteLater()
            for key in list(self.gaps):
                if key not in order:
                    button = self.gaps.pop(key)
                    self.stack.removeWidget(button)
                    button.hide()
                    button.deleteLater()
            for i, key in enumerate(order):
                if isinstance(key, tuple):
                    if key not in self.gaps:
                        button = _button(tr("加载较早消息  ·  %d 轮") % key[1], lambda tid=key[0]: self.s.load_older(tid), "history")
                        button.setProperty("muted", True)
                        self.gaps[key] = button
                    child = self.gaps[key]
                else:
                    child = self.rows[key]
                if self.stack.indexOf(child) != i:
                    self.stack.insertWidget(i, child, 0, _CENTER if isinstance(key, tuple) else Qt.AlignmentFlag(0))
            self._order = order
        for (_, count), button in self.gaps.items():
            button.setText(tr("加载较早消息  ·  %d 轮") % count)
            button.setEnabled(self.s.online and not self.s.paging and not self.s.loading)

    def _cancel_drag(self):
        # After a manual scroll the gesture can still be active, even
        # though the selection no longer owns the reading position.
        text = self._selection_hold or self.focusWidget()
        if isinstance(text, MessageText):
            text.cancel_press()

    def _reading_changed(self, *, dragging=False):
        self._return.stop()
        if not dragging:
            self._cancel_drag()
        if self._selection_hold:
            self._jump.start(0)
        self._selection_hold = None
        self._reading_revision += 1
        self._unread_anchor = None
        self._sent_after = None
        self._tracking = self._wanted = None

    def reading_mark(self):
        ids = self.s.data.get("turnIds", ())
        return self._reading_revision, ids[-1] if ids else ""

    def follow_sent(self, mark):
        # The receipt and the updated history may arrive in either order.
        revision, after = mark
        if revision == self._reading_revision:
            self._sent_after = after

    def _follow_if_ready(self):
        after = self._sent_after
        if after is None:
            return
        ids = self.s.data.get("turnIds", ())
        if not ids or ids[-1] == after:
            return
        self._sent_after = None
        # A regular send checks expectedTurn on the server. Only its immediate
        # successor can be ours, even after a delayed receipt on reconnect.
        previous = ids[-2] if len(ids) > 1 else ""
        newest = self.rows.get(ids[-1])
        device = self.s.data.get("device")
        if previous == after and newest and newest.record.get("device", device) == device:
            self._to_end()

    def _sync_bottom(self):
        gap = self.bar.maximum() - self.bar.value()
        # While a reply grows, allow resuming even one step from the end
        # or after a layout change temporarily clamps the reader there.
        # Once it's finished, keep the actions at the end unobstructed.
        latest = self.rows.get(self._latest_id)
        resume = (self.bar.maximum() > 0 and self._anchor is not None
                  and latest is not None and latest.record.get("state") == "running")
        threshold = 0 if self._selection_hold else 72
        self.bottom.setVisible(not self._follow and (gap > threshold or resume))

    def _scrolled(self):
        clamped, self._clamping = self._clamping, False
        if self._moving or self._refreshing or clamped or not self.bar.maximum():
            return
        # Even a small upward step is intentional. A stream update must
        # not undo it before the next wheel or keyboard event arrives.
        follow = self.bar.value() == self.bar.maximum()
        self._reading_changed(dragging=not follow)
        self._pause_find()
        self._follow = follow
        self._anchor = None if self._follow else Anchor.read(self)
        self._sync_bottom()
        self._observe()

    def remember_selection(self, text, tid):
        if self._tracking or self._refreshing or tid not in self.rows:
            return
        latest = self.rows.get(self._latest_id)
        live = self._selection_hold is text or (
            self._follow and latest and latest.record.get("state") == "running")
        if text.textCursor().hasSelection():
            anchor = Anchor.selection(self, self.rows[tid], text)
            if not anchor:
                return
            self._reading_changed(dragging=True)
        elif live and text._pressed:
            # Keep the press point steady until the first move. A plain
            # click does not invalidate a pending send receipt.
            self._return.stop()
            anchor = Anchor.read(self)
        else:
            return
        self._selection_hold = text if live else None
        self._follow, self._anchor = False, anchor

    def finish_selection(self, text):
        if text is not None and self._selection_hold is text:
            self._selection_hold = self._anchor = None
            text.cancel_press()
            self._follow = True
            self._jump.start(0)

    def _range_changed(self):
        # Qt emits rangeChanged before clamping the value. Growing the
        # viewport (e.g. an empty queue) is not a request to follow replies.
        self._clamping = self.bar.value() > self.bar.maximum()
        # A prepended page can paint before the next event-loop turn. Align
        # mounted rows now, then refine once wrapped text has settled.
        if self._anchor and not (self._clamping or self._moving or self._refreshing or self._tracking):
            self._align()
        self._jump.start(0)

    def _resume_at_bottom(self):
        # A downward scroll at the clamped bottom won't emit valueChanged.
        if (not self._follow and not self._moving and not self._refreshing
                and self.bar.sliderPosition() == self.bar.value() == self.bar.maximum()):
            self._reading_changed()
            self._to_end()

    def _restore(self):
        if not self.cid:
            return
        latest = self.rows.get(self._latest_id)
        if latest:
            latest.activity.fit_live()
        # Width changes and streamed text can reflow a hit many screens
        # away from the original pixel offset. A manual scroll unpins it.
        if self._tracking:
            tid, widget = self._tracking
            row = self.rows.get(tid)
            if row:
                line = widget.match_y() if self._result else None
                if line is None:
                    cursor = widget.textCursor()
                    line = widget.match_y(cursor)
                    cursor.setPosition(cursor.selectionStart())
                else:
                    selections = widget.extraSelections()
                    cursor = selections[0].cursor
                    cursor.setPosition(cursor.selectionStart())
                y = widget.mapTo(row, QPoint()).y() + line
                top = self.scroll.viewport().height() // 3
                # Keep reading the hit after closing Find or revisiting the chat.
                self._anchor = Anchor(tid, y - top, line=ReadingLine.capture(row, widget, cursor, top))
        self._align()

    def _align(self):
        pos = self.bar.maximum() if self._follow else self.bar.value()
        if self._follow and self._return.state() == self._return.State.Running:
            pos = round(self._return_start + (pos - self._return_start) * self._return.currentValue())
        if self._anchor:
            tid, delta, reply, line = self._anchor
            row = self.rows.get(tid)
            if row:
                pin = row._change_pin
                if reply and pin and pin[0] == self._reading_revision:
                    delta = pin[1].mapTo(row.body, QPoint()).y() - pin[2]
                    self._anchor = Anchor(tid, delta, True)
                    line = None
                if line and not self._tracking:
                    current = line.refreshed(row)
                    if current is not line:
                        self._anchor = self._anchor._replace(line=current)
                    pos = current.locate(self, row)
                else:
                    pos = None
                if pos is None:
                    pos = row.y() + (row.body.y() if reply else 0) + delta
        # A completed turn can lose its live footer mid-gesture. Leave
        # just enough room below it to keep the selected line in place.
        before = self._selection_space.minimumSize().height()
        space = 0
        if self._selection_hold and pos > 0:
            space = max(0, before + pos + self.scroll.viewport().height() - self.stack.minimumSize().height())
        if space != before:
            self._selection_space.changeSize(0, space)
            self.stack.invalidate()
        self._moving = True
        try:
            self.bar.setValue(pos)
            self._sync_bottom()
        finally:
            self._moving = False

    def _jump_to_latest(self):
        # Animate an explicit, nearby jump only. A long history should never
        # race past the reader, and sends and End remain immediate.
        gap = self.bar.maximum() - self.bar.value()
        self._reading_changed()
        if 32 < gap <= self.scroll.viewport().height() and self.scroll.isVisible() and motion_enabled():
            self._return_start = self.bar.value()
            self._return.start()
        self._to_end()

    def _return_frame(self):
        if self._follow and self._return.state() == self._return.State.Running:
            self._align()

    def _finish_return(self):
        if self._return.state() == self._return.State.Running:
            self._return.stop()
            self._align()

    def _to_end(self):
        self._cancel_drag()
        self._selection_hold = None
        self._pause_find()
        self._clear_result()
        self._tracking = None
        self._follow, self._anchor, self._wanted = True, None, None
        self._restore()

    def _focus_turn(self, turn_id):
        self.locate(turn_id, getattr(self.s, "focus_match", None))

    def locate(self, turn_id, match=None):
        unread = bool(match and match[0] == "unread")
        if unread:
            # An inbox item can expire during navigation or while paging.
            target = unread_target(self.s.chat())
            if not target or match != ("unread", target[3]) or turn_id != target[2]:
                return
        self._reading_changed()
        self._pause_find()
        self._clear_result()
        self._ensure_target(turn_id)
        if turn_id in self.rows:
            row = self.rows[turn_id]
            if match and not unread:
                self._show_result(row, match)
                return
            self._follow = False
            self._anchor = Anchor(turn_id, -18, reply=unread)
            self._jump.start(0)
            if unread:
                self._unread_anchor = self._anchor
                return
            row.prompt.theme(True)
            QTimer.singleShot(1500, row.prompt.bubble, row.prompt.theme)
        elif turn_id in self.s.data.get("earlier", []):
            self._wanted = turn_id, match
            self.s.load_older(turn_id)

    def _track_hit(self, tid, widget):
        self._return.stop()
        self._tracking = tid, widget
        self._follow = False
        self._jump.start(0)

    def _clear_result(self):
        if self._result:
            self._result[2].mark_match("")
            self._result = self._tracking = None
        if self._excerpt:
            self._excerpt.hide()
            self._excerpt.deleteLater()
            self._excerpt = None

    def _show_result(self, row, match, track=True):
        source, part, query = match
        widget = {"prompt": row.prompt.bubble, "answer": row.answer, "proposal": row.proposal}.get(source)
        if source == "steer" and 0 <= part < len(row.prompts) - 1:
            widget = row.prompts[part + 1].bubble
        text = source_text(row.record, source, part)
        if not widget or not text or not widget.mark_match(query, plain=isinstance(widget, _PlainText)):
            widget = self._show_excerpt(row, source, part, query, text)
        elif self._excerpt:
            self._clear_result()
        self._result = row.tid, match, widget
        if track:
            self._track_hit(row.tid, widget)

    def _show_excerpt(self, row, source, part, query, text):
        # Search uses the literal source. Link targets and formatting can
        # disappear in Markdown, and task questions normally stay collapsed.
        hit, _, _ = excerpt_text(text, query)
        text = hit or tr("内容已更新，未找到原来的匹配文字")
        title = {"prompt": tr("提问"), "answer": tr("回复原文"), "proposal": tr("计划原文"),
                 "steer": tr("补充指令"), "question": tr("问题"), "reply": tr("回答")}[source]
        if source in ("question", "reply"):
            title = tr("执行过程  ·  {} {}", title, part + 1)
        if self._excerpt:
            preview = self._result[2]
            preview.set_text(text)
        else:
            self._excerpt = QFrame()
            self._excerpt.setObjectName("composerBox")
            box = _layout(QVBoxLayout, self._excerpt)
            box.setContentsMargins(14, 6, 10, 12)
            line = _layout(QHBoxLayout)
            line.addWidget(_label(title, True), 1)
            line.addWidget(_mini("x", tr("关闭搜索片段"), self._clear_result))
            box.addLayout(line)
            preview = _PlainText(self.w, text)
            preview.setAccessibleName(title)
            box.addWidget(preview)
            row.layout().insertWidget(row.layout().indexOf(row.body), self._excerpt)
        preview.mark_match(query if hit else "", plain=True)
        if hit:
            self.quotes.bind(preview, row, source, part, excerpt=True)
        else:
            preview.quote_actions = None
        return preview

    def opened(self):
        a = self.s.chat().get("activity") or {}
        self._manual = a.get("stamp") if a.get("manual") else None
        self._receipt = None

    def office_visibility_changed(self):
        # A covering window can open and close between ticks. Start over
        # after the activation or paint event has finished.
        if not self.scroll.isVisible():
            self._check.stop()
            self._receipt = None
            QTimer.singleShot(0, self, self._observe)

    def _office_reply_visible(self, chat, row):
        target = unread_target(chat)
        turn = row.record
        if (not target or target[1] != self.cid or target[2] != chat.get("latestTurn")
                or turn.get("id") != target[2] or turn.get("state") != "done"
                or not turn.get("answer") or turn.get("proposed") or turn.get("error") or _patch(turn)
                or (row.answer_gallery and row.answer_gallery.refs) or self.s.switching_editor):
            return False
        return self.w.visible_office_reply() == (self.cid, target[2], turn["answer"])

    def _observe(self):
        """An unseen result, a covered window or a new manual flag stays unread."""
        c = self.s.chat()
        a = c.get("activity") or {}
        row = self.rows.get(a.get("turn"))
        office = not self.scroll.isVisible()
        if (not self.cid or not row or not a.get("unread") or c.get("archived")
                or (a.get("manual") and a.get("stamp") != self._manual)
                or not self.s.online or self.s.loading or self.w.isMinimized()
                or (office and not self._office_reply_visible(c, row))):
            self._check.stop()
            self._receipt = None
            return
        # The office wakes on changes to the painted card or window and
        # once when the dwell expires. Only the scrolling reader polls.
        if self._check.isSingleShot() != office:
            self._check.stop()
            self._check.setSingleShot(office)
            self._receipt = None
        if not office and not self._check.isActive():
            self._check.start(120)
        if (not self.w.isActiveWindow() or QApplication.activeModalWidget() or QApplication.activePopupWidget()):
            if office:
                self._check.stop()
            self._receipt = None
            return
        if not office:
            viewport = self.scroll.viewport()
            top = row.body.mapTo(viewport, QPoint()).y()
            available = min(viewport.height(), top + row.body.height()) - max(0, top)
            if not row.body.isVisible() or available < min(48, row.body.height() * .6):
                self._receipt = None
                return
        key = (self.cid, a["turn"], a["stamp"])
        now = time.monotonic()
        if not self._receipt or self._receipt[0] != key:
            self._receipt = key, now
        if self._marked == key:
            return
        delay = max(self._receipt[1] + .85, self._retry_at) - now
        if delay > 0:
            if office:
                self._check.start(max(1, round(delay * 1000)))
            return
        if office:
            self._check.stop()
        elif (self._anchor and self._anchor is self._unread_anchor and not self._tracking
              and self._anchor.turn == key[1] == self._latest_id and not a.get("manual")
              and self.bar.value() == self.bar.maximum() and available == row.body.height()):
            # A short unread reply may already fit at the end. Once seen,
            # release only its automatic pin so remote replies keep following.
            self._anchor = self._unread_anchor = None
            self._follow = True
        self._marked = key

        def failed(_):
            if self._marked == key:
                self._marked = None
                self._retry_at = time.monotonic() + 4.5
                if not self.scroll.isVisible():
                    self._observe()

        self.s.api.post("read", {"chat": key[0], "turn": key[1], "stamp": key[2], "unread": False},
                        lambda _: self.s.refresh(), failed)

    def _pan_message(self):
        # A scroll action precedes the value change. Revealing a match and
        # clamping the range on resize set the value without a user action.
        bar = self.sender()
        if bar.sliderPosition() != bar.value():
            self._find_return = None

    def _make_find(self, layout):
        self._find_return = None
        self.find_bar = QWidget()
        strip = _layout(QHBoxLayout, self.find_bar)
        _margins(strip, max(20, self._gutter), 1, 20, 1)
        self.search = QLineEdit()
        bind(self.search, 'placeholderText', "在对话中查找")
        bind(self.search, 'accessibleName', "在对话中查找")
        self.search.setMaxLength(256)
        self.search.setClearButtonEnabled(True)
        self.count = _label("", True)
        self._matches, self._searched = {}, {}
        self._hit = self._pending_hit = self._scan = None
        self._selection_watch = None
        self._partial = self._page_failed = self._find_paused = False
        self._search_timer = QTimer(self, singleShot=True)
        self._search_timer.timeout.connect(self._find_matches)
        self.search.textChanged.connect(self._new_query)
        strip.addWidget(self.search)
        strip.addWidget(self.count)
        strip.addWidget(_mini("up", tr("上一条匹配"), lambda: self._find_step(-1)))
        strip.addWidget(_mini("sendDown", tr("下一条匹配"), lambda: self._find_step(1)))
        strip.addWidget(_mini("x", tr("关闭查找"), lambda: self._close_find(explicit=True)))
        layout.addWidget(self.find_bar)
        self.find_bar.hide()

    def _find_draft(self):
        s, compose = self.s, self.w.compose
        editor = compose.input
        if (compose._key == (s.pid, s.cid) and self.quotes._active(s.pid, s.cid)
                and s._binding and s._binding == s._identity(s.data) and not s.switching_editor
                and editor.isVisible() and editor.isEnabled() and not editor.isReadOnly() and not editor.composing):
            return self.w._focus_context(), s._binding, s.connection_epoch, editor.document(), self.quotes._draft()

    def find(self):
        if not self.cid:
            self.w.run("search")
            return
        self._clear_result()
        self._wanted = None
        focus = QApplication.focusWidget()
        if focus and focus is getattr(getattr(self.w, "compose", None), "input", None):
            self._find_return = self._find_draft()
        self.find_bar.show()
        self.search.setFocus()
        self.search.selectAll()

    def _close_find(self, *, explicit=False):
        origin, self._find_return = self._find_return, None
        # Hiding the bar first would hand the next keystroke to the scroll area.
        if (explicit and origin and self.find_bar.isVisible() and QApplication.activeWindow() is self.w
                and not QApplication.activePopupWidget() and not QApplication.activeModalWidget()
                and origin == self._find_draft()):
            self.w.compose.focus_input()
        self.find_bar.hide()
        self.search.clear()
        self._new_query()
        self._search_timer.stop()
        self.count.clear()
        for row in self.rows.values():
            for widget in self._bodies(row):
                if widget:
                    widget.finish_find()

    def _new_query(self):
        self._clear_match()
        self._hit = self._pending_hit = self._scan = None
        self._partial = self._page_failed = self._find_paused = False
        self._matches, self._searched = {}, {}
        self._search_timer.start(150)

    @staticmethod
    def _bodies(row):
        return [p.bubble for p in row.prompts] + [row.answer, row.proposal]

    def search_selection(self, widget):
        if self._selection_watch is None or not self._hit:
            return False
        tid, index, _ = self._hit
        row = self.rows.get(tid)
        # _matching_parts addresses the answer and proposal as -2 and -1.
        return row is not None and -2 <= index < len(row.prompts) and self._bodies(row)[index] is widget

    def _pause_find(self):
        self._find_return = None
        # Manual reading takes priority over late page and streaming replies.
        # Keep counting so Enter can pick up the search again.
        if self.find_bar.isHidden() or self._find_paused:
            return
        self._find_paused = True
        self._tracking = self._pending_hit = None
        if self._hit and self._hit[0] not in self.rows:
            self._hit = None
            self._total()

    def _selection_changed(self):
        if not self._refreshing:
            self._clear_match(keep_selection=True)
            self._pause_find()

    def _clear_match(self, keep_selection=False):
        self._tracking = None
        if self._selection_watch is None:
            return
        self.disconnect(self._selection_watch)
        self._selection_watch = None
        if self._hit:
            tid, index, _ = self._hit
            if tid in self.rows and index < len(self._bodies(self.rows[tid])):
                widget = self._bodies(self.rows[tid])[index]
                if not widget:
                    return
                if keep_selection:
                    widget.finish_find(restore=False)
                    return
                cursor = widget.textCursor()
                cursor.clearSelection()
                widget.restore_selection(cursor, keep_pan=True)

    def _find_query(self):
        # Copied text preserves non-breaking spaces that Qt flattens for search.
        return plain_text(self.search.text(), plain=True).strip()

    def _index_turn(self, turn):
        query = self._find_query()
        tid = turn["id"]
        if tid in self.rows:
            self._searched[tid] = self.rows[tid].record
            counts = [body.match_count(query) if body else 0 for body in self._bodies(self.rows[tid])]
        else:
            # Keep just the number of hits per part of older turns. Only the
            # page of a selected result needs to be mounted in the window.
            documents = [plain_text(t.get("text", ""), plain=True) for t in [turn] + turn.get("steers", [])]
            documents.extend(plain_text(turn.get(key) or "") for key in ("answer", "proposed"))
            pattern = re.compile(re.escape(query), re.I)
            counts = [sum(1 for _ in pattern.finditer(text)) for text in documents]
        self._matches[tid] = counts

    def _refresh_find(self):
        if (self.s.loading or self._search_timer.isActive() or not self.find_bar.isVisible()
                or not self._find_query()):
            return
        # A new search can point to a different page while a previous request
        # is still running. Only a request made for this hit can fail it.
        target = self._hit[0] if self._hit else None
        reveal = target is not None and target not in self._searched
        for row in self.rows.values():
            if self._searched.get(row.tid) is not row.record:
                self._index_turn(row.record)
                if row.tid == target and self._tracking is not None:
                    reveal = True
        if self._pending_hit and not self.s.paging:
            self._page_failed = target not in self.rows
            self._pending_hit = None
        position, total = self._total()
        if not position and (total or self._hit):
            self._clear_match()
            self._hit = self._pending_hit = None
            self._page_failed = False
            if not self._find_paused:
                self._find_step(1)
        elif not self._find_paused and reveal and (target in self.rows or not self._page_failed):
            self._reveal_hit(self._hit)

    def _matching_parts(self):
        for tid in self.s.data.get("turnIds", ()):
            counts = self._matches.get(tid, ())
            for i, count in enumerate(counts):
                if count:
                    # A steer inserts a prompt before the answer and plan.
                    # Address those last two bodies from the end of the list.
                    yield tid, i if i < len(counts) - 2 else i - len(counts), count

    def _total(self):
        total = position = 0
        for tid, part, count in self._matching_parts():
            if self._hit and (tid, part) == self._hit[:2] and self._hit[2] < count:
                position = total + self._hit[2] + 1
            total += count
        label = f"{position} / {total}" if position else tr("共 {} 处", total) if total else tr("无匹配")
        if self._hit and self._hit[0] not in self.rows:
            label = tr("读取失败") if self._page_failed else tr("正在加载…")
        elif self._scan:
            label = (label + " · " if total else "") + tr("查找中")
        elif self._partial:
            label += tr(" · 部分")
        self.count.setText(label)
        return position, total

    def _find_matches(self, move=1):
        if not self._find_query():
            self.count.clear()
            return
        for turn in self.s.data.get("turns", ()):
            self._index_turn(turn)
        ids = self.s.data.get("turnIds", ())
        self._scan = token = object()
        if not self._find_paused:
            self._find_step(move)

        def failed(_):
            if token is self._scan:
                self._scan, self._partial = None, True
                self._total()

        def scan(offset):
            if token is not self._scan:
                return
            while offset < len(ids) and ids[offset] in self._matches:
                offset += 1
            if offset == len(ids):
                self._scan = None
                self._total()
                return
            end = offset
            while end < min(len(ids), offset + 72) and ids[end] not in self._matches:
                end += 1

            def received(data):
                if self._scan is not token:
                    return
                turns = data.get("turns", [])
                if (data.get("chat") != self.cid or not turns or
                        [t["id"] for t in turns] != ids[offset:offset+len(turns)]):
                    failed("")
                    return
                for turn in turns:
                    self._index_turn(turn)
                if not self._hit and not self._find_paused:
                    self._find_step(move)
                QTimer.singleShot(0, self, lambda: scan(offset + len(turns)))

            self.s.api.get("turns", dict(chat=self.cid, first=ids[offset], last=ids[end-1], scan=1),
                           received, failed)

        scan(0)

    def _find_step(self, move):
        self._find_paused = False
        if self._search_timer.isActive():
            self._search_timer.stop()
            self._find_matches(move)
            return
        position, total = self._total()
        if not total:
            return
        self._reading_changed()
        self._clear_match()
        number = (position - 1 + move) % total if position else (0 if move > 0 else total - 1)
        for tid, part, count in self._matching_parts():
            if number < count:
                self._hit = (tid, part, number)
                if self._pending_hit and self._pending_hit[0] != tid:
                    self._pending_hit = None
                self._page_failed = False
                self._total()
                self._reveal_hit(self._hit)
                return
            number -= count

    def _ensure_target(self, tid):
        if (tid not in self.rows and self._pending_rows and self.cid == self.s.cid
                and any(t["id"] == tid for t in self.s.data.get("turns", []))):
            self._sync_rows(self.s.data, target=tid)

    def _reveal_hit(self, hit):
        tid, part, index = hit
        self._ensure_target(tid)
        if tid not in self.rows:
            if self.s.online and not self.s.paging and not self.s.loading:
                self._pending_hit = hit
                self.s.load_older(tid)
            return
        row = self.rows[tid]
        widget = self._bodies(row)[part]
        query = self._find_query()
        # Only a new hit (including a page just loaded) should move the reader.
        reveal = self._selection_watch is None
        self._clear_match()
        if not widget or not widget.find_text(query, index, reveal=reveal):
            self.locate(tid)
            return

        self._selection_watch = widget.selectionChanged.connect(self._selection_changed)
        self._track_hit(tid, widget)

    def outline(self):
        ids = list(self.s.data.get("turnIds", ()))
        if not ids:
            self.w.notify(tr("当前对话还没有消息"))
            return
        cid = self.cid
        dialog = QDialog(self)
        closed = False
        bind(dialog, 'windowTitle', "对话目录")
        dialog.resize(548, 490)
        layout = QVBoxLayout(dialog)
        field = QLineEdit()
        bind(field, 'placeholderText', "输入轮次编号或查找提问")
        bind(field, 'accessibleName', "输入轮次编号或查找提问")
        entries = QListWidget()
        bind_selection(entries, guard_click=True)
        bind(entries, 'accessibleName', "对话目录")
        status = _label("", True)
        layout.addWidget(field)
        layout.addWidget(entries)
        layout.addWidget(status)
        preview = {key: _preview(row.record) for key, row in self.rows.items()}

        def display(*_, refresh=False):
            query = field.text().strip().casefold()
            # Late previews may change which rows match. Preserve the chosen
            # turn and the top visible turn independently of their row numbers.
            keep = refresh and entries.count()
            current = selected_item(entries) if keep else None
            top = entries.itemAt(QPoint(1, 1)) if keep else None
            wanted = current.data(Qt.UserRole) if current else None
            anchor = top.data(Qt.UserRole) if top else None
            selected, first = -1, None
            entries.clear()
            for i, tid in enumerate(ids, 1):
                text = preview.get(tid, tr("读取中…"))
                if query and str(i) != query and query not in text.casefold():
                    continue
                item = QListWidgetItem(f"{i}    {text}", entries)
                item.setData(Qt.ItemDataRole.UserRole, tid)
                item.setToolTip(text)
                if tid == wanted:
                    selected = entries.row(item)
                if tid == anchor:
                    first = item
            entries.setCurrentRow(selected if keep else 0 if query else entries.count() - 1)
            if first:
                entries.scrollToItem(first, QListWidget.PositionAtTop)
            status.setText(tr("共 {} 轮  ·  选择一轮回到提问", len(ids)))

        def activate(item):
            if item and item is selected_item(entries) and self.cid == cid == self.s.cid:
                tid = item.data(Qt.UserRole)
                dialog.accept()
                self.w.show_turn(tid)

        def load(start=0):
            if closed or self.cid != cid or not dialog.isVisible():
                return
            while start < len(ids) and ids[start] in preview:
                start += 1
            if start == len(ids):
                return
            end = min(start + 200, len(ids))

            def ready(response):
                if not closed and dialog.isVisible() and self.cid == cid:
                    for row in response.get("items", []):
                        preview[row["id"]] = row["text"]
                    display(refresh=True)
                    load(end)

            def failed(_):
                if not closed and self.cid == cid:
                    bind(status, 'text', "早期提问读取失败，可按编号跳转")

            self.s.api.get("outline", dict(chat=cid, first=ids[start], last=ids[end-1]), ready, failed)

        field.textChanged.connect(display)
        field.returnPressed.connect(lambda: activate(selected_item(entries)))
        entries.itemClicked.connect(activate)
        entries.itemActivated.connect(activate)
        display()
        QTimer.singleShot(0, dialog, load)
        dialog.exec()
        closed = True
        dialog.deleteLater()
