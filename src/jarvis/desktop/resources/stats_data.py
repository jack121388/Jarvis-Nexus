"""Presentation of host-reported samples. A missing counter is never zero."""

from collections import deque
from html import escape
import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication

from ...resources.stats_pci import adapter_label
from ..i18n import tr


DASH = "—"
RANGES = {60: "1 分钟", 3600: "1 小时", 86400: "24 小时"}
# Label, unit and the independent series in each chart. Disk space is a
# system-volume measurement, whereas disk rates span all physical disks.
METRICS = {
    "cpu": ("CPU", "%", (("cpu_pct", "使用率", "blue"),)),
    "memory": ("内存", "%", (("mem_pct", "使用率", "violet"),)),
    "gpu": ("GPU", "%", (("gpu_pct", "使用率", "teal"), ("vram_pct", "显存", "violet"))),
    "frequency": ("频率", "MHz", (("cpu_mhz", "CPU", "blue"), ("gpu_mhz", "GPU", "teal"))),
    "disk": ("磁盘", "B/s", (("disk_read_bps", "读取", "ochre"),
                            ("disk_write_bps", "写入", "blue"))),
    "network": ("网络", "B/s", (("net_down_bps", "下载", "teal"),
                               ("net_up_bps", "上传", "violet"))),
    "temp": ("温度", "°C", (("cpu_temp_c", "CPU", "rose"), ("gpu_temp_c", "GPU", "teal"),
                           ("system_temp_c", "系统", "blue"))),
    "battery": ("电池", "%", (("battery_pct", "电量", "teal"),)),
}
_FIELDS = (
    "ts", "uptime_s", "cpu_count", "cpu_pct", "cpu_mhz", "cpu_base_mhz", "gpu_pct", "gpu_mhz",
    "mem_used", "mem_total", "vram_used", "vram_total", "disk_used", "disk_total",
    "disk_read_bps", "disk_write_bps", "net_down_bps", "net_up_bps",
    "cpu_temp_c", "gpu_temp_c", "system_temp_c", "battery_pct",
)


def number(value, low=0, high=1e24):
    if type(value) in (int, float) and low <= value <= high:
        return value
    return None


def _text(value):
    if not isinstance(value, str):
        return ""
    return " ".join("".join(c for c in value[:256] if c.isprintable() or c.isspace()).split())


def tooltip(text):
    # Qt guesses rich text in tooltips even on a plain-text label. Keep
    # arbitrary device names and model strings literal.
    if "<" in text or "&" in text:
        return "<qt>" + escape(text).replace("\n", "<br>") + "</qt>"
    return text


def gpu_name(row):
    name = row.get("gpu_name") or ""
    # Older Linux peers sent unknown PCI vendors as “1013 0x00b8”.
    match = re.fullmatch(r"([a-f0-9]{4}) 0x([a-f0-9]{4})", name, re.I)
    if match:
        name = adapter_label(int(match[1], 16), int(match[2], 16))
    if re.fullmatch(r"PCI [A-F0-9]{4}:[A-F0-9]{4}", name):
        return tr("显示适配器 {}", name)
    return name or tr("显卡型号未提供")


def sensor_hint(key, row):
    if key == "disk":
        if not row.get("disk_health"):
            return tr("设备未提供完整的磁盘健康数据。磁盘空间和读写速度无法说明健康状况。")
        return tr("容量仅统计系统盘，健康状态取系统报告中最差的一项。")
    if key == "gpu" and "gpu_pct" not in row and "vram_pct" not in row:
        return tr("设备未提供 GPU 使用率和显存占比。")
    if key in ("cpu", "gpu", "frequency", "temp") and row.get("os", "").startswith("Windows"):
        return tr("部分硬件监控传感器每分钟更新一次。")
    return ""


def _counters(raw):
    if not isinstance(raw, dict) or not number(raw.get("ts"), 0, 1e11):
        return None
    row = {}
    for key in _FIELDS:
        if key.endswith("_pct"):
            value = number(raw.get(key), 0, 100)
        elif key.endswith("_temp_c"):
            value = number(raw.get(key), -100, 200)
        elif key.endswith("_mhz"):
            value = number(raw.get(key), 0.01, 100000)
        elif key == "cpu_count":
            value = number(raw.get(key), 1, 65536)
            if type(value) is not int:
                continue
        else:
            value = number(raw.get(key), 1 if key.endswith("_total") else 0, 2**64 - 1)
        if value is not None:
            row[key] = value
    for resource in ("disk", "mem", "vram"):
        used, total = row.get(resource + "_used"), row.get(resource + "_total")
        if total and used is not None:
            if used <= total:
                row[resource + "_pct"] = 100 * (used / total)
            else:
                row.pop(resource + "_used")
    return row


