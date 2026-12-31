"""Shared palette, vector icons and controls for Jarvis desktop."""

import re
import sys
import time
from collections import Counter, defaultdict
from functools import lru_cache
from html import escape
from os.path import commonprefix

from PySide6.QtCore import (QByteArray, QEasingCurve, QEvent, QEventLoop, QObject, QPointF, QPropertyAnimation,
                            QRectF, QRegularExpression, QSize, Qt, QTimer, QVariantAnimation, Signal)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QIconEngine, QInputMethodEvent, QPainter, QPalette, QPixmap, QTextCursor, QTextDocument, QTextDocumentFragment
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (QAbstractButton, QAbstractItemView, QApplication, QDialog, QLabel, QLineEdit, QMenu,
                               QMessageBox, QPushButton, QTabBar, QToolButton, QToolTip, QWidget)
from shiboken6 import isValid


from ._combo_selection import bind_combo_popup
from .i18n import tr
_LIGHT = dict(
    bg="#ffffff", side="#faf8f7", fg="#1a1c1f", muted="#6b6c6f",
    sideText="#47484a", userText="#0d0d0d", subtle="#8d8e8f", permission="#8c3a03",
    line="#ededed", fieldEdge="#e4e4e4", cardEdge="#f4f4f4",
    border="#dcdcdc", soft="#f4f4f4", code="#f7f7f7",
    hover="#f1f1f2", active="#eae9e9", pressed="#e2e1e1", editing="#ededed",
    primary_hover="#363636", primary_pressed="#494949", focus="#356aa6",
    accent="#245fa8", selection="#dceaff", ok="#16734d", error="#b93e34",
    placeholder="#747474", disabled="#888888", track="#babbbc",
)
_DARK = dict(
    bg="#212121", side="#191919", fg="#f2f2f2", muted="#b6b6b6",
    sideText="#dedede", userText="#f2f2f2", subtle="#a0a0a0", permission="#ffae75",
    line="#333333", fieldEdge="#454545", cardEdge="#333333",
    border="#484848", soft="#303030", code="#292929",
    hover="#303030", active="#3a3a3a", pressed="#444444", editing="#505050",
    primary_hover="#dbdbdb", primary_pressed="#c7c7c7", focus="#96c4f9",
    accent="#91c3ff", selection="#32496b", ok="#67d3a1", error="#ff978b",
    placeholder="#a4a4a4", disabled="#909090", track="#5a5a5a",
)
_colors = _LIGHT


def color(key):
    """Return a theme color, or pass through an explicit RGB value."""
    if key.startswith("#"):
        return key
    return _colors.get("bg" if key == "surface" else key, _colors["fg"])


