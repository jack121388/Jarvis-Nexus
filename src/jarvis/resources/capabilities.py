"""Read-only scheduler hints. Never run a discovered program or return its path.

capabilities.snapshot takes an empty object and no bytes. Tool and task IDs are
positive metadata matches, not a guarantee about a particular project, SDK
version, license, running daemon, or the caller's permission to execute it.
GPUs are distinct profiles, never a physical board count or a VRAM pool.
"""
from __future__ import annotations

from copy import deepcopy
import ctypes as ct
from itertools import islice
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import threading
import time

from .protocol import ROLES, ResourceError, authorized
from .stats_common import bind


_CACHE_SECONDS = 60
_SCAN_SECONDS = 3
_RPC_TIMEOUT = _SCAN_SECONDS + 1
_MAX_DIRS = 64
_MAX_GPUS = 16
_OS_ERRORS = (OSError, ValueError, AttributeError, OverflowError, ct.ArgumentError)
_VENDORS = {0x10DE: "nvidia", 0x1002: "amd", 0x8086: "intel", 0x106B: "apple"}


def _label(value):
    # Only hardware descriptors from OS-owned sources. No arbitrary registry
    # labels, PCI serial numbers, account, path, environment or network data.
    if (not isinstance(value, str) or not value.isprintable() or len(value) > 160
            or re.search(r'[/\\:=<>]|(?:password|token|secret|bearer)\b', value, re.I)):
        return None
    return " ".join(value.split()) or None


def _size(value):
    return value if type(value) is int and 0 < value < 2**63 else None


def _gpu(name, vendor, memory=None):
    return {"name": _label(name), "vendor": _VENDORS.get(vendor), "vram_total": _size(memory)}


def _profiles(devices):
    # Hybrid graphics can expose multiple logical DXGI adapters for the same
    # hardware. Identical devices are indistinguishable without durable IDs.
    profiles = []
    for item in devices:
        if any(item.values()) and item not in profiles:
            profiles.append(item)
    return profiles


def _read(path):
    try:
        with path.open("rb") as stream:
            return stream.read(16384).decode("utf-8", "replace").strip()
    except OSError:
        return ""


def _number(path):
    try:
        return int(_read(path), 0)
    except ValueError:
        return None


def _linux(out, proc=Path("/proc"), sysfs=Path("/sys")):
    info = os.uname()
    out["arch"] = _label(info.machine)
    version = re.match(r"\d+(?:\.\d+){1,3}", info.release)
    if version:
        out["os_version"] = version.group()
    match = re.search(r"^(?:model name|Hardware|Processor)\s*:\s*(.+)$",
                      _read(proc / "cpuinfo"), re.M)
    if match:
        out["cpu_name"] = _label(match[1])
    match = re.search(r"^MemTotal:\s*(\d+)\s+kB", _read(proc / "meminfo"), re.M)
    if match:
        out["mem_total"] = _size(int(match[1]) * 1024)

    # A headless NVIDIA card may have no DRM node. Merge by PCI slot only
    # within the probe, never exposing bus identifiers on the wire.
    cards = {}
    folder = proc / "driver/nvidia/gpus"
    if folder.is_dir():
        for entry in islice(folder.iterdir(), _MAX_GPUS + 1):
            if not re.fullmatch(r"[\da-fA-F]{4}:[\da-fA-F]{2}:[\da-fA-F]{2}\.\d", entry.name):
                continue
            model = re.search(r"^Model:\s*(.+)$", _read(entry / "information"), re.M)
            if model:
                cards[entry.name.lower()] = _gpu(model[1], 0x10DE)
            if len(cards) == _MAX_GPUS:
                break
    drm = sysfs / "class/drm"
    for index in range(_MAX_GPUS):
        node = drm / f"card{index}/device"
        if not node.is_dir():
            continue
        slot = re.search(r"^PCI_SLOT_NAME=(.+)$", _read(node / "uevent"), re.M)
        key = slot[1].lower() if slot else index
        vendor, device = _number(node / "vendor"), _number(node / "device")
        if vendor is None and key in cards:
            vendor = 0x10DE
        name = _read(node / "product_name") or cards.get(key, {}).get("name")
        if not name and vendor is not None and device is not None:
            name = f"{vendor:04x}-{device:04x}"
        if name or vendor is not None:
            cards[key] = _gpu(name, vendor, _number(node / "mem_info_vram_total"))
    out["gpus"] = _profiles(cards.values())[:_MAX_GPUS]
    out["partial"] |= len(cards) >= _MAX_GPUS


