"""Live receive statistics and display controls for the desktop viewer."""

import math
import unicodedata

from PySide6.QtCore import Qt
from PySide6.QtGui import QActionGroup
from PySide6.QtWidgets import QLabel, QMenu, QSizePolicy

from ... import remote
from ..design import ComposerMenu, color
from ..i18n import tr
from ._viewport import ZOOM_LEVELS


def quality_choices():
    return (("auto", tr("自动")), ("sharp", tr("清晰优先")), ("smooth", tr("流畅优先")))


def zoom_label(zoom):
    return f"{zoom}%" if zoom else tr("适应窗口")


def _metric(text, rtl):
    # Give a local numeric run an LTR base inside an Arabic or Persian
    # caption. Otherwise Qt can display height before width, or FPS first.
    return "\u200e" + text if rtl else text


def quality_hint(quality, adaptive, delayed):
    if quality == "auto" and adaptive:
        return tr("画质会随网络状况自动调整。")
    if delayed and quality != "smooth":
        return tr("若画面卡顿，可尝试“流畅优先”。")
    return ""


def _bitrate(bps):
    if bps < 1000:
        return f"{bps:.0f} b/s"
    if bps < 1000000:
        return f"{bps / 1000:.0f} kb/s"
    return f"{bps / 1000000:.2f} Mb/s"


class StreamStats(QLabel):
    """Use measured values only. Keep changing numbers out of layout sizing."""

    def __init__(self):
        super().__init__()
        self.setTextFormat(Qt.PlainText)
        self.setProperty("muted", True)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setLayoutDirection(Qt.LeftToRight)
        self.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self._lines = ("",)
        self.delayed = False

    def describe(self, stats, size, *, quality=None, limits=None, zoom=0):
        # Keep units and dimensions in reading order, anchored to the
        # leading edge of the surrounding toolbar in either direction.
        rtl = self.parentWidget() and self.parentWidget().isRightToLeft()
        self.setAlignment(Qt.AlignAbsolute | Qt.AlignVCenter | (Qt.AlignRight if rtl else Qt.AlignLeft))
        route = stats.get("path")
        values, details = [], []
        self.delayed = False
        if route == "direct":
            details.append(tr("直连") + " · P2P")
        elif route == "relay":
            details.append(tr("中继"))
        for key, caption, fmt in (
            ("rtt_ms", tr("往返延迟"), lambda n: f"{n:.0f} ms"),
            ("fps", tr("解码帧率"), lambda n: f"{n:.1f} FPS"),
            ("rx_bps", tr("接收码率"), _bitrate),
        ):
            value = stats.get(key)
            if type(value) in (int, float) and 0 <= value <= 1e12 and math.isfinite(value):
                text = fmt(value)
                if key == "rtt_ms":
                    # A display hint only. Low FPS or bitrate alone could
                    # simply mean a static desktop. Never change the stream.
                    self.delayed = value >= 250
                values.append("RTT " + text if key == "rtt_ms" else text)
                details.append(caption + "  " + _metric(text, rtl))
        compact = " · ".join(values).removeprefix("RTT ")
        dense = [v.removeprefix("RTT ").replace(" ", "") for v in values]
        if size:
            value = f"{size[0]} × {size[1]}"
            values.append(value)
            details.append(tr("实际分辨率") + "  " + _metric(value, rtl))
        if self.delayed:
            details.insert(0, tr("往返延迟较高"))
        lines = []
        if quality and size:
            current = dict(quality_choices())[quality]
            details.append(tr("画质") + "  " + current)
            if hint := quality_hint(quality, limits is not None, self.delayed):
                details.append(hint)
            if limits:
                resolution, fps = limits
                label = {"auto": tr("自动"), "native": tr("原始尺寸（最高 2560 × 1600）")}.get(resolution, resolution)
                details.append(tr("分辨率上限") + "  " + _metric(label, rtl and label[:1].isdigit()))
                details.append(tr("帧率上限") + "  " + (_metric(f"{fps} FPS", rtl) if fps else tr("自动")))
            details.append(tr("本机缩放") + "  " + _metric(zoom_label(zoom), rtl and zoom))
            if self.delayed:
                lines.append(" · ".join([tr("往返延迟较高"), current, *values]))
        lines.append(" · ".join(values))
        if size and dense:
            lines.append(" ".join([*dense, f"{size[0]}×{size[1]}"]))
        lines.extend((compact, " ".join(dense)))
        # Do not truncate a measurement halfway through its unit.
        self._lines = (*lines, " ".join(dense[:2]), dense[0] if dense else lines[0])
        style = "color: " + color("permission") if self.delayed else ""
        if style != self.styleSheet():
            self.setStyleSheet(style)
        description = "\n".join([*details, "CrossDesk · AV1"])
        self.setAccessibleName(description)
        self.setToolTip(description)
        self._fit()

    def _fit(self):
        metrics, width = self.fontMetrics(), self.contentsRect().width()
        for line in self._lines:
            if line and metrics.horizontalAdvance(line) <= width:
                self.setText(line)
                return
        self.setText(metrics.elidedText(self._lines[-1] or self._lines[0], Qt.ElideRight, width))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()