# Jarvis glyphs use a 24-unit grid with rounded caps and joins.
_PATHS = {
    "dingtalk": "M3 4l17 4-6 7h3l-8 7 2-6H8l4-4-5-1-2-2 8 1L5 7Z",
    "weixin": (
        "M11 16c-1 .25-2 .25-3.4-.2L4 17l1-3C-2 7 10-1 16 6q1 1 1 3"
        "M20 18.3l.8 2.7-3.1-1.1c-8 1.4-10-9.1-1.7-9.6 5.3-.3 8 5 4 8Z"
        "M7.4 8.2h.1m4.5 0h.1M14.5 14h.1m3.5 0h.1"
    ),
    "keyboard": (
        "M4 5h16q2 0 2 2v10q0 2-2 2H4q-2 0-2-2V7q0-2 2-2Z"
        "M5.5 9h.1m3.1 0h.1m3.1 0h.1m3.1 0h.1m3.1 0h.1"
        "M5.5 12h.1m3.1 0h.1m3.1 0h.1m3.1 0h.1m3.1 0h.1M8 15.3h8"
    ),
    "account": "M16 7.5a4 4 0 1 1-8 0 4 4 0 1 1 8 0M4.5 20q.3-5.5 7.5-5.5t7.5 5.5Z",
    "mobile": "M8 2.5h8q2.5 0 2.5 2.5v14q0 2.5-2.5 2.5H8q-2.5 0-2.5-2.5V5Q5.5 2.5 8 2.5ZM10.5 18.5h3",
    "newTab": "M11 4H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-5M14 4h6v6m0-6-10 10",
    "compact": "M4 12h16M12 2v7m-3.5-3.5L12 9l3.5-3.5M12 22v-7m-3.5 3.5L12 15l3.5 3.5",
    "quote": (
        "M10.5 5C6 6 3.2 9.2 3.2 14v2.8c0 1 .8 1.8 1.8 1.8h3.7c1 0 1.8-.8 1.8-1.8"
        "v-3.6c0-1-.8-1.8-1.8-1.8H6.9c.5-1.8 1.8-3.1 3.6-3.9Z"
        "M20.8 5c-4.5 1-7.3 4.2-7.3 9v2.8c0 1 .8 1.8 1.8 1.8H19c1 0 1.8-.8 1.8-1.8"
        "v-3.6c0-1-.8-1.8-1.8-1.8h-1.8c.5-1.8 1.8-3.1 3.6-3.9Z"
    ),
    "outline": (
        "M8.25 6.75a2.75 2.75 0 1 1-5.5 0 2.75 2.75 0 1 1 5.5 0ZM8.25 17.25"
        "a2.75 2.75 0 1 1-5.5 0 2.75 2.75 0 1 1 5.5 0ZM12.75 6.75H21m-8.25 10.5H21"
    ),
    "link": "M9 15l6-6m-6 1L6.5 12.5a4.25 4.25 0 0 0 6 6L15 16m0-2 2.5-2.5a4.25 4.25 0 0 0-6-6L9 8",
    "draft": "M13 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-5M7 8h4M7 12h2m3 4 .6-3.4 6.8-6.8a1.8 1.8 0 1 1 2.5 2.5l-6.8 6.8L12 16Z",
    "commit": "M2 12h5m10 0h5M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0",
    "history": "M3 4v5h5M3.5 9a9 9 0 1 1 0 6M12 7v5l3.5 2",
    "minus": "M5 12h14",
    "unread": "M21 12v6a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h10M4 7l8 6 4-3M22 6a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0",
    "read": "M3 10l9-7 9 7v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zm0 0 9 5 9-5",
    "pause": "M8 6v12M16 6v12",
    "alert": "M12 7v6m0 3v.2M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0",
    "queue": "M3 6h12M3 12h8M3 18h8M16 11l5 4-5 4Z",
    "files": (
        "M10 2.5h3.5q1.5 0 2.5 1l4.5 4.4q1 1 1 2.5V14q0 3.5-3.5 3.5h-8q-3.5 0-3.5-3.5V6q0-3.5 3.5-3.5ZM15 3v4"
        "q0 2 2 2h4M2.5 7.5V18q0 3.5 3.5 3.5h10.5"
    ),
    "download": "M12 3v12m-5-5 5 5 5-5M4 15v4q0 2 2 2h12q2 0 2-2v-4",
    "plan": "M8 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0ZM3 17l1.8 1.8L8.5 15M12.5 7H21m-8.5 10H21",
    "panel": "M7.5 4.2h9Q21 4.2 21 8.7v6.6q0 4.5-4.5 4.5h-9Q3 19.8 3 15.3V8.7q0-4.5 4.5-4.5ZM9 4.2v15.6",
    "write": "M11 3.5H8q-4.5 0-4.5 4.5v8q0 4.5 4.5 4.5h8q4.5 0 4.5-4.5v-3M9 15l.6-3.7 7.2-7.2a2.2 2.2 0 0 1 3.1 3.1l-7.2 7.2Z",
    "search": "M17.7 10.6a7 7 0 1 1-14 0 7 7 0 1 1 14 0ZM15.8 15.7l4.7 4.8",
    "folder": "M6 4h3.3q1 0 1.7.7l1.5 1.5H18q3 0 3 3V17q0 3-3 3H6q-3 0-3-3V7q0-3 3-3ZM3 11h18",
    "folderOpen": (
        "M19.5 10.5V9q0-3-3-3h-4l-1.3-1.3Q10.5 4 9 4H4.8Q1.6 4 2 7.5l1 9q.3 3 3.25 3h10.4q2.1 0 3-2l2.2-4.4"
        "q1-2.6-1.6-2.6H8.6q-2.25 0-3.15 2.1l-2.15 5"
    ),
    "folderPlus": "M12 19.8H6q-3 0-3-3V7.2q0-3 3-3h3.3q1 0 1.7.7l1.5 1.5H18q3 0 3 3v1.4M18 13.5V21m-3.75-3.75h7.5",
    "plus": "M12 5v14M5 12h14",
    "right": "M9.5 6l5.75 6-5.75 6",
    "down": "M6 10l6 5.75L18 10",
    "up": "M12 19.5v-15M5.5 11 12 4.5l6.5 6.5",
    "send": "M12 19.11V4.89M5.78 11.11 12 4.89l6.22 6.22",
    "check": "M4.25 12.5 9.5 18l10.25-12.5",
    "x": "M5.6 5.6l12.8 12.8M5.6 18.4 18.4 5.6",
    "model": "M2.5 8 12 5l9.5 3-9.5 3ZM2.5 12l9.5 3 9.5-3M2.5 16l9.5 3 9.5-3",
    "effort": "M4.8 18a9 9 0 1 1 14.4 0H4.8ZM12 14l4.1-5.1",
    "lightning": "M14.5 2 4 13h7l-1.5 9L20 11h-7l1.5-9Z",
    "desktop": "M6.5 4h11Q21 4 21 7.5v5Q21 16 17.5 16h-11Q3 16 3 12.5v-5Q3 4 6.5 4ZM12 16v4m-4 0h8",
    "laptop": "M3 15.75V7.5q0-3 3-3h12q3 0 3 3v8.25M3 15.75h18q1.25 0 1.25 1.25 0 2.75-3 2.75H4.75q-3 0-3-2.75 0-1.25 1.25-1.25Z",
    "server": "M5 3.5h14q2 0 2 2v3q0 2-2 2H5q-2 0-2-2v-3q0-2 2-2ZM5 13.5h14q2 0 2 2v3q0 2-2 2H5q-2 0-2-2v-3q0-2 2-2ZM7 7h.5M7 17h.5",
    "devices": "M10 17H5.5Q2.5 17 2.5 14V7q0-3 3-3h11Q19 4 19 5.5M8 17v3M5.5 20H10M15.5 9h4q2 0 2 2v8q0 2-2 2h-4q-2 0-2-2v-8q0-2 2-2ZM17.2 18h.6",
    "gear": (
        "M9.9 4.6 10.5 3h3l.6 1.6q.3.8 1.2 1.2l.8.5q.7.5 1.7.3l1.6-.3 1.5 2.6-1.1 1.3q-.6.7-.6 1.8t.6 1.8l1.1 1.3-1.5 2.6-1.6-.3q-1-.2"
        "-1.7.3l-.8.5q-.9.4-1.2 1.2l-.6 1.6h-3l-.6-1.6q-.3-.8-1.2-1.2l-.8-.5q-.7-.5-1.7-.3l-1.6.3-1.5-2.6 1.1-1.3q.6-.7.6-1.8t-.6-1.8L"
        "3.1 8.9l1.5-2.6 1.6.3q1 .2 1.7-.3l.8-.5q.9-.4 1.2-1.2ZM15.2 12a3.2 3.2 0 1 1-6.4 0 3.2 3.2 0 1 1 6.4 0Z"
    ),
    "copy": (
        "M11.25 7.5h6q3.75 0 3.75 3.75v6Q21 21 17.25 21h-6Q7.5 21 7.5 17.25v-6q0-3.75 3.75-3.75ZM3.5 15"
        "q-.5-.75-.5-2.25v-6Q3 3 6.75 3h6q1.5 0 2.25.5"
    ),
    "paper": (
        "M7.5 3.5h6q1.25 0 2.2 1l3 3q.8.8.8 2V17q0 3.5-3.5 3.5H8q-3.5 0-3.5-3.5V7q0-3.5 3-3.5ZM14 4v3q0 2 2 2h3"
        "M8.5 12.5H15m-6.5 3.75H13"
    ),
    "stop": "M8.25 6h7.5Q18 6 18 8.25v7.5q0 2.25-2.25 2.25h-7.5Q6 18 6 15.75v-7.5Q6 6 8.25 6Z",
    "terminal": "M7 3.5h10q3.5 0 3.5 3.5v10q0 3.5-3.5 3.5H7q-3.5 0-3.5-3.5V7q0-3.5 3.5-3.5ZM7.5 9.5 10 12l-2.5 2.5M13 15h3.5",
    "activity": "M4 8h6M7 5v6M14 16h6M13 4 8 20",
    "diff": "M7 4h10q3 0 3 3v10q0 3-3 3H7q-3 0-3-3V7q0-3 3-3ZM7 9.5h5M9.5 7v5m2.5 3h5",
    "transfer": "M3 8h17l-4-4M21 16H4l4 4",
    "archive": "M5 4h14q2 0 2 2v1q0 2-2 2H5Q3 9 3 7V6q0-2 2-2ZM4.5 9v8q0 3 3 3h9q3 0 3-3V9M10 13h4",
    "pin": "M9 4h10l-2 3-1 5 3 3H5l3-3 1-5-2-3Zm3 11v6",
    "auto": "M12 3v4m0 10v4M3 12h4m10 0h4M6.25 6.25l2.1 2.1m7.3 7.3 2.1 2.1m0-11.5-2.1 2.1m-7.3 7.3-2.1 2.1",
    "chat": "M21 11.7c0 4.8-3.8 8.3-9 8.3q-1.6 0-3.2-.5L4 20.7l1-4a8 8 0 0 1-2-5C3 7 6.8 3.5 12 3.5S21 7 21 11.7Z",
    "more": "M5 12h.1M12 12h.1m6.9 0h.1",
    "refresh": "M20 5v5h-5M4 19v-5h5M20 10a8 8 0 0 0-15-2M4 14a8 8 0 0 0 15 2",
    "branch": "M6 3v12m0 0a3 3 0 1 0 .01 0M18 3a3 3 0 1 0 .01 0M18 9q0 8-9 9",
    "mic": "M9 6a3 3 0 0 1 6 0v6a3 3 0 0 1-6 0ZM5 11v1a7 7 0 0 0 14 0v-1M12 19v3",
    "shield": "M12 2.6 20 6v5.5q0 6-8 10-8-4-8-10V6ZM8.5 12l2.2 2.2 4.7-5",
    "sendDown": "M12 4.5v15M5.5 13l6.5 6.5 6.5-6.5",
    "left": "M14.25 6 8.5 12l5.75 6",
    "arrowLeft": "M20 12H4m7-7-7 7 7 7",
    "arrowRight": "M4 12h16m-7-7 7 7-7 7",
    "chevronUp": "M6 14l6-5.75L18 14",
    "dot": "M18 12a6 6 0 1 1-12 0 6 6 0 1 1 12 0Z",
    "attach": "M18 9v6.5a6 6 0 0 1-12 0v-9a4 4 0 0 1 8 0V15a2 2 0 0 1-4 0V7.5",
    "trash": "M4 6h16M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7m4-7v7",
    "save": "M4 4h13l3 3v13H4ZM8 4v6h8V4M8 20v-6h8v6",
    "image": (
        "M7 4h10q3.5 0 3.5 3.5v9q0 3.5-3.5 3.5H7q-3.5 0-3.5-3.5v-9Q3.5 4 7 4ZM4 16l4.5-4.5 5 5 3.5-3.5 3.5 3.5"
        "M16.5 8.5a1.5 1.5 0 1 1-3 0 1.5 1.5 0 1 1 3 0Z"
    ),
    "expand": "M4 10V4h6M14 4h6v6M20 14v6h-6M10 20H4v-6",
    "code": "M8 7l-5 5 5 5M16 7l5 5-5 5M14 4l-4 16",
    "play": "M6 4v16l14-8Z",
    "sun": "M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5",
    "moon": "M21 14a9 9 0 1 1-11-11A8 8 0 0 0 21 14Z",
    "restore": "M8 4l-5 5 5 5M3 9h11a5 5 0 0 1 0 10H8",
    "info": "M12 11v6m0-10v.2M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0",
    "zoomIn": "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0M15 15l6 6M7 10h6M10 7v6",
    "zoomOut": "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0M15 15l6 6M7 10h6",
}
_ALIASES = {
    "logo": "mark",
    "settings": "gear", "close": "x", "cancel": "x", "menu": "more",
    "add": "plus", "new": "write", "newChat": "write", "edit": "write",
    "rename": "write", "arrowUp": "up", "arrowDown": "sendDown",
    "chevronDown": "down", "chevronRight": "right", "chevronLeft": "left",
    "back": "arrowLeft", "forward": "arrowRight", "sidebar": "panel",
    "file": "paper", "newProject": "folderPlus", "project": "folder", "review": "diff",
    "tasks": "activity", "task": "activity", "reload": "refresh", "retry": "refresh",
    "clip": "attach", "paperclip": "attach", "attachment": "attach",
    "windows": "desktop", "mac": "laptop", "checkmark": "check", "remove": "minus",
    "delete": "trash", "export": "download", "warning": "alert",
    "fork": "branch", "comment": "chat",
    "external": "newTab", "unarchive": "restore", "regenerate": "refresh",
}


