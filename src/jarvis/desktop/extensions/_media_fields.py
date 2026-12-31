"""Text-only OmniGen draft and a plain-text review of the exact choices."""
from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QTextOption
from PySide6.QtWidgets import (
    QGridLayout, QHBoxLayout, QPlainTextEdit, QSizePolicy, QVBoxLayout, QWidget,
)

from ..design import protect_ime
from ..i18n import bind, tr
from ..workflows._editor_fields import check_line, label
from ._media_rules import FIELDS, KINDS, MAX_PROMPT, valid_prompt
from .provider_view import Menu


_FORMAT = "由 OmniGen 决定输出格式"
_PROMPT = "提示词"
_PRICE = "计费条件与本次预计总价"


def note(source, **style):
    view = label(wrap_long=True, **style)
    bind(view, "text", source)
    return view


def text_area(title, *, readonly=False, lines=4):
    view = QPlainTextEdit()
    view.setReadOnly(readonly)
    view.setAcceptDrops(False)
    view.setTabChangesFocus(True)
    view.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    view.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
    view.setFixedHeight(lines * view.fontMetrics().lineSpacing() + 26)
    bind(view, "accessibleName", title)
    if not readonly:
        protect_ime(view)
    return view


def _field(title, menu):
    item = QWidget()
    column = QVBoxLayout(item)
    column.setContentsMargins(0, 0, 0, 0)
    column.setSpacing(4)
    caption = note(title, heading=True)
    caption.setBuddy(menu)
    column.addWidget(caption)
    column.addWidget(menu)
    return item


def _fill(menu, choices, *, preserve=False):
    # An explicit placeholder is mandatory even for single values, including false.
    index = menu.currentIndex() if preserve else 0
    menu.fill([("", tr("请选择"), ""), *((value, text, "") for value, text in choices)], "")
    with QSignalBlocker(menu):
        menu.setCurrentIndex(max(0, index))
        menu.setToolTip(menu.currentText())


def _display(key, value):
    if type(value) is bool:
        return tr("是" if value else "否")
    if key == "video_mode":
        return tr("纯文字，无首尾帧")
    if value is None:
        return tr(_FORMAT)
    return str(value)


