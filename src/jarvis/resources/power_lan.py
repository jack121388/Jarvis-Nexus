"""Discover only local IPv4 LANs, without sending probes or resolving names."""
from __future__ import annotations

import ctypes as ct
from dataclasses import dataclass
from hashlib import sha256
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
import os
from pathlib import Path
import re
import socket
import sys

from .power_native import run, windows_tool
from .protocol import ResourceError, valid_binding


_PRIVATE = tuple(IPv4Network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
STATES = ("on", "unknown", "off", "unsupported")
MEDIA = ("ethernet", "wifi", "network")


def mac_address(value):
    """Normalize even the unpadded components used by macOS arp."""
    if not isinstance(value, str) or len(value) > 17:
        return ""
    if re.fullmatch(r"[0-9a-fA-F]{12}", value):
        name = value.lower()
    elif re.fullmatch(r"(?:[0-9a-fA-F]{1,2}:){5}[0-9a-fA-F]{1,2}", value):
        name = "".join(item.zfill(2) for item in value.lower().split(":"))
    else:
        return ""
    return "" if name == "0" * 12 or int(name[:2], 16) & 1 else name


@dataclass(frozen=True)
class Adapter:
    address: IPv4Interface
    mac: str
    lan: str
    medium: str
    wake: str

    def profile(self):
        # Never persist or send host addresses, router identifiers or interface names.
        return dict(mac=self.mac, lan=self.lan, medium=self.medium, wake=self.wake)


def _private_host(address):
    network = address.network
    return (16 <= network.prefixlen <= 30 and any(network.subnet_of(private) for private in _PRIVATE)
            and address.ip not in (network.network_address, network.broadcast_address))


def _adapter(ip, mask, mac, gateway, neighbor, medium, wake):
    try:
        address = IPv4Interface((ip, mask))
        network = address.network
        local, router = mac_address(mac), mac_address(neighbor)
        if not local or not _private_host(address):
            return None
        fingerprint = ""
        if gateway and router and router != local:
            gateway = IPv4Address(gateway)
            if gateway in network and gateway not in (address.ip, network.network_address, network.broadcast_address):
                # Overlapping private address ranges are common. Match the same
                # subnet AND observed default gateway IP AND gateway MAC.
                fingerprint = sha256(f"{network}/{gateway}/{router}".encode("ascii")).hexdigest()
        return Adapter(address, local, fingerprint, medium, wake)
    except ValueError:
        return None


def adapters(probe=False):
    try:
        find = {"win32": _windows, "darwin": _mac, "linux": _linux}.get(sys.platform)
        result = []
        if find:
            for item in find(probe):
                if item:
                    result.append(item)
                if len(result) == 16:
                    break
        result.sort(key=lambda a: (not a.lan, STATES.index(a.wake), MEDIA.index(a.medium)))
        return result
    except (ResourceError, OSError, AttributeError, ValueError):
        return []


def send(adapter, destination):
    """One fixed magic packet. The route comes exclusively from a fresh local adapter."""
    address = adapter.address
    if (not valid_binding(adapter.lan) or not isinstance(address, IPv4Interface) or not _private_host(address)
            or not adapter.mac or mac_address(adapter.mac) != adapter.mac or not destination
            or mac_address(destination) != destination or destination == adapter.mac):
        raise ResourceError("wrong_lan")
    packet = b"\xff" * 6 + bytes.fromhex(destination) * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as out:
        out.settimeout(1)
        out.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, 1)
        out.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        out.bind((str(address.ip), 0))
        if out.sendto(packet, (str(address.network.broadcast_address), 9)) != len(packet):
            raise ResourceError("uncertain")


