"""Controls and validation for a single, explicitly chosen model profile."""
import base64
from pathlib import Path
import re
from threading import BoundedSemaphore

from PySide6.QtCore import QByteArray, QDataStream, QIODevice, QSignalBlocker, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import (
    QDialog, QFrame, QHBoxLayout, QLineEdit, QScrollArea, QStyledItemDelegate,
    QVBoxLayout, QWidget,
)

from ..chat.media import _image_format, _raster
from ..design import icon, protect_ime
from ..i18n import bind, tr
from ..tasks._center_view import Button, Caption
from ..workflows._editor_fields import Choice, check_line, label


CAPABILITIES = {"text": "文本", "code": "代码", "vision": "图片问答"}
AUTO = "auto"
LIMIT = 32
_IMAGE_LIMIT = 3 << 20
_DECODER = BoundedSemaphore(1)
_ID = re.compile(r"[0-9a-f]{32}")
_MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:+/-]{0,127}")
_SECRET = re.compile(r"(?:\bBearer\s+\S+|\bsk-[A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{20,})", re.I)
_KEY_ERROR = "请核对 API 密钥，并确保其他字段不含密钥"
_PROFILE = {"id", "name", "endpoint", "model", "capabilities", "enabled", "automatic", "hasKey"}
_KEY_ACTIONS = {"keep": "保留已保存的密钥", "set": "更换密钥", "clear": "移除密钥"}
_ADDRESS_HINT = ("使用兼容 OpenAI 的服务地址，如 https://api.example.com/v1。"
                 "本地地址指 Jarvis 服务器，如 http://127.0.0.1:11434/v1，支持端口 11434、1234、8080 和 8000。")
_FILE_HINT = "请提供一张不超过 3 MiB 的 PNG 或 JPEG 图片"


def _text(value, limit):
    return (isinstance(value, str) and 0 < len(value) <= limit
            and value == value.strip() and value.isprintable() and "<" not in value and ">" not in value)


def _model(value):
    return (isinstance(value, str) and _MODEL.fullmatch(value)
            and ".." not in value and "//" not in value)


def _endpoint(value):
    if not _text(value, 512):
        return False
    if re.fullmatch(r"http://(?:localhost|127\.0\.0\.1|\[::1\]):(?:11434|1234|8080|8000)/v1/?", value):
        return True
    cloud = re.fullmatch(r"https://([a-zA-Z0-9.-]{3,253})(?::443)?(?:/[a-zA-Z0-9_-]{1,64}){0,8}"
                         r"/v[0-9]{1,2}(?:(?:alpha|beta)[0-9]?)?/?", value)
    if not cloud:
        return False
    labels = cloud[1].lower().split(".")
    return (len(labels) > 1 and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                                    for part in labels)
            and re.fullmatch("[a-z][a-z0-9-]+", labels[-1])
            and labels[-1] not in ("local", "localhost", "internal", "home", "arpa", "onion", "lan"))


def catalog(reply):
    """Reject mixed, ambiguous or secret-bearing records as a whole."""
    if not isinstance(reply, dict):
        return False
    revision, rows = reply.get("revision"), reply.get("models")
    if (type(revision) is not int or not 0 <= revision < 2**53
            or not isinstance(rows, list) or len(rows) > LIMIT):
        return False
    ids = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != _PROFILE:
            return False
        caps, key = row["capabilities"], row["id"]
        if (not isinstance(key, str) or not _ID.fullmatch(key) or key in ids
                or not _text(row["name"], 64) or not _model(row["model"]) or not _endpoint(row["endpoint"])
                or any(_SECRET.search(row[k]) for k in ("name", "model", "endpoint"))
                or not isinstance(caps, list) or not 1 <= len(caps) <= len(CAPABILITIES)
                or not all(isinstance(cap, str) and cap in CAPABILITIES for cap in caps)
                or len(caps) != len(set(caps))
                or any(type(row[field]) is not bool for field in ("enabled", "automatic", "hasKey"))):
            return False
        ids.add(key)
    return True


def image_file(filename):
    """Take one bounded snapshot. No path or filename is included in the request."""
    if not _DECODER.acquire(blocking=False):
        raise ValueError("当前请求较多，请稍后再试")
    try:
        return _read_image(filename)
    finally:
        _DECODER.release()