@lru_cache(maxsize=1)
def _mark_svg():
    from pathlib import Path

    return (Path(__file__).with_name("assets") / "mark.svg").read_text(encoding="ascii")


@lru_cache(maxsize=256)
def _glyph(name, ink, weight=1.575):
    if name == "mark":
        image = _mark_svg()
        if ink == "brand-dark":
            image = (image.replace("#182989", "#4058b9").replace("#2947d2", "#5178ef")
                     .replace("#4445df", "#7985ff").replace("#6655ec", "#998bff")
                     .replace("#3663ec", "#5482ff"))
        elif ink != "brand":
            image = image.replace("url(#stem)", ink).replace("url(#ribbon)", ink)
        return QSvgRenderer(QByteArray(image.encode("ascii")))
    path = _PATHS.get(name, _PATHS["chat"])
    fill = "none"
    if name in ("dot", "stop", "quote"):
        fill = ink
        weight = 0
    elif name == "more":
        weight = 3.55
    elif name == "send":
        # Fit a 16 px arrow in the 18 px slot shared with Retry.
        weight = 1.42
    elif name in ("up", "sendDown", "plus"):
        weight = 2
    image = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        f'<path d="{path}" fill="{fill}" stroke="{ink}" stroke-width="{weight}" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    return QSvgRenderer(QByteArray(image.encode("ascii")))


