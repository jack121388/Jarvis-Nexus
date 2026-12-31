"""Classify clear work requests and rank only verified, eligible endpoints."""
from __future__ import annotations

from dataclasses import dataclass
import re

from . import _placement_memory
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
    r"(?:不要|请勿|别|不能|禁止|避免|不必|不想|不)\s*(?:去|实际|真的)?"
    r"(?:在|用|选择|交给|指定|运行|执行|使用|构建|编译|部署|切换|启用)|无需|不需要|"
    r"解释|比较|对比|怎么|如何|教程|示例|能否|是什么|为什么|写方案|写文档|调度规则|工作流|只(?:给|写|做|问|要)|"
    r"(?<![a-z])(?:explain|compare|why|how|what|workflow|example|without|avoid|don['’]t|not|never|except|dry[ -]run)(?![a-z])"
)
_BIG = re.compile(r"大文件|大型文件|海量数据|大数据集|\d\s*(?:gib|gb|tib|tb)(?![a-z])|large (?:files?|datasets?)|big files?")
_LONG = re.compile(r"长时间|长任务|长时任务|长跑|耗时|通宵|过夜|整夜|持续运行|后台常驻|\d{1,5}\s*(?:小时|hours?)|long[- ]running|overnight")
_PATH = re.compile(
    r"(?<![a-z0-9_./\\-])(?:(?P<windows>[a-z]:[\\/])|(?P<mac>/users/|/volumes/)"
    r"|(?P<server>/home/|/srv/|/var/lib/))[a-z0-9_./\\~@+%-]*"
)
_LOCATIONS = {
    "windows": r"(?<![a-z])(?:windows|win(?:10|11))(?![a-z])|电脑\s*w(?![a-z])",
    "mac": r"(?<![a-z])mac(?:os|book)?(?![a-z])|电脑\s*m(?![a-z])",
    "server": r"服务器|当前项目|(?<![a-z])server(?![a-z])",
}
_USE = r"(?:在|用|通过|选择|交给|交由|指定|放到|(?<![a-z])(?:on|using|use)\s)\s*(?:(?:我的|这台|the |my )\s*)?(?:{})"
_HERE = r"本机|这台电脑|我这边|this computer|this machine"
_OTHER = r"另一台电脑|(?:the )?other computer"


@dataclass(frozen=True)
class Intent:
    profile: str
    environment: str = ""
    source: str = ""
    fixed: str = ""
    long: bool = False
    local_only: bool = False
    min_vram: int = 0
    min_free_vram: int = 0
    min_ram: int = 0
    min_free_ram: int = 0
    preferred: str = ""

    @property
    def memory_required(self):
        return bool(self.min_ram or self.min_free_ram or self.min_vram or self.min_free_vram)

    @property
    def requires_source(self):
        return self.profile == "large" or self.local_only

    @property
    def required_role(self):
        if self.fixed:
            return self.fixed
        if self.profile == "ios":
            return "mac"
        return self.source if self.requires_source else ""


def _uploads(turn):
    files = turn.get("files")
    if type(files) not in (tuple, list):
        return 0
    return sum(item["size"] for item in files if type(item) is dict
               and type(item.get("size")) is int and item["size"] > 0)


def _requirements(text, uploads):
    data, limits = _placement_memory.requirements(text)
    return uploads >= 8 * 1024**2 or bool(_BIG.search(data)), limits


def _command(text):
    paths = set()

    def strip_path(match):
        # A folder called "example", "server" or "gpu" is not an instruction.
        paths.add(match.lastgroup)
        return next((" " + ext + " " for ext in (".py", ".sln") if match[0].endswith(ext)), " ")

    return _PATH.sub(strip_path, text.casefold()), paths


def constraints(turn, *, system=False):
    """Rebuild compound constraints from an immutable turn, including queued jobs."""
    text = turn.get("text", "")
    if not isinstance(text, str) or len(text) > 4096:
        return {}
    text, paths = _command(text)
    large, limits = _requirements(text, _uploads(turn))
    if not system:
        # Keep the original pre-2.13 snapshot shape for legacy readers.
        return dict(local_only=bool(paths) or large, min_vram=limits["min_vram"],
                    min_free_vram=limits["min_free_vram"])
    return dict(local_only=bool(paths) or large, **limits)


def classify(turn, origin, *, preferred=""):
    """Never forward a user's prose, path, attachment name or executable to the registry."""
    text = turn.get("text", "")
    if not isinstance(text, str) or len(text) > 4096 or turn.get("collaboration") == "plan":
        return None
    text, paths = _command(text)
    if _EXPLAIN.search(text) or not _EXECUTE.search(text):
        return None
    labels = _LOCATIONS.copy()
    if origin in ("windows", "mac"):
        labels[origin] += "|" + _HERE
        labels["mac" if origin == "windows" else "windows"] += "|" + _OTHER
    locations = paths | {role for role, pattern in labels.items() if re.search(pattern, text)}
    if len(locations) > 1:
        return None  # A cross-device transfer has no single compute destination.
    location = next(iter(locations), "")
    fixed = ""
    if location and (re.search(_USE.format(labels[location]), text)
                     or re.search(r"(?:" + labels[location] + r")\s*(?:电脑)?上(?!的)", text)):
        fixed = location
    uploads = _uploads(turn)
    large, limits = _requirements(text, uploads)
    if paths and uploads and paths != {"server"}:
        return None  # The request refers to files on multiple devices.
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
    elif limits["min_vram"] or limits["min_free_vram"] or re.search(r"gpu|显卡|图形加速|图形处理器", text):
        profile = "gpu"
    elif large:
        profile = "large"
    elif build or env in ("render_blender", "transcode_media") or env and re.search(r"测试|运行|执行|test|run", text):
        profile = "build"
    elif long:
        profile = "long"
    elif re.search(r"计算|运算|数值|矩阵|仿真|模拟|批量|benchmark|compute|calculate|simulate", text):
        profile = "compute"
    elif fixed or paths or limits["min_ram"] or limits["min_free_ram"]:
        profile = "compute"
    else:
        return None
    return Intent(profile, env if profile in ("cuda", "gpu", "ios", "build", "large") else "",
                  source, fixed, long, bool(paths) or large, preferred=preferred, **limits)


