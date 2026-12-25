"""Build a local pair of selectors from untrusted, decoded proxy records.

Only the caller supplies listener and controller addresses. Never resolve a
hostname here. Network checks and validating the resulting config with the
installed core are separate installation steps.
"""
import base64
import ipaddress
import json
import re
from uuid import UUID


_TYPES = {"ss", "ssr", "trojan", "vmess", "vless", "http", "socks5", "hysteria2", "tuic", "anytls"}
_CIPHERS = {"aes-128-gcm", "aes-192-gcm", "aes-256-gcm", "chacha20-ietf-poly1305",
            "xchacha20-ietf-poly1305", "2022-blake3-aes-128-gcm", "2022-blake3-aes-256-gcm",
            "2022-blake3-chacha20-poly1305"}
_SSR_CIPHERS = {"chacha20-ietf", "chacha20", "salsa20", "aes-128-cfb", "aes-192-cfb",
                "aes-256-cfb", "aes-128-ctr", "aes-192-ctr", "aes-256-ctr"}
_SSR_PROTOCOLS = {"origin", "auth_sha1_v4", "auth_aes128_sha1", "auth_aes128_md5",
                  "auth_chain_a", "auth_chain_b"}
_SSR_OBFS = {"plain", "http_simple", "http_post", "random_head", "tls1.2_ticket_auth",
             "tls1.2_ticket_fastauth"}
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_LOCAL = {"internal", "invalid", "localhost", "local", "lan", "home", "arpa", "test",
          "example", "onion", "localdomain", "intranet", "corp"}
_NOTICE = re.compile(r"剩余流量|流量剩余|到期时间|套餐到期|过期时间|下次重置|官网地址|订阅到期")
_UNSAFE = {"plugin", "plugin-opts", "private-key", "private-key-path", "certificate",
           "ca", "ca-str", "dialer-proxy", "interface-name", "routing-mark", "headers",
           "shadow-tls-opts", "restls-opts", "jls-opts", "realm-opts", "ech-opts"}


def _require(condition):
    if not condition:
        raise ValueError("invalid proxy field")


def _text(value, limit=1024):
    _require(type(value) is str and 0 < len(value) <= limit and value.isprintable() and value.strip())
    return value


def _number(value, low=1, high=65535):
    if type(value) is str and re.fullmatch("[0-9]{1,5}", value):
        value = int(value)
    _require(type(value) is int and low <= value <= high)
    return value


def _choice(value, options):
    value = _text(value, 64).lower()
    _require(value in options)
    return value


def _host(value):
    value = _text(value, 253)
    _require(value.isascii() and "%" not in value)
    value = value.lower()
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        # Reject numeric abbreviations, hex/octal IPv4, scope IDs and local names.
        labels = value.removesuffix(".").split(".")
        _require(len(labels) >= 2 and all(_LABEL.fullmatch(label) for label in labels))
        _require(labels[-1] not in _LOCAL and re.fullmatch(r"[a-z]{2,63}|xn--[a-z0-9-]+", labels[-1]))
        return ".".join(labels)
    _require(address.is_global and not address.is_multicast and not address.is_reserved)
    if address.version == 6:
        _require(address.packed[0] >> 5 == 1 and not address.sixtofour and not address.teredo)
        _require(not address.exploded.startswith(("2001:0db8:", "3fff:0")))
    else:
        _require(not str(address).startswith(("192.0.0.", "192.88.99.")))
    return str(address)


def _uuid(value):
    value = _text(value, 36)
    _require(re.fullmatch(r"[a-fA-F0-9-]{32,36}", value))
    parsed = UUID(value)
    _require(parsed.int and value.lower() in (parsed.hex, str(parsed)))
    return str(parsed)


