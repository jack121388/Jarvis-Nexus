"""One explicitly approved text handoff between the two private phone roles.

Provider identities are unrelated. Require possession of both private chats,
in both directions. All functions run under Store.lock. Only a tombstone in
channel_focus survives restart or downgrade, never the grant.
"""

import hashlib
import hmac
import re
import secrets
import time

from .phone_questions import PhoneError, check
from ...resources.protocol import ResourceError


HELP = ("/接续码 在接收端获取口令，按提示在本人另一端确认。仅限已完成且没有桌面轮次的默认手机对话\n"
        "/撤销转接 随时撤销。英文命令 /relaycode、/relay、/acceptrelay、/unrelay")
DENIED = "无法确认转接。请在两端发送 /默认，核对原对话已完成，再从接收端发送 /接续码。"
EXPIRED = "转接已失效。请发送 /默认 返回你的手机对话，或重新申请转接。"
TEXT_ONLY = "手机转接仅支持文字。请在原渠道或桌面端处理附件和交付文件。"
FOLLOWUP = "这段对话已由转接端继续。请在转接端或桌面端核对最新任务和提问。"
ACTIONS = {
    "/接续码": "relay_code", "/relaycode": "relay_code",
    "/转接": "relay_offer", "/relay": "relay_offer",
    "/接续": "relay_accept", "/acceptrelay": "relay_accept",
    "/撤销转接": "relay_cancel", "/unrelay": "relay_cancel",
}
_OTHER = {"dingtalk": "weixin", "weixin": "dingtalk"}
_LABEL = {"weixin": "微信", "dingtalk": "钉钉"}
_PROOF_TTL = 300
_GRANT_TTL = 900
_PREFIX = "relay-"
_CODE = re.compile(r"JXR[12]-", re.I)


def contains_code(text):
    # A bare or mis-pasted challenge must never become an AI prompt, an
    # answer, an attachment caption or a conversation title.
    return _CODE.search(text) is not None


def is_route(route):
    return bool(route and route.startswith(_PREFIX))


def prepare(db):
    # TEMP shares the send transaction. In particular a failed dispatch
    # cannot advance the approved head. Limit the server to one live flow.
    db.execute("""CREATE TEMP TABLE IF NOT EXISTS mobile_relay(
        slot INTEGER PRIMARY KEY CHECK(slot=1), phase TEXT NOT NULL, expires REAL NOT NULL,
        receiver TEXT NOT NULL, peer TEXT NOT NULL, generation TEXT NOT NULL,
        source TEXT NOT NULL, owner TEXT, origin TEXT, proof TEXT, ticket TEXT,
        chat TEXT, turn TEXT, target TEXT, binding TEXT)""")
    db.execute("""CREATE TEMP TRIGGER IF NOT EXISTS retire_relay_archive
        AFTER UPDATE OF archived ON main.chats WHEN NEW.archived=1 BEGIN
            DELETE FROM mobile_relay WHERE chat=NEW.id;
        END""")
    db.execute("""CREATE TEMP TRIGGER IF NOT EXISTS retire_relay_delete
        AFTER DELETE ON main.chats BEGIN
            DELETE FROM mobile_relay WHERE chat=OLD.id;
        END""")


def invalidate(db):
    # Binding changes can precede creation of the first Session.
    if db.execute("SELECT 1 FROM sqlite_temp_master WHERE type='table' AND name='mobile_relay'").fetchone():
        db.execute("DELETE FROM temp.mobile_relay")


def retire(store):
    # A code request can still be in the other phone's queue. Retiring
    # this process-local nonce also cancels grants not yet issued.
    invalidate(store.db)
    store._relay_epoch = secrets.token_hex(16)


def _owner(store, role):
    return store.channel_peers.get(role), getattr(store, "channel_generations", {}).get(role)


def _live(store, phase):
    row = store.db.execute("SELECT * FROM temp.mobile_relay WHERE phase=? AND expires>?",
                           (phase, time.monotonic())).fetchone()
    stops = getattr(store, "_channel_stops", {})
    if (row and row["owner"] and row["origin"] and row["generation"]
            and _owner(store, row["receiver"]) == (row["peer"], row["generation"])
            and _owner(store, row["source"]) == (row["owner"], row["origin"])
            and not any(flag.is_set() for role in _OTHER for flag in stops.get(role, ()))):
        return row
    return None


