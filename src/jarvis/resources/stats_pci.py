"""Display adapter names from an installed PCI database, without running tools."""

from functools import lru_cache
import os
import re
import stat
import sys


_DATABASES = ("/usr/share/misc/pci.ids", "/usr/share/hwdata/pci.ids", "/usr/share/pci.ids")
_LIMIT = 8 * 1024 * 1024
_VENDORS = {0x10DE: "NVIDIA", 0x1002: "AMD", 0x8086: "Intel"}

# Small server images often omit pci.ids. These exact IDs describe the display
# adapter only. They do not imply a particular hypervisor or GPU acceleration.
_ADAPTERS = {
    (0x1013, 0x00B8): "Cirrus Logic GD 5446",
    (0x1414, 0x5353): "Microsoft Hyper-V VGA",
    (0x15AD, 0x0405): "VMware SVGA II",
    (0x15AD, 0x0710): "VMware SVGA",
    (0x1AF4, 0x1050): "Virtio GPU",
    (0x1B36, 0x0100): "QXL",
    (0x80EE, 0xBEEF): "VirtualBox Graphics Adapter",
}


def adapter_label(vendor, product):
    """Stable fallback also used when reading a pre-lookup Linux snapshot."""
    return _ADAPTERS.get((vendor, product), f"PCI {vendor:04X}:{product:04X}")


def _lookup(stream, vendor, product):
    vendor_id, product_id = f"{vendor:04x}".encode(), f"{product:04x}".encode()
    make = ""
    remaining = _LIMIT
    while remaining > 0:
        line = stream.readline(min(remaining, 1024))
        if not line or not line.endswith(b"\n"):
            break
        remaining -= len(line)
        if line.startswith((b"#", b"\t\t")) or not line.strip():
            continue
        # Only match a one-tab device row under its own vendor. Subsystem
        # rows have two tabs and may use the same numeric IDs.
        if not line.startswith(b"\t"):
            if make:
                break
            if line[:4].lower() == vendor_id and line[4:6] == b"  ":
                make = _VENDORS.get(vendor) or line[6:].decode("utf-8", "replace").strip()
        elif make and line[1:5].lower() == product_id and line[5:7] == b"  ":
            model = line[7:].decode("utf-8", "replace").strip()
            if model and make.isprintable() and model.isprintable():
                name = model if model.casefold().startswith(make.casefold() + " ") else f"{make} {model}"
                return name[:128]
    return ""


@lru_cache(maxsize=32)
def _installed_name(vendor, product):
    if not sys.platform.startswith("linux"):
        return ""
    for path in _DATABASES:
        try:
            with open(path, "rb", opener=lambda p, flags: os.open(
                    p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as source:
                info = os.fstat(source.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                        or info.st_mode & 0o022 or not 0 < info.st_size <= _LIMIT):
                    continue
                name = _lookup(source, vendor, product)
                if name:
                    return name
        except OSError:
            continue
    return ""


def linux_adapter(node, vendor, product, uevent):
    """Return the label and whether it identifies a PCI adapter, not just a driver."""
    valid = all(type(value) is int and 0 <= value < 0xFFFF for value in (vendor, product))
    if valid:
        # Virtio and other buses can also have numeric vendor/device files
        # with unrelated device IDs. Do not look those up as PCI devices.
        try:
            valid = node.joinpath("subsystem").readlink().name == "pci"
        except OSError:
            pass
    if valid:
        model = _installed_name(vendor, product) or _ADAPTERS.get((vendor, product))
        if model:
            return model, True
    try:
        driver = node.joinpath("driver").readlink().name
    except OSError:
        match = re.search(r"^DRIVER=([A-Za-z0-9_.-]{1,48})$", uevent, re.M)
        driver = match[1] if match else ""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}", driver):
        driver = ""
    if not valid:
        return driver, False
    if vendor in _VENDORS:
        return f"{_VENDORS[vendor]} 0x{product:04x}", True
    label = adapter_label(vendor, product)
    return (f"{driver} · {label}" if driver else label), True