def _eligibility(item, intent):
    role, route = item["role"], item["route"]
    caps, stats = item.get("inventory") or {}, item.get("stats") or {}
    if route not in CONNECTED:
        return route
    if intent.fixed and role != intent.fixed:
        return "other"
    if intent.requires_source and not intent.source:
        return "need_source"
    if intent.requires_source and role != intent.source:
        return "source_only"
    if intent.profile == "health":
        return "" if any(stats.get(k) is not None for k in ("cpu_pct", "mem_pct", "disk_pct")) else "no_stats"
    if intent.profile == "ios" and role != "mac":
        return "need_mac"
    if intent.profile == "cuda" and role == "mac":
        return "need_nvidia"
    if not caps and (intent.environment or intent.profile in ("cuda", "build", "ios")):
        return "unverified"
    if not stats and not caps:
        return "unverified"
    if intent.profile == "ios" and caps.get("os") != "macos":
        return "need_mac"
    if intent.profile == "cuda" and (caps.get("os") not in ("windows", "linux")
                                     or "nvidia" not in caps.get("vendors", ())):
        return "need_nvidia"
    if intent.profile == "gpu" and not (caps.get("gpu") or stats.get("vram_total") or stats.get("gpu_pct") is not None):
        return "need_gpu"
    if intent.profile == "build" and not intent.environment:
        if not caps.get("builds"):
            return "need_build"
    if intent.environment and intent.environment not in caps.get("tasks", ()):
        return "need_tool"
    issue = _placement_memory.system(caps, stats, intent)
    if issue:
        # Legacy desktops use a closed reason vocabulary. Newer ones can
        # distinguish a missing sample from an insufficient byte count.
        item["ramIssue"] = issue
        return "unverified"
    return _placement_memory.eligible(caps, stats, intent)


def _load(item, gpu):
    """A ranking cost only. Never expose a synthetic utilization percentage."""
    stats = item.get("stats") or {}
    cpu, memory = stats.get("cpu_pct"), stats.get("mem_pct")
    effort = [(cpu, 1 if gpu else 3), (memory, 1)]
    if gpu:
        effort.extend(((stats.get("gpu_pct"), 6), (stats.get("vram_pct"), 2)))
    known = [(number, weight) for number, weight in effort if number is not None]
    pressure = sum(n * w for n, w in known) / sum(w for _, w in known) if known else 0
    slots = stats.get("cpu_count") or (item.get("inventory") or {}).get("cpu_count")
    jobs = item.get("jobs")
    if jobs is not None:
        pressure += min(25., 25 * jobs / slots if slots else 5 * jobs)
    # Only discriminate materially different response times. No active ping or
    # fabricated value for legacy devices. A slow response cannot dominate load.
    probe = item.get("probeMs")
    if probe is not None:
        pressure += min(6, probe // 100)
    # A missing CPU sample should not disqualify a measured idle GPU.
    primary = stats.get("gpu_pct") if gpu else cpu
    saturated = any(value is not None and value >= 95 for value in
                    (memory, stats.get("vram_pct") if gpu else None))
    return (not known, saturated, primary is None, pressure, cpu is None,
            jobs is None, jobs or 0)


def _rank(item, intent):
    caps = item.get("inventory") or {}
    remote_data = bool(intent.source and item["role"] != intent.source)
    non_linux = (intent.long or intent.profile == "long") and caps.get("os") != "linux"
    gpu = intent.profile in ("gpu", "cuda")
    stats = item.get("stats") or {}
    if (intent.profile == "cuda" and len(caps.get("vendors", ())) > 1
            and "nvidia_vram_total" not in stats):
        # A hybrid device may be reporting the integrated GPU's idle counters.
        stats = dict(stats, gpu_pct=None, vram_pct=None, vram_free=None)
        item = dict(item, stats=stats)
    vram = stats.get("vram_free") if gpu else None
    known_missing, saturated, primary_missing, pressure, *load = _load(item, gpu)
    # A preference can break a close load comparison, never a hard check,
    # locality, saturation, missing telemetry or a material load difference.
    if item["role"] == intent.preferred:
        pressure -= 10
    return (remote_data, known_missing, saturated, non_linux, primary_missing, pressure, *load,
            vram is None, -(vram or 0),
            ROLES.index(item["role"]))


def decide(rows, intent, target="auto"):
    """Annotate the given snapshot. Explicit targets are never substituted."""
    candidates = []
    for item in rows:
        item.pop("ramIssue", None)
        item["reason"] = _eligibility(item, intent)
        if not item["reason"]:
            candidates.append(item)
    if target in ROLES:
        preferred = next(item for item in rows if item["role"] == target)
        warning = "other_source" if intent.source and target != intent.source else ""
        return dict(role=target, code="manual", warning=preferred["reason"] or warning)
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
