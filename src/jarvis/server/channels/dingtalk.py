"""One paired DingTalk private chat, sharing the running Jarvis server."""

import hashlib
import hmac
import sqlite3
import time
from functools import partial

from . import stream
from .gateway import Gateway, identity


def _private_text(data, config):
    if (not isinstance(data, dict) or data.get("conversationType") != "1"
            or data.get("msgtype") != "text" or data.get("robotCode") != config["clientId"]
            or data.get("senderCorpId") != data.get("chatbotCorpId")
            or (config.get("corpId") and data.get("senderCorpId") != config["corpId"])):
        return None
    for field in ("senderCorpId", "senderStaffId", "conversationId", "msgId"):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > 512:
            return None
    body = data.get("text")
    text = body.get("content") if isinstance(body, dict) else None
    if not isinstance(text, str) or not 0 < len(text) <= 16384 or not text.strip() or "\0" in text:
        return None
    created = data.get("createAt")
    if type(created) is not int or not -60_000 <= int(time.time() * 1000) - created <= 300_000:
        return None
    expires = data.get("sessionWebhookExpiredTime")
    if (type(expires) is not int or expires >= 2 ** 63
            or not stream.valid_webhook(data.get("sessionWebhook"), expires)):
        return None
    return text


def _receive(gateway, data, config):
    # Keep the pairing secret out of both the queue and conversation history.
    try:
        text = _private_text(data, config)
        if text is None:
            return
        peer = identity(gateway.generation, data["senderCorpId"], data["senderStaffId"], data["conversationId"])
        rid = identity(peer, data["msgId"])
        stripped = text.strip()
        words = stripped.split(None, 1)
        bind = words[0] == "绑定"
        enrollment = getattr(getattr(gateway, "store", None), "channel_enrollment", None)
        code = words[1] if bind and len(words) == 2 else stripped
        digest = hashlib.sha256(code.encode()).hexdigest()
        local = hmac.compare_digest(digest, config["pairHash"])
        desktop = enrollment is not None and enrollment.matches(config, digest)
        if bind:
            if len(words) != 2 or not (desktop or local and int(time.time()) < config["pairExpires"]):
                return
        elif words[0] == "/绑定" or local or desktop:
            return
        if not gateway.accept(peer, rid, text, data["sessionWebhook"], data["sessionWebhookExpiredTime"], bind=bind):
            raise ConnectionError
    except (ValueError, TypeError):
        return
    except sqlite3.Error:
        gateway.report("storage_error")
        # Stream must not acknowledge an uncommitted message as delivered.
        raise


def run(store, config, root, on_state, stop):
    generation = identity(config["clientId"], config.get("corpId", ""), config["pairHash"])
    with Gateway(root, store, on_state, stop, channel="dingtalk", generation=generation, peer=None,
                 reply=partial(stream.reply, stop=stop), valid=stream.valid_webhook) as gateway:
        stream.run(config["clientId"], config["clientSecret"],
                   lambda data: _receive(gateway, data, config), on_state, stop)
