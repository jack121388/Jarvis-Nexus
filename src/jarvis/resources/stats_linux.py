"""Unprivileged Linux counters. No shell, SMART passthrough or proc command lines."""

from __future__ import annotations

import os
from pathlib import Path
import platform
import re

from .stats_common import Nvidia, Probe, Process, worst_health


def _text(path, limit=4096):
    try:
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            return stream.read(limit).strip()
    except OSError:
        return ""


def _int(path):
    try:
        return int(_text(path), 0)
    except ValueError:
        return None


def _average(values):
    values = [v for v in values if v is not None and v > 0]
    return sum(values) / len(values) if values else None


def _temperatures(directory):
    for node in directory.glob("temp[0-9]*_input"):
        value = _int(node)
        if value is not None and 0 < value < 200000:
            label = _text(node.with_name(node.name.replace("_input", "_label")))
            yield label.lower(), value / 1000


class Linux(Probe):
    readers = ("_cpu", "_memory", "_disk", "_network", "_temperatures", "_gpu", "_power", "_uptime")

    def __init__(self, proc=Path("/proc"), sysfs=Path("/sys")):
        super().__init__()
        self.proc, self.sys = proc, sysfs
        try:
            distro = platform.freedesktop_os_release().get("PRETTY_NAME")
        except (AttributeError, OSError, ValueError):
            distro = None
        if distro:
            self.info["os"] = f"{distro} ({self.info['os']})"
        self.ticks = os.sysconf("SC_CLK_TCK")
        self.page = os.sysconf("SC_PAGE_SIZE")
        self.nvidia = Nvidia.available()

    def _cpu(self, out):
        row = _text(self.proc / "stat").splitlines()[0].split()
        if row[0] == "cpu" and len(row) >= 5:
            # guest/guest_nice are already included in user/nice.
            ticks = [int(x) for x in row[1:9]]
            total = sum(ticks)
            out["cpu_ticks"] = total - sum(ticks[3:5]), total
        info = _text(self.proc / "cpuinfo", 2**20)
        clocks = []
        for line in info.splitlines():
            key, _, value = line.partition(":")
            key, value = key.strip(), value.strip()
            if key in ("model name", "Hardware", "Processor"):
                out.setdefault("cpu_name", value)
            elif key == "cpu MHz":
                clocks.append(float(value))
        if not out.get("cpu_name"):
            out["cpu_name"] = _text(self.sys / "devices/soc0/machine")
        if clocks:
            out["cpu_mhz"] = _average(clocks)
        else:
            folder = self.sys / "devices/system/cpu/cpufreq"
            khz = _average(_int(file) for file in folder.glob("policy*/scaling_cur_freq"))
            if khz:
                out["cpu_mhz"] = khz / 1000

    def _uptime(self, out):
        out["uptime_s"] = float(_text(self.proc / "uptime").split()[0])

    def _memory(self, out):
        stats = {}
        for line in _text(self.proc / "meminfo", 65536).splitlines():
            key, _, value = line.partition(":")
            if key in ("MemTotal", "MemAvailable"):
                stats[key] = int(value.split()[0]) * 1024
        out["mem_total"] = stats["MemTotal"]
        out["mem_used"] = stats["MemTotal"] - stats["MemAvailable"]

    def _devices(self):
        # Whole leaf disks only. For md, LVM or dm-crypt the backing disks
        # already account for those bytes. Partitions aren't in /sys/block.
        for node in (self.sys / "block").iterdir():
            if node.name.startswith(("loop", "ram", "zram", "dm-", "md", "sr", "fd")):
                continue
            if not any((node / "slaves").glob("*")):
                yield node

    def _disk(self, out):
        devices = {node.name for node in self._devices()}
        counts = {}
        for line in _text(self.proc / "diskstats", 2**20).splitlines():
            values = line.split()
            if len(values) >= 10 and values[2] in devices:
                # Kernel diskstats always reports 512-byte sectors.
                counts[tuple(values[:3])] = int(values[5]) * 512, int(values[9]) * 512
        out["disk_counts"] = counts

    def health(self):
        statuses = []
        for node in self._devices():
            # eMMC EXT_CSD pre-EOL. A disk merely being online is not evidence
            # of good health. Most kernels do not expose SMART to this user.
            code = _int(node / "device/pre_eol_info")
            statuses.append({1: "ok", 2: "warning", 3: "critical"}.get(code))
        return worst_health(statuses)

    def _network(self, out):
        interfaces, hardware = {}, {}
        for line in _text(self.proc / "net/dev", 2**20).splitlines():
            name, sep, rest = line.partition(":")
            name, columns = name.strip(), rest.split()
            if not sep or name == "lo" or len(columns) < 16:
                continue
            counters = int(columns[8]), int(columns[0])
            interfaces[name] = counters
            if (self.sys / "class/net" / name / "device").exists():
                hardware[name] = counters
        out["net_counts"] = hardware or interfaces

    def _temperatures(self, out):
        cpu, board = [], []
        for sensor in (self.sys / "class/hwmon").glob("hwmon*"):
            name = _text(sensor / "name").lower()
            if name in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "cpu-thermal", "x86_pkg_temp"):
                cpu.extend(v for _, v in _temperatures(sensor))
            elif name in ("acpitz", "acpi_thermal"):
                board.extend(v for _, v in _temperatures(sensor))
            elif name not in ("nvme", "amdgpu", "nouveau"):
                for label, value in _temperatures(sensor):
                    if label in ("system", "motherboard", "mainboard"):
                        board.append(value)
                    elif label in ("cpu", "cpu package"):
                        cpu.append(value)
        for zone in (self.sys / "class/thermal").glob("thermal_zone*"):
            name = _text(zone / "type").lower()
            value = _int(zone / "temp")
            if value is not None and 0 < value < 200000:
                if name.startswith(("cpu", "x86_pkg_temp", "soc_thermal", "soc-thermal")):
                    cpu.append(value / 1000)
                elif name.startswith(("acpitz", "board", "system")):
                    board.append(value / 1000)
        out.update(cpu_temp_c=max(cpu, default=None), system_temp_c=max(board, default=None))

    def _gpu(self, out):
        if self.nvidia:
            self.nvidia.read(out)
            if out.get("gpu_name") or "gpu_pct" in out:
                return
        choices = []
        for card in (self.sys / "class/drm").glob("card[0-9]*"):
            if not re.fullmatch(r"card\d+", card.name):
                continue
            node = card / "device"
            name = _text(node / "product_name")
            vendor = _int(node / "vendor")
            product = _int(node / "device")
            if not name and vendor is not None and product is not None:
                make = {0x10de: "NVIDIA", 0x1002: "AMD", 0x8086: "Intel"}.get(vendor, f"{vendor:04x}")
                name = f"{make} 0x{product:04x}"
            temps = [v for sensor in node.glob("hwmon/hwmon*") for _, v in _temperatures(sensor)]
            reading = dict(gpu_name=name, gpu_pct=_int(node / "gpu_busy_percent"),
                           vram_used=_int(node / "mem_info_vram_used"),
                           vram_total=_int(node / "mem_info_vram_total"),
                           gpu_temp_c=max(temps, default=None))
            choices.append(reading)
        if choices:
            out.update(max(choices, key=lambda a: (a["gpu_pct"] is not None, a["vram_total"] or 0)))

    def _power(self, out):
        external = []
        for supply in sorted((self.sys / "class/power_supply").glob("*")):
            if _text(supply / "scope") == "Device":
                continue
            kind = _text(supply / "type")
            if kind == "Battery" and "battery_pct" not in out and _int(supply / "present") != 0:
                out["battery_pct"] = _int(supply / "capacity")
                state = _text(supply / "status")
                if state in ("Charging", "Discharging", "Full", "Not charging"):
                    out["battery_charging"] = state == "Charging"
            elif kind == "Mains" or kind.startswith("USB"):
                value = _int(supply / "online")
                if value in (0, 1):
                    external.append(bool(value))
        if external:
            out["ac_power"] = any(external)

    def processes(self):
        for folder in self.proc.iterdir():
            if not folder.name.isdigit():
                continue
            line = _text(folder / "stat")
            name, sep, tail = line.rpartition(")")
            fields = tail.split()
            if not sep or len(fields) < 22:
                continue
            try:
                # comm can itself contain spaces and ')' characters.
                yield Process(int(folder.name), name.partition("(")[2], int(fields[19]),
                              (int(fields[11]) + int(fields[12])) / self.ticks,
                              int(fields[21]) * self.page)
            except ValueError:
                continue

    def close(self):
        if self.nvidia:
            self.nvidia.close()
