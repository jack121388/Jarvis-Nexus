"""Outbound HTTPS transport for Weixin iLink owner login and private text."""

import base64
import json
import re
import secrets
import socket
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode, urlsplit

from . import ReplyRejected, ReplySender


BASE_URL = "https://ilinkai.weixin.qq.com"
_API = re.compile(r"https://ilinkai(?:[0-9]{1,2}|-[a-z0-9]{1,10})?\.weixin\.qq\.com(?::443)?/?")
_VERSION = (3, 0, 0)
_JARVIS = "1.0.54"
_BASE_INFO = {"channel_version": ".".join(map(str, _VERSION)) + "/jarvis-" + _JARVIS,
              "bot_agent": "Jarvis/" + _JARVIS}


class Error(Exception):
    """Only fixed error categories may cross the transport boundary."""

    def __init__(self, kind):
        self.kind = kind
        super().__init__(kind)


def valid_base_url(url):
    return isinstance(url, str) and len(url) < 128 and _API.fullmatch(url) is not None


def _field(value, limit):
    if not isinstance(value, str) or len(value) > limit or not re.fullmatch(r"[!-~]+", value):
        raise Error("protocol")
    return value


def _receipt_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _decode(raw, *, delivery=False):
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_receipt_fields if delivery else None)
    except (ValueError, RecursionError):
        raise Error("protocol") from None
    if not isinstance(data, dict):
        raise Error("protocol")
    codes = [data.get(field, 0) for field in ("ret", "errcode")]
    if any(code in (-14, "-14") for code in codes):
        raise Error("auth_error")
    if any(type(code) not in (int, str) or code not in (0, "0") for code in codes):
        if delivery and (accepted(data) or any(type(code) not in (int, str) for code in codes)):
            raise Error("protocol")
        raise Error("api_error")
    return data


def _request(base, path, body=None, *, token=None, poll=0):
    if not valid_base_url(base):
        raise Error("protocol")
    headers = {"iLink-App-Id": "bot", "iLink-App-ClientVersion": str(int.from_bytes(bytes(_VERSION), "big"))}
    if body is not None:
        headers["Content-Type"] = "application/json"
        headers["AuthorizationType"] = "ilink_bot_token"
        number = str(secrets.randbits(32)).encode("ascii")
        headers["X-WECHAT-UIN"] = base64.b64encode(number).decode("ascii")
        if token is not None:
            headers["Authorization"] = "Bearer " + _field(token, 4096)
            body = dict(body, base_info=_BASE_INFO)
        body = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    # Connect directly, with normal certificate verification. Never follow a
    # redirect carrying a login code, bearer token or conversation context.
    conn = HTTPSConnection(urlsplit(base).hostname, timeout=10)
    try:
        try:
            conn.request("GET" if body is None else "POST", "/ilink/bot/" + path,
                         body=body, headers=headers)
        except (ConnectionRefusedError, socket.gaierror):
            if path == "sendmessage":
                raise ReplyRejected from None
            raise
        conn.sock.settimeout(poll or 15)
        try:
            response = conn.getresponse()
        except (socket.timeout, TimeoutError):
            if poll:
                return None
            raise
        if response.status in (401, 403):
            raise Error("auth_error")
        if path == "sendmessage" and response.status == 429:
            raise ReplyRejected(response.getheader("Retry-After"))
        if response.status != 200:
            if path == "sendmessage" and (200 <= response.status < 300 or response.status == 408):
                raise Error("protocol")
            raise Error("offline" if response.status >= 500 else "api_error")
        limit = 4 * 1024 * 1024 if path == "getupdates" else 64 * 1024
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise Error("protocol")
        # HTTPResponse.read(n) can return a valid JSON prefix on early EOF.
        # A positive remaining Content-Length is an incomplete receipt.
        remaining = getattr(response, "length", None)
        if path == "sendmessage" and type(remaining) is int and remaining > 0:
            raise Error("protocol")
        return _decode(raw, delivery=path == "sendmessage")
    except (OSError, HTTPException, ValueError):
        # Low-level messages can contain complete request paths or headers.
        raise Error("offline") from None
    finally:
        conn.close()


def get_bot_qrcode():
    """Request a fresh owner binding. Only the display content goes on screen."""
    result = _request(BASE_URL, "get_bot_qrcode?bot_type=3", {"local_token_list": []})
    return {field: _field(result.get(field), 8192) for field in ("qrcode", "qrcode_img_content")}