def _read_image(filename):
    path = Path(filename)
    if (not path.is_absolute() or str(path).startswith(("//", "\\\\"))
            or path.is_symlink() or not path.is_file()):
        raise ValueError("附件只支持普通文件，请勿选择文件夹或链接")
    if path.stat().st_size > _IMAGE_LIMIT:
        raise ValueError(_FILE_HINT)
    with path.open("rb") as stream:
        data = stream.read(_IMAGE_LIMIT + 1)
    fmt = _image_format(data)
    if len(data) > _IMAGE_LIMIT or fmt not in (b"png", b"jpeg"):
        raise ValueError(_FILE_HINT)
    source = _raster(data)
    if source is None:
        raise ValueError("图片内容无效")
    # Only re-encode the decoded pixels. Discard comments, EXIF, GPS and trailing data.
    normalized = source.convertToFormat(QImage.Format_RGBA8888 if source.hasAlphaChannel()
                                        else QImage.Format_RGB888)
    if normalized.isNull():
        raise ValueError("图片内容无效")
    pixels = QImage(normalized.constBits(), normalized.width(), normalized.height(),
                    normalized.bytesPerLine(), normalized.format())
    encoded = QByteArray()
    output = QDataStream(encoded, QIODevice.WriteOnly)
    if not pixels.save(output.device(), fmt.decode("ascii"), 90 if fmt == b"jpeg" else -1):
        raise ValueError("图片内容无效")
    if not 0 < len(encoded) <= _IMAGE_LIMIT:
        raise ValueError(_FILE_HINT)
    image = {"mime": "image/" + fmt.decode("ascii"), "data": base64.b64encode(encoded).decode("ascii")}
    return path.name if path.name.isprintable() else "", image


class Menu(Choice):
    """No scroll-wheel destination changes and no rich text from a profile name."""

    def __init__(self, title):
        super().__init__(title, {}, "")
        self.setMinimumWidth(80)
        self.setItemDelegate(QStyledItemDelegate(self))
        self.setLabelDrawingMode(self.LabelDrawingMode.UseDelegate)
        self.view().setMinimumWidth(260)
        self.view().setProperty("wrapItemTips", True)
        self.currentTextChanged.connect(self.setToolTip)

    def fill(self, entries, selected):
        with QSignalBlocker(self):
            self.clear()
            for value, text, glyph in entries:
                if glyph:
                    self.addItem(icon(glyph, 16), text, value)
                else:
                    self.addItem(text, value)
                self.setItemData(self.count() - 1, text, Qt.ToolTipRole)
            self.setCurrentIndex(max(0, self.findData(selected)))
            self.setToolTip(self.currentText())