def _windows_wake(key, description, armed, programmable):
    import winreg

    description = description.casefold()
    if armed is not None and description not in armed and description in programmable:
        return "off"
    root = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root) as group:
            for n in range(min(512, winreg.QueryInfoKey(group)[0])):
                name = winreg.EnumKey(group, n)
                if not re.fullmatch(r"\d{4}", name):
                    continue
                try:
                    with winreg.OpenKey(group, name) as adapter:
                        if winreg.QueryValueEx(adapter, "NetCfgInstanceId")[0].lower() != key.lower():
                            continue
                        value = str(winreg.QueryValueEx(adapter, "*WakeOnMagicPacket")[0])
                        if value == "0":
                            return "off"
                        if armed is not None and description in armed and value == "1":
                            return "on"
                except (OSError, AttributeError):
                    continue
    except OSError:
        pass
    return "unknown"


def _windows(probe):
    # GetAdaptersInfo and GetIpNetTable enumerate IPv4 settings and the ARP
    # cache, respectively. Neither operation actively solicits neighbors.
    class Ip(ct.Structure):
        pass

    class Info(ct.Structure):
        pass

    u32 = ct.c_uint32
    Ip._fields_ = [("next", ct.POINTER(Ip)), ("ip", ct.c_char * 16),
                   ("mask", ct.c_char * 16), ("context", u32)]
    Info._fields_ = [("next", ct.POINTER(Info)), ("combo", u32),
                     ("name", ct.c_char * 260), ("description", ct.c_char * 132),
                     ("length", u32), ("mac", ct.c_ubyte * 8), ("idx", u32),
                     ("kind", u32), ("dhcp", u32), ("current", ct.POINTER(Ip)),
                     ("address", Ip), ("gateway", Ip)]

    class Row(ct.Structure):
        _fields_ = [("index", u32), ("length", u32), ("mac", ct.c_ubyte * 8),
                    ("ip", ct.c_ubyte * 4), ("kind", u32)]

    api = ct.WinDLL("iphlpapi")

    def records(read, *extra):
        size = u32()
        if read(None, ct.byref(size), *extra) in (111, 122) and 0 < size.value <= 4 * 1024 * 1024:
            buffer = ct.create_string_buffer(size.value)
            if not read(buffer, ct.byref(size), *extra):
                return buffer
        return None

    neighbors = {}
    table = records(api.GetIpNetTable, False)
    if table is not None:
        for i in range(min(u32.from_buffer(table).value, (len(table) - 4) // ct.sizeof(Row))):
            row = Row.from_buffer(table, 4 + i * ct.sizeof(Row))
            if row.kind in (3, 4) and row.length == 6:
                neighbors[row.index, str(IPv4Address(bytes(row.ip)))] = bytes(row.mac[:6]).hex()
    items = records(api.GetAdaptersInfo)
    if items is None:
        return
    def devices(kind):
        raw = run(windows_tool("powercfg.exe"), "/devicequery", kind)
        encoding = "utf-16-le" if b"\0" in raw else "oem"
        lines = raw.decode(encoding).lstrip("\ufeff").splitlines()
        return {line.strip().casefold() for line in lines if line.strip()}

    armed, programmable = None, set()
    if probe:
        try:
            armed = devices("wake_armed")
            programmable = devices("wake_programmable")
        except (ResourceError, UnicodeError):
            pass
    cursor = ct.cast(items, ct.POINTER(Info))
    while cursor:
        item = cursor.contents
        cursor = item.next
        if item.length != 6 or item.kind not in (6, 71):
            continue
        gateway = item.gateway.ip.decode("ascii")
        mac = bytes(item.mac[:6]).hex()
        mode = "wifi" if item.kind == 71 else "ethernet"
        status = (_windows_wake(item.name.decode("ascii"), item.description.decode("mbcs", "replace"),
                                armed, programmable)
                  if probe else "unknown")
        node = ct.pointer(item.address)
        while node:
            value = node.contents
            yield _adapter(value.ip.decode("ascii"), value.mask.decode("ascii"), mac, gateway,
                           neighbors.get((item.idx, gateway)), mode, status)
            node = value.next


def _linux_wake(sock, name):
    import fcntl
    import struct

    # SIOCETHTOOL / ETHTOOL_GWOL. Drivers sometimes require CAP_NET_ADMIN.
    info = (ct.c_uint32 * 5)(5)
    try:
        request = struct.pack("16sP", name, ct.addressof(info)).ljust(40, b"\0")
        fcntl.ioctl(sock, 0x8946, request)
    except OSError:
        return "unknown"
    # The fixed Jarvis packet cannot carry a SecureOn password.
    if not (info[1] & 32) or info[2] & 64:
        return "unsupported"
    return "on" if info[2] & 32 else "off"


def _linux(probe):
    import fcntl

    gateways, neighbors = {}, {}
    for line in Path("/proc/net/route").read_text().splitlines()[1:]:
        row = line.split()
        if len(row) >= 8 and row[1] == row[7] == "00000000" and int(row[3], 16) & 3 == 3:
            gateways[row[0]] = str(IPv4Address(bytes.fromhex(row[2])[::-1]))
    for line in Path("/proc/net/arp").read_text().splitlines()[1:]:
        row = line.split()
        if len(row) >= 6 and int(row[2], 16) & 2:
            neighbors[row[5], row[0]] = row[3]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, iface in socket.if_nameindex():
            root = Path("/sys/class/net") / iface
            try:
                if not (root / "device").exists() or (root / "operstate").read_text().strip() != "up":
                    continue
                name = os.fsencode(iface)
                arg = name.ljust(40, b"\0")
                ip = socket.inet_ntoa(fcntl.ioctl(sock, 0x8915, arg)[20:24])
                mask = socket.inet_ntoa(fcntl.ioctl(sock, 0x891b, arg)[20:24])
                mac = (root / "address").read_text().strip()
                gateway = gateways.get(iface)
                mode = "wifi" if (root / "wireless").exists() else "ethernet"
                yield _adapter(ip, mask, mac, gateway, neighbors.get((iface, gateway)), mode,
                               _linux_wake(sock, name) if probe else "unknown")
            except OSError:
                continue


def _mac(probe):
    def read(*args):
        return run(*args).decode("utf-8", "replace")

    routers, neighbors = {}, {}
    for line in read("/usr/sbin/netstat", "-rn", "-f", "inet").splitlines():
        row = line.split()
        if len(row) >= 4 and row[0] in ("default", "0.0.0.0"):
            routers[row[3]] = row[1]
    for ip, mac, name in re.findall(r"\(([\d.]+)\) at ([\da-f:]+) on (\w+)", read("/usr/sbin/arp", "-an")):
        neighbors[name, ip] = mac
    wake, wifi = "unknown", set()
    if probe:
        try:
            flag = re.search(r"(?m)^\s*womp\s+([01])\b", read("/usr/bin/pmset", "-g", "live"))
            if flag:
                wake = "on" if flag[1] == "1" else "off"
        except ResourceError:
            pass
        try:
            ports = read("/usr/sbin/networksetup", "-listallhardwareports")
            wifi.update(re.findall(r"(?im)^.*(?:Wi-Fi|AirPort).*\n.*\b(en\d+)\s*$", ports))
        except ResourceError:
            pass
    for block in re.split(r"(?m)(?=^\S)", read("/sbin/ifconfig", "-a")):
        name = block.partition(":")[0]
        mac = re.search(r"\bether ([\da-f:]+)", block)
        if not re.fullmatch(r"en\d+", name) or not mac or "status: active" not in block:
            continue
        gateway = routers.get(name)
        medium = ("wifi" if name in wifi or "IEEE802.11" in block else
                  "ethernet" if re.search(r"\d+base", block, re.I) else "network")
        # womp describes a system power setting. It does not establish
        # per-adapter magic-packet support on wireless or unknown media.
        status = "unknown" if wake == "on" and medium != "ethernet" else wake
        for ip, mask in re.findall(r"\binet ([\d.]+) netmask 0x([0-9a-f]+)", block):
            yield _adapter(ip, str(IPv4Address(int(mask, 16))), mac[1], gateway,
                           neighbors.get((name, gateway)), medium, status)