class _GlyphEngine(QIconEngine):
    """Resolve the color at paint time, including for icons in inactive panes."""

    def __init__(self, name, size, tone):
        super().__init__()
        self.name = name
        self.size = size
        self.tone = tone

    def clone(self):
        return _GlyphEngine(self.name, self.size, self.tone)

    def actualSize(self, size, mode, state):
        n = min(size.width(), size.height(), self.size)
        return QSize(n, n)

    def paint(self, painter, rect, mode, state):
        tone = "disabled" if mode == QIcon.Mode.Disabled else self.tone
        if tone in ("muted", "subtle", "sideText") and (
                mode == QIcon.Mode.Active or state == QIcon.State.On):
            tone = "fg"
        size = min(rect.width(), rect.height())
        square = QRectF(0, 0, size, size)
        square.moveCenter(QRectF(rect).center())
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if tone == "brand":
            ink = "brand-dark" if QColor(color("bg")).lightness() < 128 else "brand"
        else:
            ink = color(tone)
        # Match the stroke to the logical slot, including on fractional-DPI screens.
        logical = min(size, self.size)
        weight = 1.575 if logical <= 17 else 1.6
        if logical <= 14:
            weight = 1.8
        _glyph(self.name, ink, weight).render(painter, square)
        painter.restore()

    def pixmap(self, size, mode, state):
        return self.scaledPixmap(size, mode, state, 1.0)

    def scaledPixmap(self, size, mode, state, scale):
        image = QPixmap(size * scale)
        image.setDevicePixelRatio(scale)
        image.fill(Qt.GlobalColor.transparent)
        with QPainter(image) as painter:
            self.paint(painter, QRectF(0, 0, size.width(), size.height()), mode, state)
        return image


def icon(name, size=18, tone=None):
    name = _ALIASES.get(name, name)
    if tone is None:
        tone = "brand" if name == "mark" else "fg"
    return QIcon(_GlyphEngine(name, size, tone))


def tool(name, tooltip, callback):
    button = QToolButton()
    button.setFixedSize(30, 30)
    button.setIcon(icon(name))
    button.setIconSize(QSize(18, 18))
    button.setToolTip(tooltip)
    button.setAccessibleName(tooltip)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    if callback is not None:
        button.clicked.connect(lambda checked=False: callback())
    return button


class MenuFilter(QLineEdit):
    """Keep keyboard navigation in a searchable menu safe during IME composition."""

    def __init__(self, items):
        super().__init__()
        self.items = items
        protect_ime(self)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key_Escape and self._ime_guard.composing:
            QApplication.inputMethod().reset()
            QApplication.sendEvent(self, QInputMethodEvent())
            return
        if key in (Qt.Key_Up, Qt.Key_Down) and not event.modifiers():
            if not self._ime_guard.composing:
                step = 1 if key == Qt.Key_Down else -1
                count = self.items.count()
                start = self.items.currentRow()
                if start == -1 and step < 0:
                    start = 0
                for offset in range(1, count + 1):
                    item = self.items.item((start + step * offset) % count)
                    if not item.isHidden() and item.flags() & Qt.ItemIsEnabled:
                        self.items.setCurrentItem(item)
                        self.items.scrollToItem(item)
                        break
            return
        super().keyPressEvent(event)


class ComposerMenu(QMenu):
    """Keep dismissal clicks away from the controls underneath the menu."""

    def mousePressEvent(self, event):
        if self.rect().contains(event.position().toPoint()):
            return super().mousePressEvent(event)
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
        event.accept()
        # On Windows a synchronous close can replay this press on Send.
        QTimer.singleShot(0, self, self.close)

    def closeEvent(self, event):
        # Escape after dragging outside can also arm replay for the next menu.
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
        super().closeEvent(event)


class _SheetLoop(QEventLoop):
    def eventFilter(self, dialog, event):
        # hide() does not emit finished. Minimizing the app is not dismissal.
        if event.type() == QEvent.Hide and not event.spontaneous():
            self.quit()
        return False


def exec_child_dialog(dialog):
    """Let AppKit return a nested panel to its actual window."""
    if QApplication.platformName() != "cocoa":
        return dialog.exec()
    parent = dialog.parentWidget()
    if parent is None or not isinstance(parent.window(), QDialog):
        return dialog.exec()
    if (not parent.isVisible() or parent.window().isMinimized()
            or QApplication.applicationState() != Qt.ApplicationActive):
        return QDialog.Rejected
    # Native exec() can run an application-wide panel and return to the main
    # window. open() presents a sheet while retaining the page as its parent
    # so revocation can still reject it. Keep the synchronous caller contract.
    wait = _SheetLoop()
    dialog.installEventFilter(wait)
    dialog.finished.connect(wait.quit)
    dialog.destroyed.connect(wait.quit)
    dialog.open()
    if isValid(dialog) and dialog.isVisible():
        wait.exec(QEventLoop.DialogExec)
    return dialog.result() if isValid(dialog) else QDialog.Rejected


