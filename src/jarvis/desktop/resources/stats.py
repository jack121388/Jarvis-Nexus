"""Read-only live system monitor for a single authenticated device."""

from threading import Event
from time import monotonic

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QHeaderView, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QStackedWidget, QTabBar, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ...resources.protocol import pinned
from ..design import icon, tool
from ..i18n import tr
from .labels import error_text, role_name
from .stats_chart import MetricButton, Timeline, face, ink, stamp
from .stats_data import (
    DASH, METRICS, RANGES, Samples, battery, details, gpu_name, quantity, sensor_hint, snapshot,
    tooltip, uptime,
)


_ROUTES = {"local": "本机", "direct": "直连", "relay": "中继", "https": "HTTPS", "offline": "离线",
           "connected": "已连接", "server": "经服务器", "denied": "未授权", "unsupported": "不可用"}
_LINK_ERRORS = {"offline", "timeout", "unavailable", "invalid", "protocol", "unsupported"}


class _Line(QLabel):
    """Single-line text with a full accessible name, including at narrow widths."""

    def __init__(self, size, strong=False, muted=False, trailing=False):
        super().__init__()
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setAlignment(Qt.AlignVCenter | (Qt.AlignTrailing if trailing else Qt.AlignLeading))
        self.setProperty("muted", muted)
        self.setFont(face(self, size, strong))
        self.setMinimumHeight(self.fontMetrics().height())
        self.value = self.hint = self.compact = ""

    def display(self, value, hint="", compact=""):
        self.value, self.hint, self.compact = value, hint, compact
        self.setAccessibleName(value)
        self.setAccessibleDescription(hint)
        self._fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        metrics = self.fontMetrics()
        text = self.compact if self.compact and metrics.horizontalAdvance(self.value) > self.width() else self.value
        visible = metrics.elidedText(text, Qt.ElideRight, self.width())
        self.setText(visible)
        self.setToolTip(tooltip("\n".join(
            s for s in (self.value if visible != self.value else "", self.hint) if s)))


