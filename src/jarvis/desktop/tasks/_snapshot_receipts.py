"""Validate optional delivery matches without changing snapshot permissions."""
from __future__ import annotations

from dataclasses import dataclass
import re

from ..i18n import tr
from ..services.agents import _public


_ID = re.compile("[0-9a-f]{32}")
_PRIVATE = re.compile(r"jarvis[-_]staff[-_]|【Jarvis 员工岗位指令", re.I)
_HIDDEN = "含敏感信息，已隐藏"


def _id(value):
    return isinstance(value, str) and bool(_ID.fullmatch(value))


def check(data):
    token = data.get("deliveryCheck")
    return token if _id(token) else ""


@dataclass(frozen=True)
class Matches:
    task: str
    project: str
    chat: str
    revision: str
    files: dict

    def live(self, session):
        # The conversation may be outside the mounted history. Its withdrawal
        # stamp is still present in the desktop session, even across projects.
        chats = session.data.get("chats")
        deleting = getattr(session, "deleting_project", None)
        if callable(deleting) and deleting(self.project):
            return False
        if not isinstance(chats, list) or not any(
                isinstance(c, dict) and c.get("id") == self.chat and _public(c) and c.get("project") == self.project
                and c.get("deliveryRevision") == self.revision for c in chats):
            return False
        if getattr(session, "cid", None) == self.chat:
            turns = session.data.get("turns", ())
            if not isinstance(turns, (list, tuple)):
                return False
            for row in turns:
                if isinstance(row, dict) and row.get("id") == self.task:
                    count = row.get("deliveryCount")
                    return (_public(row) and not row.get("redacted") and row.get("answer") != _HIDDEN
                            and type(count) is int and len(self.files) <= count <= 16
                            and (row.get("state") == "done" or row.get("state") in ("error", "stopped")
                                 and row.get("workerDeliveries") is True
                                 and all(name for name, _ in self.files.values())))
        return True

    def label(self, key):
        if key not in self.files:
            return ""
        name, number = self.files[key]
        if not name:
            return tr("快照内容与本次交付版本一致")
        if number:
            name += "（" + tr("员工任务") + f" {number}）"
        return tr("快照内容与{}的交付版本一致", name)


def read(data, project):
    """Reject ambiguous, foreign or partial metadata. Keep the ordinary diff."""
    proof = data.get("deliveryMatches")
    if (not check(data) or data["state"] != "ready" or not isinstance(proof, dict)
            or proof.keys() != {"task", "project", "chat", "revision", "version", "items"}
            or not all(_id(proof[k]) for k in ("task", "project", "chat", "revision", "version"))
            or proof["task"] != data["task"] or proof["version"] != data["version"]
            or proof["project"] != project or not isinstance(proof["items"], list)
            or not 1 <= len(proof["items"]) <= 16):
        return None
    eligible = {r["id"] for r in data["files"] if r["newSize"] is not None
                and r["status"] == ("A" if r["oldSize"] is None else "M")}
    matches = {}
    for item in proof["items"]:
        if (not isinstance(item, dict) or not _id(item.get("file"))
                or item["file"] not in eligible or item["file"] in matches):
            return None
        if item.get("kind") == "turn" and item.keys() == {"file", "kind"}:
            matches[item["file"]] = ("", 0)
            continue
        name, number = item.get("name"), item.get("number", 0)
        if (item.get("kind") != "agent" or item.keys() - {"file", "kind", "name", "number"}
                or not isinstance(name, str) or not 0 < len(name) <= 128 or not name.isprintable()
                or name != name.strip() or name == _HIDDEN or _PRIVATE.search(name)
                or "number" in item and (type(number) is not int or not 1 <= number <= 16)):
            return None
        matches[item["file"]] = (name, number)
    return Matches(proof["task"], project, proof["chat"], proof["revision"], matches)
