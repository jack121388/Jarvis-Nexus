"""Classify clear work requests and rank only verified, eligible endpoints."""
from __future__ import annotations

from dataclasses import dataclass
import re

from ._dispatch_registry import CONNECTED, ROLES


PROFILES = ("compute", "gpu", "cuda", "ios", "long", "large", "build", "health")
# Fixed capability identifiers, never commands. More specific matches come first.
_BUILD = {
    "build_xcode": r"xcode|(?<![a-z])ios(?![a-z])|swiftui|iphone|ipad",
    "build_cmake": r"cmake",
    "build_msbuild": r"msbuild|visual studio(?! code)|\.sln",
    "build_dotnet": r"dotnet|\.net|c#",
    "build_rust": r"rust|cargo",
    "build_flutter": r"flutter",
    "build_node": r"node(?:\.js)?|npm|pnpm|yarn|javascript|typescript|vue|react",
    "build_go": r"(?<![a-z])go(?:lang)?(?![a-z])",
    "compile_swift": r"swift",
    "compile_java": r"java|javac|maven|gradle",
    "compile_cpp": r"c\+\+|cpp|g\+\+|clang\+\+",
    "compile_c": r"gcc|clang|(?<![a-z])c语言",
    "run_python": r"python|pytest|\.py\b",
}
ENVIRONMENTS = ("", *_BUILD, "compile_cuda", "render_blender", "transcode_media")
_EXECUTE = re.compile(
    r"运行|执行|计算|编译|构建|打包|测试|开发|渲染|分析|转码|压缩|处理|校验|训练|推理|跑|部署|生成|仿真|模拟|批量|用.{0,12}做"
    r"|(?<![a-z])(?:run|build|test|train|compile|benchmark|process|render|simulate|compute|calculate|"
    r"transcode|compress|analy[sz]e|package|develop|deploy|execute|inference)(?![a-z])"
)
_EXPLAIN = re.compile(
    r"不要(?:去|实际|真的)?(?:运行|执行|用|使用|构建|编译)|别(?:运行|执行|用)|无需|不需要|"
    r"解释|比较|对比|怎么|如何|教程|示例|能否|是什么|为什么|写方案|写文档|调度规则|工作流|只(?:给|写|做|问|要)|"
    r"(?<![a-z])(?:explain|compare|why|how|what|workflow|example|without|avoid|don't|do not|never|dry[ -]run)(?![a-z])"
)
_BIG = re.compile(r"大文件|大型文件|海量数据|大数据集|\d\s*(?:gib|gb|tib|tb)|large (?:files?|datasets?)|big files?")
_LONG = re.compile(r"长时间|长任务|长时任务|长跑|耗时|通宵|过夜|整夜|持续运行|后台常驻|\d{1,5}\s*(?:小时|hours?)|long[- ]running|overnight")
_LOCATIONS = {
    "windows": r"windows|win(?:10|11)|电脑\s*w(?![a-z])|(?<![a-z])[a-z]:[\\/]",
    "mac": r"(?<![a-z])mac(?:os|book)?(?![a-z])|电脑\s*m(?![a-z])|/users/|/volumes/",
    "server": r"服务器|当前项目|(?<![a-z])server(?![a-z])|/home/|/srv/|/var/lib/",
}
_USE = r"(?:在|用|通过|选择|交给|交由|指定|(?:on|using|use)\s+)\s*(?:我的|这台|the |my )?\s*(?:{})"


@dataclass(frozen=True)
class Intent:
    profile: str
    environment: str = ""
    source: str = ""
    fixed: str = ""
    long: bool = False


def classify(turn, origin):
    """Never forward a user's prose, path, attachment name or executable to the registry."""
    text = turn.get("text", "")
    if not isinstance(text, str) or len(text) > 4096 or turn.get("collaboration") == "plan":
        return None
    text = text.casefold()
    if _EXPLAIN.search(text) or not _EXECUTE.search(text):
        return None
    locations = {role for role, pattern in _LOCATIONS.items() if re.search(pattern, text)}
    if origin in ("windows", "mac"):
        if re.search(r"本机|这台电脑|我这边|this computer|this machine", text):
            locations.add(origin)
        if "另一台电脑" in text:
            locations.add("mac" if origin == "windows" else "windows")
    if len(locations) > 1:
        return None  # A cross-device transfer has no single compute destination.
    location = next(iter(locations), "")
    fixed = ""
    if location and (re.search(_USE.format(_LOCATIONS[location]), text)
                     or re.search(r"(?:在|用|选择)(?:本机|这台电脑|我这边|另一台电脑)", text)):
        fixed = location
    uploads = sum(item["size"] for item in turn.get("files", ()) if isinstance(item, dict)
                  and type(item.get("size")) is int and item["size"] > 0)
    large = bool(_BIG.search(text)) or uploads >= 8 * 1024**2
    source = "server" if uploads or "上传的附件" in text else location
    long = bool(_LONG.search(text))
    build = bool(re.search(r"编译|构建|开发|打包|build|compile|develop|package", text))
    env = next((key for key, pattern in _BUILD.items() if re.search(pattern, text)), "")
    if "blender" in text or "ffmpeg" in text:
        env = "render_blender" if "blender" in text else "transcode_media"
    if "cuda" in text or "nvcc" in text:
        profile = "cuda"
        if build or "nvcc" in text:
            env = "compile_cuda"
    elif env == "build_xcode":
        profile = "ios"
    elif re.search(r"gpu|显卡|图形加速|图形处理器", text):
        profile = "gpu"
    elif large:
        profile, env = "large", ""
    elif build or env in ("render_blender", "transcode_media") or env and re.search(r"测试|运行|执行|test|run", text):
        profile = "build"
    elif long:
        profile = "long"
    elif re.search(r"计算|运算|数值|矩阵|仿真|模拟|批量|benchmark|compute|calculate|simulate", text):
        profile = "compute"
    elif fixed:
        profile = "compute"
    else:
        return None
    return Intent(profile, env if profile in ("cuda", "gpu", "ios", "build") else "",
                  source, fixed, long)


