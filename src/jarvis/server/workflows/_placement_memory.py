"""Independent system RAM and per-card VRAM limits, separate from file sizes."""
from __future__ import annotations

import re


_UNITS = {"g": 10**9, "mb": 10**6, "gb": 10**9, "tb": 10**12,
          "mib": 2**20, "gib": 2**30, "tib": 2**40}
_AMOUNT = (r"(?<![\d.])(?P<amount>[0-9]{1,6}(?:\.[0-9]{1,4})?)\s{0,8}"
           r"(?P<unit>mib|gib|tib|mb|gb|tb|g)(?![a-z])")
_MIN = (r"(?:(?:要求|需要)?(?:至少(?:要|为|有)?|最少|不(?:低|小|少)于|大于(?:或)?等于|>=|≥)"
        r"|(?:要求|需要)?(?P<strict>大于|超过|>(?!=)|(?<![a-z])(?:more than|greater than)(?![a-z]))"
        r"|最低(?:要求)?|需要?|要求|"
        r"(?<![a-z])(?:at least|no less than|minimum(?: of)?|requires?|needs?)(?![a-z]))")
_FREE = r"(?:可用|剩余|空闲|(?<![a-z])(?:free|available)(?![a-z]))"
_MEMORY = (r"(?:(?P<free>" + _FREE + r")的?\s{0,8})?"
           r"(?:(?P<vram>显存(?:容量)?|(?<![a-z])(?:vram|gpu内存|(?:video|gpu)\s{1,4}(?:memory|ram)))"
           r"|(?:系统|物理|统一|运行)?内存(?:容量)?|(?<![a-z])(?:(?:system|physical) )?(?:ram|memory))(?![a-z])"
           r"(?:\s{0,8}(?P<available>" + _FREE + r"))?")
_MORE = r"及以上|以上|\+|or more|minimum(?![a-z])"
_JOIN = re.compile(r"\s*(?:和|与|及|以及|、|and)\s*")
_TAIL = r"(?:\s{0,8}(?P<after>" + _MORE + r"))?"
_FIRST = re.compile(_MEMORY + r"\s{0,8}(?:[:：]\s{0,8})?(?P<minimum>" + _MIN
                    + r")?\s{0,8}(?:[为:：=]\s{0,8})?" + _AMOUNT + _TAIL)
_LAST = re.compile(r"(?P<minimum>" + _MIN + r")?\s{0,8}" + _AMOUNT
                   + r"\s{0,8}(?:(?P<more>" + _MORE + r")\s{0,8})?(?:(?:of|的)\s{0,8})?" + _MEMORY + _TAIL)


def _bytes(match, strict):
    # Use exact units and round fractional bytes upwards for a lower bound.
    whole, _, fraction = match["amount"].partition(".")
    denominator = 10 ** len(fraction)
    numerator = int(whole + fraction) * _UNITS[match["unit"]]
    if strict:
        return numerator // denominator + 1
    return (numerator + denominator - 1) // denominator


def requirements(text):
    """Return the strongest explicit lower bound for each distinct resource."""
    limits = dict(min_vram=0, min_free_vram=0, min_ram=0, min_free_ram=0)

    # Resolve both word orders in original source order. A shared lower bound
    # applies across an immediate conjunction, never past another noun or verb.
    matches = [m for pattern in (_FIRST, _LAST) for m in pattern.finditer(text)]
    remaining, end, minimum, strict = [], 0, False, False
    for match in sorted(matches, key=lambda m: (m.start(), -m.end())):
        if match.start() < end:
            continue
        gap = text[end:match.start()]
        remaining.append(gap)
        end = match.end()
        explicit = bool(match["minimum"] or match["after"] or match.groupdict().get("more"))
        if explicit or not _JOIN.fullmatch(gap):
            minimum, strict = explicit, bool(match["strict"])
        if minimum:
            prefix = "min_free_" if match["free"] or match["available"] else "min_"
            key = prefix + ("vram" if match["vram"] else "ram")
            limits[key] = max(limits[key], _bytes(match, strict))
    remaining.append(text[end:])
    return " ".join(remaining), limits


def system(caps, stats, intent):
    """Do not infer free bytes from rounded percentages or add RAM to VRAM."""
    if not intent.min_ram and not intent.min_free_ram:
        return None
    total = stats.get("mem_total")
    values = [value for value in (total, caps.get("mem_total")) if value]
    # The OS can report less usable memory than the installed capacity.
    capacity = min(values) if values else None
    if intent.min_ram and (not capacity or capacity < intent.min_ram):
        return dict(free=False, required=intent.min_ram, available=capacity)
    if intent.min_free_ram:
        free = stats.get("mem_free")
        if not total or free is None or free > capacity:
            free = None
        if free is None or free < intent.min_free_ram:
            return dict(free=True, required=intent.min_free_ram, available=free)
    return None


def eligible(caps, stats, intent):
    """A reported board is sufficient. Never add boards or assume a vendor."""
    if not intent.min_vram and not intent.min_free_vram:
        return ""
    cuda = intent.profile == "cuda"
    capacity = caps.get("maxNvidiaVram" if cuda else "maxVram")
    # The sampled board can differ from the board with the most VRAM.
    sampled = stats.get("nvidia_vram_total" if cuda else "vram_total")
    if intent.min_free_vram:
        free = stats.get("vram_free")
        if not sampled or free is None or free > sampled:
            return "unverified"
        if free < intent.min_free_vram or sampled < intent.min_vram:
            return "need_gpu"
        return ""
    largest = max(capacity or 0, sampled or 0)
    if not largest:
        return "unverified"
    return "" if largest >= intent.min_vram else "need_gpu"