def resolve(store, channel, peer, generation, focus):
    """Only the live receiver can expand the on-disk tombstone."""
    if not focus or not is_route(focus["ticket"]):
        return focus
    if store.db.execute("SELECT 1 FROM sqlite_temp_master WHERE type='table' AND name='mobile_relay'").fetchone():
        row = _live(store, "active")
        if row and (row["receiver"], row["peer"], row["generation"], row["ticket"]) == (
                channel, peer, generation, focus["ticket"]):
            return row
    return focus


def advance(db, ticket, chat, previous, turn):
    check(db.execute("""UPDATE temp.mobile_relay SET turn=? WHERE ticket=? AND chat=? AND turn=?
                        AND phase='active' AND expires>?""",
                     (turn, ticket, chat, previous, time.monotonic())).rowcount, EXPIRED)


def _digest(token):
    return hashlib.sha256(token.lower().encode("ascii")).hexdigest()


def _source(handoff, row):
    """Only the original owner's completed default, never a branch or delegated chat."""
    store, db = handoff.store, handoff.store.db
    source, owner, generation = row["source"], row["owner"], row["origin"]
    table = {"weixin": "weixin_turns", "dingtalk": "dingtalk_turns"}[source]
    if not store._has_table(table):
        raise PhoneError(DENIED)
    current = db.execute(f"""
        SELECT c.id,c.target,t.id AS turn FROM {table} r
        JOIN chats c ON c.id=r.chat AND c.archived=0 AND c.status='done'
        JOIN turns t ON t.id=r.turn AND t.chat=c.id AND t.device=?
        JOIN channel_dispatch d ON d.turn=t.id AND d.ticket=''
        WHERE r.peer=? AND r.current=1 AND d.channel=? AND d.peer=? AND d.generation=?
        AND CASE WHEN json_valid(t.content) THEN json_extract(t.content,'$.state') END='done'
        AND NOT EXISTS(SELECT 1 FROM branches WHERE chat=c.id)
        AND NOT EXISTS(SELECT 1 FROM outbox WHERE chat=c.id)
        AND NOT EXISTS(SELECT 1 FROM chat_compactions WHERE chat=c.id AND state='running')
        AND NOT EXISTS(SELECT 1 FROM channel_focus WHERE channel=? OR chat=c.id)
        AND (SELECT device FROM turns WHERE chat=c.id ORDER BY created,rowid LIMIT 1)=?
        AND NOT EXISTS(
            SELECT 1 FROM turns x LEFT JOIN channel_dispatch p ON p.turn=x.id WHERE x.chat=c.id
            AND (p.turn IS NULL OR x.device IS NOT p.channel OR NOT (
                (p.channel=? AND p.peer=? AND p.generation=?) OR
                (p.channel=? AND p.peer=? AND p.generation=? AND p.ticket GLOB 'relay-*'))))
    """, (source, owner, source, owner, generation, source, source, source, owner, generation,
          row["receiver"], row["peer"], row["generation"])).fetchone()
    check(current and store._head_id(current["id"]) == current["turn"]
          and current["id"] not in store.running
          and handoff.task_state(current["id"], current["turn"]) in (None, "completed"), DENIED)
    target = current["target"] or "auto"
    try:
        binding = handoff._binding(target)
    except (PhoneError, ResourceError):
        raise PhoneError(DENIED) from None
    return current["id"], current["turn"], target, binding


def _prove(handoff, peer, phase, proof):
    row = _live(handoff.store, phase)
    expected = ("source", "owner", "origin") if phase == "challenge" else ("receiver", "peer", "generation")
    check(row and tuple(row[key] for key in expected) == (handoff.channel, peer, handoff.generation)
          and isinstance(proof, str) and proof.isascii() and hmac.compare_digest(row["proof"], proof), DENIED)
    return row