def _tls(raw, node):
    kind = node["type"]
    server_name = "servername" if kind in {"vmess", "vless"} else "sni"
    for key in ("servername", "sni"):
        if raw.get(key) not in (None, ""):
            host = _host(raw[key])
            _require(server_name not in node or host == node[server_name])
            node[server_name] = host
    if "name-cert-verify" in raw:
        node["name-cert-verify"] = _host(raw["name-cert-verify"])
    if "fingerprint" in raw:
        pin = _text(raw["fingerprint"], 95).lower()
        _require(re.fullmatch(r"[a-f0-9]{64}|(?:[a-f0-9]{2}:){31}[a-f0-9]{2}", pin))
        node["fingerprint"] = pin.replace(":", "")
    if "client-fingerprint" in raw:
        node["client-fingerprint"] = _choice(raw["client-fingerprint"],
                                             {"chrome", "firefox", "safari", "edge", "ios", "android"})
    if "alpn" in raw:
        alpn = raw["alpn"]
        _require(type(alpn) is list and 1 <= len(alpn) <= 8)
        node["alpn"] = [_choice(v, {"http/1.1", "h2", "h3", "h3-29", "hysteria"}) for v in alpn]
    if "reality-opts" in raw:
        opts = raw["reality-opts"]
        _require(type(opts) is dict and len(opts) <= 8 and kind in {"vless", "vmess", "trojan"})
        public = _text(opts.get("public-key"), 43)
        short = opts.get("short-id", "")
        _require(re.fullmatch(r"[a-zA-Z0-9_-]{43}", public))
        _require(type(short) is str and re.fullmatch(r"(?:[a-fA-F0-9]{2}){0,8}", short))
        node["reality-opts"] = {"public-key": public, "short-id": short.lower()}


def _transport(raw, node):
    net = _choice(raw.get("network", "tcp"), {"tcp", "ws", "grpc"})
    if net == "tcp":
        return
    node["network"] = net
    opts = raw.get(net + "-opts", {})
    _require(type(opts) is dict and len(opts) <= 16)
    if net == "grpc":
        service = _text(opts.get("grpc-service-name"), 200)
        _require(re.fullmatch("[A-Za-z0-9_./-]+", service))
        node["grpc-opts"] = {"grpc-service-name": service}
        return
    path = _text(opts.get("path", "/"))
    _require(path.startswith("/") and not path.startswith("//") and path.isascii() and
             not re.search(r"[ \\#]|%0[ad]", path, re.IGNORECASE))
    ws = {"path": path}
    headers = opts.get("headers", {})
    _require(type(headers) is dict and len(headers) <= 1)
    if headers:
        ws["headers"] = {"Host": _host(headers.get("Host", headers.get("host")))}
    node["ws-opts"] = ws


def _protocol(raw, node):
    kind = node["type"]
    if kind in {"http", "socks5"}:
        if "username" in raw or "password" in raw:
            _require(raw.get("tls") is True)
            user = _text(raw.get("username"), 255)
            _require(":" not in user)
            node.update(username=user, password=_text(raw.get("password"), 255))
    elif kind in {"vmess", "vless"}:
        node["uuid"] = _uuid(raw.get("uuid"))
        if kind == "vmess":
            node["alterId"] = _number(raw.get("alterId", 0), 0)
            node["cipher"] = _choice(raw.get("cipher", "auto"),
                                     {"auto", "aes-128-gcm", "chacha20-poly1305"})
        else:
            # VLESS by itself sends its identifier without transport protection.
            _require(raw.get("tls") is True and raw.get("encryption") in (None, "", "none"))
            if raw.get("flow") not in (None, ""):
                node["flow"] = _choice(raw["flow"], {"xtls-rprx-vision"})
    elif kind == "tuic" and "token" in raw:
        _require("uuid" not in raw and "password" not in raw)
        node["token"] = _text(raw["token"])
    else:
        node["password"] = _text(raw.get("password"))
        if kind == "ss":
            cipher = node["cipher"] = _choice(raw.get("cipher"), _CIPHERS)
            if cipher.startswith("2022-"):
                size = 16 if "128" in cipher else 32
                keys = node["password"].split(":")
                _require(len(keys) <= 8 and all(len(base64.b64decode(k, validate=True)) == size for k in keys))
        elif kind == "ssr":
            _require(raw.get("tls", False) is False)
            node["cipher"] = _choice(raw.get("cipher"), _SSR_CIPHERS)
            node["protocol"] = _choice(raw.get("protocol"), _SSR_PROTOCOLS)
            node["obfs"] = _choice(raw.get("obfs"), _SSR_OBFS)
            # Parameters can carry case-sensitive identifiers. Never fold them
            # into the protocol name or use them as a URL or file path.
            for key in ("obfs-param", "protocol-param"):
                if raw.get(key) not in (None, ""):
                    value = _text(raw[key])
                    _require("://" not in value and "\\" not in value)
                    node[key] = value
        elif kind == "hysteria2":
            if raw.get("obfs") not in (None, ""):
                node["obfs"] = _choice(raw["obfs"], {"salamander"})
                node["obfs-password"] = _text(raw.get("obfs-password"))
            else:
                _require(raw.get("obfs-password") in (None, ""))
        elif kind == "tuic":
            node["uuid"] = _uuid(raw.get("uuid"))
    if kind in {"vmess", "vless", "trojan"}:
        _transport(raw, node)
    if kind in {"vmess", "vless", "http", "socks5"}:
        tls = raw.get("tls", False)
        _require(type(tls) is bool)
        if tls:
            node["tls"] = True
        else:
            _require(not raw.keys() & {"reality-opts", "name-cert-verify", "fingerprint"})
            return
    if kind not in {"ss", "ssr"}:
        _tls(raw, node)