def _eligibility(item, intent):
    role, route = item["role"], item["route"]
    caps, stats = item.get("inventory") or {}, item.get("stats") or {}
    if route not in CONNECTED:
        return route
    if intent.fixed and role != intent.fixed:
        return "other"
    if intent.profile == "health":
        return "" if any(stats.get(k) is not None for k in ("cpu_pct", "mem_pct", "disk_pct")) else "no_stats"
    if not caps and (intent.environment or intent.profile in ("cuda", "build", "ios")):
        return "unverified"
    if not stats and not caps:
        return "unverified"
    if intent.profile == "ios" and (role != "mac" or caps.get("os") != "macos"):
        return "need_mac"
    if intent.profile == "cuda" and (role == "mac" or caps.get("os") not in ("windows", "linux")
                                     or "nvidia" not in caps.get("vendors", ())):
        return "need_nvidia"
    if intent.profile == "gpu" and not (caps.get("gpu") or stats.get("vram_total") or stats.get("gpu_pct") is not None):
        return "need_gpu"
    if intent.profile == "large" and not intent.source:
        return "need_source"
    if intent.profile == "large" and role != intent.source:
        return "source_only"
    if intent.profile == "build" and not intent.environment:
        if not caps.get("builds"):
            return "need_build"
    if intent.environment and intent.environment not in caps.get("tasks", ()):
        return "need_tool"
    return ""


def _load(item, gpu):
    """A ranking cost only. Never expose a synthetic utilization percentage."""
    stats = item.get("stats") or {}
    cpu, memory = stats.get("cpu_pct"), stats.get("mem_pct")
    effort = [(cpu, 3), (memory, 1)]
    if gpu:
        effort.append((stats.get("gpu_pct"), 5))
    known = [(number, weight) for number, weight in effort if number is not None]
    pressure = sum(n * w for n, w in known) / sum(w for _, w in known) if known else 0
    slots = stats.get("cpu_count") or (item.get("inventory") or {}).get("cpu_count")
    jobs = item.get("jobs")
    if slots and jobs is not None:
        pressure += 25 * min(1., jobs / slots)
    return ((gpu and stats.get("gpu_pct") is None), cpu is None, not known,
            pressure, jobs is None, jobs or 0)


def _rank(item, intent):
    caps = item.get("inventory") or {}
    remote_data = bool(intent.source and item["role"] != intent.source)
    non_linux = (intent.long or intent.profile == "long") and caps.get("os") != "linux"
    gpu = intent.profile in ("gpu", "cuda")
    vram = (item.get("stats") or {}).get("vram_free") if gpu else None
    return (remote_data, non_linux, *_load(item, gpu), vram is None, -(vram or 0),
            ROLES.index(item["role"]))


def decide(rows, intent, target="auto"):
    """Annotate the given snapshot. Explicit targets are never substituted."""
    candidates = []
    for item in rows:
        item["reason"] = _eligibility(item, intent)
        if not item["reason"]:
            candidates.append(item)
    if target in ROLES:
        preferred = next(item for item in rows if item["role"] == target)
        return dict(role=target, code="manual", warning=preferred["reason"])
    if not candidates:
        return dict(role="", code="unmatched", warning="")
    winner = min(candidates, key=lambda item: _rank(item, intent))
    role = winner["role"]
    if intent.fixed:
        code = "specified"
    elif intent.source == role:
        code = "locality"
    elif (intent.long or intent.profile == "long") and (winner.get("inventory") or {}).get("os") == "linux":
        code = "linux"
    elif intent.profile in ("cuda", "gpu", "ios", "build"):
        code = intent.profile
    elif len(candidates) == 1:
        code = "only"
    elif (winner.get("stats") or {}).get("cpu_pct") is None:
        code = "partial"
    else:
        code = "load"
    warning = "other_source" if intent.source and role != intent.source else ""
    return dict(role=role, code=code, warning=warning)
