"""Safe, translatable placement diagnostics. The desktop does not invent measurements."""
from __future__ import annotations

import re

from ..i18n import tr
from ..tasks._center_view import STATES, device, stamp, state


ROLES = ("server", "windows", "mac")
PROFILES = {
    "compute": "普通计算", "gpu": "GPU 计算", "cuda": "CUDA 计算", "ios": "iOS 开发",
    "long": "长时间任务", "large": "处理大文件", "build": "软件构建", "health": "设备健康检查",
}
ENVIRONMENTS = {
    "": "不限工具", "run_python": "Python", "build_cmake": "CMake", "build_node": "Node.js",
    "build_xcode": "Xcode", "build_msbuild": "MSBuild", "build_dotnet": ".NET", "build_rust": "Rust",
    "build_flutter": "Flutter", "build_go": "Go", "compile_swift": "Swift", "compile_java": "Java",
    "compile_cpp": "C++", "compile_c": "C", "compile_cuda": "CUDA · nvcc",
    "render_blender": "Blender", "transcode_media": "FFmpeg",
}
ROUTES = {
    "local": "服务器本地", "direct": "直连", "relay": "中继", "connected": "已连接",
    "offline": "离线", "unbound": "未绑定", "denied": "未授权", "unsupported": "不可用",
    "changed": "设备已变更",
}
REASONS = {
    "": "符合条件", **ROUTES, "need_gpu": "未检测到 GPU", "need_nvidia": "未检测到可用的 NVIDIA 显卡",
    "need_mac": "需要运行 macOS 的 Mac", "need_build": "未检测到构建工具",
    "need_tool": "未检测到所需工具", "need_source": "请指定文件所在设备",
    "no_stats": "未取得监控数据", "unverified": "设备能力尚未确认", "other": "已指定其他设备",
    "other_source": "数据在另一台设备，传输需要单独授权",
    "source_only": "文件位于另一台设备",
}
CODES = {
    "manual": "已手动指定目标，自动调度不会改选其他设备。", "specified": "按指令中明确指定的设备选择。",
    "gpu": "已检测到图形设备，优先比较 GPU 负载。", "cuda": "已检测到 NVIDIA 显卡，运行前仍需核对驱动和 CUDA 环境。",
    "ios": "已在 Mac 上检测到 Xcode 构建工具。", "linux": "长时间任务优先使用 Linux。",
    "build": "优先选择具备所需构建环境的设备。", "only": "只有一台设备符合条件。",
    "load": "综合 CPU、内存占用和待处理任务数选择。", "locality": "优先在文件所在设备处理，减少跨设备传输。",
    "unmatched": "没有符合条件的在线设备，请核对下方的检测结果。", "partial": "负载数据不完整，按可用指标和任务数选择。",
    "required": "任务需要这台设备，连接后将核对所需环境。",
}
_SYSTEM = {"linux": "Linux", "macos": "macOS", "windows": "Windows"}
_VENDOR = {"apple": "Apple", "intel": "Intel", "amd": "AMD", "nvidia": "NVIDIA"}
_RECIPES = {"python-build": "Python 构建", "python-test": "Python 测试",
            "cmake-build": "CMake 构建", "cmake-test": "CMake 测试"}
_ID = re.compile("[a-f0-9]{32}")
_TOKEN = re.compile("[a-zA-Z0-9+_.-]{1,32}")


def _num(value, limit=2**63):
    return type(value) in (float, int) and 0 <= value <= limit


def _known(value, table):
    return isinstance(value, str) and value in table


def _list(items, allowed=None):
    return (isinstance(items, list) and len(items) <= 256
            and all(isinstance(v, str) and _TOKEN.fullmatch(v)
                    and (allowed is None or v in allowed) for v in items))


def _choice(item):
    return (isinstance(item, dict) and item.get("role") in ("", *ROLES)
            and _known(item.get("code"), CODES) and _known(item.get("warning"), REASONS))


def _candidate(item):
    return (isinstance(item, dict) and item.get("role") in ROLES
            and _known(item.get("route"), ROUTES) and _known(item.get("reason"), REASONS)
            and ("preferred" not in item or item["preferred"] is True)
            and ("ramIssue" not in item or _ram_issue(item["ramIssue"]))
            and (item.get("probeMs") is None or _num(item["probeMs"], 8000))
            and (item.get("jobs") is None or _num(item["jobs"])))


