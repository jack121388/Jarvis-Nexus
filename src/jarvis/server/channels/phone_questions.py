"""Explicit, single-question-set answers from a private mobile channel."""

from __future__ import annotations

import hashlib
import re

from ..codex.engine import _questions


class PhoneError(ValueError):
    """Only fixed, owner-facing messages may cross the provider boundary."""


def check(condition, message):
    if not condition:
        raise PhoneError(message)


EXPIRED = "问题已变化、已回答或已失效。请发送 /问题 查看当前问题。"
_BLOCKED = "当前问题无法安全地在手机上显示，请到 Jarvis 桌面端处理。"


def _key(peer, ticket, cid, tid, question):
    # Display only a selector. Authority comes from the verified sender and
    # the complete chat/turn/question identity rechecked under Store.lock.
    body = ":".join((peer, ticket, cid, tid, question["id"]))
    return "#" + hashlib.sha256(body.encode()).hexdigest()[:8]


def _form(question):
    # Apply the engine's public-field filter here too, before displaying
    # options or accepting arbitrary text. Never truncate a choice.
    check(question.get("isSecret", False) is False, _BLOCKED)
    form = _questions(question.get("questions"))
    check(form, _BLOCKED)
    return form


def render(peer, ticket, cid, tid, question):
    try:
        items = _form(question)
        token = _key(peer, ticket, cid, tid, question)
        lines = ["等待回答 " + token]
        for i, item in enumerate(items, 1):
            lines.append(f"{i}. {item['question'].strip()}")
            for n, option in enumerate(item.get("options") or (), 1):
                desc = option["description"].strip()
                lines.append(f"  #{n} {option['label'].strip()}" + ("  " + desc if desc else ""))
            if item.get("isOther") and item.get("options"):
                lines.append("  也可直接填写其他答案。")
        if len(items) > 1:
            lines.append(f"发送 /回答 {token}，再按顺序每行填写一题。用 #1 选择第一项，也可按题意填写文字。")
        else:
            item = items[0]
            if item.get("options"):
                lines.append(f"发送 /选择 {token} 1 选择第一项。")
            if not item.get("options") or item.get("isOther"):
                lines.append(f"发送 /回答 {token} 你的答案")
        result = "\n".join(lines)
        check(len(result.encode("utf-8")) <= 14000, _BLOCKED)
        return result
    except PhoneError as exc:
        return str(exc)


def prepare(peer, ticket, cid, tid, question, verb, args):
    """Bind the whole form on receipt, with no incremental or guessed answers."""
    parts = args.split(None, 1)
    check(question and parts and parts[0].lower() == _key(peer, ticket, cid, tid, question), EXPIRED)
    check(len(parts) == 2, "请在问题码之后填写答案。发送 /问题 查看格式。")
    items = _form(question)
    value = parts[1].strip()
    if verb == "choose":
        values = value.split()
    else:
        values = value.splitlines() if len(items) > 1 else [value]
    check(len(values) == len(items), "请按顺序回答全部问题，每题一行。发送 /问题 查看格式。")
    answers = {}
    for item, raw in zip(items, values):
        text = raw.strip()
        options = item.get("options") or ()
        if verb == "choose" or (len(items) > 1 and options and re.fullmatch(r"#[0-9]+", text)):
            check(re.fullmatch(r"#?[1-9][0-9]{0,5}", text), "请填写有效的选项编号。发送 /问题 查看选项。")
            pos = int(text.lstrip("#")) - 1
            check(pos < len(options), "请填写有效的选项编号。发送 /问题 查看选项。")
            text = options[pos]["label"].strip()
        check(not options or item.get("isOther") or any(o["label"].strip() == text for o in options),
              "该问题需要选择已有选项。发送 /问题 查看选项。")
        check(text and len(text) <= 8000, "每题的回答不能为空，且不能超过 8000 字。")
        answers[item["id"]] = {"answers": [text]}
    return dict(chat=cid, id=question["id"], answers=answers)
