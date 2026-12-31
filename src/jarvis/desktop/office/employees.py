"""Revision-checked editing of the shared employee roster. No workspace draft storage."""

import re

from PySide6.QtCore import QObject, QSignalBlocker, QSize, Qt
from PySide6.QtWidgets import (
    QDialog, QFrame, QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem, QSizePolicy, QStackedWidget,
    QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ...agent_names import (EMPLOYEE_TOOLS, MAX_AVATAR, MAX_INSTRUCTIONS, MAX_NAME_LENGTH, MAX_NAMES,
                            MAX_SPECIALTIES, OCCUPATIONS, clean_employee_text, clean_name, name_key)
from .._selection import bind_selection, selected_row
from ..design import MenuFilter, color, confirm_action, icon, tool
from ..i18n import bind, labeled, tr
from ..remote.access import scope_of
from ..shell.actions import NewChatGuard, _active, _button, _keep_visible, _present
from ..shell.setting_controls import RefreshButton, caption, rule
from .employee_form import EmployeeForm, JOBS, RosterDelegate, portraits


_ID = re.compile("[0-9a-f]{32}")
_KEY = "_employees_dialog"


def _blank():
    return dict(id="", name="", occupation="auto", device="auto", avatar=0, specialties="", instructions="", tools=[])


def _revision(value):
    return type(value) is int and 0 <= value < 2**53


def _normalize(record):
    try:
        name = clean_name(record["name"])
    except ValueError:
        return record, tr("请输入有效姓名，最多 {} 个字符。", MAX_NAME_LENGTH)
    try:
        specialties = clean_employee_text(record["specialties"])
    except ValueError:
        return record, tr("专长限一行，最多 {} 个字符。", MAX_SPECIALTIES)
    try:
        instructions = clean_employee_text(record["instructions"], instructions=True)
    except ValueError:
        return record, tr("请检查工作指令中的字符，最多 {} 个字符。", MAX_INSTRUCTIONS)
    return dict(record, name=name, specialties=specialties, instructions=instructions), ""


def _valid(data):
    if (not isinstance(data, dict) or not _revision(data.get("revision"))
            or not isinstance(data.get("inventory"), str) or not _ID.fullmatch(data["inventory"])):
        return False
    devices, rows = data.get("devices"), data.get("employees")
    if (not isinstance(devices, list) or "server" not in devices
            or not all(d in ("server", "windows", "mac") for d in devices)
            or len(set(devices)) != len(devices) or not isinstance(rows, list) or len(rows) > MAX_NAMES):
        return False
    ids, names = set(), set()
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != _blank().keys()
                or not isinstance(row["id"], str) or not _ID.fullmatch(row["id"]) or row["id"] in ids
                or row["occupation"] not in OCCUPATIONS or row["device"] not in ["auto", *devices]
                or type(row["avatar"]) is not int or not 0 <= row["avatar"] <= MAX_AVATAR
                or not isinstance(row["tools"], list) or not all(k in EMPLOYEE_TOOLS for k in row["tools"])
                or len(set(row["tools"])) != len(row["tools"]) or _normalize(row) != (row, "")):
            return False
        key = name_key(row["name"])
        if key in names:
            return False
        names.add(key)
        ids.add(row["id"])
    return True


def _binding(window):
    s = window.s
    scope = scope_of(s.data)
    if (window._closed or window._locked or s.authorization_lost or s._closed or s.api._closed
            or not s._binding or s._binding != s._identity(s.data) or s.data.get("desktopScope") and not scope):
        return None
    return s, s.api, s._binding, scope


def _online(s):
    return s.online and not s.loading and bool(s.api.token)


def edit(window, parent=None, *, name=""):
    """Open at most one editor. A requested name must resolve in the fresh roster."""
    existing = getattr(window, _KEY, None)
    if existing is not None:
        if isValid(existing):
            existing.sync()
            if not existing.closed:
                return _active(window, _KEY)
        else:
            setattr(window, _KEY, None)
    s = window.s
    if not _binding(window) or not _online(s):
        window.notify(tr("等待服务器连接"))
        return
    if not _revision(s.data.get("employeeRevision")):
        window.notify(tr("请更新 Jarvis 服务器"))
        return
    dialog = _Editor(window, parent or window)
    _present(window, _KEY, dialog, lambda result: None)
    dialog.load(name)
    return dialog


