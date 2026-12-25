"""Anonymous checks through a local HTTP proxy. No Codex account is consulted."""

import errno
import http.client
import io
import json
import socket
import ssl
import threading
import time


_CHAT = "chatgpt.com"
_TRACE = "/cdn-cgi/trace"
_TARGETS = ((_CHAT, _TRACE), (_CHAT, "/"), ("auth.openai.com", "/"))
_BUDGET = 10.0
_MAX_BODY = 4096
_TRANSPORT = (ConnectionError, TimeoutError, socket.timeout, ssl.SSLEOFError, ssl.SSLZeroReturnError)

# OpenAI, 2026-12-19. Refresh with the release, never at watchdog startup.
# https://help.openai.com/en/articles/7947663
# Ukraine has local exceptions an ISO country code alone cannot resolve.
_SUPPORTED = frozenset("""
AD AE AF AG AL AM AO AR AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN
BO BR BS BT BW BZ CA CD CF CG CH CI CL CM CO CR CV CY CZ DE DJ DK DM DO DZ
EC EE EG ER ES ET FI FJ FM FO FR GA GB GD GE GF GH GL GM GN GP GQ GR GT GW
GY HN HR HT HU ID IE IL IN IQ IS IT JM JO JP KE KG KH KI KM KN KR KW KY KZ
LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MQ MR MT
MU MV MW MX MY MZ NA NC NE NG NI NL NO NP NR NZ OM PA PE PF PG PH PK PL PM
PS PT PW PY QA RE RO RS RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS
ST SV SZ TD TF TG TH TJ TL TM TN TO TR TT TV TW TZ UG US UY UZ VA VC VN VU
WF WS YE YT ZA ZM ZW
""".split())
# Remaining assigned ISO codes. Unassigned and special codes are unknown.
_UNSUPPORTED = frozenset("""
AI AQ AS BQ BV BY CC CK CN CU CW CX EH FK GG GI GS GU HK HM IM IO IR JE KP
MO MP MS NF NU PN PR RU SX SY TC TK UM VE VG VI
""".split())