def confirm_action(parent, title, text, action, *, cancel="取消", detail=""):
    """Use explicit actions so a stray Y cannot activate Qt's default Yes shortcut."""
    cancel = tr(cancel)
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    if detail:
        box.setInformativeText(detail)
    proceed = box.addButton(action, QMessageBox.ButtonRole.AcceptRole)
    back = box.addButton(cancel, QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(back)
    box.setEscapeButton(back)
    exec_child_dialog(box)
    if not isValid(box):
        return False
    confirmed = box.clickedButton() is proceed
    box.deleteLater()
    return confirmed


def _palette(c):
    p = QPalette()
    role = QPalette.ColorRole
    for target, key in {
        role.Window: "bg", role.Base: "bg", role.AlternateBase: "side",
        role.WindowText: "fg", role.Text: "fg", role.ButtonText: "fg",
        role.Button: "soft", role.PlaceholderText: "placeholder", role.BrightText: "fg",
        role.ToolTipBase: "side", role.ToolTipText: "fg", role.Highlight: "selection",
        role.HighlightedText: "fg", role.Link: "accent", role.LinkVisited: "accent",
        role.Light: "bg", role.Midlight: "soft", role.Mid: "border",
        role.Dark: "muted", role.Shadow: "line", role.Accent: "accent",
    }.items():
        p.setColor(target, QColor(c[key]))
    for target in (role.WindowText, role.Text, role.ButtonText):
        p.setColor(QPalette.ColorGroup.Disabled, target, QColor(c["disabled"]))
    return p


def _style(c):
    return """
QWidget#sidebar { background: %(side)s; }
QWidget#chatHeader { background: %(bg)s; }
QWidget#chatHeaderRule { background: %(border)s; }
QPushButton#chatTitle { font-weight: 400; font-size: 13px; padding: 4px 9px; }
QWidget#onlineDevices QPushButton { font-size: 12px; padding: 2px 4px 12px; }
QWidget#deviceStatusBubble QLabel { font-size: 13px; }
QSplitter::handle { width: 1px; height: 1px; background: %(line)s; }
QSplitter::handle:hover { background: %(track)s; }
QLabel[muted=true], QPushButton[muted=true] { color: %(muted)s; }
QLabel[heading=true], QPushButton[heading=true] { font-weight: 600; }
QLabel#notice {
    background: %(soft)s; color: %(fg)s; padding: 7px 12px; border-radius: 8px;
}
QPushButton, QToolButton {
    border: 1px solid transparent; border-radius: 8px;
    color: %(fg)s; background: transparent;
}
QPushButton { padding: 5px 11px; background: %(soft)s; }
QPushButton:default { border-color: %(border)s; }
QPushButton[flat=true], QPushButton[nav=true] { background: transparent; }
QPushButton[nav=true] {
    font-size: 14px; padding: 3px 7px; text-align: left; color: %(sideText)s;
}
QPushButton:hover, QToolButton:hover { background: %(hover)s; }
QPushButton:checked, QToolButton:checked { background: %(active)s; }
QPushButton:pressed, QToolButton:pressed { background: %(pressed)s; }
QToolButton[composerTool=true], QToolButton[composerStatus=true] {
    font-size: 13px; padding: 0 2px; border-radius: 10px;
}
QToolButton[composerStatus=true] { color: %(fg)s; }
QPushButton[primary=true], QToolButton#send, QToolButton#stop {
    background: %(fg)s; color: %(bg)s; font-weight: 600;
}
QToolButton#send, QToolButton#stop { border-radius: 14px; }
QPushButton[primary=true]:hover, QToolButton#send:hover, QToolButton#stop:hover {
    background: %(primary_hover)s;
}
QPushButton[primary=true]:pressed, QToolButton#send:pressed, QToolButton#stop:pressed {
    background: %(primary_pressed)s;
}
QPushButton:disabled, QToolButton:disabled { color: %(disabled)s; }
QPushButton[primary=true]:disabled, QToolButton#send:disabled, QToolButton#stop:disabled {
    background: %(soft)s; color: %(disabled)s;
}
QPushButton[focusVisible=true]:focus, QToolButton[focusVisible=true]:focus {
    border-color: %(focus)s;
}
QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox {
    border: 1px solid %(border)s; border-radius: 8px; background: %(bg)s;
    color: %(fg)s; placeholder-text-color: %(placeholder)s; padding: 5px 7px;
}
QLineEdit#libraryQuery, QLineEdit#projectFilter, QLineEdit#shortcutQuery {
    border-color: %(fieldEdge)s;
}
QLineEdit#libraryQuery:focus, QLineEdit#projectFilter:focus, QLineEdit#shortcutQuery:focus,
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus,
QSpinBox:focus, QDoubleSpinBox:focus { border-color: %(focus)s; }
QLineEdit:disabled, QComboBox:disabled { color: %(disabled)s; }
QComboBox {
    padding: 5px 7px; selection-background-color: %(selection)s; selection-color: %(fg)s;
}
QComboBox QAbstractItemView {
    border: 1px solid %(line)s; background: %(bg)s; color: %(fg)s;
    selection-background-color: %(selection)s; selection-color: %(fg)s;
}
QComboBox QAbstractItemView::item:selected { background: %(selection)s; color: %(fg)s; }
QRadioButton { spacing: 0; }
QRadioButton::indicator {
    width: 10px; height: 10px; border: 2px solid %(muted)s;
    border-radius: 7px; background: %(bg)s;
}
QRadioButton::indicator:checked {
    border-color: %(accent)s;
    background: qradialgradient(cx: .5, cy: .5, radius: .5, fx: .5, fy: .5,
        stop: .45 %(accent)s, stop: .58 %(bg)s);
}
QRadioButton::indicator:focus { border-color: %(fg)s; }
QRadioButton::indicator:disabled { border-color: %(disabled)s; }
QRadioButton::indicator:checked:disabled {
    background: qradialgradient(cx: .5, cy: .5, radius: .5, fx: .5, fy: .5,
        stop: .45 %(disabled)s, stop: .58 %(bg)s);
}
QFrame#composerBox {
    border: 1px solid %(cardEdge)s; border-radius: 22px; background: %(bg)s;
}
QFrame#composerBox[editing=true] { border-color: %(editing)s; }
#prompt, QTextEdit#messageText, QTextBrowser, QScrollArea {
    background: transparent; border: none; padding: 0;
}
QFrame#questionBubble QTextEdit#messageText { color: %(userText)s; }
QTreeWidget, QListWidget, QTableWidget, QTreeView, QListView, QTableView {
    border: none; outline: 0; background: transparent;
}
QTreeView::item, QListView::item { padding: 4px 2px; border-radius: 6px; }
QTreeView::item:hover, QListView::item:hover { background: %(hover)s; }
QTreeView::item:selected, QListView::item:selected {
    background: %(active)s; color: %(fg)s;
}
QHeaderView::section {
    background: %(side)s; font-weight: 500; color: %(muted)s; border: none;
    border-bottom: 1px solid %(line)s; padding: 5px;
}
QTabWidget::pane { border: none; border-top: 1px solid %(line)s; }
QTabBar::tab {
    padding: 7px 10px; background: transparent; color: %(muted)s;
    border-bottom: 2px solid transparent;
}
QTabBar::tab:hover { background: %(hover)s; }
QTabBar::tab:selected { color: %(fg)s; border-bottom-color: %(fg)s; }
QMenu {
    background: %(bg)s; color: %(fg)s; border: 1px solid %(border)s;
    border-radius: 16px; padding: 6px;
}
QMenu::item { padding: 5px 24px; border-radius: 12px; }
QMenu::item:selected { background: %(hover)s; }
QMenu::item:disabled { color: %(disabled)s; }
QMenu::separator { height: 1px; background: %(line)s; margin: 4px 7px; }
QToolTip {
    color: %(fg)s; background: %(side)s; border: 1px solid %(border)s;
    padding: 5px 8px; border-radius: 6px;
}
QScrollBar { border: none; background: transparent; }
QScrollBar:vertical { width: 10px; }
QScrollBar:horizontal { height: 10px; }
QScrollBar::handle {
    background: %(track)s; margin: 2px; border-radius: 3px; min-height: 25px; min-width: 25px;
}
QScrollBar::handle:hover { background: %(muted)s; }
QScrollBar::handle:pressed { background: %(sideText)s; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; width: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: none; }
""" % c


class _ImeGuard(QObject):
    def __init__(self, field):
        super().__init__(field)
        self.composing = False
        self.until = 0.0
        self.direct = QTimer(self, singleShot=True)

    def eventFilter(self, field, event):
        kind = event.type()
        if kind == QEvent.Type.InputMethod:
            was_composing = self.composing
            self.composing = bool(event.preeditString())
            self.direct.stop()
            if was_composing and not self.composing and event.commitString():
                # Some IMEs forward the Return that just committed a candidate.
                self.until = time.monotonic() + 0.05
            else:
                self.until = 0.0
                if event.commitString() and not self.composing:
                    # A direct commit has no candidate UI. Guard only this
                    # dispatch so an intentional subsequent Return still works.
                    self.direct.start(0)
        elif kind == QEvent.Type.FocusOut:
            self.composing = False
            self.until = 0.0
            self.direct.stop()
        elif kind in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress):
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if self.composing or self.direct.isActive() or time.monotonic() < self.until:
                    if kind == QEvent.Type.KeyPress:
                        self.until = 0.0
                        self.direct.stop()
                    event.accept()
                    return True
        return False


