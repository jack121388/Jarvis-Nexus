"""Strict 101 negotiation for the authenticated native transports."""
import re
import socket
import ssl
from time import monotonic

from ... import remote
from ...link.file_offer import FLOW_HEADER, FLOW_VERSION
from ...link.session import UPGRADE
from ...resources import protocol as resources


def _require(condition):
    if not condition:
        raise ValueError


def upgrade(sock, origin, token, body, stopped, *, link=False, companion=False, file=False,
            on_file_flow=None):
    _require(type(companion) is bool and type(file) is bool and sum((bool(link), companion, file)) <= 1)
    if companion or file:
        _require(isinstance(sock, ssl.SSLSocket) and sock.version() and sock.selected_alpn_protocol() == "http/1.1")
        kind, protocol = ("desktop/v2/file", "Jarvis-File/1") if file else ("desktop/v2/stream", "Jarvis-Desktop/2")
    elif link:
        kind, protocol = "link/stream", UPGRADE
    else:
        kind, protocol = "desktop/stream", "Jarvis-Desktop/1"
    _require(origin.scheme == "https" and re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", token))
    # The pinned TLS peer is already authenticated. Keep the original HTTPS
    # authority even when a hostname resolves to a numeric socket address.
    optional = f"{resources.HEADER}: {resources.VERSION}\r\n" if link else ""
    if on_file_flow is not None:
        _require(file and callable(on_file_flow))
        optional = f"{FLOW_HEADER}: {FLOW_VERSION}\r\n"
    headers = (
        f"POST /api/{kind} HTTP/1.1\r\n"
        f"Host: {origin.netloc}\r\nOrigin: {origin.geturl()}\r\n"
        f"X-Jarvis-Token: {token}\r\n"
        f"{remote.DIRECT_HEADER}: {remote.DIRECT_CAPABILITY}\r\n"
        f"{optional}"
        f"Connection: Upgrade\r\nUpgrade: {protocol}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    )
    if stopped():
        return "cancelled"
    sock.settimeout(2)
    sock.sendall(headers.encode("ascii") + body)

    # A buffered HTTPResponse can swallow the first binary packet sent with
    # the 101. Read only through the delimiter, with one total header budget.
    deadline = monotonic() + 10
    data = bytearray()
    while not data.endswith(b"\r\n\r\n"):
        _require(len(data) < 8192)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        if stopped():
            return "cancelled"
        sock.settimeout(min(.25, remaining))
        try:
            byte = sock.recv(1)
        except socket.timeout:
            continue
        if not byte:
            raise EOFError
        data.extend(byte)
    first, *fields = bytes(data[:-4]).split(b"\r\n")
    status = re.fullmatch(rb"HTTP/1\.([01]) ([0-9]{3})(?: [ -~]*)?", first)
    _require(status)
    code = int(status[2])
    if code != 101:
        if companion or file:
            return {401: "denied", 403: "denied", 404: "updated", 409: "busy",
                    426: "updated"}.get(code, "protocol")
        return {400: "unavailable", 404: "unavailable", 403: "denied", 409: "busy",
                426: "updated"}.get(code, "protocol")
    _require(status[1] == b"1")
    response = {}
    for line in fields:
        name, sep, value = line.lower().partition(b":")
        _require(sep and re.fullmatch(rb"[a-z0-9-]+", name) and name not in response)
        response[name] = value.strip(b" \t")
    _require(response.get(b"connection") == b"upgrade" and response.get(b"upgrade") == protocol.lower().encode("ascii")
             and b"transfer-encoding" not in response and b"content-length" not in response)
    if response.get(remote.DIRECT_HEADER.lower().encode("ascii")) != remote.DIRECT_CAPABILITY.encode("ascii"):
        return "updated"
    flow = response.get(FLOW_HEADER.lower().encode("ascii"))
    if file and flow is not None:
        _require(on_file_flow is not None and flow == str(FLOW_VERSION).encode("ascii"))
        on_file_flow()
    return ""