def get_qrcode_status(qrcode, base_url=BASE_URL, verify_code=""):
    query = {"qrcode": _field(qrcode, 8192)}
    if verify_code:
        if not isinstance(verify_code, str) or not re.fullmatch(r"[0-9]{1,16}", verify_code):
            raise Error("protocol")
        query["verify_code"] = verify_code
    result = _request(base_url, "get_qrcode_status?" + urlencode(query), poll=35)
    if result is None:
        return {"status": "wait"}
    state = _field(result.get("status"), 64)
    reply = {"status": state}
    if state == "confirmed":
        base = result.get("baseurl") or base_url
        if not valid_base_url(base):
            raise Error("protocol")
        reply.update(baseurl=base.rstrip("/"), bot_token=_field(result.get("bot_token"), 4096),
                     ilink_user_id=_field(result.get("ilink_user_id"), 512),
                     ilink_bot_id=_field(result.get("ilink_bot_id"), 512))
    elif state == "scaned_but_redirect":
        host = _field(result.get("redirect_host"), 120)
        if "/" in host or not valid_base_url("https://" + host):
            raise Error("protocol")
        reply["redirect_host"] = host
    elif state not in ("wait", "scaned", "expired", "verify_code_blocked", "binded_redirect") \
            and "need_verifycode" not in state:
        raise Error("protocol")
    return reply


def _timeout(value):
    return min(60000, max(1000, value)) if type(value) is int and value > 0 else 35000


def _cursor(value):
    if not isinstance(value, str) or len(value) > 1024 * 1024 or not value.isascii():
        raise Error("protocol")
    return value


def getupdates(config, cursor, timeout_ms=35000):
    timeout_ms = _timeout(timeout_ms)
    data = _request(config["baseurl"], "getupdates", {"get_updates_buf": _cursor(cursor)},
                    token=_field(config["bot_token"], 4096), poll=timeout_ms / 1000)
    if data is None:
        return dict(msgs=[], get_updates_buf=cursor, longpolling_timeout_ms=timeout_ms, timed_out=True)
    messages = data.get("msgs")
    if messages is None:
        messages = []
    if not isinstance(messages, list) or not all(isinstance(item, dict) for item in messages):
        raise Error("protocol")
    cursor_next = data.get("get_updates_buf")
    return dict(msgs=messages, get_updates_buf=cursor if cursor_next in (None, "") else _cursor(cursor_next),
                longpolling_timeout_ms=_timeout(data.get("longpolling_timeout_ms", timeout_ms)))


def _parts(text):
    if not isinstance(text, str) or not text.strip():
        raise Error("protocol")
    try:
        raw = text.encode("utf-8")
    except UnicodeError:
        raise Error("protocol") from None
    offset = 0
    while offset < len(raw):
        # Prefer paragraph boundaries and keep every complete UTF-8 character.
        part = raw[offset:offset + 3800].decode("utf-8", "ignore")
        if offset + 3800 < len(raw):
            newline = part.rfind("\n")
            if newline >= len(part) // 2:
                part = part[:newline + 1]
        yield part
        offset += len(part.encode("utf-8"))


def send_item(config, context_token, item, sender):
    """One private message to the owner established by QR enrollment."""
    owner = _field(config["ilink_user_id"], 512)
    token = _field(config["bot_token"], 4096)
    context = _field(context_token, 8192)
    message = dict(from_user_id="", to_user_id=owner, client_id=secrets.token_hex(16),
                   message_type=2, message_state=2, context_token=context, item_list=[item])
    return sender.post(_request, config["baseurl"], "sendmessage", {"msg": message}, token=token)


def accepted(result):
    """A missing server ID cannot confirm acceptance of a proactive notice or file."""
    mid = result.get("message_id") if isinstance(result, dict) else None
    return type(mid) in (int, str) and str(mid).isascii() and str(mid).isdigit() and str(mid).strip("0") != ""


def sendmessage(config, context_token, text, *, can_send=None, stop=None):
    """Only answer the confirmed owner. Never retry an uncertain delivery."""
    sender = ReplySender(stop, can_send)
    for part in _parts(text):
        if send_item(config, context_token, {"type": 1, "text_item": {"text": part}}, sender) is None:
            return False
    return True