def _ram_issue(issue):
    return (isinstance(issue, dict) and issue.keys() == {"free", "required", "available"}
            and type(issue["free"]) is bool and type(issue["required"]) is int
            and 0 < issue["required"] < 2**63
            and (issue["available"] is None or _num(issue["available"], issue["required"] - 1)))


def _valid_device(item):
    if not _candidate(item):
        return False
    stats, caps, recipes = (item.get(k) for k in ("stats", "inventory", "recipes"))
    if stats is not None and not (
            isinstance(stats, dict) and _num(item.get("statsAge"), 120)
            and all(v is None or _num(v, 100 if k.endswith("_pct") else 2**63)
                    for k, v in stats.items() if isinstance(k, str))):
        return False
    if caps is not None and not (
            isinstance(caps, dict) and _known(caps.get("os"), _SYSTEM)
            and _list(caps.get("vendors"), _VENDOR) and _num(item.get("inventoryAge"), 120)
            and type(caps.get("partial")) is bool and type(caps.get("gpu")) is bool
            and all(caps.get(k) is None or _num(caps[k])
                    for k in ("maxVram", "maxNvidiaVram", "mem_total", "cpu_count"))
            and all(_list(caps.get(k)) for k in ("tools", "languages", "builds", "software", "tasks"))):
        return False
    return recipes is None or isinstance(recipes, dict) and all(
        _list(recipes.get(k), _RECIPES) for k in ("available", "approved"))


def _job(item):
    if not (_choice(item) and _known(item.get("status"), STATES)
            and _known(item.get("profile"), (*PROFILES, "manual"))
            and _known(item.get("environment"), ENVIRONMENTS)
            and _num(item.get("at"), 2**35) and isinstance(item.get("task"), str)
            and _ID.fullmatch(item["task"])):
        return False
    evidence = item.get("evidence")
    return (isinstance(evidence, list) and len(evidence) <= 3
            and all(_candidate(row) and all(row.get(key) is None or _num(row[key], 100)
                    for key in ("cpu", "gpu", "memory", "vram")) for row in evidence))


def valid(value):
    if not (isinstance(value, dict) and _choice(value.get("decision")) and _num(value.get("now"), 2**35)):
        return False
    devices, recent = value.get("devices"), value.get("recent")
    return (isinstance(devices, list) and len(devices) == 3 and all(map(_valid_device, devices))
            and {item["role"] for item in devices} == set(ROLES)
            and isinstance(recent, list) and len(recent) <= 10 and all(map(_job, recent)))


def _percent(value):
    return f"{value:.0f}%" if value is not None else "—"


def _capacity(value):
    return f"{value / 1024**3:.1f} GiB"


def _usage(cpu, gpu, memory, jobs, probe_ms=None, vram=None):
    values = ["CPU " + _percent(cpu), "GPU " + _percent(gpu), tr("内存 {}", _percent(memory))]
    if vram is not None:
        values.append(tr("显存") + " " + _percent(vram))
    if jobs is not None:
        values.append(tr("{} 个待处理任务", int(jobs)))
    if probe_ms is not None:
        values.append(tr("状态探测 {} 毫秒", round(probe_ms)))
    return "  ·  ".join(values)


def outcome(decision):
    # Historical rows share the same codes across releases. Only mention
    # measurements actually recorded for an eligible candidate at the time.
    eligible = [row for row in decision.get("evidence", ()) if not row.get("reason")]
    code = decision["code"]
    if code == "load" and any(row.get("probeMs") is not None for row in eligible):
        text = tr("综合 CPU、内存占用、待处理任务数和状态探测耗时选择。")
    elif code == "gpu" and any(row.get("vram") is not None for row in eligible):
        text = tr("已检测到图形设备，优先比较 GPU 负载和显存占用。")
    else:
        text = tr(CODES[code])
    if decision["warning"]:
        text += " " + tr(REASONS[decision["warning"]])
    return text