def protect_ime(field):
    """Keep candidate confirmation in the line edit, ahead of form shortcuts."""
    if not hasattr(field, "_ime_guard"):
        field._ime_guard = _ImeGuard(field)
        field.installEventFilter(field._ime_guard)


def _project_focus(names):
    """Collect the graphemes at which similar names branch, including across groups."""
    parts, points = {}, {}
    grapheme = QRegularExpression(r"\X")
    for name in names:
        parts[name], points[name] = [], []
        if re.fullmatch(r"[ -~\u4e00-\u9fff]+", name):
            parts[name] = list(name)
            continue
        matches = grapheme.globalMatch(name)
        while matches.hasNext():
            parts[name].append(matches.next().captured())

    pending = [names]
    while pending:
        group = pending.pop()
        index = len(commonprefix([parts[n] for n in group]))
        branches = defaultdict(list)
        for name in group:
            word = parts[name]
            points[name].append(min(index, len(word) - 1))
            branches[word[index] if index < len(word) else None].append(name)
        pending.extend(g for g in branches.values() if len(g) > 1)
    return parts, points


def _focus_text(word, points, metrics, width):
    # Expand from each distinguishing grapheme until the label fills its slot.
    low, high, best = 0, len(word) * 2, ""
    while low <= high:
        extra = (low + high) // 2
        chunks, stop = [], 0
        for index in points:
            start = max(stop, index - extra // 2)
            if start > stop:
                chunks.append("…")
            end = index + 1 + (extra + 1) // 2
            chunks.extend(word[start:end])
            stop = end
        if stop < len(word):
            chunks.append("…")
        value = "".join(chunks)
        if metrics.horizontalAdvance(value) <= width:
            best, low = value, extra + 1
        else:
            high = extra - 1
    return best


class ProjectLabels:
    """Cache each layout by font and width, not by individual painted row."""
    def __init__(self, projects=()):
        self.names = ()
        self.layouts = []
        self.similar = ()
        self.update(projects)

    def update(self, projects):
        names = tuple(p["name"] for p in projects)
        if names != self.names:
            self.names = names
            self.layouts.clear()
            self.similar = ()
            self.focus = None

    def layout(self, metrics, width):
        for saved, size, labels in self.layouts:
            if width == size and metrics == saved:
                return labels
        labels = {n: metrics.elidedText(n, Qt.ElideMiddle, width) for n in self.names}
        counts = Counter(labels.values())
        similar = tuple(n for n, label in labels.items() if counts[label] > 1 and label != n)
        if similar:
            if similar != self.similar:
                self.focus = _project_focus(similar)
                self.similar = similar
            parts, points = self.focus
            for name in similar:
                focus = _focus_text(parts[name], points[name], metrics, width)
                if focus:
                    labels[name] = focus
            # If the branching points alone do not fit, keep a stable visible identifier.
            counts = Counter(labels.values())
            for i, name in enumerate(sorted(labels), 1):
                label = labels[name]
                if counts[label] > 1 and label != name:
                    labels[name] = metrics.elidedText(f"{name} · {i}", Qt.ElideLeft, width)
        self.layouts.insert(0, (QFontMetrics(metrics), width, labels))
        del self.layouts[8:]
        return labels


def project_text(name, projects, metrics, width):
    if width <= 0:
        return ""
    if not isinstance(projects, ProjectLabels):
        projects = ProjectLabels(projects)
    label = projects.layout(metrics, width).get(name)
    return label if label is not None else metrics.elidedText(name, Qt.ElideMiddle, width)


def show_item_tip(view, index, point):
    # Keep the full value for accessibility. Wrap only the popup on narrow
    # screens, using Qt's line layout to avoid splitting a grapheme.
    path = index.data(Qt.ItemDataRole.ToolTipRole)
    if not path:
        return
    doc = QTextDocument()
    doc.setDefaultFont(QToolTip.font())
    doc.setPlainText(path)
    screen = view.screen().availableGeometry()
    doc.setTextWidth(max(160, screen.width() - 48))
    size = doc.size()  # Populate the line layout.
    layout = doc.firstBlock().layout()
    cursor = QTextCursor(doc)
    lines = []
    for i in range(layout.lineCount()):
        line = layout.lineAt(i)
        cursor.setPosition(line.textStart())
        cursor.setPosition(line.textStart() + line.textLength(), QTextCursor.MoveMode.KeepAnchor)
        lines.append(cursor.selectedText())

    def display(parts):
        text = "\n".join(parts)
        if "<" in text or "&" in text:
            return QTextDocumentFragment.fromPlainText(text).toHtml()
        return text

    widget = view.viewport()
    text = display(lines)
    height = size.height() + 24
    rich = "<" in text
    if rich and len(lines) > 5:
        # Qt may wrap escaped text a second time. Measure without showing it.
        label = QLabel(text, widget)
        label.setFont(QToolTip.font())
        label.setWordWrap(True)
        height = label.sizeHint().height() + 28
        label.deleteLater()
    if len(lines) > 5 and height > screen.height():
        # The native tooltip cannot scroll. Leave the suggestion visible.
        keep = 1 if rich else 2
        text = display(lines[:keep] + [tr("… 中间路径已省略 …")] + lines[-keep:])
        top = widget.mapToGlobal(widget.rect().topLeft())
        point = widget.mapToGlobal(widget.rect().bottomLeft())
        if top.y() - screen.top() > screen.bottom() - point.y():
            point = top
            space = int(layout.lineAt(0).height() * (7 if rich else 5)) + 68
            point.setY(max(screen.top(), point.y() - space))
    QToolTip.showText(point, text, widget, view.visualRect(index), widget.toolTipDuration())


def _button_focus(button, event):
    """Change only the painted ring. Keep Qt's click and keyboard focus policies."""
    if event.type() == QEvent.Type.FocusIn:
        reason = event.reason()
        if reason in (Qt.FocusReason.PopupFocusReason, Qt.FocusReason.ActiveWindowFocusReason):
            return
        visible = reason in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
                             Qt.FocusReason.ShortcutFocusReason)
    else:
        # Clicking a button that already has keyboard focus sends no new FocusIn.
        visible = event.type() == QEvent.Type.KeyPress
    if bool(button.property("focusVisible")) != visible:
        button.setProperty("focusVisible", visible)
        button.style().unpolish(button)
        button.style().polish(button)
        button.update()


