"""Shared controls for the desktop preferences window."""

import unicodedata

from PySide6.QtCore import QEvent, QLocale, QPoint, QRect, QSize, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QColor, QIcon, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QBoxLayout, QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPushButton, QScrollArea, QSizePolicy, QStyle, QStyleOptionToolButton,
    QToolButton, QVBoxLayout, QWidget, QWidgetAction,
)

from ..design import ComposerMenu, MenuFilter, color, icon, motion_enabled, on_motion_disabled
from .._selection import bind_selection, selected_item
from ..i18n import bind, labeled, tr
from .actions import _label


def rule(vertical=False):
    line = QFrame()
    line.setObjectName("settingsRule")
    if vertical:
        line.setFixedWidth(1)
    else:
        line.setFixedHeight(1)
    return line


def caption(text="", *, secondary=False):
    widget = labeled(_label, text, muted=secondary, heading=not secondary) if text else _label("", muted=secondary)
    widget.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    if secondary:
        widget.setProperty("note", True)
    return widget


class SettingsButton(QPushButton):
    """A keyboard target without a dialog-wide default action."""

    def __init__(self, text=""):
        super().__init__(text)
        self.setAutoDefault(False)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        # Use the painted row, excluding native macOS button insets.
        self.setAttribute(Qt.WA_LayoutUsesWidgetRect)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and event.modifiers() in (Qt.NoModifier, Qt.KeypadModifier):
            if not event.isAutoRepeat():
                self.click()
            return
        super().keyPressEvent(event)


def bind_choice(button, selected):
    # Accessible Toggle changes the checked state without emitting clicked.
    # Only the newly checked member of an exclusive group should act.
    def changed(checked):
        if checked:
            if button.isVisible() and not button.hasFocus():
                # Qt keeps the last focused member in the group's tab order.
                button.setFocus(Qt.TabFocusReason)
            selected()

    button.toggled.connect(changed)


class Page(QScrollArea):
    """Only the current page scrolls. A long translation never moves the navigation."""

    def __init__(self):
        super().__init__()
        self.setWidgetResizable(True)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        self.content = QVBoxLayout(body)
        self.content.setContentsMargins(1, 1, 2, 12)
        self.content.setSpacing(0)
        self.content.setAlignment(Qt.AlignTop)
        self._reveal = QTimer(self, singleShot=True)
        self._reveal.timeout.connect(self._follow_focus)
        self.setWidget(body)
        body.setAutoFillBackground(False)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # A status update can relayout a row while the user is reading a
        # different one. Only resizing the viewport should follow the focus.
        self._reveal.start()

    def _follow_focus(self):
        focus = QApplication.focusWidget()
        if focus and self.isVisible() and self.widget().isAncestorOf(focus):
            self.ensureWidgetVisible(focus, 0, 18)

    def section(self, source):
        title = caption(source)
        self.content.addWidget(title)
        self.content.addSpacing(13)
        return title

    def row(self, source, control, *, description="", symbol=None, divider=True):
        if divider:
            self.content.addWidget(rule())
        row = _Row(source, control, description, symbol)
        self.content.addWidget(row)
        return row


