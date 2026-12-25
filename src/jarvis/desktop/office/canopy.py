"""Wide views through the tea house, tree house and mountain lodge."""

from functools import lru_cache
from math import sin
from random import Random

from PySide6.QtGui import QColor


@lru_cache(maxsize=256)
def _ink(color):
    return QColor("#" + color)


def _blocks(p, width):
    # Crop the last repeat at the jamb, never scale the landmarks.
    def block(x, y, w, h, color):
        left, top = max(0, x), max(0, y)
        right, bottom = min(width, x + w), y + h
        if left < right and top < bottom:
            p.fillRect(left, top, right - left, bottom - top, _ink(color))
    return block


def _bands(b, x, y, width, *rows):
    for height, color in rows:
        b(x, y, width, height, color)
        y += height


def _tuft(b, x, y, r, palette):
    shadow, body, sun, edge = palette
    for dy, radius, color in ((1, r, shadow), (-1, r - 1, body), (-r // 3, r * 2 // 3, sun)):
        k = max(1, radius // 2)
        b(x - radius, y + dy - k // 2, 2 * radius, k + 1, color)
        b(x - radius + 2, y + dy - k, 2 * radius - 4, 2 * k, color)
    b(x - r // 2, y - r // 2, r // 2, 2, edge)
    b(x + 2, y - r // 3, 2, 1, edge)


def _hill(b, w, base, phase, color):
    for x in range(0, w, 6):
        rise = round(7 * sin(x / 37 + phase) + 4 * sin(x / 13 + phase))
        b(x, base - rise, 6, 14 + rise, color)


_CHERRY = ("b1527a", "ee88a0", "ffb5c4", "ffefd7")
_MOSS = ("235450", "418654", "87b943", "d2e875")


def sakura(p, w, h):
    b, rng = _blocks(p, w), Random(43)
    _bands(b, 0, 0, w, (18, "95cced"), (13, "bedff5"), (11, "ffdfda"),
           (21, "fff0cc"), (15, "86d5d8"), (20, "57b4c9"))
    # Snow line on the distant cone, and wisps of morning mist.
    peak = w // 2 - 96
    for i in range(20):
        r = 6 + i + i * i // 6
        b(peak - r, 18 + 2 * i, 2 * r, 2, "fff9ec" if i < 7 else "aca9d6")
        b(peak + i, 18 + 2 * i, r - i, 2, "c9d9ef" if i < 9 else "898cc9")
    for i in range(0, w, 68):
        b(i, 34 + i % 15, 54, 2, "acfff7ee")
    _hill(b, w, 50, 0, "c2b2cd")
    _hill(b, w, 57, 2, "958eb9")
    b(0, 62, w, 4, "9d858e")
    for x in range(0, w, 8):
        _tuft(b, x, 60 + rng.randrange(4), rng.randrange(5, 11), _CHERRY)
        b(x, 68 + rng.randrange(19), rng.randrange(4, 17), 1, "c3f1e7")
    # A vermilion drum bridge, with pickets and brass caps.
    for i in range(-17, 18):
        x, y = w // 2 + i * 4, 56 + i * i // 14
        _bands(b, x, y, 4, (2, "ffd399"), (4, "d4463c"), (3 + i * i // 58, "873844"))
        if i % 3 == 0:
            b(x, y - 15, 3, 15, "b03235")
            b(x - 1, y - 16, 5, 3, "ffb955")
        _bands(b, x, y - 11, 4, (2, "ff7252"), (2, "9b2636"))
        b(x + i % 3, 81 + (17 - abs(i)) // 3, 3, 2, "92d4746c")
    for side, origin in ((1, 31), (-1, w - 31)):
        for i in range(24):
            x, y = origin + side * (i + i * i // 12), 85 - 3 * i
            b(x - 9, y, 19, 5, "57354a")
            b(x - 5, y, 5, 5, "995569")
            b(origin + side * (30 + 5 * i), 55 - i, 7, 5, "67394c")
        for i in range(48):
            dx = rng.randrange(154)
            _tuft(b, origin + side * dx, rng.randrange(9, 41) - dx // 24, rng.randrange(8, 21), _CHERRY)
        for i in range(34):
            b(origin + side * rng.randrange(160), rng.randrange(39, 80), 3, 2, "ffe1df")
        # Suspended paper lantern, inside the veranda.
        x = origin + side * 27
        b(x, 0, 2, 74, "6b3539")
        _bands(b, x - 6, 19, 13, (5, "492639"), (30, "c63645"), (5, "492639"), (2, "f5ac63"))
        b(x - 10, 28, 21, 22, "d74943")
        b(x - 8, 26, 16, 26, "ff7954")
        b(x - 5, 26, 8, 26, "ffbc6d")
        for y in range(29, 52, 5):
            b(x - 9, y, 19, 1, "bd473f")
        b(x - 1, 62, 4, 12, "e85343")
    for x in (0, w // 3 - 6, w * 2 // 3 - 6, w - 13):
        b(x, 0, 13, 97, "643247")
        b(x + 1, 0, 8, 97, "ad594c")
        b(x + 2, 0, 2, 97, "e9a96d")
        b(x - 5, 5, 23, 7, "643247")
        b(x - 3, 11, 19, 2, "ed9261")
    _bands(b, 0, 0, w, (4, "763541"), (2, "ca7556"), (3, "512b40"))
    _bands(b, 0, 89, w, (2, "6d3443"), (4, "ffb978"), (3, "cc7051"), (4, "96494b"), (2, "623445"))
    # Flowering bonsai in a celadon dish and a tray with a pot and tea bowl.
    for x in (10, w - 66):
        b(x, h - 24, 56, 5, "55432637")
    for i in range(7):
        b(33 + i, h - 36 - i * 4, 6, 5, "683b45")
    b(24, h - 53, 34, 4, "683b45")
    for x, dy, r in ((23, 56, 14), (49, 59, 14), (37, 67, 16), (17, 46, 10)):
        _tuft(b, x, h - dy, r, _CHERRY)
    _bands(b, 15, h - 38, 41, (3, "7cddd3"), (3, "22515e"))
    _bands(b, 19, h - 32, 33, (6, "46949a"), (3, "3a4051"))
    _bands(b, w - 70, h - 30, 61, (2, "ffbc63"), (5, "a34237"), (2, "632d38"))
    b(w - 49, h - 46, 12, 13, "985145")
    b(w - 46, h - 43, 6, 7, "f3bb92")
    b(w - 69, h - 44, 8, 5, "466481")
    _bands(b, w - 65, h - 45, 21, (4, "e5ede0"), (3, "6599b1"), (6, "f9ffe5"), (2, "506289"))
    b(w - 61, h - 49, 13, 4, "466481")
    b(w - 57, h - 52, 5, 3, "ffecce")
    _bands(b, w - 30, h - 41, 13, (2, "fff2e4"), (2, "8ca455"), (5, "8ec8ce"), (2, "414b70"))


def _trunk(b, x, r, rng):
    b(x - r, 0, 2 * r, 94, "422a31")
    for u in range(-r + 2, r - 2, 4):
        tone = "965230" if u < 0 else "65372a"
        b(x + u, 0, 4, 94, tone)
        b(x + u, rng.randrange(36), 2, rng.randrange(16, 53), "d98a43" if u < 0 else "854830")
    for i in range(12):
        b(x - r - i, 72 + 2 * i, r * 2 + i * 2, 2, "673725")
        b(x - r + 2 - i, 72 + 2 * i, 6, 2, "98522e")
    for y in (35, 50, 56):
        _bands(b, x + r - y % 7, y, y % 9 + 6, (2, "f8c65f"), (3, "ae4c27"), (1, "472b26"))


def _mushroom(b, x, y, r):
    b(x - 3, y - r - 1, 7, r, "7e422a")
    b(x - 2, y - r, 4, r - 1, "ffe7ad")
    _bands(b, x - r, y - r - 5, 2 * r, (5, "ab3025"), (2, "ffd078"), (1, "673a2d"))
    b(x - r + 2, y - r - 8, 2 * r - 4, 7, "e44b29")
    b(x - r // 2, y - r - 10, r, 3, "ff8345")
    b(x - r + 3, y - r - 5, 3, 3, "fff7c7")
    b(x + 2, y - r - 8, 2, 2, "fff7c7")


def forest(p, w, h):
    b, rng = _blocks(p, w), Random(42)
    _bands(b, 0, 0, w, (21, "fcf194"), (35, "bedf83"), (48, "90c787"))
    # A receding forest, framed by the supports of the suspension bridge.
    for step, tone in ((24, "9dce76"), (57, "5ba274")):
        for x in range(0, w, step):
            x += rng.randrange(0, 18)
            b(x, 0, step // 4, 81, tone)
            for i in range(7):
                b(x + 2 * i, 34 - 2 * i, 8, 3, tone)
    _hill(b, w, 48, 2, "70ac6d")
    _hill(b, w, 62, 4, "498971")
    b(0, 75, w, 21, "315e54")
    for x in range(0, w, 116):
        for i in range(23):
            b(x + 55 - 3 * i, i * 4, 21, 4, "42fff38f")
            b(x + 82 - 3 * i, i * 4, 5, 4, "72fffeb6")
    for x in range(0, w, 14):
        _tuft(b, x, rng.randrange(76, 88), rng.randrange(11, 21), _MOSS)
    center = w // 2
    for x, r in ((28, 26), (w - 26, 25), (center - 118, 13), (center + 106, 17)):
        _trunk(b, x, r, rng)
    for x in range(0, w, 19):
        _tuft(b, x, rng.randrange(0, 11), rng.randrange(16, 27), _MOSS)
    # Twisting creepers, with paired leaves and occasional gold flower buds.
    for x in range(65, w, 103):
        if abs(x - center) < 129:
            continue
        for i in range(rng.randrange(7, 17)):
            u, y = x + round(3 * sin(i * .7)), 9 + 3 * i
            b(u, y, 3, 4, "315535")
            if i % 3 == 2:
                b(u - 4, y - 3, 5, 4, "88b638")
                b(u + 3, y + 1, 5, 4, "61982d")
        b(u - 1, y + 3, 5, 5, "ffbe50")
    for i in range(-20, 21):
        x, y = center - 20 + 5 * i, 83 - i * i // 22
        _bands(b, x, y, 5, (2, "ffc174"), (3, "88472f"), (2, "55322a"))
        if i % 3 == 0:
            b(x, y - 12, 3, 17, "713b2c")
        b(x, y - 13, 5, 2, "6b492d")
    # Shingled lookout, projecting deck and ladder.
    x = center + 102
    b(x - 30, 33, 60, 34, "4c2e2b")
    for y in range(38, 65, 5):
        b(x - 27, y, 54, 4, "bf733a")
    for u in (x - 21, x - 2):
        b(u - 2, 43, 15, 16, "572a2b")
        b(u, 45, 11, 12, "ffe771")
        b(u + 5, 45, 1, 13, "bb5c25")
        b(u, 51, 12, 1, "bb5c25")
    b(x + 15, 46, 11, 21, "76402e")
    b(x + 16, 55, 2, 2, "ffd967")
    b(x + 16, 15, 8, 19, "824730")
    for i in range(10):
        y = 13 + i * 3
        b(x - 5 - i * 4, y, 10 + i * 8, 4, "963c26")
        b(x - 4 - i * 4, y, 4 + i * 4, 2, "f09c38")
        b(x, y, 4 + i * 4, 2, "d86c25")
    _bands(b, x - 41, 66, 81, (2, "ecc273"), (3, "955328"), (3, "512e22"))
    for i in range(5):
        b(x + 14, 75 + i * 4, 13, 2, "f5cb82")
    for u in (14, 25):
        b(x + u, 72, 2, 24, "935535")
    _bands(b, 0, 91, w, (2, "5e3a26"), (3, "ffda82"), (5, "a55532"), (3, "653c2a"))
    for u in range(0, w, 34):
        b(u, 93, 2, 7, "714426")
        b(u + 5, 96, 2, 2, "5d3727")
    for u in (34, w - 44):
        b(u - 27, h - 26, 62, 9, "56321830")
        _tuft(b, u, h - 32, 23, _MOSS)
    _mushroom(b, 27, h - 24, 17)
    _mushroom(b, 56, h - 20, 10)
    stump = w - 62
    b(stump, h - 55, 39, 32, "693428")
    for i in range(6):
        b(stump + i * 6, h - 54, 4, 27, "ab582a")
    _bands(b, stump - 2, h - 58, 43, (2, "71361c"), (8, "ffc572"), (3, "894932"))
    b(stump + 6, h - 54, 24, 4, "d57d3d")
    b(stump + 10, h - 53, 16, 2, "ffe196")
    _mushroom(b, w - 21, h - 21, 8)


def _pine(b, x, base, height, dark, light):
    b(x - 1, base - height, 3, height, dark)
    for i in range(4):
        r = 2 + i * height // 14
        y = base - height + (i + 1) * height // 5
        b(x - r + 2, y - 3, 2 * r - 3, 4, dark)
        b(x - r, y, 2 * r + 1, 3, dark)
        b(x - r, y - 1, r + 1, 2, light)
        b(x - r // 2, y - 3, r, 2, light)


def snow(p, w, h):
    b, rng = _blocks(p, w), Random(177)
    _bands(b, 0, 0, w, (17, "18204e"), (15, "263574"), (17, "494c94"),
           (19, "847db9"), (24, "cae7fb"), (12, "442739"))
    # Translucent northern lights between the rafters and the mountain skyline.
    for x in range(0, w, 4):
        y = round(21 + 10 * sin(x / 52) + 6 * sin(x / 25))
        _bands(b, x, y - 13, 4, (6, "3676efa4"), (8, "573ae6b2"),
               (4, "9693ffd0"), (3, "6951e8d8"), (7, "396ff0ec"))
        b(x, y - rng.randrange(12), 2, 13, "205affe3")
    for i in range(w // 11):
        x, y = rng.randrange(w), rng.randrange(7, 44)
        b(x, y, 1, 1, "dfe8ff")
        if i % 11 == 0:
            b(x - 1, y, 3, 1, "fff5cb")
            b(x, y - 2, 1, 5, "fff5cb")
    for x in range(42, w, 106):
        top = rng.randrange(21, 38)
        for dy in range(0, 68 - top, 2):
            r = dy * 2 + 2
            edge = x + dy // 2 + (dy // 6 % 3 - 1) * 2
            b(x - r, top + dy, edge - x + r, 2, "d7f6ff" if dy < 18 else "9bb6e7")
            b(edge, top + dy, x + r - edge, 2, "8091ce" if dy < 14 else "5266a1")
            if dy > 6:
                b(x - r // 2, top + dy, dy // 2, 2, "768cd0")
    for x in range(0, w, 12):
        _pine(b, x, 71, rng.randrange(10, 25), "4e6b9e", "a6d4f9")
    _bands(b, 0, 70, w, (4, "c2dafc"), (6, "a2c4e8"), (7, "ecfaff"))
    for x in range(33, w, 37):
        if abs(x - w // 2) > 43:
            _pine(b, x, 87, rng.randrange(21, 46), "22395c", "e4f3fd")
    for x in range(22, w, 17):
        b(x, 86 - rng.randrange(4), 18, 5, "f6fbff")
    # Front window, log walls and a frosted sill.
    for x in (w // 3, 2 * w // 3):
        b(x, 0, 10, 96, "412a36")
        b(x + 1, 0, 5, 96, "935947")
        b(x + 2, 0, 1, 96, "c49979")
    _bands(b, 0, 88, w, (2, "55405a"), (3, "ba8c76"), (4, "8a5346"), (4, "60363a"), (3, "402739"))
    for x, width in ((0, 63), (w - 87, 87)):
        b(x, 0, width, 104, "4d2a34")
        for i in range(9):
            _bands(b, x + 2, 12 * i, width - 5, (1, "c68c65"), (4, "9f5d43"), (2, "80463a"))
            b(x + 3, i * 12 + 4, rng.randrange(8, 50), 1, "c78251")
    _bands(b, 0, 0, w, (2, "e39555"), (5, "874634"), (2, "4c2831"))
    for x in (24, 43):
        b(x, 11, 1, 19, "472937")
        b(x - 8, 25, 16, 26, "563346")
        _bands(b, x - 6, 27, 12, (4, "ae3f42"), (4, "ffb05a"), (4, "ffe8af"),
               (4, "b33134"), (3, "fae2b9"), (2, "d54745"))
        b(x - 10, 48, 10, 5, "6a3742")
        b(x - 9, 47, 9, 5, "e94f45")
    # Stone chimney, firebox and an amber cast on the mantel.
    hearth = w - 44
    for i in range(9):
        width = min(74, 45 + max(0, i - 2) * 12)
        x = hearth - width // 2
        _bands(b, x, i * 11, width, (2, "b78368"), (6, "73515a"), (3, "4d3547"))
        b(x + 13 + i % 2 * 16, i * 11, 3, 11, "473041")
    _bands(b, hearth - 41, 41, 82, (2, "ffbe61"), (6, "9b5632"), (3, "492a32"))
    b(hearth - 26, 56, 52, 39, "462433")
    b(hearth - 22, 59, 44, 36, "671d20")
    for x, tip in ((-15, 74), (-6, 60), (7, 68), (16, 75)):
        for y in range(tip, 91, 3):
            u = hearth + x + round(2 * sin(y / 4))
            r = min(6, (y - tip) // 3 + 1)
            b(u - r, y, 2 * r, 3, "eb4c23")
            b(u - r // 2, y + 5, r, 3, "ffbc38")
    _bands(b, hearth - 16, 86, 32, (4, "fff985"), (2, "ff7629"), (4, "83392b"))
    _bands(b, hearth - 39, 95, 78, (3, "e89556"), (4, "914139"), (2, "52282d"))
    # Birch sledge with bent runners, and split logs stacked beside the hearth.
    for x in (10, w - 73):
        b(x, h - 22, 62, 7, "5845233d")
    for y in (h - 35, h - 21):
        for x in (26, 58):
            b(x, y - 11, 4, 13, "542938")
        b(14, y, 57, 3, "bb373a")
        b(10, y - 6, 5, 8, "bb373a")
        b(12, y - 7, 8, 2, "ff8358")
        b(16, y + 3, 55, 2, "7c3b3d")
    for i in range(3):
        _bands(b, 20, h - 49 + 6 * i, 48, (2, "ffce85"), (3, "b86937"), (1, "532739"))
    for i in range(3):
        for j in range(3 - i):
            x, y = w - 70 + 8 * i + j * 16, h - 36 - 13 * i
            _bands(b, x + 3, y - 3, 20, (3, "c87242"), (9, "773832"), (2, "4e2430"))
            b(x, y, 15, 15, "432333")
            b(x + 2, y + 2, 11, 11, "e39c54")
            b(x + 4, y + 4, 7, 7, "ffdd8f")
            b(x + 6, y + 6, 3, 3, "a05731")