class Editor(QDialog):
    """A stored key cannot follow an endpoint change, even while editing."""

    def __init__(self, parent, profile):
        super().__init__(parent)
        self.source = profile
        self.setModal(True)
        self.setSizeGripEnabled(True)
        self.setMinimumSize(365, 300)
        self.setStyleSheet(
            "QCheckBox::indicator:unchecked { width: 12px; height: 12px; border-radius: 3px;"
            " border: 1px solid palette(dark); }"
            "QCheckBox::indicator:unchecked:disabled { border-color: palette(mid); }"
            "QCheckBox::indicator:unchecked:focus { border-color: palette(window-text); }")
        area = self.screen().availableGeometry()
        self.resize(min(620, area.width() - 48), min(600, area.height() - 70))
        bind(self, "windowTitle", "编辑模型" if profile else "添加模型")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        fields = QWidget()
        self.form = QVBoxLayout(fields)
        self.form.setContentsMargins(2, 3, 8, 5)
        self.form.setSpacing(7)
        self.scroll.setWidget(fields)
        layout.addWidget(self.scroll, 1)

        self.name = self._field("显示名称", "name")
        self.model = self._field("模型标识", "model")
        self.endpoint = self._field("服务地址", "endpoint")
        for field in (self.model, self.endpoint):
            field.setLayoutDirection(Qt.LeftToRight)
        self._note(_ADDRESS_HINT)
        self.method = Menu("API 密钥")
        self.secret = QLineEdit()
        self.secret.setEchoMode(QLineEdit.Password)
        self.secret.setInputMethodHints(Qt.ImhHiddenText | Qt.ImhSensitiveData | Qt.ImhNoPredictiveText)
        self.secret.setDragEnabled(False)
        self.secret.setLayoutDirection(Qt.LeftToRight)
        protect_ime(self.secret)
        self._title("API 密钥", self.method if profile.get("hasKey") else self.secret)
        bind(self.secret, "accessibleName", "API 密钥")
        self.form.addWidget(self.method)
        self.form.addWidget(self.secret)
        self._note("密钥可选，保存在 Jarvis 服务器上。更改地址后需重新填写或移除密钥。")
        self.method.currentIndexChanged.connect(self._key_mode)
        self._key_choices()

        self.options = {}
        caps = QHBoxLayout()
        for key, title in CAPABILITIES.items():
            row, flag = check_line(title)
            self.options[key] = flag
            flag.setChecked(key in profile.get("capabilities", ["text"]))
            caps.addWidget(row, 1)
        self._title("模型能力", self.options["text"])
        self.form.addLayout(caps)
        row, self.enabled = check_line("启用模型")
        self.form.addWidget(row)
        row, self.automatic = check_line("允许按能力自动选择此模型")
        self.form.addWidget(row)
        self._note("自动选择会使用列表中首个符合条件的模型。每次发送前都需确认，服务商可能收费。")
        self.enabled.setChecked(profile.get("enabled", False))
        self.automatic.setChecked(profile.get("automatic", False))
        self.enabled.toggled.connect(self._enabling)
        self._enabling()
        self._destination = self.endpoint.text().strip()
        self.endpoint.textChanged.connect(self._destination_changed)
        self.form.addStretch()

        buttons = QHBoxLayout()
        self.notice = Caption()
        self.cancel = Button("取消", "x")
        self.save = Button("保存", "save", "bg")
        self.save.setProperty("primary", True)
        self.cancel.clicked.connect(self.reject)
        self.save.clicked.connect(self.accept)
        buttons.addWidget(self.notice, 1)
        buttons.addWidget(self.cancel)
        buttons.addWidget(self.save)
        layout.addLayout(buttons)
        self.name.setFocus()

    def _field(self, title, key):
        field = QLineEdit()
        field.setText(self.source.get(key, ""))
        field.setCursorPosition(0)
        field.setClearButtonEnabled(True)
        protect_ime(field)
        self._title(title, field)
        bind(field, "accessibleName", title)
        self.form.addWidget(field)
        return field

    def _title(self, source, field):
        view = label(heading=True)
        bind(view, "text", source)
        view.setBuddy(field)
        self.form.addWidget(view)

    def _note(self, source):
        view = label(muted=True)
        bind(view, "text", source)
        self.form.addWidget(view)

    def _enabling(self):
        if not self.enabled.isChecked():
            self.automatic.setChecked(False)
        self.automatic.setEnabled(self.enabled.isChecked())

    def _destination_changed(self, text):
        # Credentials and routing choices belong to the address just reviewed.
        address = text.strip()
        if address != self._destination:
            self._destination = address
            self.enabled.setChecked(False)
            self._key_choices()

    def _key_choices(self):
        stored = self.source.get("hasKey", False)
        changed = self.source.get("endpoint") != self.endpoint.text().strip()
        self.method.setVisible(stored)
        if stored and changed:
            choices = {"": "请选择", "set": _KEY_ACTIONS["set"], "clear": _KEY_ACTIONS["clear"]}
        else:
            choices = _KEY_ACTIONS if stored else {"set": _KEY_ACTIONS["set"]}
        self.method.fill(((key, tr(title), "") for key, title in choices.items()), "")
        self._key_mode()

    def _key_mode(self):
        self.secret.setText("")
        self.secret.setVisible(self.method.currentData() == "set")

    def _error(self, widget, source):
        self.notice.setText(tr(source))
        self.scroll.ensureWidgetVisible(widget)
        widget.setFocus()

    def accept(self):
        key_mode = self.method.currentData()
        secret = self.secret.text()
        for field in (self.name, self.model, self.endpoint):
            if _SECRET.search(field.text()) or secret and secret in field.text():
                return self._error(field, _KEY_ERROR)
        if not _text(self.name.text().strip(), 64):
            return self._error(self.name, "名称限 1 至 64 个字符，不能包含尖括号。")
        if not _model(self.model.text().strip()):
            return self._error(self.model, "请检查模型标识。")
        if not _endpoint(self.endpoint.text().strip()):
            return self._error(self.endpoint, "请填写公共 HTTPS 模型接口，或指定端口的服务器本机 HTTP 接口")
        if not key_mode:
            return self._error(self.method, "请选择更换或移除密钥。")
        if key_mode == "set" and (secret or self.source.get("hasKey")):
            if not re.fullmatch(r"[!-~]{1,1024}", secret):
                return self._error(self.secret, _KEY_ERROR)
        if not any(item.isChecked() for item in self.options.values()):
            return self._error(self.options["text"], "请至少选择一项模型能力。")
        super().accept()

    def take_changes(self):
        profile = dict(id=self.source.get("id", ""), name=self.name.text().strip(),
                       endpoint=self.endpoint.text().strip(), model=self.model.text().strip(),
                       capabilities=[k for k, flag in self.options.items() if flag.isChecked()],
                       enabled=self.enabled.isChecked(), automatic=self.automatic.isChecked())
        changes = {"profile": profile}
        if self.method.currentData() != "keep":
            changes["apiKey"] = self.secret.text() if self.method.currentData() == "set" else ""
        self.secret.setText("")
        return changes

    def reject(self):
        self.secret.setText("")
        super().reject()
