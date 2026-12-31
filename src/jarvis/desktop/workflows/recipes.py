"""Review and revoke build permissions on this computer only."""
from __future__ import annotations

from html import escape
from pathlib import Path

from PySide6.QtCore import QDateTime, QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QPlainTextEdit, QPushButton, QSizePolicy, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from .._selection import bind_selection, selected_item
from ..design import color, confirm_action, icon, tool
from ..i18n import tr
from ..resources.labels import error_text


_NAMES = {"python-build": "Python 编译", "python-test": "Python 单元测试",
          "cmake-build": "CMake 构建（Release）", "cmake-test": "CMake 构建并运行 CTest"}
_DETAILS = {
    "python-build": "只编译纳入的 .py 文件，检查生成的字节码。",
    "python-test": "只复制 .py 文件。优先在 tests 目录中查找 test*.py，使用 Python 标准库运行测试。",
    "cmake-build": "复制 CMake 配置和 C/C++ 等源码，构建 Release 并检查编译产物。需要本机编译器。",
    "cmake-test": "构建 Release 并用 CTest 运行测试。需要本机编译器和 CTest 3.21 或更高版本。",
}
_ERRORS = {
    "limit": "已达到本机上限。最多批准 64 项，每个项目最多 2,048 个文件、32 MiB。",
    "denied": "无法访问此目录。请检查共享权限，避开受保护目录、网络盘和链接。",
    "changed": "源码、工具或设备登记已变化。请重新核对。",
    "no_sources": "未找到可编译的 .py 文件或项目根目录下的 CMakeLists.txt。",
    "no_tests": "未找到以 test 开头的 Python 测试文件。",
    "timeout": "读取项目超时。请选择更小的本地目录。",
    "unsupported": "未找到所需的系统工具。请安装 Python 3.9 或更高版本，CMake 项目还需安装 CMake。",
}


def _revision(row):
    source = row["source"]
    return " · ".join(x for x in ("GitHub", source["repo"], source["branch"], source["commit"]) if x)


def _detail(row):
    lines = [tr(_NAMES[row["recipe"]]), row["root"]]
    if "source" in row:
        lines.extend((_revision(row), "SHA-256  " + row["digest"]))
    return "\n".join(lines)


def _label(muted=False):
    label = QLabel()
    label.setProperty("muted", muted)
    label.setWordWrap(True)
    label.setTextFormat(Qt.PlainText)
    label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    return label


def _line(name):
    edit = QLineEdit()
    edit.setAccessibleName(tr(name))
    edit.setReadOnly(True)
    edit.setLayoutDirection(Qt.LeftToRight)
    return edit


class _Button(QPushButton):
    def setText(self, text):
        self.setAccessibleName(text)
        self.setToolTip(text)
        super().setText(self.fontMetrics().elidedText(text, Qt.ElideRight, 132))


def _button(callback, primary=False):
    button = _Button()
    button.setProperty("primary", primary)
    button.setCursor(Qt.PointingHandCursor)
    button.setAutoDefault(False)
    button.clicked.connect(callback)
    return button


