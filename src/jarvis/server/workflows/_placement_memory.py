"""Parse explicit per-card VRAM lower bounds, keeping memory out of file sizes."""
from __future__ import annotations

import re


_UNITS = {"g": 10**9, "mb": 10**6, "gb": 10**9, "tb": 10**12,
          "mib": 2**20, "gib": 2**30, "tib": 2**40}
_AMOUNT = (r"(?<![\d.])(?P<amount>[0-9]{1,6}(?:\.[0-9]{1,4})?)\s{0,8}"
           r"(?P<unit>mib|gib|tib|mb|gb|tb|g)(?![a-z])")
_MIN = (r"(?:(?:要求|需要)?(?:至少(?:要|为)?|最少|不(?:低|小|少)于|大于(?:或)?等于|>=|≥)"
        r"|最低(?:要求)?|需要?|要求|"
        r"(?<![a-z])(?:at least|no less than|minimum(?: of)?|requires?|needs?)(?![a-z]))")
_MEMORY = (r"(?P<free>可用|剩余|空闲|free |available )?"
           r"(?:(?P<vram>显存(?:容量)?|(?<![a-z])(?:vram|(?:video|gpu) (?:memory|ram)))"
           r"|内存|(?<![a-z])(?:ram|memory))(?![a-z])")
_MORE = r"及以上|以上|\+|or more"
_TAIL = r"(?:\s{0,8}(?P<after>" + _MORE + r"))?"
_FIRST = re.compile(_MEMORY + r"\s{0,8}(?:[:：]\s{0,8})?(?P<minimum>" + _MIN
                    + r")?\s{0,8}(?:[为:：=]\s{0,8})?" + _AMOUNT + _TAIL)
_LAST = re.compile(r"(?P<minimum>" + _MIN + r")?\s{0,8}" + _AMOUNT
                   + r"\s{0,8}(?:(?P<more>" + _MORE + r")\s{0,8})?(?:(?:of|的)\s{0,8})?" + _MEMORY + _TAIL)


def _bytes(match):
    # Use exact units and round fractional bytes upwards for a lower bound.
    whole, _, fraction = match["amount"].partition(".")
    denominator = 10 ** len(fraction)
    numerator = int(whole + fraction) * _UNITS[match["unit"]]
    return (numerator + denominator - 1) // denominator


def requirements(text):
    """Return remaining text, minimum card size and minimum currently free VRAM."""
    total = free = 0

    def memory(match):
        nonlocal total, free
        if match["vram"] and (match["minimum"] or match["after"] or match.groupdict().get("more")):
            if match["free"]:
                free = max(free, _bytes(match))
            else:
                total = max(total, _bytes(match))
        return " "

    remaining = _LAST.sub(memory, _FIRST.sub(memory, text))
    return remaining, total, free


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
        if not sampled or free is None:
            return "unverified"
        if free < intent.min_free_vram or sampled < intent.min_vram:
            return "need_gpu"
        return ""
    largest = max(capacity or 0, sampled or 0)
    if not largest:
        return "unverified"
    return "" if largest >= intent.min_vram else "need_gpu"
