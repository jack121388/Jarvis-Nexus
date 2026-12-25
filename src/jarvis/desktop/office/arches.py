"""Window bays and foreground furnishings for three of the office interiors."""

from functools import lru_cache
from math import isqrt, sin, sqrt
from random import Random

from PySide6.QtGui import QColor


@lru_cache(maxsize=256)
def _ink(hex_code):
    return QColor("#" + hex_code)


def _brush(p):
    def rect(x, y, width, height, color):
        p.fillRect(x, y, width, height, _ink(color))
    return rect


def _bands(r, x, y, width, *layers):
    for height, color in layers:
        r(x, y, width, height, color)
        y += height


def _disc(r, x, y, radius, color, hole=0):
    # Scan the ring one pixel at a time so the view through it stays intact.
    for dy in range(-radius, radius + 1):
        a = isqrt(radius * radius - dy * dy)
        if abs(dy) < hole:
            b = isqrt(hole * hole - dy * dy)
            r(x - a, y + dy, a - b, 1, color)
            r(x + b + 1, y + dy, a - b, 1, color)
        else:
            r(x - a, y + dy, a * 2 + 1, 1, color)


def _horizon(r, w, bottom, top, amplitude, span, shade, rim):
    for x in range(0, w, 3):
        t = x / span
        y = top + round(amplitude * (sin(t) + .34 * sin(3 * t - 1)))
        r(x, y, min(3, w - x), bottom - y, shade)
        r(x, y, min(3, w - x), 2, rim)


