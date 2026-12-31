"""Static project descriptors and exported state. Do not return free-form fields."""
from __future__ import annotations

import json
import math
import re


def _require(condition):
    if not condition:
        raise ValueError


def _pairs(items):
    result = dict(items)
    _require(len(items) == len(result))
    return result


def _integer(text):
    _require(len(text) <= 20)
    return int(text)


def _number(text):
    _require(len(text) <= 64 and math.isfinite(float(text)))
    return float(text)


def decode(raw):
    # In addition to the worker timeout, cap Python objects before decoding.
    _require(raw.count(b",") <= 100_000 and raw.count(b"{") + raw.count(b"[") <= 30_000)
    depth = 0
    quoted = False
    for token in re.finditer(rb'\\.|["{}\[\]]', raw):
        if token[0] == b'"':
            quoted = not quoted
        elif not quoted:
            depth += 1 if token[0] in (b"{", b"[") else -1
            _require(0 <= depth <= 64)
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_pairs, parse_int=_integer,
                      parse_constant=_number, parse_float=_number)


def _items(obj, field, kind=dict):
    items = obj.get(field, [])
    _require(isinstance(items, list) and len(items) <= 4096 and all(isinstance(x, kind) for x in items))
    return items


def _unreal(obj):
    version = obj.get("FileVersion")
    _require(type(version) is int and 1 <= version <= 100)
    engine = obj.get("EngineAssociation", "")
    _require(isinstance(engine, str))
    if not re.fullmatch(r"[0-9]{1,2}(?:\.[0-9]{1,3}){1,2}", engine):
        engine = "—"
    modules, plugins = _items(obj, "Modules"), _items(obj, "Plugins")
    _require(all(isinstance(d.get("Name"), str) and d["Name"] for d in modules + plugins))
    _require(all(type(d.get("Enabled")) is bool for d in plugins))
    return {"引擎版本": engine, "FileVersion": version, "模块": len(modules),
            "已启用的插件": f"{sum(d['Enabled'] for d in plugins)} / {len(plugins)}"}


def _unity(obj):
    deps = obj.get("dependencies")
    _require(isinstance(deps, dict) and len(deps) <= 4096)
    local = git = 0
    for name, version in deps.items():
        _require(re.fullmatch(r"[A-Za-z0-9._-]{1,256}", name)
                 and isinstance(version, str) and 0 < len(version) <= 2048)
        local += version.startswith("file:")
        git += version.startswith(("git:", "git+", "git@", "ssh:", "https:", "http:"))
    return {"直接依赖": len(deps), "本地依赖": local, "Git / URL": git,
            "scopedRegistries": len(_items(obj, "scopedRegistries"))}


_PERMISSIONS = frozenset("""
    activeTab bookmarks browsingData clipboardRead clipboardWrite contentSettings cookies
    debugger desktopCapture downloads downloads.open geolocation history identity management
    nativeMessaging privacy proxy scripting sessions tabCapture tabs webNavigation webRequest
    webRequestBlocking declarativeNetRequest declarativeNetRequestWithHostAccess
""".split())


def _chrome(obj):
    version = obj.get("manifest_version")
    _require(type(version) is int and version in (2, 3)
             and isinstance(obj.get("name"), str) and obj["name"]
             and isinstance(obj.get("version"), str)
             and re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){0,3}", obj["version"]))
    permissions = set(_items(obj, "permissions", str))
    optional = set(_items(obj, "optional_permissions", str))

    def sites(access, field):
        return set(_items(obj, field, str)) | {s for s in access if "://" in s or s == "<all_urls>"}

    hosts = sites(permissions, "host_permissions")
    for script in _items(obj, "content_scripts"):
        hosts.update(_items(script, "matches", str))
    broad = sum(h == "<all_urls>" or bool(re.match(r"^(?:https?|\*)://\*/", h)) for h in hosts)
    return {"Manifest": f"V{version}", "版本": obj["version"],
            "重点权限": ", ".join(sorted(_PERMISSIONS & permissions)) or "—",
            "可选重点权限": ", ".join(sorted(_PERMISSIONS & optional)) or "—",
            "网站匹配规则": len(hosts), "匹配任意主机的规则": broad,
            "可选网站规则": len(sites(optional, "optional_host_permissions"))}


def _battery(domain, state, attrs):
    if attrs.get("device_class") == "battery":
        if domain == "binary_sensor":
            return state == "on"
        if domain == "sensor" and attrs.get("unit_of_measurement") == "%":
            return bool(re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,5})?", state)) and float(state) <= 20
    value = attrs.get("battery_level")
    return type(value) in (float, int) and 0 <= value <= 20


def _home(rows):
    _require(isinstance(rows, list) and len(rows) <= 10_000)
    seen = set()
    unavailable = unknown = lights = switches = low = 0
    for row in rows:
        _require(isinstance(row, dict))
        name, state, attrs = row.get("entity_id"), row.get("state"), row.get("attributes", {})
        _require(isinstance(name, str) and re.fullmatch(r"[a-z0-9_]{1,64}\.[a-z0-9_]{1,255}", name)
                 and name not in seen and isinstance(state, str) and isinstance(attrs, dict))
        seen.add(name)
        domain = name.partition(".")[0]
        unavailable += state == "unavailable"
        unknown += state == "unknown"
        lights += domain == "light" and state == "on"
        switches += domain == "switch" and state == "on"
        low += _battery(domain, state, attrs)
    return {"实体总数": len(rows), "不可用": unavailable, "状态未知": unknown,
            "低电量告警或电量不超过 20%": low, "已开启的灯": lights, "已开启的开关": switches}


def inspect_json(key, suffix, raw):
    if key == "unity" and suffix == ".txt":
        versions = [line.partition(":")[2].strip() for line in raw.decode("utf-8-sig").splitlines()
                    if line.startswith("m_EditorVersion:")]
        _require(len(versions) == 1 and re.fullmatch(r"[0-9]{1,4}\.[0-9]{1,3}\.[0-9]{1,4}[abcfp][0-9]{1,3}",
                                                     versions[0]))
        return {"引擎版本": versions[0]}
    obj = decode(raw)
    if key == "home":
        return _home(obj)
    _require(isinstance(obj, dict))
    return {"unreal": _unreal, "unity": _unity, "chrome": _chrome}[key](obj)