class _Row(QWidget):
    def __init__(self, source, control, description, symbol):
        super().__init__()
        self.bar = QBoxLayout(QBoxLayout.LeftToRight, self)
        self.bar.setContentsMargins(0, 17, 0, 17)
        self.control = control
        self.title = caption(source)
        self.title.setBuddy(control)
        self.note = caption(description, secondary=True)
        self.note.setVisible(bool(description))
        leading = QHBoxLayout()
        leading.setSpacing(12)
        if symbol:
            glyph = QLabel()
            glyph.setObjectName("settingsGlyph")
            glyph.setProperty("symbol", symbol)
            glyph.setFixedSize(34, 34)
            glyph.setAlignment(Qt.AlignCenter)
            tone = "#ffffff" if symbol in ("dingtalk", "weixin") else "fg"
            glyph.setPixmap(icon(symbol, 20, tone).pixmap(20))
            leading.addWidget(glyph)
        labels = QVBoxLayout()
        labels.setSpacing(5)
        labels.addWidget(self.title)
        labels.addWidget(self.note)
        leading.addLayout(labels, 1)
        self.bar.addLayout(leading, 1)
        self.bar.addWidget(control, 0, Qt.AlignVCenter)
        self.bar.setSpacing(20)
        self.bar.setSizeConstraint(QBoxLayout.SetNoConstraint)
        self._align_labels()

    def _align_labels(self):
        # A Latin device or app name must stay beside its icon in RTL UIs.
        edge = Qt.AlignRight if self.isRightToLeft() else Qt.AlignLeft
        for label in (self.title, self.note):
            label.setAlignment(Qt.AlignVCenter | Qt.AlignAbsolute | edge)

    def _fit(self):
        # Move wide controls underneath their caption rather than eliding the value.
        stack = self.width() < self.control.sizeHint().width() + 224
        direction = QBoxLayout.TopToBottom if stack else QBoxLayout.LeftToRight
        if self.bar.direction() != direction:
            self.bar.setDirection(direction)
            self.bar.setSpacing(11 if stack else 20)
            self.bar.setAlignment(self.control, Qt.AlignLeading if stack else Qt.AlignVCenter)
            if hasattr(self.control, "set_stacked"):
                self.control.set_stacked(stack)
            self.updateGeometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def event(self, event):
        if event.type() == QEvent.LayoutRequest:
            self._fit()
        elif event.type() == QEvent.LayoutDirectionChange:
            self._align_labels()
        return super().event(event)


class RefreshButton(QToolButton):
    """Keep focus while loading so a repeated Space cannot invoke a neighboring action."""

    def __init__(self):
        super().__init__()
        self.setObjectName("refreshSettings")
        self.setFixedSize(30, 30)
        self.setIconSize(QSize(18, 18))
        self.setFocusPolicy(Qt.StrongFocus)
        self._spin = QVariantAnimation(self)
        self._spin.setStartValue(0.)
        self._spin.setEndValue(360.)
        self._spin.setDuration(950)
        self._spin.setLoopCount(-1)
        self._spin.valueChanged.connect(self._frame)
        on_motion_disabled(self._stop)
        self.busy = None
        self.set_busy(False)

    def _frame(self):
        self.update()

    def _stop(self):
        self._spin.stop()
        self.update()

    def set_busy(self, busy):
        if self.busy == busy:
            return
        self.busy = busy
        label = "刷新中…" if busy else "刷新"
        bind(self, "toolTip", label)
        bind(self, "accessibleName", label)
        self.setCursor(Qt.BusyCursor if busy else Qt.PointingHandCursor)
        self.setIcon(icon("refresh", 18, "accent" if busy else "fg"))
        if busy and self.isVisible() and motion_enabled():
            self._spin.start()
        else:
            self._stop()

    def hideEvent(self, event):
        self._stop()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if self.busy and motion_enabled():
            self._spin.start()

    def paintEvent(self, event):
        if self._spin.state() != QVariantAnimation.State.Running:
            return super().paintEvent(event)
        option = QStyleOptionToolButton()
        self.initStyleOption(option)
        option.icon = QIcon()
        with QPainter(self) as painter:
            self.style().drawComplexControl(QStyle.CC_ToolButton, option, painter, self)
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            painter.translate(self.width() / 2, self.height() / 2)
            painter.rotate(self._spin.currentValue())
            self.icon().paint(painter, QRect(-9, -9, 18, 18))


