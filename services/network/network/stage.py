"""Validate an incoming node list without changing the running proxy."""

import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from . import local, pool

_LIMIT = 4 * 1024 * 1024


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _number(text):
    if len(text) > 128:
        raise ValueError
    value = float(text) if any(c in text for c in ".eE") else int(text)
    if not math.isfinite(value):
        raise ValueError
    return value


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def _decode(raw):
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                       parse_int=_number, parse_float=_number, parse_constant=_number)
    if not isinstance(value, dict) or set(value) != {"proxies"}:
        raise ValueError
    nodes = value["proxies"]
    if not isinstance(nodes, list) or not all(isinstance(item, dict) for item in nodes):
        raise ValueError
    return pool.sanitize(nodes)


def _validate(nodes, folder):
    # The checker gets a disposable private home and no SSH environment.
    runtime = Path("/run/user") / str(os.getuid())
    if runtime.is_dir():
        local.private_dir(runtime)
    else:
        runtime = folder
    with tempfile.TemporaryDirectory(dir=runtime, prefix="check-") as name:
        root = Path(name)
        config = root / "config.yaml"
        data = pool.render(nodes, 19080, 19081, str(root / "ctl.sock"))
        local.atomic_write(config, _encode(data))
        return subprocess.run(
            ["/usr/local/bin/mihomo", "-t", "-d", name, "-f", str(config)],
            cwd=name, env={"HOME": name, "PATH": "/usr/bin:/bin"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=15, check=False,
        ).returncode == 0


def _stage(raw):
    if len(raw) > _LIMIT:
        return {"ok": False, "error": "too_large"}
    try:
        nodes = _decode(raw)
        payload = _encode({"proxies": nodes})
    except (ValueError, TypeError, RecursionError, OverflowError):
        return {"ok": False, "error": "invalid_input"}
    if not nodes:
        return {"ok": False, "error": "no_candidates"}
    if len(payload) > _LIMIT:
        return {"ok": False, "error": "too_large"}

    folder = Path.home() / ".local/state/jarvis-network"
    local.private_dir(folder)
    with local.locked(folder / "guard.lock"):
        try:
            if not _validate(nodes, folder):
                return {"ok": False, "error": "invalid_pool"}
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return {"ok": False, "error": "unavailable"}
        local.atomic_write(folder / "incoming.json", payload)
    return {"ok": True, "count": len(nodes)}


def main():
    """Emit only fixed diagnostics, even if a parser included a secret in its error."""
    try:
        result = _stage(sys.stdin.buffer.read(_LIMIT + 1))
    except RuntimeError as error:
        result = {"ok": False, "error": "busy" if error.args == ("busy",) else "storage"}
    except OSError:
        result = {"ok": False, "error": "storage"}
    except Exception:
        result = {"ok": False, "error": "unavailable"}
    print(json.dumps(result, separators=(",", ":")))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
