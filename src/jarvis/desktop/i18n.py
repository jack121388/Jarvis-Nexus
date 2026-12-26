"""Device-local language selection and translation of Jarvis UI messages."""

import json
from pathlib import Path

from PySide6.QtCore import QLocale, QSettings, QSignalBlocker, Qt, QTranslator
from PySide6.QtWidgets import QAbstractButton, QApplication, QComboBox, QStyledItemDelegate, QWidget

# Endonyms stay recognizable even after an accidental language change.
LANGUAGES = {
    "en-US": "English", "zh-CN": "简体中文", "zh-TW": "繁體中文（台灣）", "zh-HK": "繁體中文（香港）",
    "ja-JP": "日本語", "ko-KR": "한국어", "am": "አማርኛ", "ar": "العربية", "bg-BG": "Български",
    "bn-BD": "বাংলা", "bs-BA": "Bosanski", "ca-ES": "Català", "cs-CZ": "Čeština", "da-DK": "Dansk",
    "de-DE": "Deutsch", "el-GR": "Ελληνικά", "es-ES": "Español (España)", "es-419": "Español (Latinoamérica)",
    "et-EE": "Eesti", "fa": "فارسی", "fi-FI": "Suomi", "fr-FR": "Français (France)",
    "fr-CA": "Français (Canada)", "gu-IN": "ગુજરાતી", "hi-IN": "हिन्दी", "hi-Latn": "Hindi (Latin)",
    "hr-HR": "Hrvatski", "hu-HU": "Magyar", "hy-AM": "Հայերեն", "id-ID": "Bahasa Indonesia",
    "is-IS": "Íslenska", "it-IT": "Italiano", "ka-GE": "ქართული", "kk": "Қазақша", "kn-IN": "ಕನ್ನಡ",
    "lt": "Lietuvių", "lv-LV": "Latviešu", "mk-MK": "Македонски", "ml": "മലയാളം",
    "mn": "Монгол", "mr-IN": "मराठी", "ms-MY": "Bahasa Melayu", "my-MM": "မြန်မာ",
    "nb-NO": "Norsk bokmål", "nl-NL": "Nederlands", "pa": "ਪੰਜਾਬੀ", "pl-PL": "Polski",
    "pt-BR": "Português (Brasil)", "pt-PT": "Português (Portugal)", "ro-RO": "Română",
    "ru-RU": "Русский", "sk-SK": "Slovenčina", "sl-SI": "Slovenščina", "so-SO": "Soomaali",
    "sq-AL": "Shqip", "sr-RS": "Српски", "sv-SE": "Svenska", "sw-TZ": "Kiswahili", "ta-IN": "தமிழ்",
    "te-IN": "తెలుగు", "th-TH": "ไทย", "tl": "Filipino", "tr-TR": "Türkçe",
    "uk-UA": "Українська", "ur": "اردو", "vi-VN": "Tiếng Việt",
}
_DEFAULT = "zh-CN"
_preference = _active = _DEFAULT
_messages = {}
_tables = []


def resolve(code):
    if code == "system":
        code = QLocale.system().name()
    tag = str(code).replace("_", "-").lower()
    for key in LANGUAGES:
        if key.lower() == tag:
            return key
    base, *region = tag.split("-")
    if base == "zh":
        if "hk" in region or "mo" in region:
            return "zh-HK"
        if "tw" in region or "hant" in region:
            return "zh-TW"
    if base == "es" and region and "es" not in region:
        return "es-419"
    if base in ("fil", "no", "nn"):
        return "tl" if base == "fil" else "nb-NO"
    return next((k for k in LANGUAGES if k.split("-")[0] == base), "en-US")


def _load(code):
    if code == _DEFAULT:
        return {}
    # Each line is an independent JSON dictionary. Load only this locale
    # and its English fallback, even on a machine with limited memory.
    result = {}
    with Path(__file__).with_name("assets").joinpath("languages.jsonl").open(encoding="utf-8") as stream:
        for row in stream:
            if row.startswith(('["en-US",', '["' + code + '",')):
                key, items = json.loads(row)
                result.update(items)
                if key == code:
                    return result
    return result


def tr(source, *values):
    """Only call on application text. Interpolate user values after translation."""
    if not isinstance(source, str):
        return source
    key = source.strip()
    text = _messages.get(key)
    if text is None:
        text = source
    elif source != key:
        start = len(source) - len(source.lstrip())
        text = source[:start] + text + source[start + len(key):]
    if not values:
        return text
    if text.count("{}") != len(values):
        text = source
    parts = text.split("{}")
    return parts[0] + "".join(str(value) + part for value, part in zip(values, parts[1:]))


def project_name(project, session):
    """Only the server's original workspace has a built-in name."""
    name = project.get("name", "")
    anchor = session.data.get("initialProject")
    if anchor and project.get("id") == anchor and name == "工作区":
        label = tr("工作区")
        # A user can create a project named "Workspace". Show the original
        # name if translating it would make two different projects identical.
        if label == name or not any(p.get("name") == label for p in session.data.get("projects", ())):
            return label
    if project.get("unscoped") is True and name == "不在项目中工作":
        return tr("不在项目中工作")
    return name


def translated(value):
    if isinstance(value, (tuple, set)):
        return type(value)(translated(item) for item in value)
    return tr(value)


def labels(original):
    """Keep imported lookup tables current without changing protocol keys."""
    table = {k: translated(v) for k, v in original.items()}
    _tables.append((table, original))
    return table