def _reason(row):
    if row.get("ramIssue"):
        issue = row["ramIssue"]
        needed, available = issue["required"], issue["available"]
        if available is None:
            return tr("设备能力尚未确认") + " · " + tr("内存") + " ≥ " + _capacity(needed)
        label = tr("可用内存不足") if issue["free"] else tr("内存")
        if _capacity(available) == _capacity(needed):
            return f"{label} {available:,} B < {needed:,} B"
        return label + " " + _capacity(available) + " < " + _capacity(needed)
    if row["reason"] == "need_gpu" and "probeMs" in row:
        return tr("未检测到满足任务要求的 GPU")
    return tr(REASONS[row["reason"]])


def summary(row, selected):
    role = row["role"]
    parts = [device(role), tr(ROUTES[row["route"]])]
    if selected == role:
        parts.append(tr("选定目标"))
    if row["reason"] != row["route"]:
        parts.append(_reason(row))
    stats = row.get("stats") or {}
    load = _usage(stats.get("cpu_pct"), stats.get("gpu_pct"), stats.get("mem_pct"),
                  row.get("jobs"), row.get("probeMs"), stats.get("vram_pct"))
    if stats:
        load += "  ·  " + tr("{} 秒前读取", row["statsAge"])
    return "  ·  ".join(parts), load


def inventory(row):
    stats, caps = row.get("stats") or {}, row.get("inventory") or {}
    parts = []
    if row.get("probeMs") is not None:
        parts.append(tr("状态探测耗时包含设备采样和通信时间。"))
    if caps:
        system = [_SYSTEM[caps["os"]]]
        if caps.get("cpu_count"):
            system.append(tr("{} 个逻辑处理器", int(caps["cpu_count"])))
        if caps.get("mem_total"):
            system.append(tr("内存 {}", _capacity(caps["mem_total"])))
        if caps.get("vendors"):
            system.append("GPU " + " / ".join(_VENDOR[v] for v in caps["vendors"]))
        if caps.get("maxVram"):
            system.append(tr("单卡最大显存 {}", _capacity(caps["maxVram"])))
        if caps.get("maxNvidiaVram") and caps["maxNvidiaVram"] != caps.get("maxVram"):
            system.append(tr("NVIDIA 单卡最大显存 {}", _capacity(caps["maxNvidiaVram"])))
        if stats.get("disk_free") is not None:
            system.append(tr("可用磁盘空间 {}", _capacity(stats["disk_free"])))
        parts.append("  ·  ".join(system))
        for key, title in (("languages", "语言"), ("builds", "构建工具"), ("software", "软件"),
                           ("tools", "命令行工具")):
            if caps.get(key):
                parts.append(tr(title) + "  ·  " + " / ".join(caps[key]))
        parts.append(tr("设备清单于 {} 秒前读取", row["inventoryAge"])
                     + ("  ·  " + tr("仅检测到部分信息") if caps["partial"] else ""))
    else:
        parts.append(tr("暂无设备清单"))
    if stats.get("vram_free") is not None:
        parts.append(tr("采样显卡的可用显存 {}", _capacity(stats["vram_free"])))
    recipes = row.get("recipes")
    if recipes:
        for key, title in (("available", "可用配方"), ("approved", "已有本机授权的配方")):
            items = " / ".join(tr(_RECIPES[name]) for name in recipes[key])
            parts.append(tr(title) + "  ·  " + (items or tr("无")))
    return "\n".join(parts)


def history(item):
    profile = tr("手动指定") if item["profile"] == "manual" else tr(PROFILES[item["profile"]])
    if item["environment"]:
        profile += " · " + tr(ENVIRONMENTS[item["environment"]])
    location = device(item["role"]) if item["role"] else tr("未分配")
    title = "  ·  ".join((stamp(item["at"]), profile, location, state(item["status"])[0]))
    evidence = [outcome(item)]
    for row in item["evidence"]:
        note = _reason(row) if row["reason"] else _usage(
            row.get("cpu"), row.get("gpu"), row.get("memory"), row.get("jobs"),
            row.get("probeMs"), row.get("vram"))
        if row.get("preferred"):
            note = tr("首选设备") + "  ·  " + note
        evidence.append(device(row["role"]) + "  ·  " + note)
    return title, "\n".join(evidence)