class ThemeChoice(QAbstractButton):
    """A scalable, keyboard-selectable preview of the application chrome."""

    def __init__(self, mode, source):
        super().__init__()
        self.mode = mode
        self.label_height = self.fontMetrics().height()
        self.compact = False
        self.setObjectName("theme_" + mode)
        bind(self, "text", source)
        bind(self, "accessibleName", source)
        bind(self, "toolTip", source)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCheckable(True)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)

    def sizeHint(self):
        return QSize(156, 104 + self.label_height)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Enter, Qt.Key_Return) and event.modifiers() in (Qt.NoModifier, Qt.KeypadModifier):
            if not event.isAutoRepeat():
                self.click()
            return
        super().keyPressEvent(event)

    def wrap_flags(self, width):
        flags = int(Qt.TextWordWrap)
        if any(self.fontMetrics().horizontalAdvance(word) > width for word in self.text().split()):
            flags |= int(Qt.TextWrapAnywhere)
        return flags

    def arrange(self, compact, height):
        if (compact, height) != (self.compact, self.label_height):
            self.compact, self.label_height = compact, height
            self.updateGeometry()
            self.update()

    def paintEvent(self, event):
        checked = self.isChecked()
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            bounds = self.rect().adjusted(2, 2, -2, -2)
            highlight = checked or self.hasFocus() and self.property("focusVisible")
            stroke = "accent" if highlight else "track" if self.underMouse() else "fieldEdge"
            p.setPen(QPen(QColor(color(stroke)), 2 if highlight else 1))
            p.setBrush(QColor(color("hover" if self.isDown() else "bg")))
            p.drawRoundedRect(bounds, 12, 12)
            pane = bounds.adjusted(8, 8, -8, -self.label_height - 16)
            p.save()
            p.setClipRect(pane)
            for dark in (False, True):
                if self.mode == ("light" if dark else "dark"):
                    continue
                p.save()
                if self.mode == "system":
                    half = QRect(pane)
                    if dark:
                        half.setLeft(pane.center().x() + 1)
                    else:
                        half.setRight(pane.center().x())
                    p.setClipRect(half, Qt.IntersectClip)
                self._sample(p, pane, dark)
                p.restore()
            p.restore()
            label = bounds.adjusted(12, pane.bottom() - bounds.top() + 4, -12, -4)
            if checked:
                y = pane.top() + 4 if self.compact else label.center().y() - 7
                mark = QRect(label.right() - 15, y, 16, 16)
                mark = QStyle.visualRect(self.layoutDirection(), label, mark)
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(color("accent")))
                p.drawEllipse(mark)
                icon("check", 13, "bg").paint(p, mark.adjusted(1, 1, -1, -1))
            text = label if self.compact else QStyle.visualRect(self.layoutDirection(), label, label.adjusted(0, 0, -21, 0))
            p.setPen(QColor(color("fg")))
            p.drawText(text, int(Qt.AlignVCenter | Qt.AlignLeading) | self.wrap_flags(text.width()), self.text())

    @staticmethod
    def _sample(p, rect, dark):
        def box(x, y, w, h, fill, radius=2):
            p.setBrush(QColor(fill))
            p.drawRoundedRect(QRect(x, y, w, h), radius, radius)

        p.setPen(Qt.NoPen)
        p.translate(rect.topLeft())
        width, height = rect.width(), rect.height()
        box(0, 0, width, height, "#353949" if dark else "#edf0fa", 7)
        x = max(8, width // 10)
        w = width - x * 2
        side = max(15, w // 4)
        box(x, 10, w, height, "#252731" if dark else "#ffffff", 6)
        box(x, 10, side + 6, height, "#1b1d25" if dark else "#f6f7fa", 5)
        box(x + side, 10, 7, height, "#252731" if dark else "#ffffff", 0)
        for index, fill in enumerate(("#fd867e", "#ffcc6c", "#75d49f")):
            box(x + 4 + index * 5, 16, 3, 3, fill)
        for i in range(4):
            box(x + 4, 27 + i * 9, side - 8, 4,
                ("#556698" if dark else "#c0d0f9") if i == 1 else ("#393b49" if dark else "#e1e3ec"))
        left, room = x + side + 6, w - side - 12
        box(left + room // 3, 22, room * 2 // 3, 11, "#405483" if dark else "#dee8ff", 5)
        box(left, 40, 7, 7, "#809afb" if dark else "#6587ec", 4)
        for i in range(2):
            box(left + 11, 41 + 7 * i, max(4, room - 14 - i * room // 5), 3,
                "#787e92" if dark else "#d6dae7")
        box(left, 62, room, 11, "#393c4b" if dark else "#eff1f7", 5)


# Keep the displayed endonyms, but let someone starting in Chinese find an
# unfamiliar language before they know its spelling or locale identifier.
_LANGUAGE_ALIASES = {
    "system": "跟随系统 跟隨系統 自动 自動 System default",
    "en": "英语 英語 英文 美国 美國", "zh-CN": "简中 简体 简体中文 簡體中文 大陆 大陸 zh-Hans Simplified Chinese",
    "zh-TW": "繁中 繁体中文 台湾 台灣 臺灣 zh-Hant Traditional Chinese",
    "zh-HK": "繁中 繁体中文 香港 粤语 粵語 zh-Hant-HK Traditional Chinese",
    "ja": "日语 日語 日文", "ko": "韩语 韓語 韩文 韓文 朝鲜语",
    "am": "阿姆哈拉语", "ar": "阿拉伯语 阿拉伯文", "bg": "保加利亚语",
    "bn": "孟加拉语 Bengali", "bs": "波斯尼亚语", "ca": "加泰罗尼亚语", "cs": "捷克语",
    "da": "丹麦语", "de": "德语 德語 德文", "el": "希腊语", "es": "西班牙语 西语 西文",
    "es-419": "拉丁美洲 拉美", "et": "爱沙尼亚语", "fa": "波斯语 Farsi", "fi": "芬兰语",
    "fr": "法语 法語 法文", "fr-CA": "加拿大", "gu": "古吉拉特语", "hi": "印地语 印度语",
    "hi-Latn": "拉丁字母", "hr": "克罗地亚语", "hu": "匈牙利语", "hy": "亚美尼亚语",
    "id": "印尼语 印度尼西亚语", "is": "冰岛语", "it": "意大利语 意语 義大利語",
    "ka": "格鲁吉亚语", "kk": "哈萨克语", "kn": "卡纳达语", "lt": "立陶宛语",
    "lv": "拉脱维亚语", "mk": "马其顿语", "ml": "马拉雅拉姆语", "mn": "蒙古语 蒙古文",
    "mr": "马拉地语", "ms": "马来语", "my": "缅甸语", "nb": "挪威语",
    "nl": "荷兰语", "pa": "旁遮普语", "pl": "波兰语", "pt": "葡萄牙语 葡语",
    "pt-BR": "巴西", "ro": "罗马尼亚语", "ru": "俄语 俄語 俄文 俄罗斯语",
    "sk": "斯洛伐克语", "sl": "斯洛文尼亚语", "so": "索马里语", "sq": "阿尔巴尼亚语",
    "sr": "塞尔维亚语", "sv": "瑞典语", "sw": "斯瓦希里语", "ta": "泰米尔语",
    "te": "泰卢固语", "th": "泰语 泰文", "tl": "菲律宾语 他加禄语 Tagalog",
    "tr": "土耳其语", "uk": "乌克兰语", "ur": "乌尔都语", "vi": "越南语 越南文",
}


def _search_text(text):
    return unicodedata.normalize("NFKC", text).casefold().strip().replace("_", "-")


def _language_search(name, code):
    aliases = [name, code, _LANGUAGE_ALIASES.get(code, "")]
    if code != "system":
        locale = QLocale(code)
        language = QLocale.languageToString(locale.language())
        territory = QLocale.territoryToString(locale.territory())
        aliases += [language, locale.nativeLanguageName()]
        if "-" in code:
            aliases += [f"{language} ({territory})", _LANGUAGE_ALIASES.get(code.split("-")[0], "")]
    return _search_text(" ".join(aliases))


class LanguageChoice(QComboBox):
    """Preview search results without changing language until explicit selection."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(216, 36)

    def wheelEvent(self, event):
        event.ignore()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Up, Qt.Key_Down, Qt.Key_Left, Qt.Key_Right, Qt.Key_Return, Qt.Key_Enter,
                           Qt.Key_Space, Qt.Key_F4, Qt.Key_Home, Qt.Key_End, Qt.Key_PageUp, Qt.Key_PageDown):
            self.showPopup()
        elif event.text() and event.text().isprintable() and not event.modifiers() & (Qt.ControlModifier | Qt.MetaModifier):
            self.showPopup(event.text())
        else:
            event.ignore()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(QColor(color("focus" if self.hasFocus() else "fieldEdge")))
            p.setBrush(QColor(color("hover" if self.underMouse() else "bg")))
            p.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 8, 8)
            rect = QStyle.visualRect(self.layoutDirection(), self.rect(), self.rect().adjusted(13, 0, -33, 0))
            p.setPen(QColor(color("fg")))
            p.drawText(rect, Qt.AlignVCenter | Qt.AlignLeading,
                       self.fontMetrics().elidedText(self.currentText(), Qt.ElideRight, rect.width()))
            arrow = QRect(self.width() - 26, (self.height() - 16) // 2, 16, 16)
            icon("down", 16, "muted").paint(p, QStyle.visualRect(self.layoutDirection(), self.rect(), arrow))

    def showPopup(self, initial=""):
        if QApplication.activePopupWidget():
            return
        menu = ComposerMenu(self)
        menu.setObjectName("languageMenu")
        bind(menu, "accessibleName", "选择语言")
        menu.setAttribute(Qt.WA_DeleteOnClose)
        menu.setAttribute(Qt.WA_TranslucentBackground)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(2, 2, 2, 2)
        listing = QListWidget()
        bind_selection(listing, guard_click=True)
        listing.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        listing.viewport().setCursor(Qt.PointingHandCursor)
        listing.setUniformItemSizes(True)
        listing.setFrameShape(QFrame.NoFrame)
        listing.setIconSize(QSize(16, 16))
        bind(listing, "accessibleName", "选择语言")
        query = MenuFilter(listing)
        query.setObjectName("languageSearch")
        bind(query, "placeholderText", "搜索语言")
        bind(query, "accessibleName", "搜索语言")
        query.addAction(icon("search", 16, "muted"), QLineEdit.LeadingPosition)
        query.setClearButtonEnabled(True)
        layout.addWidget(query)
        layout.addWidget(listing)
        empty = labeled(QLabel, "无匹配", listing.viewport())
        empty.setAlignment(Qt.AlignCenter)
        empty.setProperty("muted", True)
        for i in range(self.count()):
            item = QListWidgetItem(self.itemText(i), listing)
            key = self.itemData(i)
            item.setData(Qt.UserRole, _language_search(item.text(), key))
            item.setData(Qt.UserRole + 1, key)
            item.setSizeHint(QSize(1, 33))
            if i == self.currentIndex():
                item.setIcon(icon("check", 16, "accent"))
                listing.setCurrentItem(item)
        screen = self.screen().availableGeometry()
        listing.setFixedSize(min(280, screen.width() - 48), min(300, screen.height() - 130))
        action = QWidgetAction(menu)
        action.setDefaultWidget(body)
        menu.addAction(action)

        def narrow(text):
            text = _search_text(text)
            visible = []
            exact, regional = None, []
            for i in range(listing.count()):
                item = listing.item(i)
                item.setHidden(text not in item.data(Qt.UserRole))
                if not item.isHidden():
                    visible.append(i)
                    code = item.data(Qt.UserRole + 1).casefold()
                    if text in (code, _search_text(item.text())):
                        exact = i
                    elif code.startswith(text + "-"):
                        regional.append(i)
            # "ar" also occurs in "Amharic". Return must commit the exact
            # locale rather than an unrelated substring match.
            candidates = regional or visible
            preferred = self.currentIndex()
            if preferred not in candidates:
                preferred = candidates[0] if candidates else -1
            listing.setCurrentRow(exact if exact is not None else preferred)
            if listing.currentItem():
                listing.scrollToItem(listing.currentItem())
            empty.setGeometry(listing.viewport().rect())
            empty.setVisible(not visible)

        def choose(item):
            if item and item is selected_item(listing) and menu.isVisible():
                code = item.data(Qt.UserRole + 1)
                menu.close()
                row = self.findData(code)
                if row >= 0:
                    self.setCurrentIndex(row)

        query.textChanged.connect(narrow)
        query.returnPressed.connect(lambda: choose(selected_item(listing)))
        listing.itemClicked.connect(choose)
        listing.itemActivated.connect(choose)
        menu.aboutToHide.connect(self.hidePopup)
        at = self.mapToGlobal(QPoint(0 if self.isRightToLeft() else self.width() - menu.sizeHint().width(),
                                      self.height() + 3))
        menu.popup(at)
        query.setFocus(Qt.PopupFocusReason)
        query.setText(initial)
        narrow(initial)
