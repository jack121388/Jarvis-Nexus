"""One step of the local network watchdog. No I/O or implicit clock."""

_BACKOFF = (60, 120, 240, 300)
_FAILURE_GAP = 120
_HEALTHY_GAP = 240
_STABLE_TIME = 120


def committed(state: dict, current: str, now: int) -> dict:
    """Start a clean run after the active route has been verified."""
    if type(current) is not str or not current or type(now) is not int or now < 0:
        return {}
    return {"version": 1, "active": current, "seen": now, "failures": 0, "healthy": 0,
            "cursor": 0, "rounds": 0, "retry": 0}


def _choices(nodes, current):
    if (type(nodes) is not list or current not in nodes
            or any(type(node) is not str or not node for node in nodes)):
        return None
    order = list(dict.fromkeys(nodes))
    start = order.index(current)
    return order[start + 1:] + order[:start]


def _restore(state, fresh, pool_size):
    if (type(state) is not dict or state.keys() != fresh.keys()
            or state["active"] != fresh["active"]
            or any(type(v) is not int or v < 0 for k, v in state.items() if k != "active")
            or state["healthy"] > state["seen"] + 1 or (state["healthy"] and state["failures"])
            or state["version"] != 1 or state["failures"] > 2
            or state["cursor"] >= max(1, pool_size) or state["rounds"] > len(_BACKOFF)
            or state["retry"] > state["seen"] + _BACKOFF[-1]):
        return None
    restored = state.copy()
    if fresh["seen"] < restored["seen"]:
        # A wall-clock correction must not pin us to an old deadline.
        restored.update(seen=fresh["seen"], failures=0, healthy=0, retry=0)
    return restored


def validated(state: dict, nodes: list, current: str, now: int):
    """Return a checked copy or None. Pending transactions use the original route."""
    fresh = committed(state, current, now)
    choices = _choices(nodes, current)
    if not fresh or choices is None:
        return None
    return _restore(state, fresh, len(choices))


def plan(state: dict, nodes: list, current: str, verdict: str, now: int) -> tuple[dict, str]:
    """Persist the returned state *before* probing the optional candidate.

    Only the live current route is authoritative. A failed preflight or switch
    needs no further mutation, so even a killed worker advances around the pool.
    """
    fresh = committed(state, current, now)
    choices = _choices(nodes, current)
    if not fresh or choices is None:
        return fresh, ""

    result = _restore(state, fresh, len(choices)) or fresh.copy()
    elapsed = now - result["seen"]
    result["seen"] = now
    if not choices:
        result.update(rounds=0, retry=0)

    if verdict == "ok":
        # A single good sample breaks a failure streak. Keep the next choice
        # until sustained recovery so a flapping route cannot starve the tail.
        result["failures"] = 0
        # Zero means no streak. Adding one also represents epoch time zero.
        if not result["healthy"] or elapsed > _HEALTHY_GAP:
            result["healthy"] = now + 1
        if now + 1 - result["healthy"] >= _STABLE_TIME:
            return fresh, ""
        return result, ""

    result["healthy"] = 0
    if verdict == "down":
        if not result["failures"] or elapsed > _FAILURE_GAP:
            result["failures"] = 1
        elif elapsed:
            result["failures"] = 2
        if result["failures"] < 2:
            return result, ""
    else:
        result["failures"] = 0
        if verdict != "region":
            return result, ""

    if not choices or now < result["retry"]:
        return result, ""

    return _advance(result, choices, now)


def followup(state: dict, nodes: list, current: str, now: int) -> tuple[dict, str]:
    """Continue the same failed sweep without crossing its backoff boundary."""
    result = validated(state, nodes, current, now)
    if (result is None or result["seen"] != now or result["failures"] != 2
            or not result["cursor"] or result["retry"] != now + 1):
        return state, ""
    return _advance(result, _choices(nodes, current), now)


def _advance(result, choices, now):
    candidate = choices[result["cursor"]]
    result["cursor"] = (result["cursor"] + 1) % len(choices)
    if result["cursor"] == 0:
        result["rounds"] = min(len(_BACKOFF), result["rounds"] + 1)
        result["retry"] = now + _BACKOFF[result["rounds"] - 1]
    else:
        result["retry"] = now + 1  # Ignore a repeated call for the same tick.
    return result, candidate
