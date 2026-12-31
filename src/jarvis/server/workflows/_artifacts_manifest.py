"""Validate the enrolled recipe host's path-free replies before releasing any bytes."""
from __future__ import annotations

import base64
import hashlib
import time

from ...resources._recipe_artifacts import CHUNK, VERSION, validate_manifest
from ...resources.protocol import ResourceError


_PLATFORMS = {"server": "linux", "windows": "windows", "mac": "macos"}


def _check(condition):
    if not condition:
        raise ResourceError("changed")


def check_time(manifest):
    now = time.time()
    _check(manifest["created"] <= now + 300)
    if now >= manifest["expires"]:
        raise ResourceError("expired")


def validate(value, request):
    params, pins = request.params, request.pins
    # The vault checks local source bytes against its retained grant. For
    # GitHub, also bind them to the digest in this run's immutable checkpoint.
    source = params["snapshot"]["digest"] if "snapshot" in params else value.get("source")
    try:
        validate_manifest(value, params, pins[request.role], pins["server"], request.checks, source)
    except ResourceError:
        raise ResourceError("changed") from None
    _check(value["platform"] == _PLATFORMS[request.role])
    check_time(value)


def chunk(header, block, item, offset, public_id):
    _check(type(header) is dict and header.keys() == {"version", "id", "size", "sha256", "offset"}
           and type(header["version"]) is int and header["version"] == VERSION
           and type(header["offset"]) is int and header["offset"] == offset
           and type(header["size"]) is int and header["size"] == item["size"]
           and header["sha256"] == item["sha256"] and header["id"] == item["id"]
           and type(block) is bytes and len(block) == min(CHUNK, item["size"] - offset))
    if len(block) == item["size"]:
        _check(hashlib.sha256(block).hexdigest() == item["sha256"])
    # The desktop must check the complete digest before publishing a download.
    return dict(header, id=public_id, data=base64.b64encode(block).decode("ascii"))