def _cocoa_motion_reader():
    """Older Qt for macOS lacks QAccessibilityHints.motionPreference."""
    from ctypes import CDLL, CFUNCTYPE, c_bool, c_byte, c_char_p, c_void_p
    from os import uname

    try:
        objc = CDLL("/usr/lib/libobjc.A.dylib")
        lookup = CFUNCTYPE(c_void_p, c_char_p)
        selector = lookup(("sel_registerName", objc))
        workspace_class = lookup(("objc_getClass", objc))(b"NSWorkspace")
        shared = selector(b"sharedWorkspace")
        reduced = selector(b"accessibilityDisplayShouldReduceMotion")
        pointer = CFUNCTYPE(c_void_p, c_void_p, c_void_p)
        if (not workspace_class or not shared or not reduced
                or not pointer(("class_getClassMethod", objc))(workspace_class, shared)
                or not pointer(("class_getInstanceMethod", objc))(workspace_class, reduced)):
            return None
        workspace = pointer(("objc_msgSend", objc))(workspace_class, shared)
        if not workspace:
            return None
        # Objective-C BOOL is a signed char on Intel Macs and bool on Apple silicon.
        flag = c_byte if uname().machine == "x86_64" else c_bool
        read = CFUNCTYPE(flag, c_void_p, c_void_p)(("objc_msgSend", objc))
        return lambda: not read(workspace, reduced)
    except (AttributeError, OSError):
        return None


def motion_enabled():
    app = QApplication.instance()
    controls = getattr(app, "_jarvis_controls", None)
    if controls is None or app.property("reduceMotion"):
        return False
    if controls.accessibility is not None:
        return controls.accessibility.motionPreference() != Qt.MotionPreference.ReducedMotion
    return controls.native_motion is not None and controls.native_motion()


def on_motion_disabled(callback):
    """Use a QObject's bound slot so its destruction disconnects it automatically."""
    controls = getattr(QApplication.instance(), "_jarvis_controls", None)
    if controls is not None:
        controls.motion_disabled.connect(callback)


def motion_curve(kind="standard"):
    x1, y1, x2, y2 = {
        "standard": (.4, 0, .2, 1),
        "ease": (.25, .1, .25, 1),
        "text": (.37, .55, .86, .88),
        "enter": (.19, 1, .22, 1),
        "exit": (.8, 0, .4, 1),
        "move": (.65, 0, .35, 1),
    }[kind]
    curve = QEasingCurve(QEasingCurve.Type.BezierSpline)
    curve.addCubicBezierSegment(QPointF(x1, y1), QPointF(x2, y2), QPointF(1, 1))
    return curve


class _HoverFade(QVariantAnimation):
    """Fade only the departing hover fill. Qt still draws the button and handles input."""

    def __init__(self, button):
        super().__init__(button)
        self.setDuration(150)
        self.setEasingCurve(motion_curve("ease"))
        self.setStartValue(1.)
        self.setEndValue(0.)
        self.valueChanged.connect(self._refresh)
        self.stateChanged.connect(self._toggle)
        on_motion_disabled(self.stop)

    def _refresh(self):
        self.parent().update()

    def _toggle(self, state):
        button = self.parent()
        if state == self.State.Running:
            button.installEventFilter(self)
        else:
            button.removeEventFilter(self)
        button.update()

    def eventFilter(self, button, event):
        kind = event.type()
        if kind in (QEvent.Type.Enter, QEvent.Type.Hide, QEvent.Type.EnabledChange,
                    QEvent.Type.MouseButtonPress, QEvent.Type.KeyPress, QEvent.Type.PaletteChange):
            self.stop()
        elif kind == QEvent.Type.Paint and not button.isChecked() and not button.isDown():
            radius = 10 if button.property("composerTool") or button.property("composerStatus") else 8
            with QPainter(button) as painter:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setOpacity(self.currentValue())
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(color("hover")))
                painter.drawRoundedRect(QRectF(button.rect()), radius, radius)
        return False


def _leave_button(button):
    if (not button.isVisible() or not button.isEnabled() or button.isDown() or button.isChecked()
            or not motion_enabled()):
        return
    if isinstance(button, QToolButton):
        if button.objectName() in ("send", "stop"):
            return
    elif not button.property("nav") and not button.property("flat"):
        return
    if not hasattr(button, "_jarvis_hover"):
        button._jarvis_hover = _HoverFade(button)
    button._jarvis_hover.start()


class _WindowFade(QPropertyAnimation):
    def __init__(self, widget):
        super().__init__(widget, b"windowOpacity", widget)
        self.setDuration(135)
        self.setEasingCurve(motion_curve("enter"))
        # Keep a nonzero alpha so a new Windows popup accepts the first click.
        self.setStartValue(.01 if isinstance(widget, QMenu) else .72)
        self.setEndValue(1.)
        on_motion_disabled(self.finish)

    def finish(self):
        self.stop()
        self.parent().setWindowOpacity(1.)


