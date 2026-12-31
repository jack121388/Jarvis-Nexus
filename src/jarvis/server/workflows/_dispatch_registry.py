"""Bounded, consent-aware inventory of authenticated Jarvis endpoints."""
from __future__ import annotations

from copy import deepcopy
from contextvars import copy_context
import threading
import time

from ...resources import capabilities, protocol


ROLES = ("server", "windows", "mac")
_TASKS = set(capabilities._TASKS) | {"build_rust", "build_dotnet", "build_cmake", "build_node"}
_RECIPES = {"python-build", "python-test", "cmake-build", "cmake-test"}
_VENDORS = {"apple", "amd", "intel", "nvidia"}


def _number(value, maximum=2**63, minimum=0):
    if type(value) in (int, float) and minimum <= value <= maximum:
        return value
    return None


def _labels(value, allowed):
    if type(value) is not list or len(value) > 256:
        return []
    return sorted({v for v in value if type(v) is str and len(v) <= 48 and v in allowed})


def _fresh(raw, seconds):
    ts = _number(raw.get("ts"), 2**35) if type(raw) is dict else None
    return ts is not None and abs(time.time() - ts) <= seconds


def _stats(raw, role):
    if not _fresh(raw, 120) or raw.get("role", role) != role:
        return None
    out = {key: _number(raw.get(key), 100) for key in ("cpu_pct", "gpu_pct")}
    for prefix in ("mem", "disk", "vram"):
        total = _number(raw.get(prefix + "_total"), minimum=1)
        used = _number(raw.get(prefix + "_used"), total) if total else None
        out[prefix + "_total"] = total
        out[prefix + "_free"] = total - used if used is not None else None
        out[prefix + "_pct"] = round(100 * used / total, 1) if used is not None else None
    out["cpu_count"] = _number(raw.get("cpu_count"), 65536, 1)
    # The utilization sample may represent an integrated adapter even on
    # a machine with an NVIDIA board. Never expose the driver-provided name.
    name = raw.get("gpu_name")
    if type(name) is str and len(name) <= 160 and name.casefold().startswith("nvidia "):
        out["nvidia_vram_total"] = out["vram_total"]
    if not any(value is not None for value in out.values()):
        return None
    return out


def _inventory(raw, role):
    if (type(raw) is not dict or type(raw.get("schema")) is not int or raw["schema"] != 1
            or raw.get("role") != role or raw.get("os") not in ("linux", "windows", "macos")
            or not _fresh(raw, 180)):
        return None
    vendors, memory, nvidia_memory, gpu = set(), [], [], False
    devices = raw.get("gpus")
    if type(devices) is list and len(devices) <= 16:
        for card in devices:
            if type(card) is not dict:
                continue
            vendor = card.get("vendor")
            if type(vendor) is str and vendor in _VENDORS:
                vendors.add(vendor)
            size = _number(card.get("vram_total"), minimum=1)
            if size:
                memory.append(size)
                if vendor == "nvidia":
                    nvidia_memory.append(size)
            if (type(card.get("name")) is str and 0 < len(card["name"]) <= 160
                    and card["name"].isprintable() and card["name"].strip()):
                gpu = True
    return dict(os=raw["os"], gpu=bool(gpu or vendors or memory), vendors=sorted(vendors),
                maxVram=max(memory, default=None), maxNvidiaVram=max(nvidia_memory, default=None),
                partial=raw.get("partial") is not False,
                cpu_count=_number(raw.get("cpu_count"), 65536, 1),
                mem_total=_number(raw.get("mem_total"), minimum=1),
                tasks=_labels(raw.get("tasks"), _TASKS),
                tools=_labels(raw.get("tools"), capabilities._COMMANDS),
                languages=_labels(raw.get("languages"), capabilities._LANGUAGES),
                software=_labels(raw.get("software"), capabilities._SOFTWARE),
                builds=_labels(raw.get("builds"), capabilities._BUILD_TOOLS | {"dotnet_sdk"}))


def _recipes(raw, role):
    if type(raw) is not dict or not all(type(raw.get(k)) is list for k in ("available", "approved")):
        return None
    available = _labels(raw["available"], _RECIPES)
    return dict(available=available, approved=_labels(raw["approved"], available))


_PROBES = {
    "stats": ("stats.snapshot", {"history": 0, "processes": False}, _stats, 8.),
    "inventory": ("capabilities.snapshot", {}, _inventory, 60.),
    "recipes": ("recipes.capabilities", {}, _recipes, 15.),
}


def identity(host, role):
    try:
        value = host.binding(role)
        return value if protocol.valid_binding(value) else ""
    except (AttributeError, OSError, ValueError, protocol.ResourceError):
        return ""


def binding_set(host):
    return {role: pin for role in ROLES if (pin := identity(host, role))}


def route(store, host, role, pins):
    """Resource connections share the authenticated desktop link."""
    if host is None or getattr(store, "resources", None) is not host:
        return "unsupported"
    pin = identity(host, role)
    if not pin:
        return "unbound"
    if pin != pins.get(role):
        return "changed"
    try:
        status = host.status(role)
        if status in ("denied", "offline", "unsupported"):
            return status
        if not host.available(role):
            return "offline"
        if role == "server":
            return "local"
        link = getattr(store, "link_status", None)
        path = link(role) if callable(link) else "connected"
        if path in ("https", "offline", "disconnected"):
            return "offline"
        return path if path in ("direct", "relay") else "connected"
    except (AttributeError, OSError, ValueError, protocol.ResourceError):
        return "offline"


