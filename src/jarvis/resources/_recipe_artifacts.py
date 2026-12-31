"""Shared, path-free wire format for approved recipe results."""
from __future__ import annotations

from hashlib import sha256
import json
import re

from .files_paths import is_private_name, number, require
from .protocol import valid_binding


VERSION = 1
CHUNK = 1 << 20
MAX_ITEMS = 32
MAX_BYTES = 128 << 20
MAX_GROUPS = 64
CAPACITY = 512 << 20
LIFETIME = 7 * 86400
KINDS = ("executable", "static_library", "shared_library", "module_library", "object_library")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,119}")
_DEVICE = re.compile(r"CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", re.I)
_ID = re.compile("[0-9a-f]{32}")
_STEP = re.compile("[A-Za-z][A-Za-z0-9_]{0,31}")


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode()


def safe_part(name):
    return (type(name) is str and name.isprintable() and not name.startswith(".")
            and not name.endswith((" ", ".")) and not re.search(r'[\\/:*?"<>|]', name)
            and not _DEVICE.fullmatch(name.split(".")[0].rstrip(" ")) and not is_private_name(name))


def valid_name(name):
    return safe_part(name) and bool(_NAME.fullmatch(name)) and ".." not in name


def binary_name(name):
    return valid_name(name) and (
        "." not in name or name.lower().endswith((".exe", ".dll", ".lib", ".obj", ".so", ".a",
                                                 ".o", ".dylib", ".bundle", ".bin"))
        or bool(re.search(r"\.so(?:\.[0-9]+)+$", name)))


def validate_request(params, *, read=False):
    context = params["context"]
    require(type(context) is dict and context.keys() == {"workflow", "run", "step"}
            and all(type(context[k]) is str and _ID.fullmatch(context[k]) for k in ("workflow", "run"))
            and type(context["step"]) is str and _STEP.fullmatch(context["step"])
            and type(params["key"]) is str and _ID.fullmatch(params["key"]))
    if read:
        require(valid_binding(params["id"]))
        number(params["offset"], 0, MAX_BYTES - 1)
        number(params["limit"], 1, CHUNK)


def ticket(params, owner, server):
    request = {key: params[key] for key in ("root", "recipe", "key", "context", "snapshot")
               if key in params}
    return sha256(encoded(["jarvis.recipe.v1", owner, server, request])).hexdigest()


def item_id(manifest, item, params, owner, server):
    """A deterministic binding for both endpoints. Authorization stays in the host."""
    header = {k: v for k, v in manifest.items() if k != "items"}
    fields = {k: v for k, v in item.items() if k != "id"}
    return sha256(encoded(["jarvis.artifact.v1", ticket(params, owner, server), header, fields])).hexdigest()


def validate_manifest(manifest, params, owner, server, checks, source):
    """Even a damaged local database cannot introduce arbitrary fields or paths."""
    validate_request(params)
    require(valid_binding(owner) and valid_binding(server)
            and type(checks) is int and 0 < checks <= 1000000, "io")
    require(type(manifest) is dict and manifest.keys() == {
        "version", "context", "recipe", "source", "tools", "platform", "arch",
        "checks", "created", "expires", "items"}, "io")
    require(type(manifest["version"]) is int and manifest["version"] == VERSION
            and manifest["context"] == params["context"] and manifest["recipe"] == params["recipe"]
            and valid_binding(source) and manifest["source"] == source
            and ("snapshot" not in params or params["snapshot"]["digest"] == source)
            and valid_binding(manifest["tools"]) and manifest["platform"] in ("linux", "windows", "macos")
            and type(manifest["arch"]) is str and re.fullmatch("[a-z0-9_]{1,32}", manifest["arch"])
            and type(manifest["checks"]) is int and manifest["checks"] == checks
            and type(manifest["created"]) is int and 0 < manifest["created"] < 2**62
            and type(manifest["expires"]) is int and manifest["expires"] == manifest["created"] + LIFETIME,
            "io")
    items = manifest["items"]
    binary = params["recipe"] == "cmake-build"
    require(type(items) is list and 1 <= len(items) <= MAX_ITEMS
            and (len(items) >= checks if binary else len(items) == 1), "io")
    total, names = 0, set()
    for item in items:
        require(type(item) is dict and item.keys() == {"id", "name", "kind", "size", "sha256"}
                and valid_name(item["name"]) and item["name"].casefold() not in names
                and (binary_name(item["name"]) if binary else item["name"] == params["recipe"] + "-report.json")
                and item["kind"] in (KINDS if binary else ("report",))
                and type(item["size"]) is int and 0 < item["size"] <= MAX_BYTES
                and valid_binding(item["sha256"])
                and item["id"] == item_id(manifest, item, params, owner, server), "io")
        total += item["size"]
        names.add(item["name"].casefold())
    require(total <= MAX_BYTES, "io")
    return total
