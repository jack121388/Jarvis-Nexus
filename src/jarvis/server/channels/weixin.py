"""Weixin owner-only conversations over the iLink long poll."""

import random
import sqlite3
import time

from . import ReplySender, ilink, weixin_media
from .gateway import Gateway, identity
from ...resources.protocol import ResourceError


def _valid(token, expires):
    return (isinstance(token, str) and 0 < len(token) <= 8192 and token.isascii()
            and token.isprintable() and " " not in token and expires > time.time_ns() // 1_000_000)


def _row(message, config, peer, now):
    """Only one completed item from the scanning user may enter the queue."""
    if (not isinstance(message, dict) or message.get("from_user_id") != config["ilink_user_id"]
            or message.get("to_user_id", "") not in ("", config["ilink_bot_id"])
            or message.get("group_id", "") != "" or message.get("delete_time_ms")
            or type(message.get("message_type")) is not int or message["message_type"] != 1
            or type(message.get("message_state", 0)) is not int or message.get("message_state", 0) not in (0, 2)):
        return None

    created = message.get("create_time_ms")
    if isinstance(created, str) and len(created) == 13 and created.isascii() and created.isdigit():
        created = int(created)
    if (type(created) is not int or created < config["paired_at"]
            or not -60_000 <= now - created <= 300_000):
        return None

    items = message.get("item_list")
    if not isinstance(items, list) or not items or not all(
            isinstance(part, dict) and part.get("is_completed", True) is True for part in items):
        return None
    item = items[0] if len(items) == 1 else {}
    kind = item.get("type")
    tag = {1: "text_item", 2: "image_item", 4: "file_item"}.get(kind) if type(kind) is int else None
    if not tag or not isinstance(item.get(tag), dict) or any(k.endswith("_item") and k != tag for k in item):
        # A completed mixed upload must retire any implicit selection.
        # Never execute its text, fetch its bytes or retain its contents.
        if not any(type(part.get("type")) is int and part["type"] in (2, 4) for part in items):
            return None
        tag = None
    # Quoted text (ref_msg) and voice transcripts never become instructions.
    text = item["text_item"].get("text") if tag == "text_item" else "/附件"
    if not isinstance(text, str) or not 0 < len(text) <= 16384 or not text.strip() or "\0" in text:
        return None
    try:
        text.encode("utf-8")
    except UnicodeError:
        return None

    # iLink may put the server ID on the text item and may encode it as a string.
    mid = message.get("message_id") or item.get("msg_id")
    if type(mid) not in (int, str) or not str(mid).strip() or len(str(mid)) > 512:
        return None
    token = message.get("context_token")
    # Keep the owner's reply window anchored to the original message time.
    expires = created + 86_400_000
    if not _valid(token, expires):
        return None
    row = identity(peer, str(mid)), text, token, expires
    if tag == "text_item":
        return row
    if tag is None:
        return (*row, {"error": "invalid"})
    try:
        source = weixin_media.incoming(item)
    except ResourceError as exc:
        source = {"error": exc.code}
    return (*row, source)


def _commit(gateway, page, config, stop):
    cursor = page.get("get_updates_buf") or gateway.cursor
    now = time.time_ns() // 1_000_000
    rows = [row for msg in page.get("msgs", []) if (row := _row(msg, config, gateway.peer, now))]
    # Retry the same page after a storage fault. Only poll again once its
    # cursor and pending messages have been committed together.
    while not stop.is_set():
        try:
            if gateway.accept_batch(rows, cursor):
                return
        except sqlite3.Error:
            gateway.report("storage_error")
        stop.wait(1)


def run(store, config, root, on_state, stop):
    peer = identity("weixin", config["ilink_bot_id"], config["ilink_user_id"], config["paired_at"])
    generation = identity(peer, config["bot_token"])

    def expired():
        # The supervisor handles the protocol's one-hour pause and re-binding.
        stop.set()
        on_state("auth_error")

    def reply(token, expires, text):
        if stop.is_set() or not _valid(token, expires):
            return False
        try:
            return ilink.sendmessage(config, token, text, stop=stop,
                                     can_send=lambda: _valid(token, expires))
        except ilink.Error as error:
            if error.kind == "auth_error":
                expired()
            return False

    def notice(token, expires, text):
        sender = ReplySender(stop, lambda: _valid(token, expires))
        try:
            response = ilink.send_item(config, token, {"type": 1, "text_item": {"text": text}}, sender)
            if response is None:
                return "failed"
            return "accepted" if ilink.accepted(response) else "uncertain"
        except ilink.Error as error:
            if error.kind == "auth_error":
                expired()
            return "failed" if error.kind in ("api_error", "auth_error") else "uncertain"

    with Gateway(root, store, on_state, stop, channel="weixin", generation=generation,
                 peer=peer, reply=reply, valid=_valid, send_notice=notice,
                 media=weixin_media.Media(config, stop, expired)) as gateway:
        delay, timeout = 1, 35000
        while not stop.is_set():
            started = time.monotonic()
            try:
                page = ilink.getupdates(config, gateway.cursor, timeout_ms=timeout)
            except ilink.Error as error:
                if stop.is_set():
                    return
                if error.kind == "auth_error":
                    expired()
                    return
                on_state("offline")
                stop.wait(delay + random.random())
                delay = min(60, delay * 2)
                continue
            if stop.is_set():
                return
            if not page.get("timed_out"):
                _commit(gateway, page, config, stop)
                if stop.is_set():
                    return
                on_state("connected")
                delay = 1
                suggested = page.get("longpolling_timeout_ms")
                if type(suggested) is int and 1000 <= suggested <= 60000:
                    timeout = suggested
            # Avoid spinning on an endpoint that returns immediately.
            stop.wait(max(0., .25 - (time.monotonic() - started)))