class _Marker(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedSize(9, 9)
        self.tone = None

    def paintEvent(self, event):
        if self.tone:
            with QPainter(self) as p:
                p.setRenderHint(QPainter.Antialiasing)
                p.setPen(Qt.NoPen)
                p.setBrush(ink(self.tone))
                p.drawEllipse(1, 1, 7, 7)


class _StatusGlyph(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedSize(36, 36)
        self.name = "effort"

    def paintEvent(self, event):
        with QPainter(self) as painter:
            icon(self.name, 36, "muted").paint(painter, self.rect())


class _Readings(QWidget):
    def __init__(self):
        super().__init__()
        self.items = []
        bar = QHBoxLayout(self)
        bar.setContentsMargins(6, 0, 6, 0)
        bar.setSpacing(8)
        for _ in range(4):
            box, marker, label, value = QWidget(), _Marker(), _Line(12, muted=True), _Line(14, True)
            column = QVBoxLayout(box)
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(1)
            top = QHBoxLayout()
            top.setSpacing(4)
            top.addWidget(marker)
            top.addWidget(label, 1)
            column.addLayout(top)
            column.addWidget(value)
            bar.addWidget(box)
            self.items.append((box, marker, label, value))

    def display(self, key, row):
        data = details(key, row)
        for i, (box, marker, label, value) in enumerate(self.items):
            box.setVisible(i < len(data))
            if i >= len(data):
                label.display("")
                value.display("")
                continue
            name, reading, tone = data[i]
            marker.tone = tone
            marker.setVisible(bool(tone))
            marker.update()
            label.display(name)
            hint = sensor_hint(key, row) if (key, i) == ("disk", 3) else ""
            value.display(reading if reading != DASH else tr("无读数"), hint or name,
                          DASH if reading == DASH else "")
            self.layout().setStretch(i, 16 if (key, i) in (("gpu", 1), ("disk", 2)) else 10)


class _Processes(QTableWidget):
    """Sort measured values (missing last) and follow a selection by PID."""

    def __init__(self):
        super().__init__(0, 4)
        self.rows = []
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setProperty("wrapItemTips", True)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setTabKeyNavigation(False)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(28)
        self.setFont(face(self, 13))
        self.setMinimumHeight(84)
        head = self.horizontalHeader()
        head.setSectionsClickable(True)
        head.setHighlightSections(False)
        head.setTextElideMode(Qt.ElideRight)
        head.setSortIndicatorShown(True)
        head.setSortIndicator(2, Qt.DescendingOrder)
        head.setSectionResizeMode(QHeaderView.Fixed)
        head.setSectionResizeMode(0, QHeaderView.Stretch)
        head.sortIndicatorChanged.connect(self._sort)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setColumnWidth(1, min(108, max(70, self.width() // 6)))
        self.setColumnWidth(2, min(118, max(78, self.width() // 6)))
        self.setColumnWidth(3, min(160, max(100, self.width() // 5)))
        height = self.viewport().height()
        self.verticalHeader().setDefaultSectionSize(max(24, height // max(1, round(height / 29))))

    def display(self, rows):
        self.rows = rows
        title = tr("活跃进程")
        description = tr("最多显示 20 个进程。CPU 占比按整机算力计算，内存为驻留内存。")
        self.setAccessibleName(title)
        self.setAccessibleDescription(description)
        self.setHorizontalHeaderLabels([f"{title}  ({len(rows)})", "PID", "CPU", tr("内存")])
        for i in range(4):
            header = self.horizontalHeaderItem(i)
            header.setToolTip(description)
            header.setTextAlignment(Qt.AlignVCenter | (Qt.AlignLeading if i == 0 else Qt.AlignCenter))
        position = self.verticalScrollBar().value()
        self._sort()
        self.verticalScrollBar().setValue(position)

    def _sort(self):
        head = self.horizontalHeader()
        column = head.sortIndicatorSection()
        present = [r for r in self.rows if r[column] is not None]
        present.sort(key=lambda r: r[column].casefold() if column == 0 else r[column],
                     reverse=head.sortIndicatorOrder() == Qt.DescendingOrder)
        rows = present + [r for r in self.rows if r[column] is None]
        old = self.item(self.currentRow(), 1)
        current = (old.text(), self.item(self.currentRow(), 0).text()) if old and old.isSelected() else None
        with QSignalBlocker(self):
            self.setRowCount(len(rows))
            self.clearSelection()
            for i, (name, pid, cpu, memory) in enumerate(rows):
                for j, text in enumerate((name, str(pid), quantity(cpu, "%"), quantity(memory, "B"))):
                    cell = self.item(i, j)
                    if cell is None:
                        cell = QTableWidgetItem()
                        if j:
                            cell.setTextAlignment(Qt.AlignCenter)
                        self.setItem(i, j, cell)
                    cell.setText(text)
                    cell.setToolTip(text)
                if (str(pid), name) == current:
                    self.setCurrentCell(i, max(0, self.currentColumn()))
                    self.selectRow(i)


class Page(QWidget):
    """Poll only the selected, visible and permitted source. Never overlap RPCs per role."""

    def __init__(self, hub, parent=None):
        super().__init__(parent)
        self.hub = hub
        self.role = hub.role
        self._source = None
        self._route = ""
        self._route_epoch = 0
        self._active = self._closed = self._pending = False
        self._cancelled = Event()
        self._jobs = set()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._fetch)
        self.samples = Samples()
        self.latency = None
        self.error = ""
        self.key, self.span = "cpu", 60
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(9)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(4)
        self.system = _Line(16, True)
        self.power = _Line(12, muted=True)
        self.route = _Line(13, True, trailing=True)
        self.updated = _Line(12, muted=True, trailing=True)
        for first, second, weight in ((self.system, self.power, 2), (self.route, self.updated, 1)):
            if first is self.route:
                toolbar.addSpacing(10)
            block = QVBoxLayout()
            block.setSpacing(2)
            block.addWidget(first)
            block.addWidget(second)
            toolbar.addLayout(block, weight)
        toolbar.addSpacing(6)
        # Native accessibility actions can toggle a control without a click.
        self.process_toggle = tool("queue", "", None)
        self.process_toggle.setCheckable(True)
        self.process_toggle.setChecked(True)
        self.process_toggle.toggled.connect(self._toggle_processes)
        self.pause = tool("pause", "", None)
        self.pause.setCheckable(True)
        self.pause.toggled.connect(self._pause)
        self.refresh = tool("refresh", "", self._fetch)
        toolbar.addWidget(self.process_toggle)
        toolbar.addWidget(self.pause)
        toolbar.addWidget(self.refresh)
        layout.addLayout(toolbar)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)
        self._build_message()
        self._build_monitor()
        self.refresh_language()
        hub.changed.connect(self._sync)

    def _build_message(self):
        self.message = QWidget()
        layout = QVBoxLayout(self.message)
        layout.setContentsMargins(36, 8, 36, 8)
        layout.setSpacing(12)
        layout.addStretch()
        self.glyph = _StatusGlyph()
        layout.addWidget(self.glyph, 0, Qt.AlignHCenter)
        self.notice = QLabel()
        self.notice.setTextFormat(Qt.PlainText)
        self.notice.setAlignment(Qt.AlignCenter)
        self.notice.setWordWrap(True)
        self.notice.setProperty("muted", True)
        layout.addWidget(self.notice)
        self.retry = QPushButton()
        self.retry.setCursor(Qt.PointingHandCursor)
        self.retry.clicked.connect(self._fetch)
        layout.addWidget(self.retry, 0, Qt.AlignHCenter)
        layout.addStretch()
        self.stack.addWidget(self.message)

    def _build_monitor(self):
        self.monitor = QWidget()
        body = QHBoxLayout(self.monitor)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(14)
        rail = QVBoxLayout()
        rail.setSpacing(3)
        self.group = QButtonGroup(self)
        self.buttons = {}
        for key in METRICS:
            button = self.buttons[key] = MetricButton(key)
            self.group.addButton(button)
            rail.addWidget(button, 1)
        self.buttons[self.key].setChecked(True)
        self.group.buttonToggled.connect(self._metric)
        card = QWidget()
        card.setMinimumWidth(166)
        card.setMaximumWidth(274)
        rail.setContentsMargins(0, 0, 0, 0)
        card.setLayout(rail)
        body.addWidget(card, 28)
        main = QVBoxLayout()
        main.setSpacing(8)
        bar = QHBoxLayout()
        self.heading = _Line(18, True)
        self.heading.setMinimumWidth(132)
        self.hardware = _Line(12, muted=True)
        title = QVBoxLayout()
        title.setSpacing(1)
        title.addWidget(self.heading)
        title.addWidget(self.hardware)
        bar.addLayout(title, 1)
        self.ranges = QTabBar()
        self.ranges.setDrawBase(False)
        self.ranges.setDocumentMode(True)
        self.ranges.setElideMode(Qt.ElideRight)
        self.ranges.setUsesScrollButtons(True)
        self.ranges.setExpanding(False)
        self.ranges.setCursor(Qt.PointingHandCursor)
        self.ranges.setFocusPolicy(Qt.StrongFocus)
        self.ranges.setFont(face(self, 13))
        for _ in RANGES:
            self.ranges.addTab("")
        self.ranges.currentChanged.connect(self._span)
        bar.addWidget(self.ranges)
        main.addLayout(bar)
        self.chart = Timeline()
        main.addWidget(self.chart, 5)
        self.readings = _Readings()
        main.addWidget(self.readings)
        main.addSpacing(4)
        self.processes = _Processes()
        self.no_processes = QLabel()
        self.no_processes.setTextFormat(Qt.PlainText)
        self.no_processes.setWordWrap(True)
        self.no_processes.setAlignment(Qt.AlignCenter)
        self.no_processes.setProperty("muted", True)
        main.addWidget(self.processes, 5)
        main.addWidget(self.no_processes, 2)
        body.addLayout(main, 72)
        self.stack.addWidget(self.monitor)

    def refresh_language(self):
        self.setAccessibleName(tr("资源监控"))
        for i, name in enumerate(RANGES.values()):
            self.ranges.setTabText(i, tr(name).replace("&", "&&"))
            self.ranges.setTabToolTip(i, tr(name))
            self.ranges.setAccessibleTabName(i, tr(name))
        self.ranges.setAccessibleName(tr("时间范围"))
        self.retry.setText(tr("重试"))
        self.no_processes.setText(tr("设备未提供进程信息"))
        self.refresh.setToolTip(tr("立即刷新"))
        self.refresh.setAccessibleName(self.refresh.toolTip())
        self._draw()

    def select(self, role):
        self.role = role or self.hub.role
        self._sync()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._closed:
            self._active = True
            if not self._sync() and not self.pause.isChecked():
                self._fetch()

    def hideEvent(self, event):
        self._active = False
        self._cancel()
        super().hideEvent(event)

    def _cancel(self):
        self._timer.stop()
        self._cancelled.set()
        self._cancelled = Event()
        self._pending = False

    def shutdown(self):
        self._closed = True
        self._active = False
        self._cancel()
        self.samples = Samples()
        self.latency = None
        self._draw()

    def _sync(self, *, from_reply=False):
        if self._closed:
            return False
        route = self.hub.route(self.role)
        if route in ("denied", "unsupported"):
            blocked = route
        elif not self.hub.roles().get(self.role) or route == "offline":
            blocked = "offline"
        elif "stats" not in self.hub.features(self.role):
            blocked = "denied"
        else:
            blocked = ""
        route = blocked or route
        switched = route != self._route
        if switched:
            # A peer can move between relay and direct transport without a
            # new grant. Keep its history, but discard the old route's timing.
            self._route, self.latency = route, None
            self._route_epoch += 1
        source = (self.role, self.hub.binding(self.role), blocked)
        if source == self._source:
            if self._active:
                self._header()
                if (switched and not from_reply and not blocked and self.error in _LINK_ERRORS
                        and self.role not in self._jobs and not self.pause.isChecked()):
                    self._timer.start(300)
            return False
        self._source = source
        self._cancel()
        with QSignalBlocker(self.pause):
            self.pause.setChecked(False)
        self.samples = Samples()
        self.error, self.latency = blocked, None
        self._draw()
        if not blocked:
            self._fetch()
        return True

    def _pause(self):
        self._cancel()
        self._header()
        if not self.pause.isChecked():
            self._fetch()

    def _toggle_processes(self):
        self._cancel()
        # Drop an in-flight reply as well as the rendered names. Turning the
        # table off means no process enumeration on subsequent snapshots.
        if self.samples.live:
            self.samples.live[-1]["processes"] = []
        self._draw()
        if not self.pause.isChecked():
            self._fetch()

    def _metric(self, button, checked):
        if not checked or button.key == self.key:
            return
        self.key = button.key
        self.chart.clear_cursor()
        self._chart()

    def _span(self, index):
        self.span = list(RANGES)[index]
        self.chart.clear_cursor()
        self._chart()
        if not self.pause.isChecked() and self.samples.request_size(self.span):
            self._fetch()

    def _fetch(self):
        if not self._active or self._closed or not self._source or self._source[2]:
            return
        role, binding, _ = self._source
        requested_route = self._route_epoch
        cancelled = self._cancelled
        self._timer.stop()
        if role in self._jobs:
            self._pending = True
            return
        self._jobs.add(role)
        self._pending = False
        self._header()
        count = self.samples.request_size(self.span)
        processes = self.process_toggle.isChecked()
        call = self.hub.call
        started = monotonic()

        def work():
            if cancelled.is_set():
                return None
            with pinned({role: binding}):
                before = monotonic()
                raw, _ = call(role, "stats.snapshot", {"processes": processes, "history": count})
                elapsed = monotonic() - before
            return snapshot(raw), elapsed

        def finish(result, code=""):
            self._jobs.discard(role)
            if self._closed or not self._active or self.role != role or self._sync(from_reply=True):
                return
            if cancelled.is_set():
                if self._pending:
                    self._fetch()
                return
            if result and result[0]:
                data, history = result[0]
                if not processes:
                    data["processes"] = []
                self.samples.add(data, history, count)
                self.latency = result[1] if self._route_epoch == requested_route else None
                self.error = ""
            elif self._route_epoch != requested_route and (code or "invalid") in _LINK_ERRORS:
                # A late transport failure says nothing about the replacement
                # route. Only retry for this same, still authorized source.
                if self._pending or not self.pause.isChecked():
                    self._fetch()
                else:
                    self._header()
                return
            else:
                self.samples = Samples()
                self.error = code or "invalid"
                self.latency = None
            self._draw()
            if self._pending and not self.error:
                self._fetch()
            elif not self.pause.isChecked() and self.error not in (
                    "denied", "unauthorized", "access", "unsupported", "invalid", "protocol"):
                delay = 6 if self.error else 2
                self._timer.start(max(300, round(1000 * (delay - (monotonic() - started)))))

        self.hub.submit(self, work, finish, lambda code: finish(None, code))

    def _header(self):
        row = self.samples.live[-1] if self.samples.live else {}
        route = self._route if not self._closed else "offline"
        paused = self.pause.isChecked()
        pending = self.role in self._jobs
        enabled = bool(self._source and not self._source[2] and not self._closed)
        self.retry.setEnabled(enabled and not pending)
        self.refresh.setEnabled(enabled and not pending)
        self.process_toggle.setEnabled(enabled)
        process_tip = tr("隐藏进程并停止请求进程信息") if self.process_toggle.isChecked() else tr("显示活跃进程")
        self.process_toggle.setToolTip(process_tip)
        self.process_toggle.setAccessibleName(process_tip)
        self.pause.setEnabled(enabled and (bool(row) or paused))
        self.pause.setIcon(icon("play" if paused else "pause"))
        self.pause.setToolTip(tr("恢复自动刷新") if paused else tr("暂停自动刷新"))
        self.pause.setAccessibleName(self.pause.toolTip())
        name = role_name(self.role)
        platform = row.get("os") or (tr("系统未知") if row else "")
        if platform.casefold().startswith(name.casefold()):
            name = ""
        self.system.display(" · ".join(s for s in (name, platform, row.get("arch")) if s))
        if row:
            self.power.display("   ·   ".join(filter(None, (tr("已运行 {}", uptime(row)), battery(row)))))
        else:
            last = self.hub.last_seen(self.role) if not self._closed else 0
            self.power.display(tr("上次在线 {}", stamp(last, "yyyy-MM-dd HH:mm:ss")) if last else DASH)
        if self.error in ("denied", "unauthorized", "access"):
            route = "denied"
        elif self.error in ("offline", "unsupported"):
            route = self.error
        elif route == "connected" and self.role == self.hub.role:
            route = "local"
        elif route == "server" and self.role == "server":
            route = "connected"
        link = tr(_ROUTES.get(route, "未知"))
        if self.latency is not None and route in ("direct", "relay", "https", "connected", "server"):
            elapsed = quantity(self.latency * 1000, "ms", 1)
            self.route.display(link + " · " + tr("请求 {}", elapsed),
                               tr("请求往返耗时，包含设备采集与传输时间。"), link + " · " + elapsed)
        else:
            self.route.display(link)
        if row:
            date = stamp(row["ts"])
            self.updated.display(tr("已暂停 · {}", date) if paused else tr("采样于 {}", date),
                                 tr("已暂停自动刷新，显示上次采样的本地时间。") if paused else
                                 tr("显示本地时间，每 2 秒自动刷新一次。"))
        else:
            self.updated.display(tr("正在读取…") if pending else DASH)

    def _draw(self):
        self._header()
        rows = list(self.samples.live)
        row = rows[-1] if rows else {}
        self.stack.setCurrentWidget(self.monitor if row else self.message)
        self.retry.setVisible(bool(self.error and self._source and not self._source[2]))
        self.glyph.name = {"denied": "shield", "offline": self.role, "": "effort"}.get(self.error, "alert")
        self.glyph.update()
        self.notice.setText(error_text(self.error) if self.error else tr("正在读取设备数据…"))
        for key, button in self.buttons.items():
            if key in ("frequency", "battery"):
                fields = [name for name, _, _ in METRICS[key][2]]
                available = any(name in item for item in rows for name in fields) or any(
                    name in item for item in self.samples.archive.values() for name in fields)
                button.setVisible(available)
                if not available and key == self.key:
                    self.key = "cpu"
                    self.buttons["cpu"].setChecked(True)
                    self.chart.clear_cursor()
            button.display(rows)
        self._chart()
        requested = self.process_toggle.isChecked()
        processes = row.get("processes", []) if requested else []
        self.processes.display(processes)
        self.processes.setVisible(bool(processes))
        self.no_processes.setVisible(requested and not processes)

    def _chart(self):
        row = self.samples.live[-1] if self.samples.live else {}
        self.heading.display(tr(METRICS[self.key][0]))
        descriptions = {
            "cpu": row.get("cpu_name") or DASH, "gpu": gpu_name(row),
            "disk": tr("所有磁盘的读写速度"),
            "network": tr("设备收发速度"),
            "memory": tr("物理内存使用率"),
            "temp": tr("设备报告的传感器读数"),
            "frequency": tr("设备报告的 CPU 和 GPU 频率"),
            "battery": tr("电池剩余电量"),
        }
        self.hardware.display(descriptions[self.key], sensor_hint(self.key, row))
        self.chart.display(self.key, self.samples.window(self.span), self.span)
        self.readings.display(self.key, row)
