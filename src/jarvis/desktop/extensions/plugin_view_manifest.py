"""Install or update a local text template only after an explicit manifest preview."""
import os

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QDialog, QHBoxLayout, QVBoxLayout
from shiboken6 import isValid

from ...resources import files_paths as files
from ..chat.attachments import _Click
from ..i18n import bind, tr
from ..services.connection import settings_directory
from ..tasks._center_view import Button, Caption
from .manifest import MAX_MANIFEST, VERSION, version as version_tuple
from .plugin_host import PluginError, SAMPLE_MANIFEST, SAMPLE_MANIFEST_V2
from .plugin_view import Paragraph, choose_path, compatibility, field_label, plain_editor, scope_name, version


def _editor_text(raw):
    # Qt normalizes these characters on plain-text round trips. Preserve JSON string values.
    return raw.replace("\u00a0", "\\u00a0").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _summary(info):
    scopes = " · ".join(map(scope_name, info["scopes"]))
    lines = [info["name"], info["id"] + "  ·  " + version(info)]
    if info.get("description"):
        lines.append(info["description"])
    if info["schema"] == 2:
        lines.append(compatibility(info))
    lines.extend((tr("权限") + "  ·  " + scopes, tr("安装或更新后默认停用，需要重新授权。")))
    if info["schema"] == 1:
        lines.extend(("", info["template"]))
    else:
        for index, action in enumerate(info["actions"], 1):
            lines.extend(("", f'{index}. {action["name"]}  ·  {action["id"]}'))
            for field in action["fields"]:
                lines.append("{" + field["id"] + "}  " + field_label(field))
            lines.append(action["template"])
    return "\n".join(lines)


class ManifestDialog(QDialog):
    def __init__(self, parent, host, ready, current=None):
        sample = SAMPLE_MANIFEST_V2 if version_tuple(VERSION) >= (2, 15, 0) else SAMPLE_MANIFEST
        original = host.manifest(current["id"]) if current else sample
        super().__init__(parent)
        self.host, self.ready, self.current = host, ready, current
        self.preview = None
        self._generation = 0
        self.installed = ""
        self.setWindowFlag(Qt.WindowMaximizeButtonHint)
        bind(self, "windowTitle", "模板插件")
        self.resize(QSize(650, 560).boundedTo(self.screen().availableGeometry().size()))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 14)
        top = QHBoxLayout()
        help_text = Paragraph(muted=True)
        help_text.setMinimumWidth(180)
        bind(help_text, "text", "用 {name} 标记输入项。模板只在本机生成文本。更新时请保留 ID 并提高版本号。")
        top.addWidget(help_text, 1)
        self.load = Button("打开文件", "folderOpen")
        self.load.setMaximumWidth(170)
        self.load.clicked.connect(self._open)
        top.addWidget(self.load)
        layout.addLayout(top)
        self.editor = plain_editor()
        self.editor.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.editor.setLayoutDirection(Qt.LeftToRight)
        bind(self.editor, "accessibleName", "插件清单（JSON）")
        self.editor.setPlainText(_editor_text(original))
        layout.addWidget(self.editor, 3)
        self.review = plain_editor(True)
        bind(self.review, "accessibleName", "预览")
        bind(self.review, "placeholderText", "预览")
        layout.addWidget(self.review, 2)
        footer = QHBoxLayout()
        self.message = Caption()
        layout.addWidget(self.message)
        footer.addStretch()
        self.cancel = Button("取消", "x")
        self.cancel.clicked.connect(self.reject)
        self.inspect = Button("预览", "search")
        self.inspect.clicked.connect(self._preview)
        self.install = Button("安装", "plus", "bg")
        self.update_button = Button("更新", "refresh", "bg")
        for button in (self.install, self.update_button):
            button.setProperty("primary", True)
            _Click(button, self._target, self._commit)
        for button in (self.cancel, self.inspect, self.install, self.update_button):
            footer.addWidget(button)
        layout.addLayout(footer)
        self.editor.textChanged.connect(self._invalidate)
        self._invalidate()

    def _invalidate(self):
        self._generation += 1
        self.preview = None
        self._reviewed = None
        self.message.clear()
        self.review.clear()
        self.install.hide()
        self.update_button.hide()

    def _open(self):
        path = choose_path(self, tr("插件清单（JSON）"), "file", ".json")
        if not isValid(self) or not path or not self.ready():
            return
        self._invalidate()
        try:
            file = files.Access(settings_directory()).path(path)
            files.require(file.suffix.lower() == ".json")
            with files.directory(file.parent) as folder:
                info = folder.stat(file.name)
                files.regular(info)
                stamp = files.version(info)
                with folder.file(file.name) as fd:
                    files.verify(files.native.snapshot(fd), stamp)
                    raw = os.read(fd, MAX_MANIFEST + 1)
                    files.require(len(raw) == info.st_size)
                files.verify(folder.stat(file.name), stamp)
                folder.check()
            self.host.preview(raw)
        except PluginError as exc:
            self.message.setText(tr(str(exc)))
        except (OSError, ValueError, files.ResourceError):
            self.message.setText(tr("无法打开文件，请刷新重试"))
        else:
            self.editor.setPlainText(_editor_text(raw.decode("utf-8-sig")))
            self._preview()

    def _target(self):
        if self.preview and self.ready() and self.editor.toPlainText() == self._reviewed:
            return self._generation, self.editor.document().revision()

    def _preview(self):
        self._invalidate()
        if not self.ready():
            return
        try:
            raw = self.editor.toPlainText()
            info = self.host.preview(raw)
        except PluginError as exc:
            self.message.setText(tr(str(exc)))
            return
        if self.current and (info["id"] != self.current["id"] or info["revision"] != self.current["revision"]):
            self.message.setText(tr("插件或版本已变化，请重新核对。"))
            return
        if info["installed"] and not info["update_available"]:
            self.message.setText(tr("更新时请使用更高的版本号。"))
            return
        self.review.setPlainText(_summary(info))
        self._reviewed = raw
        self.preview = info
        (self.update_button if info["installed"] else self.install).show()

    def _commit(self):
        if not self._target():
            return
        info = self.preview
        try:
            self.host.install_manifest(self._reviewed, update=info["installed"], revision=info["revision"])
        except PluginError as exc:
            self._invalidate()
            self.message.setText(tr(str(exc)))
            return
        self.installed = info["id"]
        self.accept()