def _windows(out):
    import winreg

    kernel = ct.WinDLL("kernel32.dll", winmode=0x800)
    version = sys.getwindowsversion().platform_version
    out["os_version"] = ".".join(map(str, version))
    native, process = ct.c_uint16(), ct.c_uint16()
    wow64 = bind(kernel, "IsWow64Process2", ct.c_int, ct.c_void_p,
                 ct.POINTER(ct.c_uint16), ct.POINTER(ct.c_uint16))
    if wow64(-1, ct.byref(process), ct.byref(native)):
        out["arch"] = {0x8664: "x86_64", 0xAA64: "arm64", 0x014C: "x86"}.get(native.value)

    class Memory(ct.Structure):
        _fields_ = [("size", ct.c_uint32), ("load", ct.c_uint32), ("physical", ct.c_uint64),
                    ("other", ct.c_uint64 * 6)]

    mem = Memory()
    mem.size = ct.sizeof(mem)
    if bind(kernel, "GlobalMemoryStatusEx", ct.c_int, ct.POINTER(Memory))(ct.byref(mem)):
        out["mem_total"] = _size(mem.physical)
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            out["cpu_name"] = _label(winreg.QueryValueEx(key, "ProcessorNameString")[0])
    except OSError:
        out["partial"] = True

    from .stats_windows_gpu import adapters

    devices = adapters()
    out["partial"] |= len(devices) > _MAX_GPUS
    out["gpus"] = _profiles(_gpu(name, vendor, dedicated)
                            for dedicated, name, _, vendor in devices)[:_MAX_GPUS]


def _mac(out):
    out["arch"] = _label(os.uname().machine)
    sysctl = bind(ct.CDLL("/usr/lib/libSystem.B.dylib"), "sysctlbyname", ct.c_int,
                  ct.c_char_p, ct.c_void_p, ct.POINTER(ct.c_size_t), ct.c_void_p, ct.c_size_t)
    for key, field in ((b"kern.osproductversion", "os_version"),
                       (b"machdep.cpu.brand_string", "cpu_name"), (b"hw.memsize", "mem_total")):
        buffer = ct.create_string_buffer(256)
        length = ct.c_size_t(len(buffer))
        if sysctl(key, buffer, ct.byref(length), None, 0) == 0:
            if field == "mem_total":
                out[field] = _size(int.from_bytes(buffer.raw[:length.value], sys.byteorder))
            else:
                out[field] = _label(buffer.value.decode("utf-8", "replace"))

    devices = metal_gpus()
    out["gpus"] = _profiles(devices)
    out["partial"] |= len(devices) >= _MAX_GPUS


def metal_gpus() -> list[dict]:
    """Visible Metal devices. Unified memory is not dedicated VRAM."""
    gpus = []
    metal = ct.CDLL("/System/Library/Frameworks/Metal.framework/Metal")
    cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    objc = ct.CDLL("/usr/lib/libobjc.A.dylib")
    ptr = ct.c_void_p
    count = bind(cf, "CFArrayGetCount", ct.c_ssize_t, ptr)
    at = bind(cf, "CFArrayGetValueAtIndex", ptr, ptr, ct.c_ssize_t)
    string = bind(cf, "CFStringGetCString", ct.c_bool, ptr, ptr, ct.c_ssize_t, ct.c_uint32)
    release = bind(cf, "CFRelease", None, ptr)
    message = bind(objc, "objc_msgSend", ptr, ptr, ptr)
    selector = bind(objc, "sel_registerName", ptr, ct.c_char_p)(b"name")
    pop = bind(objc, "objc_autoreleasePoolPop", None, ptr)
    pool = bind(objc, "objc_autoreleasePoolPush", ptr)()
    try:
        devices = bind(metal, "MTLCopyAllDevices", ptr)()
        if not devices:
            return []
        try:
            total = count(devices)
            for index in range(min(total, _MAX_GPUS)):
                name = message(at(devices, index), selector)
                buffer = ct.create_string_buffer(512)
                if name and string(name, buffer, len(buffer), 0x08000100):  # kCFStringEncodingUTF8
                    label = buffer.value.decode("utf-8", "replace")
                    vendor = next((n for n, text in _VENDORS.items() if text in label.lower()), None)
                    gpus.append(_gpu(label, vendor))
        finally:
            release(devices)
    finally:
        pop(pool)
    return gpus