def bind(widget, field, source):
    """Bind a fixed caption. Never register editor buffers or user data."""
    value = tr(source)
    setter = getattr(widget, "set" + field[0].upper() + field[1:])
    setter(value)
    if isinstance(widget, QWidget):
        if not hasattr(widget, "_jarvis_labels"):
            widget._jarvis_labels = {}
        widget._jarvis_labels[field] = source


def labeled(factory, source, *args, **kwargs):
    widget = factory(tr(source), *args, **kwargs)
    bind(widget, "text", source)
    return widget


def _refresh(widget, previous, captions):
    if isinstance(widget, QAbstractButton):
        # Shared icon factories take translated action names. Preserve any
        # shortcut suffix, and leave editable fields and project names alone.
        name = widget.accessibleName()
        # A project or file named "Save" can have that same visible caption,
        # tooltip and accessible name. It is not an unbound icon action.
        bindings = getattr(widget, "_jarvis_labels", {})
        same_caption = widget.text().replace("&&", "&").strip() == name
        key = bindings.get("text") if same_caption else captions.get(name)
        if name and key and not bindings.get("accessibleName"):
            if widget.toolTip() == name:
                bind(widget, "toolTip", key)
            bind(widget, "accessibleName", key)
    for field, source in getattr(widget, "_jarvis_labels", {}).items():
        old = previous.get(source.strip(), source.strip())
        if getattr(widget, field)().strip() == old:
            bind(widget, field, source)
    if isinstance(widget, QComboBox) and widget.objectName() == "language":
        with QSignalBlocker(widget):
            widget.setItemText(0, tr("跟随系统"))
            widget.setCurrentIndex(widget.findData(_preference))
    widget.update()


class _NativeText(QTranslator):
    """Qt supplies these standard labels in English when no system pack exists."""

    _keys = {
        "OK": "确定", "Cancel": "取消", "Close": "关闭", "Yes": "是", "No": "否",
        "Apply": "应用", "Open": "打开", "Save": "保存", "Retry": "重试", "Discard": "放弃",
        "Cut": "剪切", "Copy": "复制", "Paste": "粘贴", "Delete": "删除", "Select All": "全选",
        "Undo": "撤销", "Redo": "重做", "Copy Link Location": "复制链接", "Help": "帮助",
    }

    def isEmpty(self):
        return False

    def translate(self, context, source, disambiguation=None, n=-1):
        if context in ("QPlatformTheme", "QDialogButtonBox", "QLineEdit", "QWidgetTextControl",
                       "QTextControl", "QAbstractSpinBox", "QMessageBox") and source:
            name, sep, shortcut = source.partition("\t")
            key = self._keys.get(name.replace("&", ""))
            if key:
                return tr(key) + sep + shortcut
        return None


def _apply(app, preference, *, persist):
    global _preference, _active, _messages
    code = resolve(preference)
    previous = _messages
    new = _load(code)
    if persist:
        settings = QSettings()
        settings.setValue("language", preference)
        settings.sync()
        if settings.status() != QSettings.Status.NoError:
            raise OSError("language")
    _preference, _active, _messages = preference, code, new
    for table, original in _tables:
        table.update({k: translated(v) for k, v in original.items()})
    locale = QLocale(code.replace("-", "_"))
    app.setLayoutDirection(locale.textDirection())
    if not hasattr(app, "_jarvis_native_text"):
        app._jarvis_native_text = _NativeText(app)
        app.installTranslator(app._jarvis_native_text)
    if persist:
        captions = {v: k for k, v in previous.items()} if previous else {k: k for k in new}
        for widget in app.allWidgets():
            _refresh(widget, previous, captions)


def initialize(app, install_language=None):
    """Only an interactive installer passes an explicit selection on first launch."""
    settings = QSettings()
    preference = settings.value("language", _DEFAULT)
    if install_language in LANGUAGES:
        preference = install_language
    if not isinstance(preference, str) or preference not in LANGUAGES and preference != "system":
        preference = _DEFAULT
    try:
        _apply(app, preference, persist=False)
    except (OSError, ValueError):
        _apply(app, _DEFAULT, persist=False)
    else:
        if install_language in LANGUAGES:
            settings.setValue("language", preference)
            settings.sync()


def selector(parent, changed, *, factory=QComboBox):
    """Use native item data, independent of the translated display name."""
    menu = factory(parent)
    menu.setObjectName("language")
    menu.setItemDelegate(QStyledItemDelegate(menu))
    menu.setMaxVisibleItems(12)
    menu.setStyleSheet("QComboBox { combobox-popup: 0; }")
    menu.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    menu.setMinimumContentsLength(13)
    bind(menu, "accessibleName", "应用语言")
    menu.addItem(tr("跟随系统"), "system")
    for tag, name in LANGUAGES.items():
        menu.addItem(name, tag)
    menu.setCurrentIndex(menu.findData(_preference))

    def update(index):
        preference = menu.itemData(index)
        if not preference or preference == _preference:
            return
        try:
            _apply(QApplication.instance(), preference, persist=True)
        except (OSError, ValueError):
            from PySide6.QtWidgets import QMessageBox
            with QSignalBlocker(menu):
                menu.setCurrentIndex(menu.findData(_preference))
            QMessageBox.warning(parent, "Jarvis", tr("未能保存语言设置。"))
            return
        changed()

    menu.currentIndexChanged.connect(update)
    return menu