class _Review(QDialog):
    def __init__(self, item, parent):
        super().__init__(parent)
        self.setWindowTitle(tr("核对本机执行权限"))
        self.resize(620, 620)
        layout = QVBoxLayout(self)
        title = _label()
        title.setStyleSheet("font-weight:600;font-size:16px")
        title.setText(tr(_NAMES[item.recipe]))
        layout.addWidget(title)
        root = _line("本机项目目录")
        root.setText(item.root)
        root.setCursorPosition(0)
        layout.addWidget(root)
        detail = _label()
        detail.setText(tr(_DETAILS[item.recipe]))
        layout.addWidget(detail)
        note = _label(True)
        note.setText(tr("纳入 {} 个文件，共 {} KiB。已忽略 {} 个条目。",
                        len(item.files), (item.size + 1023) // 1024, item.omitted))
        layout.addWidget(note)
        review = QPlainTextEdit()
        review.setReadOnly(True)
        review.setAccessibleName(tr("执行工具与源码清单"))
        review.setLayoutDirection(Qt.LeftToRight)
        review.setLineWrapMode(QPlainTextEdit.NoWrap)
        review.setPlainText("\n".join([path for path, _ in item.tools] + [""] + list(item.files)))
        layout.addWidget(review, 1)
        digest = _line("源码摘要")
        digest.setText("SHA-256  " + item.digest)
        digest.setCursorPosition(0)
        layout.addWidget(digest)
        warning = _label()
        warning.setStyleSheet("color:" + color("permission"))
        warning.setText(tr("批准后，已登记的服务器可以重复运行此版本。测试和构建脚本可使用当前账户的权限并访问网络。请先审核所有代码及其外部依赖。"))
        layout.addWidget(warning)
        trust = QCheckBox(tr("我已审核并信任这些源码和依赖"))
        layout.addWidget(trust)
        self.retain = QCheckBox(tr("在本机保留成果，允许已登记的服务器读取"))
        self.retain.setChecked(False)
        layout.addWidget(self.retain)
        retention = _label(True)
        what = (tr("仅保留已验证的 CMake 二进制文件。") if item.recipe == "cmake-build" else
                tr("仅保留编译检查或测试汇总报告，不含源码和日志。"))
        retention.setText(what + " " + tr(
            "每次最多 32 项、128 MiB。7 天后不可读取，访问时清理过期数据。本机超过 64 组或 512 MiB 时会提前清理最早的成果。"))
        layout.addWidget(retention)
        if item.previous:
            replace = _label()
            replace.setText(tr("重新批准会清除上次授权保留的成果。已下载的副本不受影响。"))
            layout.addWidget(replace)
        actions = QHBoxLayout()
        actions.addStretch()
        cancel = _button(self.reject)
        cancel.setText(tr("取消"))
        cancel.setDefault(True)
        actions.addWidget(cancel)
        approve = _button(self.accept, primary=True)
        approve.setText(tr("批准此版本"))
        approve.setEnabled(False)
        trust.toggled.connect(approve.setEnabled)
        actions.addWidget(approve)
        layout.addLayout(actions)


class Page(QWidget):
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.w = window
        self._scope = None
        self._busy = self._closed = False
        self._generation = 0
        self._state = {}
        self._message = ""
        self._error = ""
        self._review = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 3, 2, 0)
        layout.setSpacing(8)
        self.title = _label()
        self.title.setStyleSheet("font-size:17px;font-weight:600")
        layout.addWidget(self.title)
        self.note = _label(True)
        layout.addWidget(self.note)
        row = QHBoxLayout()
        self.recipe = QComboBox()
        self.recipe.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.recipe.setMinimumWidth(80)
        self.recipe.currentIndexChanged.connect(self._render)
        row.addWidget(self.recipe, 1)
        self.add = _button(self._choose, primary=True)
        row.addWidget(self.add)
        self.server = tool("terminal", "", self._server_help)
        row.addWidget(self.server)
        self.reload = tool("refresh", "", self._refresh)
        row.addWidget(self.reload)
        layout.addLayout(row)
        self.list = QTreeWidget()
        self.list.setColumnCount(3)
        self.list.setRootIsDecorated(False)
        self.list.setUniformRowHeights(True)
        self.list.setTextElideMode(Qt.ElideMiddle)
        self.list.setMinimumSize(0, 70)
        self.list.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self.list.header().setStretchLastSection(False)
        self.list.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.list.header().setSectionResizeMode(1, QHeaderView.Interactive)
        self.list.setColumnWidth(1, 172)
        self.list.header().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        bind_selection(self.list, self._render)
        layout.addWidget(self.list, 1)
        self.path = _line("本机项目目录")
        layout.addWidget(self.path)
        self.revision = _line("GitHub 审核版本")
        layout.addWidget(self.revision)
        self.usage = _label(True)
        layout.addWidget(self.usage)
        bottom = QHBoxLayout()
        self.summary = _label(True)
        bottom.addWidget(self.summary, 1)
        self.renew = _button(self._renew)
        bottom.addWidget(self.renew)
        self.clear = _button(self._clear)
        bottom.addWidget(self.clear)
        self.revoke = _button(self._revoke)
        bottom.addWidget(self.revoke)
        layout.addLayout(bottom)
        self.notice = _label()
        layout.addWidget(self.notice)
        self._timer = QTimer(self, interval=1000)
        self._timer.timeout.connect(self._sync)
        self.refresh_language()
        self.refresh_theme()

    def _current(self):
        hub = getattr(self.w, "resource_hub", None)
        if hub and isValid(hub) and not getattr(self.w, "_locked", False):
            service = hub.host.services.get("recipes")
            if service is not None:
                return hub, service, hub.host.epoch, hub.binding("server")
        return None

    def _sync(self):
        if self._closed:
            return
        scope = self._current()
        if scope != self._scope:
            self._generation += 1
            self._scope, self._busy, self._state = scope, False, {}
            self._message = self._error = ""
            if self._review and isValid(self._review):
                self._review.reject()
            self._populate()
            if scope:
                self._refresh()

    def _submit(self, work, done, message):
        scope = self._scope
        if not scope or scope != self._current() or self._busy or self._closed:
            self._sync()
            return
        version = self._generation
        self._message, self._error, self._busy = message, "", True
        self._render()

        def finish(value, error=""):
            if self._closed or version != self._generation:
                return
            if scope != self._current():
                self._sync()
                return
            self._message, self._error, self._busy = "", error, False
            if not error:
                done(value)
            if isValid(self) and not self._closed:
                self._render()

        scope[0].submit(self, lambda: work(scope[1]), finish, lambda code: finish(None, code))

    def _refresh(self, message=""):
        def loaded(state):
            self._state = state
            self._message = message
            self._populate()

        self._submit(lambda service: service.local_state(retention=True), loaded, "正在读取本机权限…")

    def _selected(self):
        item = selected_item(self.list)
        return item.data(0, Qt.UserRole) if item else None

    def _server_help(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("服务器构建授权"))
        dialog.resize(530, 270)
        body = QVBoxLayout(dialog)
        note = _label()
        note.setText(tr("使用运行 Jarvis 的普通账户，在 Linux 服务器本机终端查看帮助。用 {} 查看权限，{} 批准项目，{} 撤销权限。",
                        "list", "approve", "revoke"))
        body.addWidget(note)
        retention = _label(True)
        retention.setText(tr("批准时加 {} 可保留成果。使用 {} 和权限编号可清理已有成果。",
                             "--retain-artifacts", "clear-artifacts"))
        body.addWidget(retention)
        commands = QPlainTextEdit()
        commands.setReadOnly(True)
        commands.setAccessibleName(tr("服务器构建授权"))
        commands.setLayoutDirection(Qt.LeftToRight)
        commands.setPlainText('cd "$HOME/.local/lib/jarvis-server/runtime" && '
                              '/usr/bin/python3 -BEs -m jarvis.server.recipe_grants --help')
        body.addWidget(commands, 1)
        close = _button(dialog.accept)
        close.setText(tr("关闭"))
        body.addWidget(close, 0, Qt.AlignTrailing)
        dialog.exec()
        if isValid(dialog):
            dialog.deleteLater()

    def _populate(self):
        previous = self._selected()
        recipe = self.recipe.currentData()
        with QSignalBlocker(self.recipe), QSignalBlocker(self.list):
            self.recipe.clear()
            for key in self._state.get("available", []):
                self.recipe.addItem(tr(_NAMES[key]), key)
            self.recipe.setCurrentIndex(max(0, self.recipe.findData(recipe)))
            self.list.clear()
            for entry in self._state.get("items", []):
                when = QDateTime.fromSecsSinceEpoch(entry["approved"]).toString("yyyy-MM-dd HH:mm")
                label = Path(entry["root"]).name
                if "source" in entry:
                    label = "GitHub · " + label + " · " + entry["source"]["commit"][:12]
                row = QTreeWidgetItem([label, tr(_NAMES[entry["recipe"]]), when])
                row.setData(0, Qt.UserRole, entry)
                row.setToolTip(0, "<qt>" + escape(_detail(entry)).replace("\n", "<br>") + "</qt>")
                row.setToolTip(1, tr(_NAMES[entry["recipe"]]))
                self.list.addTopLevelItem(row)
                if previous and previous["id"] == entry["id"]:
                    self.list.setCurrentItem(row)
            if not self.list.currentItem() and self.list.topLevelItemCount():
                self.list.setCurrentItem(self.list.topLevelItem(0))
        self._render()

    def _choose(self):
        scope, recipe = self._scope, self.recipe.currentData()
        root = QFileDialog.getExistingDirectory(self, tr("选择可信的本机项目目录"), "",
                                                QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks)
        if root and isValid(self) and not self._closed and self._current() == scope:
            self._inspect(str(Path(root)), recipe)

    def _renew(self):
        row = self._selected()
        if row and "source" not in row:
            self._inspect(row["root"], row["recipe"])

    def _inspect(self, root, recipe):
        def inspect(proposal):
            scope = self._scope
            dialog = self._review = _Review(proposal, self)
            accepted = dialog.exec() == QDialog.Accepted
            if not isValid(self) or self._closed:
                return
            self._review = None
            retain = dialog.retain.isChecked()
            dialog.deleteLater()
            if accepted and scope == self._current():
                self._submit(lambda service: service.approve_local(proposal, retain=retain),
                             lambda _: self._refresh("已批准当前源码版本。"), "正在复核源码…")

        self._submit(lambda service: service.inspect_local(root, recipe), inspect, "正在核对项目源码…")

    def _clear(self):
        row, scope = self._selected(), self._scope
        if not row or not row.get("retention", {}).get("groups"):
            return
        confirmed = confirm_action(self, tr("清理本机成果"),
                                   tr("将删除此授权在本机保留的全部成果。运行回执和后续保留设置不变。已下载的副本不受影响。"),
                                   tr("清理成果"), detail=_detail(row))
        if (confirmed and isValid(self) and not self._closed and scope == self._current()
                and row == self._selected()):
            self._submit(lambda service: service.clear_local(row["id"]),
                         lambda _: self._refresh("已清理本机成果。"), "正在清理成果…")

    def _revoke(self):
        scope, row = self._scope, self._selected()
        if not row:
            return
        notice = (tr("撤销后会停止执行并删除此版本在本机保留的源码和成果。项目目录和已下载的副本不受影响。")
                  if "source" in row else
                  tr("此操作会停止正在运行的任务并清除本机保留的成果。已下载的副本不受影响。后续运行需要重新批准。"))
        confirmed = confirm_action(self, tr("撤销本机执行权限"), notice, tr("撤销权限"), detail=_detail(row))
        if (confirmed and isValid(self) and not self._closed and scope == self._current()
                and row == self._selected()):
            self._submit(lambda service: service.revoke_local(row["id"]),
                         lambda _: self._refresh("已撤销本机执行权限。"), "正在撤销权限…")

    def _render(self):
        row = self._selected()
        ready = bool(self._scope and not self._busy and not self._closed)
        enabled = ready and self._state.get("enabled", False)
        available = self._state.get("available", [])
        self.recipe.setEnabled(bool(enabled and available))
        self.add.setEnabled(bool(enabled and available))
        self.reload.setEnabled(ready)
        source = bool(row and "source" in row)
        self.renew.setVisible(not source)
        self.renew.setEnabled(bool(enabled and row and not source and row["recipe"] in available))
        value = _revision(row) if source else ""
        self.revision.setText(value)
        self.revision.setCursorPosition(0)
        self.revision.setToolTip(value)
        self.revision.setVisible(source)
        usage = row.get("retention", {}) if row else {}
        self.clear.setEnabled(bool(ready and usage.get("groups")))
        self.revoke.setEnabled(bool(ready and row))
        self.path.setText(row["root"] if row else "")
        self.path.setCursorPosition(0)
        self.summary.setText(tr("{} 个文件", row["files"]) + " · " + row["digest"][:12] if row else "")
        self.summary.setToolTip("SHA-256  " + row["digest"] if row else "")
        if usage.get("groups"):
            when = QDateTime.fromSecsSinceEpoch(usage["expires"]).toString("yyyy-MM-dd HH:mm")
            detail = tr("已保留 {} 组成果，共 {} 字节。最早于 {} 到期。",
                        usage["groups"], f'{usage["bytes"]:,}', when)
        elif usage.get("enabled"):
            detail = tr("已开启成果保留，暂无可读取的成果。")
        elif source:
            detail = tr("已保留审核过的源码，不保留构建成果。")
        else:
            detail = tr("仅记录检查结果和数量。重新审核时可开启成果保留。") if row else ""
        self.usage.setText(detail)
        self.usage.setVisible(bool(detail))
        self.recipe.setToolTip(tr(_DETAILS.get(self.recipe.currentData(), "")))
        if self._error:
            text = tr(_ERRORS[self._error]) if self._error in _ERRORS else error_text(self._error)
        elif not self._scope:
            text = tr("连接已登记的服务器后，可以管理本机执行权限。")
        elif self._message:
            text = tr(self._message)
        elif not enabled:
            text = tr("共享已关闭。仍可清理本机成果或撤销权限。")
        elif not available:
            text = tr(_ERRORS["unsupported"])
        elif row and row["recipe"] not in available:
            text = tr("这项操作需要的系统工具当前不可用。")
        elif source:
            text = tr("本机保留已审核的源码。仅在工作流中核对并批准其他版本。")
        elif not row:
            text = tr("本机尚未批准任何项目。请选择操作，再选择项目目录。")
        else:
            text = tr("运行前会核对源码和工具。发生变化后，请重新审核。")
        self.notice.setText(text)
        self.notice.setStyleSheet("color:" + color("permission" if self._error else "muted"))

    def refresh_language(self):
        self.title.setText(tr("本机构建与测试权限"))
        self.note.setText(tr("仅在执行设备上批准可信项目。默认只保留检查结果和数量，工作副本会删除。服务器权限请在 Linux 本机终端管理。"))
        self.recipe.setAccessibleName(tr("选择本机操作"))
        self.add.setText(tr("选择项目"))
        self.server.setAccessibleName(tr("服务器构建授权"))
        self.server.setToolTip(tr("服务器构建授权"))
        self.reload.setAccessibleName(tr("刷新本机权限"))
        self.reload.setToolTip(tr("刷新本机权限"))
        self.list.setAccessibleName(tr("本机已批准的项目"))
        self.list.setHeaderLabels([tr("项目"), tr("允许的操作"), tr("批准时间")])
        self.renew.setText(tr("重新审核"))
        self.clear.setText(tr("清理成果"))
        self.revoke.setText(tr("撤销权限"))
        self.path.setAccessibleName(tr("本机项目目录"))
        self.revision.setAccessibleName(tr("GitHub 审核版本"))
        self.path.setPlaceholderText(tr("选择项目后显示完整目录"))
        self._populate()

    def refresh_theme(self):
        self.reload.setIcon(icon("refresh"))
        self.server.setIcon(icon("terminal"))
        self.add.setIcon(icon("folder", 16, "bg"))
        self._render()

    def showEvent(self, event):
        super().showEvent(event)
        before = self._scope
        self._sync()
        if self._scope and before == self._scope and not self._busy:
            self._refresh()
        if not self._closed:
            self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def shutdown(self):
        self._closed = True
        self._generation += 1
        self._timer.stop()
        if self._review and isValid(self._review):
            self._review.reject()