CONNECTED = ("local", "direct", "relay", "connected")


class Registry:
    """One in-flight read per role. No timers, process lists or idle sampling."""
    def __init__(self, store):
        self.store = store
        self.stopped = threading.Event()
        self._lock = threading.Lock()
        self._cache = {}
        self._jobs = {}

    def close(self):
        self.stopped.set()
        with self._lock:
            self._cache.clear()
            jobs = list(self._jobs.values())
        for finished in jobs:
            finished.set()

    def offline(self, role):
        """A later reconnection must prove capability again, even for the same peer."""
        with self._lock:
            self._cache.pop(role, None)

    def _live(self, host, epoch, role, pins):
        return (not self.stopped.is_set() and protocol.authorized() and getattr(host, "epoch", None) == epoch
                and route(self.store, host, role, pins) in CONNECTED
                and identity(host, "server") == pins.get("server", ""))

    def _collect(self, role, bucket, probes, finished):
        stamp = bucket[0]
        host, epoch, pin, server = stamp
        pins = {role: pin, "server": server}
        try:
            for key in probes:
                if not self._live(host, epoch, role, pins):
                    break
                action, args, parse, ttl = _PROBES[key]
                value = None
                probe_ms = None
                try:
                    with protocol.pinned({k: v for k, v in pins.items() if v}):
                        started = time.monotonic()
                        data, payload = host.call(role, action, dict(args))
                        elapsed = time.monotonic() - started
                    if type(payload) is bytes and not payload and 0 <= elapsed <= ttl:
                        value = parse(data, role)
                        if key == "stats" and value is not None:
                            # Includes endpoint sampling. Never label this as network RTT.
                            probe_ms = round(1000 * elapsed)
                except Exception:
                    # Optional probes can fail independently. No remote error data escapes.
                    pass
                if not self._live(host, epoch, role, pins):
                    break
                with self._lock:
                    current = self._cache.get(role)
                    if self.stopped.is_set() or current is not bucket:
                        break
                    current[1][key] = (time.monotonic(), value, probe_ms)
        finally:
            with self._lock:
                self._jobs.pop(role, None)
            finished.set()

    def _launch(self, host, role, pins, keys, fresh):
        stamp = host, getattr(host, "epoch", None), pins[role], pins.get("server", "")
        now = time.monotonic()
        with self._lock:
            if self.stopped.is_set():
                return None
            if role not in self._cache or self._cache[role][0] != stamp:
                self._cache[role] = (stamp, {})
            cache = self._cache[role][1]
            due = []
            for key in keys:
                if key in fresh:
                    # A timeout must not let a previous positive measurement
                    # authorize a new task with a hard resource requirement.
                    cache.pop(key, None)
                if key in cache:
                    at, value, _ = cache[key]
                    if 0 <= now - at < (_PROBES[key][-1] if value is not None else 2.):
                        continue
                due.append(key)
            if not due:
                return None
            if role in self._jobs:
                return self._jobs[role]
            finished = self._jobs[role] = threading.Event()
            try:
                args = (self._collect, role, self._cache[role], due, finished)
                threading.Thread(target=copy_context().run, args=args,
                                 name="Jarvis device inventory", daemon=True).start()
            except (RuntimeError, OSError):
                self._jobs.pop(role, None)
                finished.set()
            return finished

    def refresh(self, pins, *, keys=tuple(_PROBES), timeout=5., cancel=None, roles=ROLES, fresh=()):
        """Never hold the database or cache lock during a resource round trip."""
        host = getattr(self.store, "resources", None)
        deadline = time.monotonic() + timeout
        # A concurrent health check may have asked for stats only. Fill the
        # remaining fields once that probe yields, within the original budget.
        for attempt in range(2):
            pending = []
            for role in ROLES:
                if (self.stopped.is_set() or (cancel is not None and cancel.is_set())
                        or not protocol.authorized() or time.monotonic() >= deadline):
                    return
                if role not in pins or role not in roles:
                    continue
                state = route(self.store, host, role, pins)
                if state not in CONNECTED:
                    if state in ("offline", "denied", "unsupported", "unbound"):
                        self.offline(role)
                    continue
                event = self._launch(host, role, pins, keys, fresh if not attempt else ())
                if event:
                    pending.append(event)
            if not pending:
                return
            for event in pending:
                while not event.is_set():
                    remaining = deadline - time.monotonic()
                    if (remaining <= 0 or self.stopped.is_set() or (cancel is not None and cancel.is_set())
                            or not protocol.authorized()):
                        return
                    event.wait(min(.1, remaining))

    def rows(self, pins):
        host = getattr(self.store, "resources", None)
        result = []
        for role in ROLES:
            state = route(self.store, host, role, pins)
            row = dict(role=role, route=state, stats=None, inventory=None, recipes=None, probeMs=None,
                       statsAge=None, inventoryAge=None)
            stamp = host, getattr(host, "epoch", None), pins.get(role), pins.get("server", "")
            with self._lock:
                current = self._cache.get(role)
                if state not in CONNECTED:
                    if current and current[0] == stamp:
                        del self._cache[role]
                elif current and current[0] == stamp and not self.stopped.is_set():
                    for key, (at, value, probe_ms) in current[1].items():
                        age = time.monotonic() - at
                        if value is not None and 0 <= age < _PROBES[key][-1]:
                            row[key] = deepcopy(value)
                            if key == "stats":
                                row["probeMs"] = probe_ms
                            if key != "recipes":
                                row[key + "Age"] = int(age)
            result.append(row)
        return result
