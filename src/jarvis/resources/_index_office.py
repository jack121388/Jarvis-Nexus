"""Evaluate only PowerPoint background fills and slide-sized graphics.

All XML and embedded pictures come from the caller's bounded archive reader.
None denotes a transparent shape. An empty tag set is an opaque or explicit
background whose color is unknown, which must not reveal a template beneath it.
"""
from __future__ import annotations

from collections import deque
import colorsys
import re

from ._index_images import color


_COLORS = frozenset("schemeClr srgbClr scrgbClr sysClr prstClr hslClr".split())
_FILLS = frozenset("solidFill gradFill pattFill blipFill noFill grpFill".split())
_PRESETS = {
    "black": "000000", "white": "FFFFFF", "gray": "808080", "red": "FF0000",
    "blue": "0000FF", "green": "008000", "cyan": "00FFFF", "orange": "FFA500",
    "yellow": "FFFF00", "purple": "800080", "pink": "FFC0CB",
}


def local(name):
    return name.rsplit("}", 1)[-1]


def integer(value):
    # Bound numeric parsing on Python versions without an int digit limit.
    if not re.fullmatch(r"[+-]?[0-9]{1,18}", value):
        raise ValueError
    return int(value)


def _child(element, names):
    # A color inside an effect, outline, extension or text run is not a fill.
    return next((item for item in element[:32] if local(item.tag) in names), None)


def _level(node, name="val"):
    raw = node.get(name, "")
    if re.fullmatch(r"-?[0-9]{1,7}", raw):
        return int(raw) / 100000
    if re.fullmatch(r"-?[0-9]{1,3}(?:\.[0-9]{1,6})?%", raw):
        return float(raw[:-1]) / 100
    raise ValueError


def _clamp(value):
    return max(0., min(1., value))


def _srgb(component):
    x = _clamp(component)
    return 12.92 * x if x <= .0031308 else 1.055 * x ** (1 / 2.4) - .055


def _swatch(node, aliases, palette, reference):
    item = _child(node, _COLORS)
    if item is None:
        return set()
    # A style's placeholder inherits the reference color. Apply effects from
    # the actual theme swatch first, then the reference, then the style.
    chain = [item]
    if local(item.tag) == "schemeClr" and item.get("val") == "phClr":
        item = _child(reference, _COLORS) if reference is not None else None
        if item is None:
            return set()
        chain.insert(0, item)
    value = ""
    if local(item.tag) == "schemeClr":
        key = item.get("val", "")
        key = aliases.get(key, key)
        if key in palette:
            item = palette[key]
            chain.insert(0, item)
        else:
            # The two standard system colors work even without a theme part.
            value = {"dk1": "000000", "lt1": "FFFFFF"}.get(key, "")
    if sum(map(len, chain)) > 32:
        return set()
    tag = local(item.tag)
    if tag == "scrgbClr":
        rgb = tuple(_srgb(_level(item, key)) for key in "rgb")
    elif tag == "hslClr":
        hue = integer(item.get("hue", "")) / 21600000
        rgb = colorsys.hls_to_rgb(hue % 1, _clamp(_level(item, "lum")), _clamp(_level(item, "sat")))
    else:
        if tag == "prstClr":
            value = _PRESETS.get(item.get("val"), "")
        elif tag == "sysClr":
            value = item.get("lastClr", "")
        elif tag == "srgbClr":
            value = item.get("val", "")
        elif tag != "schemeClr":
            return set()
        if not re.fullmatch(r"[a-fA-F0-9]{6}", value):
            return set()
        rgb = tuple(x / 255 for x in bytes.fromhex(value))
    alpha = 1.
    for source in chain:
        for effect in source:
            operation = local(effect.tag)
            if operation in ("lum", "lumMod", "lumOff", "sat", "satMod", "satOff"):
                h, light, saturation = colorsys.rgb_to_hls(*rgb)
                value = light if operation.startswith("lum") else saturation
                change = _level(effect)
                value = _clamp(value * change if operation.endswith("Mod") else
                               value + change if operation.endswith("Off") else change)
                rgb = (colorsys.hls_to_rgb(h, value, saturation) if operation.startswith("lum")
                       else colorsys.hls_to_rgb(h, light, value))
            elif operation in ("alpha", "alphaMod", "alphaOff"):
                change = _level(effect)
                alpha = _clamp(alpha * change if operation == "alphaMod" else
                               alpha + change if operation == "alphaOff" else change)
            elif operation in ("tint", "shade"):
                weight = _clamp(_level(effect))
                base = 1 - weight if operation == "tint" else 0.
                rgb = tuple(base + x * weight for x in rgb)
            elif operation == "inv":
                rgb = tuple(1 - x for x in rgb)
    if alpha < .5:
        return None
    tags = color(tuple(round(x * 255) for x in rgb))
    if alpha < 1:
        # Only keep tags that survive both a light and a dark backdrop.
        for base in (0., 1.):
            tags &= color(tuple(round((x * alpha + base * (1 - alpha)) * 255) for x in rgb))
    return tags