class _Editor(QDialog):
    def __init__(self, window, parent):
        super().__init__(parent)
        self.w, self.s = window, window.s
        self.binding = _binding(window)
        self.snapshot = self.pending = None
        self.closed = self.stale = False
        self.rows, self.notice = [], ()
        self._profile = -1
        self.generation = 0
        self.setObjectName("employeeProfilesDialog")
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        bind(self, "windowTitle", "员工档案")
        area = self.screen().availableGeometry()
        self.setMinimumSize(min(540, area.width() - 36), min(320, area.height() - 64))
        self.resize(min(830, area.width() - 36), min(720, area.height() - 68))
        self.icons = portraits()

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.rail = QFrame()
        self.rail.setObjectName("employeeRail")
        layout.addWidget(self.rail)
        layout.addWidget(rule(vertical=True))
        side = QVBoxLayout(self.rail)
        side.setContentsMargins(12, 14, 12, 14)
        side.setSpacing(10)
        heading = caption("员工名单")
        heading.setMinimumHeight(30)
        side.addWidget(heading)
        self.add = tool("plus", tr("添加员工"), self._add)
        self.remove = tool("trash", tr("移除员工"), self._remove)
        self.add.setObjectName("addEmployee")
        self.remove.setObjectName("removeEmployee")
        self.listing = QListWidget()
        self.listing.setObjectName("employeeRoster")
        self.listing.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.listing.setUniformItemSizes(True)
        self.listing.setItemDelegate(RosterDelegate(self.listing))
        self.listing.viewport().setCursor(Qt.PointingHandCursor)
        bind(self.listing, "accessibleName", "员工名单")
        self.query = MenuFilter(self.listing)
        self.query.setObjectName("employeeSearch")
        self.query.setClearButtonEnabled(True)
        self.query.addAction(icon("search", 16, "muted"), QLineEdit.LeadingPosition)
        bind(self.query, "placeholderText", "搜索员工")
        bind(self.query, "accessibleName", "搜索员工")
        side.addWidget(self.query)
        side.addWidget(self.listing, 1)
        actions = QHBoxLayout()
        actions.setSpacing(3)
        actions.addWidget(self.add)
        actions.addWidget(self.remove)
        self.count = caption(secondary=True)
        self.count.setAlignment(Qt.AlignTrailing | Qt.AlignVCenter)
        actions.addWidget(self.count, 1)
        side.addLayout(actions)

        self.main = QVBoxLayout()
        self.main.setSpacing(12)
        layout.addLayout(self.main, 1)
        header = QHBoxLayout()
        self.title = caption("员工档案")
        self.title.setStyleSheet("font-size: 20px; font-weight: 700;")
        header.addWidget(self.title, 1)
        self.address = _button("", self._address)
        self.address.setIcon(icon("write", 16))
        self.address.setObjectName("addressEmployee")
        bind(self.address, "accessibleName", "在草稿中指定")
        bind(self.address, "toolTip", "在当前草稿首行添加 @姓名，不会自动发送。")
        bind(self.address, "accessibleDescription", "在当前草稿首行添加 @姓名，不会自动发送。")
        header.addWidget(self.address)
        self.main.addLayout(header)

        self.stack = QStackedWidget()
        self.stack.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.main.addWidget(self.stack, 1)
        empty = QWidget()
        center = QVBoxLayout(empty)
        center.addStretch()
        self.hint = caption(secondary=True)
        self.hint.setAlignment(Qt.AlignCenter)
        center.addWidget(self.hint)
        self.create = labeled(_button, "添加员工", self._add)
        self.create.setIcon(icon("plus", 16))
        center.addWidget(self.create, 0, Qt.AlignHCenter)
        center.addStretch()
        self.stack.addWidget(empty)
        self.form = EmployeeForm(self.s, self.icons)
        self.stack.addWidget(self.form)
        self.main.addWidget(rule())
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.reload = RefreshButton()
        self.reload.setObjectName("refreshEmployees")
        self.reload.clicked.connect(self._reload)
        self.feedback = caption(secondary=True)
        self.close_button = labeled(_button, "关闭", self.reject)
        self.save = labeled(_button, "保存", self._save, True)
        self.save.setObjectName("saveEmployees")
        self.save.setMinimumWidth(72)
        footer.addWidget(self.reload)
        footer.addWidget(self.feedback, 1)
        footer.addWidget(self.close_button)
        footer.addWidget(self.save)
        self.main.addLayout(footer)

        bind_selection(self.listing, self._selection_changed)
        self.query.textChanged.connect(self._filter)
        self.form.edited.connect(self._edited)
        self.form.instructions.compositionChanged.connect(self._render)
        self.form.instructions.fileRejected.connect(self._file_rejected)
        for button in (self.add, self.remove, self.reload, self.create, self.save):
            NewChatGuard(button, self._context)
        NewChatGuard(self.address, self._draft_context)
        self.connection = self.s.changed.connect(self.sync)
        self.finished.connect(self._detach)
        self.refresh_theme()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.rail.setFixedWidth(max(166, min(232, self.width() * 28 // 100)))
        narrow = self.width() < 700
        self.main.setContentsMargins(*((14, 10, 12, 10) if narrow else (24, 18, 18, 16)))
        self.main.setSpacing(8 if narrow else 10)
        self._fit_header()

    def _fit_header(self):
        margins = self.main.contentsMargins()
        room = self.width() - self.rail.width() - margins.left() - margins.right()
        required = (self.title.fontMetrics().horizontalAdvance(self.title.text())
                    + self.address.fontMetrics().horizontalAdvance(self.address.accessibleName()) + 64)
        self.address.setText(self.address.accessibleName() if room >= required else "")

    def showEvent(self, event):
        super().showEvent(event)
        _keep_visible(self)

    def refresh_theme(self):
        self.setStyleSheet(f"""
            QFrame#employeeRail {{ background: {color("side")}; }}
            QFrame#settingsRule {{ background: {color("line")}; border: none; }}
            QLabel[note=true] {{ font-size: 13px; color: {color("muted")}; }}
            QListWidget#employeeRoster:focus {{ border: 1px solid {color("focus")}; border-radius: 8px; }}
        """)
        self.form.refresh_theme()
        self._fit_header()
        self._render()

    def _context(self):
        s = self.s
        return (_binding(self.w), s.connection_epoch, s.navigation, s.pid, s.cid, s.data.get("employeeRevision"),
                self.generation, selected_row(self.listing))

    def _draft_context(self):
        compose = self.w.compose
        doc = compose.input.document()
        return (self._context(), compose.attachments.draft_context(), doc, doc.revision(),
                self.s.chat().get("latestTurn"))

    def _detach(self):
        self.closed = True
        QObject.disconnect(self.connection)
        self.pending = self.snapshot = None
        self.rows.clear()
        self.form.fill(_blank(), [])

    def sync(self):
        if self.closed:
            return
        if _binding(self.w) != self.binding:
            return self.done(QDialog.Rejected)
        if self.pending and self.pending[0] != self.s.connection_epoch:
            self.stale = self.stale or self.pending[1]
            self.pending = None
            self.notice = ("未能保存，请核对后重试" if self.stale else "无法读取员工档案，请刷新重试",)
        self._render()

    def _dirty(self):
        return self.snapshot is not None and self.rows != self.snapshot["employees"]

    def _superseded(self, revision):
        if not self.snapshot or not _revision(revision):
            return False
        if revision != self.snapshot["revision"]:
            # The editor can receive a save receipt before state catches up.
            return revision > self.snapshot["revision"]
        if "employeeIds" in self.s.data:
            # Names can be reused after a deletion. Only a matching roster
            # can safely turn a selected employee into a name-based mention.
            ids = {row["name"]: row["id"] for row in self.snapshot["employees"]}
            return self.s.data["employeeIds"] != ids
        return False

    def _issue(self):
        seen = set()
        for i, profile in enumerate(self.rows):
            issue = self.listing.item(i).data(Qt.UserRole)
            if issue:
                return tr("第 {} 行 · {}", i + 1, issue)
            key = name_key(profile["name"])
            if key in seen:
                return tr("第 {} 行的名字重复了。", i + 1)
            seen.add(key)
        return ""

    def _render(self):
        if self.closed:
            return
        s, revision = self.s, self.s.data.get("employeeRevision")
        online = _online(s) and self.binding == _binding(self.w)
        ready = self.snapshot is not None
        newer = self._superseded(revision)
        idle = self.pending is None
        editing = idle and ready
        selected = selected_row(self.listing) >= 0
        dirty, issue = self._dirty(), self._issue()
        current = editing and online and _revision(revision) and not (self.stale or newer or self.form.composing())
        self.rail.setEnabled(editing)
        self.form.setEnabled(editing)
        self.add.setEnabled(editing and len(self.rows) < MAX_NAMES)
        self.remove.setEnabled(editing and selected)
        self.reload.set_busy(bool(self.pending and not self.pending[1]))
        self.reload.setEnabled(online and idle and _revision(revision) and not self.form.composing())
        self.save.setEnabled(current and dirty and not issue)
        self.address.setVisible(selected and hasattr(self.w, "compose"))
        self.address.setEnabled(current and not dirty and selected and revision == self.snapshot["revision"]
                                and not s.switching_editor)
        self.count.setText(f"{len(self.rows)} / {MAX_NAMES}" if ready else "—")
        self.stack.setCurrentIndex(int(selected))
        self.create.setVisible(editing and not self.rows)
        if not selected:
            self.hint.setText(tr("无匹配") if self.rows else tr("添加员工后，Jarvis 会按职业和专长匹配任务。")
                              if ready else "")
        tone = "muted"
        if not online:
            message = tr("等待服务器连接")
        elif not _revision(revision):
            message = tr("请更新 Jarvis 服务器")
        elif self.pending:
            message = tr("正在保存…") if self.pending[1] else tr("正在读取员工档案…")
        elif newer or self.stale:
            message, tone = tr("档案或设备已变化，请刷新后核对。"), "permission"
        elif issue:
            message, tone = issue, "error"
        elif self.notice:
            message, tone = tr(*self.notice), "ok" if self.notice[0] == "已保存" else "permission"
        elif dirty:
            message = tr("有未保存的更改")
        else:
            message = tr("在草稿首行输入 @姓名 可指定员工。") if self.rows else tr("自动命名")
        self.feedback.setText(message)
        style = "font-size: 13px; color: " + color(tone) + ";"
        if style != self.feedback.styleSheet():
            self.feedback.setStyleSheet(style)
        self.save.setAccessibleDescription(message)

    def _file_rejected(self):
        self.notice = ("请粘贴纯文本",)
        self._render()

    def _item(self, index, issue=""):
        row = self.rows[index]
        item = self.listing.item(index)
        name = row["name"] or tr("新员工")
        job = tr(JOBS[row["occupation"]])
        item.setData(Qt.UserRole, issue)
        item.setText(name + "\n" + job)
        item.setToolTip(name)
        item.setIcon(self.icons[row["avatar"]])
        item.setSizeHint(QSize(1, max(54, self.listing.fontMetrics().height() * 2 + 10)))

    def _selection_changed(self):
        if self.closed:
            return
        if self.pending or self.form.composing():
            # A focus-free selection must not redirect an unfinished IME commit.
            with QSignalBlocker(self.listing):
                self.listing.setCurrentRow(self._profile)
            return
        self._select()

    def _select(self):
        index = self._profile = selected_row(self.listing)
        self.generation += 1
        row = self.rows[index] if index >= 0 else _blank()
        self.form.fill(row, self.snapshot["devices"] if self.snapshot else [])
        self._render()

    def _filter(self, text):
        query = name_key(text)
        first, selected = -1, selected_row(self.listing)
        with QSignalBlocker(self.listing):
            for i, row in enumerate(self.rows):
                hidden = bool(query and query not in name_key(row["name"]))
                self.listing.item(i).setHidden(hidden)
                if not hidden and first < 0:
                    first = i
            if selected < 0 or self.listing.item(selected).isHidden():
                self.listing.setCurrentRow(first)
        if selected_row(self.listing) != selected:
            self._select()

    def _edited(self):
        index = selected_row(self.listing)
        if self.closed or self.pending or index < 0 or index != self._profile:
            return
        row = dict(self.form.fields(), id=self.rows[index]["id"])
        self.rows[index], issue = _normalize(row)
        self.generation += 1
        self.notice = ()
        self._item(index, issue)
        self._render()

    def _add(self):
        if not self.add.isEnabled() or self.form.composing():
            return
        self.query.clear()
        self.notice = ()
        self.generation += 1
        self.rows.append(_blank())
        index = len(self.rows) - 1
        QListWidgetItem(self.listing)
        self._item(index, _normalize(self.rows[index])[1])
        self.listing.setCurrentRow(index)
        self.form.name.setFocus(Qt.OtherFocusReason)

    def _remove(self):
        index = selected_row(self.listing)
        if index < 0 or index != self._profile or not self.remove.isEnabled() or self.form.composing():
            return
        row, before = self.rows[index], self._context()
        if row != _blank():
            if not confirm_action(self, tr("移除员工"), tr("保存后将同时移除“{}”的姓名和档案。", row["name"]),
                                  tr("移除"), cancel=tr("取消")):
                return
            if not isValid(self) or self.closed or self._context() != before:
                return
        self.query.clear()
        self.notice = ()
        self.generation += 1
        self.rows.pop(index)
        with QSignalBlocker(self.listing):
            self.listing.takeItem(index)
            self.listing.setCurrentRow(min(index, len(self.rows) - 1))
        self._select()

    def _address(self):
        self.sync()
        index = selected_row(self.listing)
        if self.closed or index < 0 or index != self._profile or not self.address.isEnabled():
            return
        from .actions import address
        row = self.rows[index]
        if not address(self.w, row["name"]):
            self.notice = ("请核对当前草稿和员工名单后重试",)
            self._render()
            return
        parent = self.parentWidget()
        self.accept()
        if parent is getattr(self.w, "_settings_dialog", None):
            parent.close()

    def _reload(self):
        before = self._context()
        if self._dirty() and not confirm_action(self, tr("刷新"), tr("重新载入会丢失本次未保存的内容。"),
                                                tr("重新载入"), cancel=tr("继续编辑")):
            return
        if isValid(self) and not self.closed and self.reload.isEnabled() and before == self._context():
            index = selected_row(self.listing)
            self._request({"action": "read"}, "", self.rows[index]["id"] if index >= 0 else "")

    def load(self, name=""):
        self._request({"action": "read"}, name)

    def _save(self):
        self.sync()
        if self.closed or not self.save.isEnabled():
            return
        index = selected_row(self.listing)
        self._request(dict(action="save", revision=self.snapshot["revision"], inventory=self.snapshot["inventory"],
                           employees=list(self.rows)), self.rows[index]["name"] if index >= 0 else "")

    def _request(self, body, name, employee_id=""):
        self.sync()
        if (self.closed or self.pending or not _online(self.s)
                or not _revision(self.s.data.get("employeeRevision"))):
            return
        saving = body["action"] == "save"
        ticket = self.pending = (self.s.connection_epoch, saving)
        self.notice = ()
        self._render()

        def received(data, error=None):
            if not isValid(self) or self.closed or self.pending is not ticket:
                return
            self.sync()
            if self.closed or self.pending is not ticket:
                return
            self.pending = None
            valid = _valid(data)
            if valid and saving:
                actual, submitted = data["employees"], body["employees"]
                valid = (data["revision"] > body["revision"] and data["inventory"] == body["inventory"]
                         and len(submitted) == len(actual) and all(
                             dict(wanted, id=wanted["id"] or saved["id"]) == saved
                             for saved, wanted in zip(actual, submitted)))
            announced = self.s.data.get("employeeRevision")
            if valid and (not _revision(announced) or data["revision"] < announced):
                self.stale = True
            elif valid and (not self.snapshot or data["revision"] >= self.snapshot["revision"]):
                self._adopt(data, name, employee_id)
                self.notice = ("已保存",) if saving else ()
            elif saving:
                status = getattr(error, "status", None)
                self.stale = status == 409 or error is None or (not status and getattr(error, "sent", False))
                self.notice = ("未能保存，请核对后重试",)
            else:
                self.notice = ("无法读取员工档案，请刷新重试",)
            self._render()
            if saving or (valid and _revision(announced) and data["revision"] > announced):
                self.s.refresh()

        self.s.api.post("employees", body, received, lambda error: received(None, error))

    def _adopt(self, data, name, employee_id):
        self.snapshot, self.stale = data, False
        self.generation += 1
        self.rows = list(data["employees"])
        with QSignalBlocker(self.query), QSignalBlocker(self.listing):
            self.query.clear()
            self.listing.clear()
            index = -1 if name or not self.rows else 0
            for i, row in enumerate(self.rows):
                QListWidgetItem(self.listing)
                self._item(i)
                if row["id"] == employee_id or name_key(row["name"]) == name_key(name):
                    index = i
            self.listing.setCurrentRow(index)
        self._select()

    def reject(self):
        if self.form.composing():
            return
        if self._dirty():
            checking = self.pending and self.pending[1]
            note = tr("保存结果尚未确认，关闭后请重新打开核对。") if checking else tr("放弃并退出会丢失本次未保存的内容。")
            if not confirm_action(self, tr("员工档案"), note, tr("关闭") if checking else tr("放弃更改"),
                                  cancel=tr("继续编辑")):
                return
            if not isValid(self) or self.closed:
                return
        super().reject()
