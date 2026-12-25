"""DingTalk robot callbacks over an outbound Stream connection."""
import json
import random
import re
import socket
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from . import ReplyRejected, ReplySender


_GATEWAY = "https://api.dingtalk.com/v1.0/gateway/connections/open"
_TOPIC = "/v1.0/im/bot/messages/get"
_SESSION = re.compile(
    r"https://oapi\.dingtalk\.com(?::443)?/robot/sendBySession\?session=[A-Za-z0-9_~.+%/=-]+"
)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _post(url, body):
    # A Codex proxy may be set in the environment. Neither the application
    # secret nor a single conversation's reply token should be sent through it.
    request = Request(url, json.dumps(body, ensure_ascii=False).encode(),
                      {"Content-Type": "application/json", "Accept": "application/json"})
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=8) as response:
            raw = response.read(65537)
            if response.status == 200 and len(raw) <= 65536:
                result = json.loads(raw)
                if isinstance(result, dict):
                    return result
    except HTTPError as error:
        error.close()
        if url != _GATEWAY and error.code == 429:
            raise ReplyRejected(error.headers.get("Retry-After")) from None
        if error.code in (401, 403) or (url == _GATEWAY and error.code == 400):
            raise PermissionError from None
    except URLError as error:
        if url != _GATEWAY and isinstance(error.reason, (ConnectionRefusedError, socket.gaierror)):
            raise ReplyRejected from None
    raise ConnectionError


def valid_webhook(webhook: str, expires: int) -> bool:
    return (isinstance(webhook, str) and len(webhook) <= 8192
            and _SESSION.fullmatch(webhook) is not None
            and isinstance(expires, int) and expires > time.time_ns() // 1_000_000)


def _chunks(text):
    # Bound UTF-8 bytes, preserving complete characters and paragraph breaks.
    raw = text.encode()
    pos = 0
    while pos < len(raw):
        part = raw[pos:pos + 3500].decode("utf-8", "ignore")
        if pos + 3500 < len(raw):
            end = max(part.rfind(c) for c in "\n。！？")
            if end >= len(part) // 2:
                part = part[:end + 1]
        pos += len(part.encode())
        yield part


def reply(webhook: str, expires: int, text: str, *, stop=None) -> bool:
    """Never replay accepted parts or uncertain deliveries after a timeout."""
    if not isinstance(text, str) or not text.strip():
        return False
    try:
        sender = ReplySender(stop, lambda: valid_webhook(webhook, expires))
        for part in _chunks(text):
            result = sender.post(_post, webhook, {"msgtype": "text", "text": {"content": part}})
            if result is None or str(result.get("errcode")) != "0":
                return False
        return True
    except Exception:
        # Transport exceptions can include the complete session URL.
        return False


def _address(client_id, client_secret):
    result = _post(_GATEWAY, {"clientId": client_id, "clientSecret": client_secret,
                             "subscriptions": [{"type": "CALLBACK", "topic": _TOPIC}]})
    endpoint, ticket = result.get("endpoint"), result.get("ticket")
    if not isinstance(endpoint, str) or not isinstance(ticket, str) or not ticket:
        raise ConnectionError
    target = urlsplit(endpoint)
    host = target.hostname
    if (target.scheme != "wss" or not host or not host.endswith(".dingtalk.com")
            or target.netloc not in (host, host + ":443") or target.query or target.fragment
            or not re.fullmatch(r"/[\w./-]*", target.path, re.ASCII)):
        raise ConnectionError
    return host, endpoint + "?ticket=" + quote(ticket, safe="")


def _handle(ws, raw, on_message):
    if len(raw) > 1024 * 1024:
        return
    try:
        packet = json.loads(raw)
        kind, headers = packet["type"], packet["headers"]
        topic = headers["topic"]
        if kind == "SYSTEM" and topic == "disconnect":
            raise ConnectionError
        key = headers["messageId"]
        data = packet["data"]
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(key, str) or not key or not isinstance(data, dict):
            return
    except (KeyError, ValueError, TypeError):
        return

    code, result = 200, {"response": None}
    if kind == "SYSTEM" and topic == "ping":
        result = {"opaque": data.get("opaque")}
    elif kind == "CALLBACK" and topic == _TOPIC:
        try:
            on_message(data)  # Queue only. The conversation runs outside this socket loop.
        except Exception:
            code = 500
    else:
        code = 404
    ws.send(json.dumps({"code": code, "message": "OK" if code == 200 else "Error",
                        "headers": {"messageId": key, "contentType": "application/json"},
                        "data": json.dumps(result)}))


def _listen(ws, websocket, on_message, stop):
    ws.settimeout(1)
    last, probing = time.monotonic(), False
    while not stop.is_set():
        try:
            opcode, raw = ws.recv_data(control_frame=True)
        except (websocket.WebSocketTimeoutException, TimeoutError):
            idle = time.monotonic() - last
            if idle >= 60:
                raise ConnectionError from None
            if idle >= 45 and not probing:
                ws.ping()
                probing = True
            continue
        last, probing = time.monotonic(), False
        if opcode == websocket.ABNF.OPCODE_CLOSE:
            return
        if opcode in (websocket.ABNF.OPCODE_TEXT, websocket.ABNF.OPCODE_BINARY):
            _handle(ws, raw, on_message)


def run(client_id, client_secret, on_message, on_state, stop):
    """Reconnect with a fresh, single-use ticket until the service stops."""
    try:
        import websocket
        if not hasattr(websocket, "create_connection"):
            raise ImportError
    except ImportError:
        on_state("missing_dependency")
        return
    delay = 1
    while not stop.is_set():
        state = "offline"
        connected = None
        try:
            host, url = _address(client_id, client_secret)
            if stop.is_set():
                break
            # Older websocket-client releases may ignore http_no_proxy. Supply
            # an already authenticated TLS socket instead of changing process env.
            with socket.create_connection((host, 443), timeout=8) as sock:
                with ssl.create_default_context().wrap_socket(sock, server_hostname=host) as tls:
                    ws = websocket.create_connection(url, socket=tls, timeout=8, redirect_limit=0)
                    try:
                        if ws.getstatus() != 101:
                            raise ConnectionError
                        connected = time.monotonic()
                        on_state("connected")
                        _listen(ws, websocket, on_message, stop)
                    finally:
                        ws.close(timeout=1)
        except PermissionError:
            state, delay = "auth_error", 60
        except Exception:
            # Never propagate ticket-bearing URLs, message bodies or credentials.
            pass
        if stop.is_set():
            break
        on_state(state)
        if connected is not None and time.monotonic() - connected >= 30:
            delay = 1
        stop.wait(delay + random.random())
        delay = min(60, delay * 2)