def _timeout(sock, deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    sock.settimeout(left)


class _Reader(io.RawIOBase):
    """Bound both bytes and wall time across every read by the HTTP parser."""

    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline
        self.count = 0
        self.headers_complete = False
        self.tail = b""

    def makefile(self, mode):
        return io.BufferedReader(self, 4096)

    def readable(self):
        return True

    def readinto(self, buffer):
        remaining = 32768 - self.count
        if remaining <= 0:
            raise ValueError
        _timeout(self.sock, self.deadline)
        size = self.sock.recv_into(buffer, min(len(buffer), remaining))
        self.count += size
        if not self.headers_complete:
            data = self.tail + bytes(buffer[:size])
            self.headers_complete = b"\r\n\r\n" in data
            self.tail = data[-3:]
        return size


def _body(response):
    length = response.getheader("Content-Length")
    transfer = response.getheader("Transfer-Encoding")
    if transfer is not None and (not response.chunked or length is not None):
        raise ValueError
    if length is not None and (not length.isascii() or not length.isdecimal()
                               or int(length) > _MAX_BODY):
        raise ValueError
    if response.getheader("Content-Encoding", "identity").lower() != "identity":
        raise ValueError
    data = response.read(_MAX_BODY + 1)
    if len(data) > _MAX_BODY or (length is not None and len(data) != int(length)):
        raise ValueError
    return data


def _region(data):
    # A trace on the target domain avoids relying on third-party split routing.
    # "loc" is IP geolocation at the edge. "colo" is the data center, not the user.
    fields = {}
    for line in data.decode("ascii").splitlines():
        key, sep, value = line.partition("=")
        if not sep or not key or key != key.strip() or key in fields:
            return "unknown"
        fields[key] = value
    if fields.get("h") != _CHAT or fields.get("visit_scheme", "https") != "https":
        return "unknown"
    country = fields.get("loc")
    if country in _SUPPORTED:
        return "ok"
    if country in _UNSUPPORTED:
        return "region"
    return "restricted" if country == "UA" else "unknown"


def _status(response, trace=False, tunnel=False):
    status = response.status
    if response.headers.defects:
        return "unknown"
    if response.getheader("cf-mitigated") is not None:
        return "denied"
    if status in (401, 407):
        return "auth"
    if status == 429:
        return "rate_limit"
    if status == 451:
        return "restricted"
    if tunnel and status in (502, 503, 504):
        return "gateway"
    if 500 <= status < 600:
        return "service"
    media = response.getheader("Content-Type", "").partition(";")[0].strip().lower()
    if status == 403:
        if trace and media == "application/json":
            payload = json.loads(_body(response))
            error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(error, dict) and error.get("code") == "unsupported_country_region_territory":
                return "region"
        return "denied"
    if status != 200:
        return "unknown"
    if tunnel:
        return "ok"
    if len(response.headers.get_all("Content-Type", [])) != 1:
        return "unknown"
    if trace:
        return _region(_body(response)) if media == "text/plain" else "unknown"
    return "ok" if media == "text/html" else "unknown"


def _exchange(sock, request, deadline, *, trace=False, tunnel=False):
    _timeout(sock, deadline)
    sock.sendall(request.encode("ascii"))
    stream = _Reader(sock, deadline)
    try:
        with http.client.HTTPResponse(stream, method="GET" if trace else "HEAD") as response:
            response.begin()
            if not stream.headers_complete:
                return "unknown"
            return _status(response, trace, tunnel)
    except _TRANSPORT:
        # A partial HTTP response must not be mistaken for a dead proxy.
        if stream.count:
            return "unknown"
        raise


def _check(port, host, path, deadline):
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.set_alpn_protocols(["http/1.1"])
        if time.monotonic() >= deadline:
            return "unknown"
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as raw:
            _timeout(raw, deadline)
            raw.connect(("127.0.0.1", port))
            request = f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n"
            tunnel = _exchange(raw, request, deadline, tunnel=True)
            if tunnel != "ok":
                return tunnel
            _timeout(raw, deadline)
            with context.wrap_socket(raw, server_hostname=host) as secure:
                trace = path == _TRACE
                request = (
                    f"{'GET' if trace else 'HEAD'} {path} HTTP/1.1\r\nHost: {host}\r\n"
                    "User-Agent: Jarvis-Health/1.0\r\nAccept-Encoding: identity\r\n"
                    "Connection: close\r\n\r\n"
                )
                return _exchange(secure, request, deadline, trace=trace)
    except _TRANSPORT:
        return "down"
    except ssl.SSLError:
        return "tls"
    except OSError as exc:
        return "down" if exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH) else "unknown"
    except (ValueError, http.client.HTTPException, RecursionError):
        return "unknown"


def probe(port: int, *, slot=None) -> str:
    """Check the route only. Even a successful check cannot verify model access."""
    if type(port) is not int or not 1 <= port <= 65535:
        return "unknown"
    if slot is not None and (type(slot) is not int or not 0 <= slot < len(_TARGETS)):
        return "unknown"
    results = [None] * len(_TARGETS)

    def check(index, deadline):
        try:
            results[index] = _check(port, *_TARGETS[index], deadline)
        except Exception:
            # Never emit raw exceptions or peer input via the thread hook.
            results[index] = "unknown"

    def gather(indices):
        deadline = time.monotonic() + _BUDGET
        workers = [threading.Thread(target=check, args=(i, deadline), daemon=True) for i in indices]
        try:
            for worker in workers:
                worker.start()
        except RuntimeError:
            return False
        for worker in workers:
            worker.join(max(0.0, deadline + 0.25 - time.monotonic()))
        return all(results[i] is not None for i in indices)

    if slot is not None:
        # A failed required destination can disqualify a candidate, never the live route.
        if not gather((slot,)):
            return "unknown"
        if results[slot] in ("down", "gateway"):
            return "unreachable"
        if slot:
            # A partial success on another selector is not a route verdict.
            return "recheck" if results[slot] == "ok" else results[slot]
        if not gather(range(1, len(results))):
            return "unknown"
    elif not gather(range(len(results))):
        return "unknown"
    states = set(results)
    if states == {"ok"}:
        return "ok"
    if states <= {"down", "gateway"}:
        return "down"
    # Require both destinations to fail at the transport layer before changing
    # routes. An individual challenge, policy or server error takes precedence.
    for value in ("tls", "rate_limit", "auth", "service", "restricted", "denied"):
        if value in states:
            return value
    if results == ["region", "ok", "ok"]:
        return "region"
    return "unknown"