def fill(member, element, aliases, palette, styles, picture):
    """Resolve one fill without descending into unrelated drawing properties."""
    if local(element.tag) == "bg":
        element = _child(element, ("bgRef", "bgPr"))
        if element is None:
            return set()
        if local(element.tag) == "bgPr":
            element = _child(element, _FILLS)
            if element is None:
                return set()
    reference = None
    if local(element.tag) in ("bgRef", "fillRef"):
        index = integer(element.get("idx", "0"))
        if index in (0, 1000):
            return None
        reference = element
        if index not in styles:
            # The Office default first fill uses phClr. Missing custom styles
            # do not imply that the reference swatch is the rendered color.
            if not styles and index in (1, 1001):
                return _swatch(reference, aliases, palette, None)
            return set()
        member, element = styles[index]
    tag = local(element.tag)
    if tag == "noFill":
        return None
    if tag == "solidFill":
        return _swatch(element, aliases, palette, reference)
    if tag == "blipFill":
        blip = element.find("./{*}blip")
        if blip is None:
            return set()
        alpha = blip.find("./{*}alphaModFix")
        if alpha is not None and _level(alpha, "amt") < .5:
            return None
        return picture(member, blip)
    if tag == "gradFill":
        stops = element.find("./{*}gsLst")
        if stops is None or not 2 <= len(stops) <= 32:
            return set()
        colors = list(stops)
    elif tag == "pattFill":
        colors = [element.find("./{*}" + name) for name in ("fgClr", "bgClr")]
        if any(item is None for item in colors):
            return set()
    else:
        return set()
    # Avoid labeling a white gradient or sparse pattern black on the basis
    # of just the first stop. Only report tags shared by the whole fill.
    tags = [_swatch(node, aliases, palette, reference) for node in colors]
    if all(item is None for item in tags):
        return None
    return set.intersection(*(item or set() for item in tags))


def _cover(item, width, height):
    props = item.find("./*/{*}cNvPr")
    if props is not None and props.get("hidden") in ("1", "true", "on"):
        return None
    shape = item.find("./{*}spPr")
    if shape is None:
        return None
    transform = shape.find("./{*}xfrm")
    if transform is None or integer(transform.get("rot", "0")) % 10800000:
        return None
    geometry = shape.find("./{*}prstGeom")
    if ((geometry is not None and geometry.get("prst") not in ("rect", "roundRect"))
            or shape.find("./{*}custGeom") is not None):
        return None
    size, offset = transform.find("./{*}ext"), transform.find("./{*}off")
    if size is None:
        return None
    for axis, extent in (("x", width), ("y", height)):
        origin = integer(offset.get(axis, "0")) if offset is not None else 0
        end = origin + integer(size.get("c" + axis, "0"))
        if min(extent, end) - max(0, origin) < .95 * extent:
            return None
    if local(item.tag) == "pic":
        return item.find("./{*}blipFill")
    direct = _child(shape, _FILLS)
    if direct is not None:
        return direct if local(direct.tag) != "noFill" else None
    return item.find("./{*}style/{*}fillRef")


def layers(root, width, height):
    """Return visible full-size graphics in front-to-back order and then p:bg."""
    content = root.find("./{*}cSld")
    if content is None:
        content = root
    background = content.find("./{*}bg")
    graphics = deque(maxlen=8)
    if min(width, height) > 0:
        tree = content.find("./{*}spTree")
        # Grouped shapes use group-local coordinates. Treating them as slide
        # coordinates can turn a small logo into a full-page background.
        for item in tree if tree is not None else content:
            if local(item.tag) in ("sp", "pic"):
                try:
                    graphic = _cover(item, width, height)
                except (ValueError, OverflowError):
                    continue
                if graphic is not None:
                    graphics.appendleft(graphic)
    result = tuple(graphics)
    return result + (background,) if background is not None else result