def plan(handoff, peer, verb, args):
    """Capture the exact source on receipt. No cleartext code enters either queue."""
    check(handoff.generation, DENIED)
    action = dict(action=verb)
    if verb in ("relay_code", "relay_cancel"):
        check(not args, DENIED)
        if verb == "relay_code":
            if not hasattr(handoff.store, "_relay_epoch"):
                handoff.store._relay_epoch = secrets.token_hex(16)
            action["epoch"] = handoff.store._relay_epoch
        return action
    if verb == "relay_offer":
        match = re.fullmatch(r"(JXR1-[0-9a-f]{32})\s+(?:确认|confirm)", args, re.I)
        check(match, DENIED)
        action["proof"] = _digest(match[1])
        row = _prove(handoff, peer, "challenge", action["proof"])
        action["selection"] = list(_source(handoff, row))
    else:
        check(verb == "relay_accept" and re.fullmatch(r"JXR2-[0-9a-f]{32}", args, re.I), DENIED)
        action["proof"] = _digest(args)
        _prove(handoff, peer, "approved", action["proof"])
    return action


def execute(handoff, peer, rid, plan):
    """The caller owns Store.lock and an immediate transaction."""
    store, channel, generation = handoff.store, handoff.channel, handoff.generation
    db, action = store.db, plan["action"]
    if action == "relay_cancel":
        # Older queues still need the revocation. A new receipt already
        # revoked, and must not cancel a newer flow while replying.
        if not plan.get("revoked"):
            retire(store)
        return "已撤销转接和未使用的口令。已提交的任务不会停止。发送 /默认 返回手机对话。", None
    check(generation and not handoff.focus(peer), DENIED)
    if action == "relay_code":
        # Do not disclose whether the other provider is configured or has
        # conversations. A binding change retires even an unused challenge.
        check(plan.get("epoch") and plan["epoch"] == getattr(store, "_relay_epoch", None), EXPIRED)
        check(not _live(store, "active"), DENIED)
        source = _OTHER[channel]
        code = "JXR1-" + secrets.token_hex(16)
        db.execute("""INSERT OR REPLACE INTO temp.mobile_relay
                      (slot,phase,expires,receiver,peer,generation,source,owner,origin,proof)
                      VALUES(1,'challenge',?,?,?,?,?,?,?,?)""",
                   (time.monotonic() + _PROOF_TTL, channel, peer, generation, source,
                    *_owner(store, source), _digest(code)))
        return (f"请在本人{_LABEL[source]}私聊中用 /结果 核对默认对话。确认允许{_LABEL[channel]}查看答复、"
                f"继续同一对话并共享后续上下文后，5 分钟内在那里发送\n/转接 {code} 确认\n"
                "仅支持文字，消息不会自动转发。口令请勿分享。"), None
    if action == "relay_offer":
        row = _prove(handoff, peer, "challenge", plan["proof"])
        selection = _source(handoff, row)
        check(list(selection) == plan["selection"], DENIED)
        code = "JXR2-" + secrets.token_hex(16)
        db.execute("""UPDATE temp.mobile_relay SET phase='approved',expires=?,proof=?,
                      chat=?,turn=?,target=?,binding=?""",
                   (time.monotonic() + _PROOF_TTL, _digest(code), *selection))
        return (f"已确认转接。请在本人{_LABEL[row['receiver']]}私聊中于 5 分钟内发送\n/接续 {code}\n"
                "接续后 15 分钟内可查看答复并继续对话。发送 /撤销转接 可提前收回。口令请勿分享。"), None
    check(action == "relay_accept", DENIED)
    row = _prove(handoff, peer, "approved", plan["proof"])
    check(_source(handoff, row) == tuple(row[k] for k in ("chat", "turn", "target", "binding")), DENIED)
    ticket = _PREFIX + rid
    db.execute("""INSERT INTO channel_focus(channel,peer,generation,ticket,chat,turn,target,binding)
                  VALUES(?,?,?,?,NULL,NULL,'relay','')""", (channel, peer, generation, ticket))
    db.execute("""UPDATE temp.mobile_relay SET phase='active',expires=?,proof=NULL,ticket=?""",
               (time.monotonic() + _GRANT_TTL, ticket))
    return ("已接续 15 分钟。发送 /结果 查看答复，或直接发文字继续。新消息会写入原对话，"
            "不会自动转发，也不会更换两端的默认对话。发送 /默认 退出。"), ticket + ":" + row["turn"]