def _node(raw):
    _require(type(raw) is dict and len(raw) <= 64)
    _require(all(type(k) is str and len(k) <= 64 for k in raw))
    _require(not (raw.keys() & _UNSAFE) and raw.get("skip-cert-verify", False) is False)
    label = raw.get("name", "")
    _require(type(label) is str and len(label) <= 512 and not _NOTICE.search(label))
    kind = _choice(raw.get("type"), _TYPES | {"hy2"})
    node = {"type": "hysteria2" if kind == "hy2" else kind,
            "server": _host(raw.get("server")), "port": _number(raw.get("port"))}
    if "ip-version" in raw:
        ip = _choice(raw["ip-version"], {"ipv4", "ipv6", "ipv4-prefer", "ipv6-prefer", "dual"})
        if ip != "dual":
            node["ip-version"] = ip
    _require(type(raw.get("udp", False)) is bool)
    if raw.get("udp"):
        node["udp"] = True
    _protocol(raw, node)
    return node


def sanitize(nodes: list) -> list[dict]:
    """Drop malformed records and deduplicate normalized nodes in source order."""
    if type(nodes) is not list or len(nodes) > 1501:
        return []
    out = []
    seen = set()
    for raw in nodes:
        try:
            item = _node(raw)
        except ValueError:
            continue
        key = json.dumps(item, sort_keys=True, separators=(",", ":"))
        if key not in seen:
            seen.add(key)
            out.append(dict(item, name=f"N{len(out) + 1:03d}"))
            if len(out) == 256:
                break
    return out


def render(nodes: list, port: int, test_port: int, socket_path: str) -> dict:
    """Create a standalone profile. The caller owns the private socket directory."""
    clean = sanitize(nodes)
    if not clean or clean != nodes:
        raise ValueError("invalid proxy pool")
    _require(type(port) is int and type(test_port) is int and port != test_port)
    _number(port)
    _number(test_port)
    path = _text(socket_path, 107)
    _require(path.startswith("/") and len(path.encode("utf-8")) <= 107)
    _require(all(part not in ("", ".", "..") for part in path.split("/")[1:]))
    return {
        "port": port,
        "allow-lan": False,
        "bind-address": "127.0.0.1",
        "external-controller-unix": path,
        "mode": "rule",
        "log-level": "silent",
        "profile": {"store-selected": True},
        "listeners": [
            {"name": "jarvis-check", "type": "http", "listen": "127.0.0.1",
             "port": test_port, "proxy": "JarvisTest"}
        ],
        "proxies": clean,
        "proxy-groups": [
            {"name": group, "type": "select", "proxies": [n["name"] for n in clean]}
            for group in ("JarvisLive", "JarvisTest")
        ],
        "rules": ["IN-NAME,jarvis-check,JarvisTest", "MATCH,JarvisLive"],
    }
