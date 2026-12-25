"""Weixin owner-only text conversations over the iLink long poll."""

import random
import sqlite3
import time

from . import ilink
from .gateway import Gateway, identity


def _valid(token, expires):
    return (isinstance(token, str) and 0 < len(token) <= 8192 and token.isascii()
            and token.isprintable() and " " not in token and expires > time.time_ns() // 1_000_000)


def _row(message, config, peer, now):
    """Only the scanning user's own finished text may reach the task queue."""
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
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return None
    item = items[0]
    if (type(item.get("type")) is not int or item["type"] != 1 or item.get("is_completed", True) is not True
            or not isinstance(item.get("text_item"), dict)
            or any(key.endswith("_item") and key != "text_item" for key in item)):
        return None
    # Quoted text (ref_msg) and voice transcripts never become instructions.
    text = item["text_item"].get("text")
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
    # This is our local retention limit for a reply credential, not an API TTL.
    expires = created + 86_400_000
    if not _valid(token, expires):
        return None
    return identity(peer, str(mid)), text, token, expires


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

    with Gateway(root, store, on_state, stop, channel="weixin", generation=generation,
                 peer=peer, reply=reply, valid=_valid) as gateway:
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