# Fixed identifiers are the entire command search surface. A peer cannot ask
# whether a particular filename exists. Scripts are detected, never inspected.
_LANGUAGES = {
    "python": "python python3", "javascript": "node deno bun", "typescript": "tsc deno bun",
    "java": "java javac", "kotlin": "kotlinc", "go": "go", "rust": "rustc",
    "c": "gcc clang cc cl", "cpp": "g++ clang++ c++ cl", "csharp": "csc mcs",
    "swift": "swift swiftc", "ruby": "ruby", "php": "php", "lua": "lua",
    "r": "Rscript", "julia": "julia", "dart": "dart", "zig": "zig",
    "shell": "sh bash zsh", "powershell": "pwsh powershell",
}
_BUILD_TOOLS = set("""
    pip pip3 uv poetry conda npm yarn pnpm bun cargo rustc go gcc g++ clang clang++ cc c++ cl
    cmake ninja make nmake msbuild meson bazel javac gradle mvn swiftc xcodebuild
    nvcc hipcc flutter tsc kotlinc csc mcs zig
""".split())
_SOFTWARE = {
    "blender": "blender", "libreoffice": "libreoffice soffice", "vscode": "code",
    "chrome": "google-chrome chrome", "chromium": "chromium chromium-browser",
    "firefox": "firefox", "edge": "msedge microsoft-edge", "inkscape": "inkscape",
    "gimp": "gimp", "obs": "obs obs64", "android_studio": "studio64",
}
_COMMANDS = _BUILD_TOOLS.union(
    *(row.split() for row in (*_LANGUAGES.values(), *_SOFTWARE.values())),
    "dotnet git git-lfs svn docker podman kubectl adb ffmpeg ffprobe magick pandoc tesseract codex".split(),
)
_TASKS = {
    "run_python": "python python3", "run_javascript": "node bun deno", "run_java": "java",
    "compile_java": "javac", "compile_c": _LANGUAGES["c"], "compile_cpp": _LANGUAGES["cpp"],
    "compile_swift": "swiftc", "compile_cuda": "nvcc", "compile_hip": "hipcc",
    "build_go": "go", "build_xcode": "xcodebuild", "build_msbuild": "msbuild",
    "build_flutter": "flutter", "transcode_media": "ffmpeg", "convert_document": "pandoc soffice libreoffice",
    "process_image": "magick", "ocr": "tesseract", "render_blender": "blender",
    "version_control_git": "git", "container_cli": "docker podman",
}
_MAC_STUBS = set("""
    python3 git clang clang++ cc c++ gcc g++ swift swiftc xcodebuild make javac java
""".split())
_WRAPPERS = set("npm yarn pnpm tsc mvn gradle flutter dart code codex".split())


def _regular_file(path, *, executable=True):
    try:
        info = path.stat()
        return (stat.S_ISREG(info.st_mode) and info.st_size > 0
                and (not executable or sys.platform == "win32" or os.access(path, os.X_OK)))
    except (OSError, ValueError):
        return False


def _folders(out):
    # Never use cwd, relative entries, PATH expansion, PATHEXT, or UNC paths.
    # Restrict Windows drive letters to fixed disks and RAM disks.
    windows = sys.platform == "win32"
    if windows:
        drive_type = bind(ct.WinDLL("kernel32.dll", winmode=0x800), "GetDriveTypeW",
                          ct.c_uint, ct.c_wchar_p)
    raw = os.environ.get("PATH", "")
    items = raw[:65536].split(os.pathsep, _MAX_DIRS)
    if len(raw) > 65536 or len(items) > _MAX_DIRS:
        out["partial"] = True
        items.pop()
    seen, local = set(), {}
    for item in items:
        if len(item) > 2048:
            out["partial"] = True
            continue
        if not item or item.startswith("//"):
            continue
        folder = Path(item.strip('"') if windows else item)
        if not folder.is_absolute() or folder in seen or ".." in folder.parts:
            continue
        seen.add(folder)
        if windows:
            if not re.fullmatch("[A-Za-z]:", folder.drive):
                continue
            if folder.drive not in local:
                local[folder.drive] = drive_type(folder.anchor) in (3, 6)
            if not local[folder.drive]:
                continue
        yield folder


