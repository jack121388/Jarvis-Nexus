"""Shared Jarvis instructions, independent of account and project files."""

from ..values import require


def recover(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS personalization(
          id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, instructions TEXT NOT NULL)
    """)
    db.execute("INSERT OR IGNORE INTO personalization(id,revision,instructions) VALUES(1,0,'')")


def revision(db):
    return db.execute("SELECT revision FROM personalization WHERE id=1").fetchone()[0]


def read(db):
    version, text = db.execute("SELECT revision,instructions FROM personalization WHERE id=1").fetchone()
    return dict(revision=version, instructions=text)


def save(db, req):
    """Compare and replace the entire snapshot in one conditional write."""
    require(isinstance(req, dict) and set(req) == {"revision", "instructions"})
    require(type(req["revision"]) is int and 0 <= req["revision"] < 2**53)
    value = req["instructions"]
    require(isinstance(value, str) and len(value) <= 5000 and "\x00" not in value,
            "自定义指令最多 5,000 个字符，且不能包含空字符")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("自定义指令包含无效字符") from None
    if req == read(db):
        return req
    result = db.execute("""
        UPDATE personalization SET revision=revision+1,instructions=:instructions
        WHERE id=1 AND revision=:revision
    """, req)
    if result.rowcount:
        return dict(req, revision=req["revision"] + 1)
    return None


def prompt(db):
    """One user-level snapshot for the turn, including explicit revocation on resume."""
    settings = read(db)
    if not settings["revision"]:
        return ""
    current = settings["instructions"]
    if current.strip():
        text = "以下指令替代先前的 Jarvis 自定义指令，若有冲突，以本次请求为准。\n" + current
    else:
        text = "已清空。请忽略先前的 Jarvis 自定义指令。"
    return "【Jarvis 自定义指令】" + text + "\n\n【本次请求】\n"