class Draft(QWidget):
    edited = Signal()

    def __init__(self):
        super().__init__()
        self.models = {}
        self.options = {}
        self.layout_box = QVBoxLayout(self)
        self.layout_box.setContentsMargins(2, 2, 8, 6)
        self.layout_box.setSpacing(10)
        pair = QHBoxLayout()
        self.workflow = Menu("可编辑画布")
        self.kind = Menu("生成方式与数量")
        pair.addWidget(_field("可编辑画布", self.workflow), 1)
        pair.addWidget(_field("生成方式与数量", self.kind), 1)
        self.layout_box.addLayout(pair)
        self.model = Menu("服务商与模型")
        self.layout_box.addWidget(_field("服务商与模型", self.model))
        self.pricing = label(wrap_long=True, muted=True)
        self.layout_box.addWidget(self.pricing)
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(14)
        self.grid.setVerticalSpacing(9)
        self.layout_box.addLayout(self.grid)
        heading = QHBoxLayout()
        title = note(_PROMPT, heading=True)
        heading.addWidget(title, 1)
        self.counter = label(muted=True)
        self.counter.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        heading.addWidget(self.counter)
        self.layout_box.addLayout(heading)
        self.prompt = text_area(_PROMPT)
        title.setBuddy(self.prompt)
        bind(self.prompt, "placeholderText", "描述画面内容。仅使用文字，不引用素材。")
        self.layout_box.addWidget(self.prompt)
        self.hint = label(wrap_long=True, muted=True)
        self.layout_box.addWidget(self.hint)
        self.layout_box.addStretch()
        self.workflow.currentIndexChanged.connect(self._changed)
        self.kind.currentIndexChanged.connect(self._kind)
        self.model.currentIndexChanged.connect(self._model)
        self.prompt.textChanged.connect(self._changed)

    def load(self, data):
        self.models = {model["key"]: model for model in data["models"]}
        _fill(self.workflow, ((row["key"], row["label"]) for row in data["workflows"]))
        self.kinds = [kind for kind in KINDS if any(m["kind"] == kind for m in self.models.values())]
        _fill(self.kind, ((key, tr(KINDS[key])) for key in self.kinds))
        with QSignalBlocker(self.prompt):
            self.prompt.clear()
        self._kind()

    def refresh_language(self):
        if not self.models:
            return
        self.workflow.setItemText(0, tr("请选择"))
        _fill(self.kind, ((key, tr(KINDS[key])) for key in self.kinds), preserve=True)
        self.model.setItemText(0, tr("请选择"))
        for key, (menu, values) in self.options.items():
            _fill(menu, ((v, _display(key, v)) for v in values), preserve=True)
        self._changed()

    def _kind(self):
        kind = self.kind.currentData()
        _fill(self.model, ((row["key"], row["label"] + "   ·   " + row["price"])
                           for row in self.models.values() if row["kind"] == kind))
        self.model.setEnabled(bool(kind))
        self._model()

    def _model(self):
        self.options.clear()
        while self.grid.count():
            item = self.grid.takeAt(0).widget()
            item.hide()
            item.deleteLater()
        model = self.chosen_model()
        self.pricing.setVisible(bool(model))
        if model:
            self.pricing.setText(model["label"] + "   ·   " + model["price"])
            fields = {row["key"]: row["options"] for row in model["fields"]}
            # No format parameter exists for these models. Acknowledge the limitation explicitly.
            fields.setdefault("output_format", [None])
            previous = self.model
            for index, (key, values) in enumerate(fields.items()):
                menu = Menu(FIELDS[key])
                self.options[key] = menu, values
                _fill(menu, ((v, _display(key, v)) for v in values))
                self.grid.addWidget(_field(FIELDS[key], menu), index // 2, index % 2)
                menu.currentIndexChanged.connect(self._changed)
                QWidget.setTabOrder(previous, menu)
                previous = menu
            QWidget.setTabOrder(previous, self.prompt)
        else:
            self.pricing.clear()
        self._changed()

    def chosen_model(self):
        return self.models.get(self.model.currentData())

    def selection(self):
        row = self.chosen_model()
        text = self.prompt.toPlainText()
        if (not row or self.kind.currentData() != row["kind"] or self.workflow.currentIndex() <= 0
                or not valid_prompt(text)):
            return None
        params = {}
        for key, (menu, values) in self.options.items():
            index = menu.currentIndex() - 1
            if not 0 <= index < len(values):
                return None
            if values[index] is not None:
                params[key] = values[index]
        return dict(kind=row["kind"], workflow_key=self.workflow.currentData(), model_key=row["key"],
                    prompt=text, params=params)

    def _changed(self):
        text = self.prompt.toPlainText()
        self.counter.setText(f"{len(text)} / {MAX_PROMPT}")
        invalid = text and not valid_prompt(text)
        self.hint.setText(tr("请输入 1 至 4000 个字符的纯文字提示词，不含素材标记、控制字符或密钥。" if invalid else
                             "请逐项选择。核价时，Jarvis 服务器会收到本次提示词和参数，暂不生成。"))
        self.edited.emit()


class Review(QWidget):
    def __init__(self):
        super().__init__()
        column = QVBoxLayout(self)
        column.setContentsMargins(2, 2, 8, 8)
        column.setSpacing(9)
        column.addWidget(note(_PRICE, heading=True))
        self.price = label(wrap_long=True, heading=True)
        self.price.setObjectName("notice")
        self.price.setLayoutDirection(Qt.LeftToRight)
        column.addWidget(self.price)
        self.summary = QGridLayout()
        self.summary.setHorizontalSpacing(14)
        self.summary.setVerticalSpacing(6)
        self.summary.setColumnStretch(0, 2)
        self.summary.setColumnStretch(1, 3)
        column.addLayout(self.summary)
        self.prompt = text_area(_PROMPT, readonly=True)
        column.addWidget(note(_PROMPT, heading=True))
        column.addWidget(self.prompt)
        column.addWidget(note("确认后，OmniGen 会收到提示词和所选参数，并在所选画布创建任务。仅返回结果链接。", muted=True))
        line, self.agree = check_line("我已核对提示词和所有选项，同意本次费用。")
        column.addWidget(line)
        column.addStretch()

    def clear(self):
        self.agree.setChecked(False)
        self.price.clear()
        self.prompt.clear()
        while self.summary.count():
            view = self.summary.takeAt(0).widget()
            view.clear()
            view.hide()
            view.deleteLater()

    def show_quote(self, reply, draft, selection):
        self.clear()
        self.price.setText(reply["price"])
        rows = [("可编辑画布", reply["workflow_label"]), ("服务商与模型", reply["model_label"]),
                ("生成方式与数量", tr(KINDS[selection["kind"]]))]
        for key in draft.options:
            rows.append((FIELDS[key], _display(key, selection["params"].get(key))))
        for index, (key, value) in enumerate(rows):
            self.summary.addWidget(note(key, muted=True), index, 0)
            self.summary.addWidget(label(value, wrap_long=True), index, 1)
        self.prompt.setPlainText(selection["prompt"])