def _versions(path):
    # Only check children whose names consist of a bounded numeric version.
    try:
        with os.scandir(path) as children:
            for entry in islice(children, 32):
                if re.fullmatch(r"\d{1,5}(?:\.\d{1,6}){1,3}", entry.name):
                    yield path / entry.name
    except OSError:
        return


def _fixed_apps(os_name):
    # Include canonical GUI installations missing from a desktop service PATH.
    if os_name == "macos":
        apps = Path("/Applications")
        for tool, path in (
            ("blender", "Blender.app/Contents/MacOS/Blender"),
            ("soffice", "LibreOffice.app/Contents/MacOS/soffice"),
            ("code", "Visual Studio Code.app/Contents/MacOS/Electron"),
            ("google-chrome", "Google Chrome.app/Contents/MacOS/Google Chrome"),
            ("firefox", "Firefox.app/Contents/MacOS/firefox"),
            ("studio64", "Android Studio.app/Contents/MacOS/studio"),
        ):
            yield tool, apps / path
        xcode = apps / "Xcode.app/Contents/Developer"
        yield "xcodebuild", xcode / "usr/bin/xcodebuild"
        for directory in (xcode / "usr/bin", xcode / "Toolchains/XcodeDefault.xctoolchain/usr/bin",
                          Path("/Library/Developer/CommandLineTools/usr/bin")):
            for tool in _MAC_STUBS - {"xcodebuild", "java", "javac"}:
                yield tool, directory / tool
    elif os_name == "windows":
        # Use the OS-provided Program Files folders only; no uninstall inventory.
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion") as key:
            for name in ("ProgramFilesDir", "ProgramFilesDir (x86)"):
                try:
                    base = Path(winreg.QueryValueEx(key, name)[0])
                except OSError:
                    continue
                if not re.fullmatch("[A-Za-z]:", base.drive) or not base.is_absolute():
                    continue
                for tool, path in (
                    ("chrome", "Google/Chrome/Application/chrome.exe"),
                    ("msedge", "Microsoft/Edge/Application/msedge.exe"),
                    ("firefox", "Mozilla Firefox/firefox.exe"),
                    ("soffice", "LibreOffice/program/soffice.exe"),
                    ("code", "Microsoft VS Code/Code.exe"),
                    ("studio64", "Android/Android Studio/bin/studio64.exe"),
                    ("obs64", "obs-studio/bin/64bit/obs64.exe"),
                ):
                    yield tool, base / path
                for release in ("18", "2022", "2019"):
                    for edition in ("Community", "Professional", "Enterprise", "BuildTools"):
                        root = base / "Microsoft Visual Studio" / release / edition
                        yield "msbuild", root / "MSBuild/Current/Bin/MSBuild.exe"
                        for version in _versions(root / "VC/Tools/MSVC"):
                            yield "cl", version / "bin/Hostx64/x64/cl.exe"
                for version in _versions(base / "dotnet/sdk"):
                    yield "dotnet_sdk", version / "MSBuild.dll"
    if os_name in ("linux", "macos"):
        for root in (Path("/usr/local/share/dotnet"), Path("/usr/share/dotnet"), Path("/usr/lib/dotnet")):
            for version in _versions(root / "sdk"):
                yield "dotnet_sdk", version / "MSBuild.dll"


def _classify(out, tools, installed):
    found = tools | installed
    out["tools"] = sorted(tools)
    languages = {k for k, row in _LANGUAGES.items() if found.intersection(row.split())}
    builds = found & _BUILD_TOOLS
    out["software"] = sorted(k for k, row in _SOFTWARE.items() if found.intersection(row.split()))
    tasks = {k for k, row in _TASKS.items() if found.intersection(row.split())}
    if {"rustc", "cargo"} <= found:
        tasks.add("build_rust")
    if {"dotnet_sdk", "dotnet"} <= found:
        builds.add("dotnet_sdk")
        languages.add("csharp")
        tasks.add("build_dotnet")
    if ("cmake" in found and found & {"make", "ninja", "nmake", "msbuild", "xcodebuild"}
            and languages & {"c", "cpp"}):
        tasks.add("build_cmake")
    if "node" in found and found & {"npm", "pnpm", "yarn"}:
        tasks.add("build_node")
    out.update(languages=sorted(languages), builds=sorted(builds), tasks=sorted(tasks))