def _display_label(index, item, rtl=False):
    fields = [tr("显示器 {}", index)]
    if item["primary"]:
        fields.append(tr("主屏幕"))
    fields.append(_metric(f"{item['width']} × {item['height']}", rtl))
    # Names are optional peer data. Do not allow layout overrides, markup
    # or mnemonics; retain a unique numeric label even after elision.
    name = "".join(c for c in item.get("name", "") if unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp"))
    if name.strip():
        fields.append(name.strip())
    return " · ".join(fields)


class VideoMenu(ComposerMenu):
    """Checked native actions keep the menu keyboard and screen-reader usable."""

    def __init__(self, button, displays, selected, resolution, fps, quality, zoom=0):
        super().__init__(button)
        self.setAccessibleName(button.accessibleName())
        self.setStyleSheet("QMenu { menu-scrollable: 1; }")
        self._limit = max(96, min(480, button.screen().availableSize().width() - 120))
        if displays:
            monitors = [(key, _display_label(i, item, button.isRightToLeft()))
                        for i, (key, item) in enumerate(displays.items(), 1)]
            if len(monitors) > 1:
                number = list(displays).index(selected) + 1
                self._choices("display", tr("切换显示器"), monitors, selected, tr("显示器 {}", number))
            else:
                self.addAction(self._caption(monitors[0][1])).setEnabled(False)
            self.addSeparator()
            sizes = [(key, tr("自动") if key == "auto" else
                      tr("原始尺寸（最高 2560 × 1600）") if key == "native" else key)
                     for key in remote.RESOLUTIONS]
            rates = [(cap, f"{cap} FPS" if cap else tr("自动")) for cap in remote.FRAME_RATES]
            self._choices("resolution", tr("分辨率上限"), sizes, resolution)
            self._choices("fps", tr("帧率上限"), rates, fps)
        self._choices("quality", tr("画质") if displays else "", quality_choices(), quality)
        self.addSeparator()
        levels = [(n, zoom_label(n) + (" · " + tr("原始大小") if n == 100 else "")) for n in ZOOM_LEVELS]
        self._choices("zoom", tr("本机缩放"), levels, zoom, zoom_label(zoom))

    def _caption(self, text):
        return self.fontMetrics().elidedText(text, Qt.ElideRight, self._limit).replace("&", "&&")

    def _choices(self, key, title, options, selected, current=None):
        menu = self
        if title:
            current = current or dict(options)[selected]
            current = _metric(current, self.isRightToLeft() and current[:1].isdigit())
            menu = QMenu(self._caption(title + "    " + current), self)
            menu.setAccessibleName(title)
            menu.setAttribute(Qt.WA_NoMouseReplay)
            self.addMenu(menu)
        group = QActionGroup(menu)
        for value, label in options:
            action = menu.addAction(self._caption(label))
            group.addAction(action)
            action.setData((key, value))
            action.setCheckable(True)
            action.setChecked(value == selected)