def _reflection(r, w, top, depth, seed):
    rng = Random(seed)
    for _ in range(min(w // 4, 550)):
        length = rng.randrange(2, 16)
        r(rng.randrange(w - length), top + rng.randrange(depth), length, 1,
          rng.choice(("8cfffde9", "66fcf5cc", "40466390")))


def _palm(r, x, y, height, trunk, leaves):
    for i in range(height):
        offset = (height - i) ** 2 * 6 // height ** 2
        r(x + offset, y + i, 3 + i // 14, 1, trunk if i % 5 else "683852")
    for side in (-1, 1):
        for span, lift in ((12, 13), (22, 7), (15, 1)):
            for i in range(span):
                dy = round((i * (i - 1.66 * span) / span ** 2) * lift * 1.6 + 3 * (i / span) ** 4)
                u = x + 7 + side * i
                r(u, y + dy, 2, 3 + (i % 3) * 2, leaves)
                r(u, y + dy, 2, 1, "77a962")
    for dx, dy in ((4, 2), (9, 1), (7, 5)):
        r(x + dx, y + dy, 2, 3, "cc6b33")


def oasis(p, w, h):
    """Sandstone arcades looking west across a palm-fringed spring."""
    r, mid = _brush(p), w // 2
    _bands(r, 0, 0, w, (18, "c16c85"), (14, "e17b78"), (9, "f89670"),
           (9, "ffac64"), (18, "ffd38a"), (10, "e49958"), (26, "32a89b"))
    for radius, color in ((28, "30ffce6e"), (22, "57ffd872"), (16, "ffcb61"), (14, "fff4aa")):
        _disc(r, mid, 48, radius, color)
    for x in range(48, w - 63, 153):
        r(x, 38, 25, 2, "ffa081")
        r(x + 12, 40, 46, 1, "ffc37a")
        r(x - 25, 49, 42, 2, "ffda87")
    _horizon(r, w, 75, 57, 5, 35, "db7c53", "ffc778")
    _horizon(r, w, 75, 64, 7, 59, "a95547", "f69f51")
    _horizon(r, w, 76, 69, 4, 23, "f4ab57", "f9c277")
    _bands(r, 0, 76, w, (2, "ffe383"), (2, "8ae2bf"), (4, "46cbb3"), (8, "258f90"))
    for i in range(8):
        radius = 5 + i + i % 3 * 5
        r(mid - radius, 77 + 2 * i, 2 * radius, 1, "ffe890")
    _reflection(r, w, 78, 13, 58)
    bays = 2 * (w // 300) + 1
    for i in range(bays):
        left, right = i * w // bays, (i + 1) * w // bays
        if i in (0, bays - 1):
            tree = left + 33 if i == 0 else right - 51
            _palm(r, tree, 48, 45, "64313d", "274d45")
            _palm(r, tree + (30 if i == 0 else -32), 61, 29, "853e42", "366953")
        # Deep scalloped intrados, with stepped gilt and clay bands.
        width = right - left
        for j in range(0, width, 2):
            u = 2 * j / width - 1
            depth = 43 - round(39 * sqrt(1 - u * u))
            _bands(r, left + j, 0, min(2, width - j), (depth, "ad5141"),
                   (3, "f8b862"), (3, "8f4241"), (2, "ffdc8b"))
        if i != bays // 2:
            x = (left + right) // 2
            r(x - 1, 9, 2, 30, "764243")
            _disc(r, x, 47, 12, "66ffcf52")
            _disc(r, x, 47, 8, "813833")
            _disc(r, x, 47, 6, "ffb224")
            r(x - 2, 42, 4, 10, "fff6ba")
            for y in (39, 54):
                r(x - 5, y, 11, 2, "794334")
                r(x - 4, y, 8, 1, "ffd357")
            r(x - 1, 56, 3, 5, "a14a3c")
    for i in range(bays + 1):
        x = min(w - 15, max(15, i * w // bays))
        for padding, color in ((12, "7a343b"), (10, "bd6550"), (7, "f6ad65"), (4, "ffe39d")):
            r(x - padding, 30, padding * 2, 65, color)
        for y in (30, 84):
            _bands(r, x - 15, y, 30, (2, "ffdb8a"), (2, "cd7752"), (3, "227a76"), (3, "924343"))
            r(x - 2, y + 3, 4, 4, "ffbd55")
    _bands(r, 0, 93, w, (2, "ffdd8c"), (3, "cf7053"), (2, "653748"), (2, "ae5c44"), (2, "74373a"))

    # Glazed planter and brass-bound travelling chest.
    y = h - 36
    r(10, y + 22, 52, 5, "50622741")
    _palm(r, 27, y - 33, 34, "733641", "1c675d")
    _disc(r, 32, y + 10, 15, "733537")
    _disc(r, 31, y + 10, 13, "198080")
    _disc(r, 26, y + 8, 6, "39b4a0")
    for dy, width in ((0, 24), (15, 28), (24, 18)):
        _bands(r, 32 - width // 2, y + dy, width, (2, "ffcc64"), (2, "a35141"))
    x = w - 67
    r(x - 4, y + 20, 58, 5, "50622741")
    r(x + 4, y - 11, 41, 9, "6d323e")
    r(x, y - 7, 49, 29, "582d3e")
    _bands(r, x + 2, y - 6, 45, (3, "ffcf66"), (6, "ba4c35"), (2, "ffc44d"),
           (3, "682739"), (8, "9a3740"), (3, "da8039"))
    for offset in (5, 38):
        r(x + offset, y - 9, 6, 29, "d68439")
        r(x + offset, y - 9, 3, 27, "ffd775")
    _disc(r, x + 24, y + 7, 6, "ffcd4b")
    _disc(r, x + 24, y + 7, 3, "1a9078")


_BOOKS = ("a85651", "cc905f", "61809e", "7472a1", "af5680", "649682", "854945", "a17d50")


def _shelf(r, x, width):
    rng = Random(254)
    r(x, 0, width, 92, "321d37")
    for y in range(22, 92, 23):
        u = x + 5
        while u < x + width - 9:
            size, tall = rng.randrange(4, 9), rng.randrange(11, 20)
            r(u, y - tall, size, tall, rng.choice(_BOOKS))
            r(u, y - tall, 1, tall, "99422b43")
            r(u + 2, y - tall + 2, size - 3, 1, "f5bb70")
            if size > 5:
                r(u + 2, y - 6, size - 3, 2, "dfae7d")
            u += size
        _bands(r, x, y, width, (1, "f6a569"), (3, "87484b"), (2, "48233d"))
    for u in (x, x + width - 5):
        r(u, 0, 5, 95, "87494a")
        r(u + 1, 0, 2, 94, "c27a52")


def _candle(r, x, base, height):
    y = base - height
    _disc(r, x, y - 4, 13, "28ff9941")
    _disc(r, x, y - 4, 7, "73ffbb39")
    r(x - 2, y - 7, 5, 6, "ffc436")
    r(x, y - 10, 2, 8, "ffe762")
    r(x - 1, y - 5, 3, 4, "ffffc1")
    r(x - 2, y, 5, height, "ce845e")
    r(x - 2, y, 3, height, "fff1ac")
    _bands(r, x - 4, base - 2, 9, (2, "f9c667"), (2, "995136"))


def library(p, w, h):
    """A vaulted gallery, with one moonlit bay and jewel-toned side lights."""
    r, mid = _brush(p), w // 2
    _bands(r, 0, 0, w, (24, "281948"), (12, "363175"), (10, "444697"),
           (14, "5958b3"), (15, "907bcd"), (29, "cc91d6"))
    rng = Random(73)
    for _ in range(min(400, w // 3)):
        x, y = rng.randrange(92, w - 92), rng.randrange(10, 73)
        r(x, y, 2, 1, "e5dcff")
        if x % 5 == 0:
            r(x, y - 2, 1, 5, "faedbe")
            r(x - 2, y, 5, 1, "faedbe")
    for radius, color in ((27, "29e6c1ff"), (21, "4ff4ddff"), (16, "9cffe8fd"), (14, "fff6d5")):
        _disc(r, mid, 51, radius, color)
    for dx, dy, size in ((-7, 6, 3), (-9, 0, 2), (6, -5, 3), (0, 10, 1)):
        _disc(r, mid + dx, 51 + dy, size, "ffe2ba")
    _horizon(r, w, 94, 73, 5, 26, "6854a1", "a28bdc")
    _horizon(r, w, 94, 81, 7, 21, "423f77", "675190")
    for x in range(90, w - 90, 17):
        y = rng.randrange(67, 82)
        r(x - 6, y, 12, 95 - y, "302b58")
        for i in range(5):
            r(x - i - 1, y - 10 + i * 2, i * 2 + 2, 2, "302b58")
        r(x - 2, y + 3, 2, 4, "ffbe71")
    shelf = 92
    for x in (0, w - shelf):
        _shelf(r, x, shelf)
    bays = 2 * ((w - 2 * shelf) // 240) + 1
    for i in range(bays):
        left = shelf + i * (w - shelf * 2) // bays
        right = shelf + (i + 1) * (w - shelf * 2) // bays
        center, half = (left + right) // 2, (right - left) // 2
        if i != bays // 2:
            for side in (-1, 1):
                u = center + side * (half // 2)
                for j in range(-17, 18):
                    width = 1 + (17 - abs(j)) // 2
                    r(u - width, 52 + j, width * 2, 1, "edba84")
                    r(u - width + 1, 52 + j, width * 2 - 1, 1, "9f75dc" if i % 2 else "38a7b7")
                r(u, 26, 1, 63, "ffc398")
            r(center - 1, 18, 3, 70, "452650")
            r(left, 72, right - left, 3, "382355")
        # A stepped pointed vault with gold leading around each light.
        for j in range(left, right, 2):
            t = abs(j - center) / half
            depth = 4 + round(14 * t + 18 * t ** 4)
            _bands(r, j, 0, min(2, right - j), (depth, "3d2346"), (3, "8c4753"),
                   (2, "f2a85d"), (4, "2a173e"), (2, "9485c4"))
        for x in (left, right):
            r(x - 6, 0, 12, 94, "2c173b")
            r(x - 4, 0, 8, 94, "7b4053")
            r(x - 2, 0, 2, 94, "bf7554")
            _bands(r, x - 8, 39, 16, (2, "f9c876"), (3, "a76148"), (2, "522448"))
        if i:
            _candle(r, left, 87, 22)
    _bands(r, 0, 92, w, (1, "fec57e"), (3, "803f48"), (3, "402043"), (1, "c47849"), (4, "311832"))
    for x in (57, w - 74):
        for dx, tall in ((0, 12), (10, 20), (20, 10)):
            _candle(r, x + dx, 91, tall)

    # Book stacks support a brass globe on one side, an astrolabe on the other.
    for x in (35, w - 39):
        y = h - 19
        r(x - 26, y + 2, 59, 7, "66200d2e")
        for dx, tone in ((-2, "964a53"), (1, "365279"), (-6, "7c3958")):
            _bands(r, x - 20 + dx, y - 4, 43, (2, tone), (4, "f7d29c"), (2, tone))
            r(x - 20 + dx, y - 4, 7, 7, tone)
            y -= 8
        _bands(r, x - 12, y - 2, 24, (1, "f7cf68"), (3, "a55939"))
        r(x - 2, y - 11, 4, 9, "d58a40")
        y -= 26
        _disc(r, x, y, 19, "ffbd56", 17)
        if x == 35:
            _disc(r, x, y, 15, "2a4375")
            _disc(r, x - 2, y - 2, 13, "4093a6")
            for dx, dy, size in ((-8, -5, 5), (-5, 0, 5), (-6, 6, 3), (7, -1, 5), (2, -9, 3)):
                _disc(r, x + dx, y + dy, size, "a2c270")
        else:
            _disc(r, x, y, 12, "f6b55e", 11)
            for d in range(-17, 18):
                r(x + d, y + d // 3, 2, 2, "ffce6f")
                r(x - d // 3, y + d, 2, 2, "f4a360")
            _disc(r, x, y, 4, "ffe9b3")


def _boat(r, x, y, size):
    r(x, y - size, 1, size, "664664")
    r(x + 1, y - size, size // 4, 3, "e36251")
    for i in range(3, size):
        radius = i // 2
        r(x - radius, y - size + i, radius, 1, "fffbed")
        r(x + 2, y - size + i, i // 3, 1, "e1edf8")
    _bands(r, x - size // 2, y, size, (2, "c55b4a"), (2, "344963"))
    r(x - size // 3, y + 5, size, 1, "b7f6e3")


def coast(p, w, h):
    """Whitewashed sea terrace with a striped beacon on a rocky headland."""
    r, mid = _brush(p), w // 2
    _bands(r, 0, 0, w, (16, "479fda"), (18, "64c4f0"), (14, "8edff8"),
           (15, "c1f4f9"), (3, "fcf7d1"), (5, "358ab8"), (7, "28aec6"),
           (6, "33c6c7"), (8, "66dfcb"), (12, "a3efd5"))
    for x in range(90, w - 70, 148):
        y = 40 + (x // 3) % 12
        for dx, size in ((0, 6), (10, 12), (28, 16), (44, 8), (54, 5)):
            _disc(r, x + dx, y - size // 2, size, "fffdf1")
        _bands(r, x - 18, y, 87, (3, "fffdf1"), (5, "cef1ff"))
        r(x + 7, y + 8, 51, 1, "a2daee")
    _horizon(r, w, 67, 60, 4, 18, "73adc7", "98c8d7")
    _reflection(r, w, 67, 24, 437)
    _boat(r, mid - 98, 79, 23)
    _boat(r, mid + 35, 73, 15)
    for dx, y in ((-48, 43), (-34, 38), (-24, 45), (91, 49)):
        for i in range(-5, 6):
            r(mid + dx + i, y - abs(i) // 2, 1, 2, "38799a")

    # A single lighthouse, well clear of both the shutters and the central sign.
    x = mid + 177
    for i in range(-58, 59, 2):
        y = 66 + abs(i) // 6 + round(2 * sin(i / 5))
        _bands(r, x + i, y, 2, (3, "88bd77"), (3, "458988"), (78 - y, "517088"))
    r(x - 62, 84, 127, 2, "f5f9dc")
    for i in range(33):
        radius = 6 + i // 7
        red = (i // 8) % 2
        r(x - radius, 36 + i, radius * 2, 1, "a3434e" if red else "b7cddd")
        r(x - radius, 36 + i, radius * 2 - 4, 1, "ec5d47" if red else "fff9da")
    r(x - 2, 47, 3, 5, "394961")
    r(x - 3, 61, 6, 8, "405977")
    _bands(r, x - 10, 33, 20, (2, "244161"), (2, "53677d"))
    r(x - 6, 23, 12, 10, "294568")
    r(x - 4, 24, 8, 8, "ffbc52")
    r(x - 3, 24, 3, 8, "fffeae")
    r(x, 10, 1, 9, "485f82")
    for i in range(7):
        r(x - 2 - i, 16 + i, 4 + 2 * i, 1, "d74441")
    r(x - 8, 23, 16, 1, "743649")

    _bands(r, 0, 0, w, (2, "84c1d4"), (4, "fffde2"), (2, "92cede"))
    for x in (0, w - 60):
        r(x, 0, 60, 97, "416e9a")
        for y in range(4, 94, 7):
            _bands(r, x + 5, y, 50, (2, "a4e4fc"), (3, "539ec6"), (2, "336999"))
        for dx in (1, 53):
            r(x + dx, 0, 6, 94, "63badd")
            r(x + dx, 0, 2, 94, "a0dbf3")
    for x in (60, w - 76):
        r(x, 0, 16, 100, "9cbecb")
        r(x + 2, 0, 10, 99, "fffee2")
    _bands(r, 0, 88, w, (2, "fffcdb"), (3, "4388a6"), (3, "98d8d4"),
           (2, "fffcd9"), (4, "b6d4cf"), (2, "628da3"))
    for x in range(92, w - 87, 85):
        _bands(r, x - 3, 83, 7, (2, "f7f6df"), (3, "c48d56"), (10, "91644e"))
        r(x - 2, 88, 2, 7, "d8a475")

    # Coral life ring with four white lashings, and two slatted cargo crates.
    for x, y, width in ((w - 53, h - 69, 33), (w - 71, h - 41, 39), (w - 32, h - 34, 26)):
        r(x - 2, y + width - 13, width + 3, 5, "5845596b")
        r(x, y, width, width - 10, "674956")
        for u in range(x + 2, x + width - 4, 5):
            r(u, y + 1, 5, width - 13, "ab704c")
            r(u, y + 1, 4, width - 13, "efb46b")
        for dy in (1, width - 16):
            _bands(r, x + 1, y + dy, width - 2, (1, "ffe3a4"), (3, "c6884f"), (1, "8c5842"))
            for offset in (3, width - 5):
                r(x + offset, y + dy + 1, 2, 2, "5f5655")
    x, y = 35, h - 35
    r(x - 24, y + 21, 52, 6, "5245657e")
    r(x - 6, y - 40, 11, 61, "9f6444")
    r(x - 5, y - 39, 5, 57, "eeaf6e")
    _disc(r, x, y, 24, "784751", 12)
    _disc(r, x, y - 1, 22, "e45643", 13)
    _disc(r, x, y - 1, 19, "ff805b", 16)
    for side in (-1, 1):
        r(x - 5, y - 6 + side * 18, 10, 10, "ffffe6")
        r(x - 5 + side * 18, y - 6, 10, 10, "ffffe6")