class _ControlEvents(QObject):
    motion_disabled = Signal()
    _focus_events = (QEvent.Type.FocusIn, QEvent.Type.MouseButtonPress, QEvent.Type.KeyPress)
    _observed = frozenset((*_focus_events, QEvent.Type.Leave, QEvent.Type.Show, QEvent.Type.Hide,
                           QEvent.Type.DynamicPropertyChange, QEvent.Type.ToolTip))

    def __init__(self, app):
        super().__init__(app)
        # Keep the owning hints wrapper alive together with its accessibility object.
        self.hints = app.styleHints()
        self.accessibility = None
        self.native_motion = None
        if hasattr(getattr(Qt, "MotionPreference", None), "ReducedMotion") and hasattr(self.hints, "accessibility"):
            access = self.hints.accessibility()
            if hasattr(access, "motionPreference") and hasattr(access, "motionPreferenceChanged"):
                self.accessibility = access
                access.motionPreferenceChanged.connect(self._motion_changed)
        if self.accessibility is None and app.platformName() == "cocoa":
            self.native_motion = _cocoa_motion_reader()
            app.applicationStateChanged.connect(self._motion_changed)
        self._native_scheme = "system"
        self._contrast = None
        if app.platformName() == "windows" and hasattr(self.hints, "accessibility"):
            access = self.hints.accessibility()
            if hasattr(access, "contrastPreferenceChanged") and hasattr(Qt, "ContrastPreference"):
                self._contrast = access
                access.contrastPreferenceChanged.connect(self.sync_title_bars)
        self.fade_menus = app.platformName() == "windows" and app.isEffectEnabled(Qt.UIEffect.UI_AnimateMenu)
        self.fade_dialogs = app.platformName() in ("windows", "cocoa")
        if self.fade_menus:
            # Replace Qt's generic popup effect. Cocoa menus keep the system transition.
            app.setEffectEnabled(Qt.UIEffect.UI_AnimateMenu, False)

    def sync_title_bars(self):
        app = self.parent()
        if app.platformName() not in ("cocoa", "windows"):
            return
        mode = getattr(app, "_jarvis_theme", "system")
        if self._contrast and self._contrast.contrastPreference() == Qt.ContrastPreference.HighContrast:
            mode = "system"
        # Pin the user's choice even if it matches today's system appearance.
        # Qt applies this to existing and future native windows in this process.
        if mode == self._native_scheme:
            return
        self._native_scheme = mode
        if mode == "system":
            self.hints.unsetColorScheme()
        else:
            self.hints.setColorScheme(Qt.ColorScheme.Dark if mode == "dark" else Qt.ColorScheme.Light)

    def _motion_changed(self):
        if not motion_enabled():
            self.motion_disabled.emit()

    def eventFilter(self, widget, event):
        kind = event.type()
        if kind not in self._observed:
            return False
        if (kind == QEvent.Type.DynamicPropertyChange and widget is self.parent()
                and event.propertyName() == b"reduceMotion"):
            self._motion_changed()
        elif kind == QEvent.Type.Show and isinstance(widget, QAbstractItemView):
            bind_combo_popup(widget)
        elif kind == QEvent.Type.Leave and isinstance(widget, (QToolButton, QPushButton)):
            _leave_button(widget)
        elif kind in (QEvent.Type.Show, QEvent.Type.Hide) and (
                (self.fade_menus and isinstance(widget, QMenu))
                or (self.fade_dialogs and isinstance(widget, QDialog) and widget.isWindow()
                    and widget.parentWidget() is not None and widget.windowType() != Qt.Sheet
                    and (type(widget) is QDialog or type(widget).__module__.startswith("jarvis.desktop.")))):
            if kind == QEvent.Type.Show and not event.spontaneous() and widget.windowOpacity() == 1 and motion_enabled():
                if not hasattr(widget, "_jarvis_fade"):
                    widget._jarvis_fade = _WindowFade(widget)
                widget._jarvis_fade.start()
            elif kind == QEvent.Type.Hide and hasattr(widget, "_jarvis_fade"):
                widget._jarvis_fade.finish()
        if kind != QEvent.Type.ToolTip:
            if kind in self._focus_events and isinstance(widget, QAbstractButton):
                _button_focus(widget, event)
            return False
        if not isinstance(widget, QWidget):
            return False
        text, rect = widget.toolTip(), widget.rect()
        view = widget.parentWidget()
        if isinstance(view, QAbstractItemView) and widget is view.viewport():
            index = view.indexAt(event.pos())
            tip = index.data(Qt.ItemDataRole.ToolTipRole)
            if tip:
                if view.property("wrapItemTips"):
                    show_item_tip(view, index, event.globalPos())
                    return True
                text, rect = tip, view.visualRect(index)
        elif isinstance(widget, QTabBar):
            tab = widget.tabAt(event.pos())
            if tab >= 0 and widget.tabToolTip(tab):
                text, rect = widget.tabToolTip(tab), widget.tabRect(tab)
        if not isinstance(text, str) or ("<" not in text and "&" not in text):
            return False
        # QToolTip auto-detects formatted text. Only Qt's own escaping may
        # supply markup, never a filename, project title or message.
        safe = QTextDocumentFragment.fromPlainText(text).toHtml()
        QToolTip.showText(event.globalPos(), safe, widget, rect, widget.toolTipDuration())
        return True


def plain_tooltip(text):
    """Prepare plain text for setToolTip or ToolTipRole, including standalone views."""
    if "<" not in text and "&" not in text:
        return text
    controls = getattr(QApplication.instance(), "_jarvis_controls", None)
    if isinstance(controls, _ControlEvents) and isValid(controls):
        # The application filter escapes the original text at display time.
        return text
    return "<qt>" + escape(text).replace("\n", "<br>") + "</qt>"


def apply_theme(app, mode="system"):
    global _colors
    first = not hasattr(app, "_jarvis_theme")
    if first:
        app._jarvis_controls = _ControlEvents(app)
        app.installEventFilter(app._jarvis_controls)
        app._jarvis_default_dark = app.palette().window().color().lightness() < 128
        font = QFont(app.font())
        if sys.platform == "win32":
            font.setFamilies(["Segoe UI Variable", "Segoe UI", "Microsoft YaHei UI"])
            font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        font.setPixelSize(14)
        app.setFont(font)
        if sys.platform == "win32":
            app.setStyle("Fusion")

        def changed():
            if app._jarvis_theme == "system":
                apply_theme(app)
                for window in app.topLevelWidgets():
                    if hasattr(window, "refresh_theme"):
                        window.refresh_theme()

        # System appearance changes can replace Qt's palette after the signal.
        app.styleHints().colorSchemeChanged.connect(lambda _: QTimer.singleShot(0, changed))
    else:
        app._jarvis_controls.motion_disabled.emit()
    if mode not in ("light", "dark"):
        mode = "system"
    app._jarvis_theme = mode
    app._jarvis_controls.sync_title_bars()
    scheme = app.styleHints().colorScheme()
    dark = mode == "dark" or (
        mode == "system" and (scheme == Qt.ColorScheme.Dark or (
            scheme == Qt.ColorScheme.Unknown and app._jarvis_default_dark
        ))
    )
    _colors = _DARK if dark else _LIGHT
    app.setPalette(_palette(_colors))
    app.setStyleSheet(_style(_colors))