def snapshot(raw):
    """Bound work and keep only the host fields the view actually uses."""
    row = _counters(raw)
    if not row:
        return None
    for key in ("cpu_name", "gpu_name", "os", "arch"):
        row[key] = _text(raw.get(key))
    for key in ("battery_charging", "ac_power"):
        if isinstance(raw.get(key), bool):
            row[key] = raw[key]
    if raw.get("disk_health") in ("ok", "warning", "critical"):
        row["disk_health"] = raw["disk_health"]
    processes = raw.get("processes")
    row["processes"] = []
    if isinstance(processes, list):
        for item in processes[:20]:
            if not isinstance(item, dict):
                continue
            pid = item.get("pid")
            if type(pid) is int and 0 < pid < 2**32:
                row["processes"].append((_text(item.get("name")) or DASH, pid,
                                         number(item.get("cpu_pct"), 0, 100),
                                         number(item.get("mem_bytes"))))
    history = raw.get("history")
    saved = [_counters(p) for p in history[-1440:]] if isinstance(history, list) else []
    return row, [p for p in saved if p]


class Samples:
    """Keep live and lower-resolution history separate, scoped to one device."""

    def __init__(self):
        self.live = deque(maxlen=180)
        self.archive = {}
        self.loaded = self.fetched = 0

    def request_size(self, span):
        if span == 60:
            return 0
        count = span // 60
        if count > self.loaded:
            return count
        elapsed = self.live[-1]["ts"] - self.fetched
        return min(count, int(elapsed // 60) + 2) if elapsed >= 60 else 0

    def add(self, sample, rows, count):
        end = sample["ts"]
        if self.live and self.live[-1]["ts"] > end:
            # Wall clock moved backwards on the source device.
            self.live.clear()
            self.archive.clear()
            self.loaded = self.fetched = 0
        while self.live and self.live[0]["ts"] < end - 60:
            self.live.popleft()
        if self.live and self.live[-1]["ts"] == end:
            self.live.pop()
        elif self.live:
            # Only current rows need device labels and process names.
            self.live[-1] = _counters(self.live[-1])
        self.live.append(sample)
        if count:
            # Replace the cache on a full refresh. Incremental requests include
            # an overlapping minute so a new grant cannot inherit old history.
            if count >= self.loaded or not any(p["ts"] in self.archive for p in rows):
                self.archive.clear()
                self.loaded = 0
            self.loaded = max(count, self.loaded)
            self.fetched = end
            self.archive.update({r["ts"]: r for r in rows if r["ts"] <= end})
            self.archive = {t: self.archive[t] for t in sorted(self.archive)[-1440:] if t >= end - 86400}

    def window(self, span):
        if span == 60 or not self.live:
            return list(self.live)
        end = self.live[-1]["ts"]
        # Preserve the first seconds of a new grant in the longer views. A
        # minute of live samples is available before a minute of history is.
        first = self.live[0]["ts"]
        return [v for t, v in self.archive.items() if end - span <= t < first] + list(self.live)


def quantity(value, unit, digits=1):
    if value is None:
        return DASH
    if unit == "B/s" or unit == "B":
        for prefix in ("", "Ki", "Mi", "Gi", "Ti", "Pi", "Ei"):
            if value < 1024:
                break
            value /= 1024
        digits = 0 if value >= 100 or not prefix or (not digits and value == int(value)) else 1
        unit = prefix + unit
    if unit == "MHz" and value >= 1000:
        value, unit, digits = value / 1000, "GHz", 2
    suffix = unit if unit == "%" else " " + unit
    if 0 < value < 10 ** -digits:
        text = "<" + f"{10 ** -digits:.{digits}f}" + suffix
    else:
        text = f"{value:.{digits}f}" + suffix
    # Preserve the order of the number and SI/IEC symbol within an RTL phrase.
    if QGuiApplication.instance() and QGuiApplication.layoutDirection() == Qt.RightToLeft:
        return "\u2066" + text + "\u2069"
    return text


def volume(data, key):
    used, total = data.get(key + "_used"), data.get(key + "_total")
    if used is None:
        return tr("总计") + " " + quantity(total, "B") if total else DASH
    if not total:
        return tr("已用") + " " + quantity(used, "B")
    return quantity(used, "B") + " / " + quantity(total, "B")


def health(data):
    state = data.get("disk_health")
    return tr({"ok": "正常", "warning": "警告", "critical": "严重"}.get(state, "不可用"))


def uptime(data):
    seconds = data.get("uptime_s")
    if seconds is None:
        return DASH
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    clock = f"{hours:02d}:{rest // 60:02d}:{rest % 60:02d}"
    return tr("{} 天 {}", days, clock) if days else clock


def _power_state(data):
    if data.get("battery_charging"):
        return tr("充电中")
    if data.get("ac_power"):
        return tr("外接电源")
    if data.get("ac_power") is False and data.get("battery_pct") is not None:
        return tr("使用电池")
    return ""


def battery(data):
    pct = quantity(data.get("battery_pct"), "%", 0)
    level = tr("电量 {}", pct) if pct != DASH else ""
    return " · ".join(i for i in (level, _power_state(data)) if i)


def summary(key, row):
    """Primary and secondary readings for the selector and spoken labels."""
    if key == "cpu":
        clock = quantity(row.get("cpu_mhz"), "MHz")
        if clock == DASH and row.get("cpu_base_mhz"):
            clock = tr("标称 {}", quantity(row["cpu_base_mhz"], "MHz"))
        return quantity(row.get("cpu_pct"), "%"), clock
    if key == "memory":
        return quantity(row.get("mem_pct"), "%"), volume(row, "mem")
    if key == "gpu":
        if "gpu_pct" in row:
            main = quantity(row["gpu_pct"], "%")
        elif "vram_pct" in row:
            main = tr("显存 {}", quantity(row["vram_pct"], "%"))
        elif "gpu_temp_c" in row:
            main = quantity(row["gpu_temp_c"], "°C")
        elif "gpu_mhz" in row:
            main = quantity(row["gpu_mhz"], "MHz")
        elif "vram_total" in row or "vram_used" in row:
            main = tr("显存 {}", volume(row, "vram"))
        else:
            main = tr("无读数")
        return main, gpu_name(row)
    if key == "frequency":
        return ("CPU " + quantity(row.get("cpu_mhz"), "MHz"),
                "GPU " + quantity(row.get("gpu_mhz"), "MHz"))
    if key == "battery":
        return quantity(row.get("battery_pct"), "%", 0), _power_state(row) or DASH
    if key == "disk":
        return tr("系统盘 {}", quantity(row.get("disk_pct"), "%")), tr("磁盘健康 {}", health(row))
    if key == "network":
        return ("↓ " + quantity(row.get("net_down_bps"), "B/s"),
                "↑ " + quantity(row.get("net_up_bps"), "B/s"))
    hottest = max(((row[name], tr(label)) for name, label, _ in METRICS[key][2] if name in row),
                  default=(None, ""))
    return quantity(hottest[0], "°C"), tr("最高温度 · {}", hottest[1]) if hottest[1] else tr("无读数")


def details(key, row):
    """Secondary device readings, independent of the chart cursor."""
    _, unit, series = METRICS[key]
    values = [(tr(label), quantity(row.get(name), unit), tone) for name, label, tone in series]
    if key == "cpu":
        count = row.get("cpu_count")
        base = "cpu_mhz" not in row and "cpu_base_mhz" in row
        values.extend(((tr("标称频率") if base else tr("频率"),
                        quantity(row.get("cpu_base_mhz" if base else "cpu_mhz"), "MHz"), None),
                       (tr("逻辑处理器"), str(int(count)) if count else DASH, None),
                       (tr("温度"), quantity(row.get("cpu_temp_c"), "°C"), None)))
    elif key == "gpu":
        label, pct, tone = values[1]
        values[1] = (tr("显存 {}", pct) if pct != DASH else label, volume(row, "vram"), tone)
        values.extend(((tr("频率"), quantity(row.get("gpu_mhz"), "MHz"), None),
                       (tr("温度"), quantity(row.get("gpu_temp_c"), "°C"), None)))
    elif key == "battery":
        values.append((tr("供电状态"), _power_state(row) or DASH, None))
    elif key == "memory":
        used, total = row.get("mem_used"), row.get("mem_total")
        free = total - used if used is not None and total and used <= total else None
        values.extend(((tr("已用"), quantity(used, "B"), None),
                       (tr("剩余"), quantity(free, "B"), None),
                       (tr("总计"), quantity(total or None, "B"), None)))
    elif key == "disk":
        values.extend(((tr("系统盘"), volume(row, "disk"), None),
                       (tr("磁盘健康"), health(row), None)))
    return values