def _software(out, expired):
    tools, installed = set(), set()
    windows = out["os"] == "windows"
    try:
        for command, path in _fixed_apps(out["os"]):
            if expired():
                out["partial"] = True
                break
            if command in installed:
                continue
            if _regular_file(path, executable=command != "dotnet_sdk"):
                installed.add(command)
    except _OS_ERRORS:
        out["partial"] = True
    try:
        for folder in _folders(out):
            if expired():
                out["partial"] = True
                break
            try:
                accessible = folder.is_dir()
            except OSError:
                out["partial"] = True
                continue
            if not accessible:
                continue
            remaining = _COMMANDS - tools
            if out["os"] == "macos" and folder == Path("/usr/bin"):
                remaining -= _MAC_STUBS
            for command in sorted(remaining):
                if expired():
                    out["partial"] = True
                    break
                if windows:
                    extensions = (".exe", ".cmd", ".bat") if command in _WRAPPERS else (".exe",)
                else:
                    extensions = ("",)
                if any(_regular_file(folder / (command + ext)) for ext in extensions):
                    tools.add(command)
    except _OS_ERRORS:
        out["partial"] = True
    _classify(out, tools, installed)


def _snapshot(role, stop):
    deadline = time.monotonic() + _SCAN_SECONDS
    system, probe = {"darwin": ("macos", _mac), "win32": ("windows", _windows),
                     "linux": ("linux", _linux)}.get(sys.platform, (None, None))
    out = dict(schema=1, role=role, os=system, os_version=None, arch=None,
               cpu_name=None, cpu_count=os.cpu_count(), mem_total=None,
               disk_total=None, disk_free=None, gpus=[], partial=probe is None)
    if probe:
        try:
            probe(out)
        except _OS_ERRORS:
            out["partial"] = True
    try:
        volume = "/"
        if system == "windows":
            folder = ct.create_unicode_buffer(1024)
            kernel = ct.WinDLL("kernel32.dll", winmode=0x800)
            if not 0 < kernel.GetSystemDirectoryW(folder, len(folder)) < len(folder):
                raise OSError
            volume = Path(folder.value).anchor
        capacity = shutil.disk_usage(volume)
        out["disk_total"] = _size(capacity.total)
        if out["disk_total"] and 0 <= capacity.free <= capacity.total:
            out["disk_free"] = capacity.free
    except _OS_ERRORS:
        out["partial"] = True
    _software(out, lambda: stop.is_set() or time.monotonic() >= deadline)
    out["partial"] |= any(out[k] is None for k in (
        "os_version", "arch", "cpu_name", "cpu_count", "mem_total", "disk_total", "disk_free"))
    out["ts"] = round(time.time(), 3)
    return out


class Service:
    """Demand-driven. One bounded cache and at most one scan for all callers."""

    def __init__(self, root: Path, role: str):
        self.role = role
        self._stop = threading.Event()
        self._ready = threading.Condition()
        self._running = False
        self._cache = None
        self._expires = 0.

    def start(self):
        # An idle or disabled resource performs no sampling.
        pass

    def _refresh(self):
        result = None
        try:
            result = _snapshot(self.role, self._stop)
        except Exception:
            # Do not leak path names via thread exception hooks or RPC errors.
            pass
        finally:
            with self._ready:
                if not self._stop.is_set():
                    self._cache = result
                    self._expires = time.monotonic() + (_CACHE_SECONDS if result else 5)
                self._running = False
                self._ready.notify_all()

    def dispatch(self, source, action, params, data=b""):
        if action != "snapshot" or type(params) is not dict or params or type(data) is not bytes or data:
            raise ResourceError("invalid")
        if source not in ROLES or not authorized():
            raise ResourceError("denied")
        with self._ready:
            if self._stop.is_set():
                raise ResourceError("denied")
            if not self._running and time.monotonic() >= self._expires:
                self._running = True
                try:
                    threading.Thread(target=self._refresh, name="jarvis-capabilities", daemon=True).start()
                except RuntimeError:
                    self._running = False
                    raise ResourceError("busy") from None
            # Filesystem I/O can stall in the kernel. Bound RPC wait time too
            # and never start another worker while the original is in flight.
            if not self._ready.wait_for(lambda: not self._running or self._stop.is_set(), _RPC_TIMEOUT):
                raise ResourceError("busy")
            result = self._cache
        if self._stop.is_set() or not authorized():
            raise ResourceError("denied")
        if result is None:
            raise ResourceError("io")
        return deepcopy(result), b""

    def close(self):
        with self._ready:
            self._stop.set()
            self._cache = None
            self._ready.notify_all()
