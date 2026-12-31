"""Native snapshot review, retention and confirmation controls."""
from html import escape

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFontDatabase, QSyntaxHighlighter
from PySide6.QtWidgets import (
    QDialog, QFormLayout, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPlainTextEdit,
    QPushButton, QSizePolicy, QSpinBox, QVBoxLayout,
)
from shiboken6 import isValid

from ..design import color
from ..i18n import bind, labeled, tr


STATUS = {"A": "新增", "D": "删除", "M": "修改"}
_ACTIONS = {"A": "删除新增文件", "D": "恢复已删文件", "M": "恢复原内容"}
STATES = {
    "active": "任务执行中，结束后可查看文件改动",
    "empty": "本次任务没有记录到可回退的文件改动",
    "busy": "有并发任务或其他项目写入，无法安全区分改动",
    "failed": "未能读取项目，无法生成可用快照",
    "hidden": "含敏感信息，已隐藏",
    "interrupted": "服务中断，无法核对任务结束时的文件",
    "applying": "回退结果待核对，请先检查项目文件",
    "uncertain": "回退结果待核对，请先检查项目文件",
}


def tip(text):
    return "<qt>" + escape(text) + "</qt>"


def _note(text):
    label = QLabel()
    label.setTextFormat(Qt.PlainText)
    label.setText(text)
    label.setWordWrap(True)
    label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    return label


class _Colors(QSyntaxHighlighter):
    def highlightBlock(self, text):
        if text.startswith(("@@", "diff --git ")):
            tone = "accent"
        elif text.startswith("+"):
            tone = "ok"
        elif text.startswith("-"):
            tone = "error"
        elif text.startswith(("\\ ", "old mode ", "new mode ")):
            tone = "muted"
        else:
            return
        self.setFormat(0, len(text.encode("utf-16-le")) // 2, QColor(color(tone)))


class Preview(QPlainTextEdit):
    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.setLayoutDirection(Qt.LeftToRight)
        self.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(" ") * 4)
        self.colors = _Colors(self.document())
        bind(self, "accessibleName", "任务前后差异")


def _buttons(layout, dialog, label):
    row = QHBoxLayout()
    row.addStretch()
    cancel = labeled(QPushButton, "取消")
    cancel.setDefault(True)
    cancel.clicked.connect(dialog.reject)
    row.addWidget(cancel)
    action = labeled(QPushButton, label)
    action.setAutoDefault(False)
    action.clicked.connect(dialog.accept)
    row.addWidget(action)
    layout.addLayout(row)


def configure(parent, options):
    dialog = QDialog(parent)
    bind(dialog, "windowTitle", "快照保留设置")
    form = QFormLayout(dialog)
    form.setRowWrapPolicy(QFormLayout.WrapLongRows)
    form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
    form.setContentsMargins(18, 16, 18, 16)
    form.setSpacing(12)
    fields = {}
    for key, caption, low, high in (("days", "保留天数", 1, 365), ("mib", "空间上限（MiB）", 16, 4096)):
        box = fields[key] = QSpinBox()
        box.setRange(low, high)
        box.setValue(options[key])
        box.setAccessibleName(tr(caption))
        form.addRow(tr(caption), box)
    form.addRow(_note(tr("设置适用于服务器上的所有项目。保存后会立即清理过期或超出容量的旧快照，项目文件不受影响。")))
    form.addRow(_note(tr("快照仅记录项目内不超过 1 MiB 的可见文本和部分媒体文件。隐藏、忽略、链接及检测到敏感信息的文件会跳过。")))
    row = QVBoxLayout()
    _buttons(row, dialog, "保存设置")
    form.addRow(row)
    dialog.resize(440, dialog.sizeHint().height())
    accepted = dialog.exec()
    if not isValid(dialog):
        return None
    values = {key: box.value() for key, box in fields.items()}
    dialog.deleteLater()
    if accepted and any(values[key] != options[key] for key in fields):
        return dict(values, revision=options["revision"], confirm=True)


def confirm(parent, task_label, rows, single, limited):
    dialog = QDialog(parent)
    bind(dialog, "windowTitle", "回退文件" if single else "回退任务")
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(10)
    title = _note(tr("将以下 {} 个文件恢复到任务开始前的状态", len(rows)))
    title.setProperty("heading", True)
    layout.addWidget(title)
    layout.addWidget(_note(task_label))
    targets = QListWidget()
    targets.setTextElideMode(Qt.ElideMiddle)
    targets.setMinimumHeight(56)
    bind(targets, "accessibleName", "要回退的文件")
    for row in rows:
        text = tr(_ACTIONS[row["status"]]) + "  ·  " + row["path"]
        item = QListWidgetItem(text)
        item.setToolTip(tip(text))
        targets.addItem(item)
    layout.addWidget(targets, 1)
    warnings = []
    if limited and not single:
        warnings.append(tr("仅回退快照中已记录的文件。"))
    if any(not row["reported"] for row in rows):
        warnings.append(tr("部分改动只能确认发生在任务期间，可能包含外部编辑。请核对文件和差异。"))
    warnings.append(tr("请先保存编辑器中的内容。任务结束后有新改动的文件会阻止本次回退。"))
    layout.addWidget(_note("\n".join(warnings)))
    _buttons(layout, dialog, "确认回退")
    dialog.resize(490, 350)
    accepted = dialog.exec()
    if not isValid(dialog):
        return False
    dialog.deleteLater()
    return bool(accepted)
