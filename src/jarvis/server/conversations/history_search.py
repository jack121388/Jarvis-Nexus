"""Literal searches of sent conversation text, independent of the writer."""
from contextlib import closing
import hashlib
import json
import re
import sqlite3

from ..values import clean, require


PAGE_SIZE = 30
_FIELDS = """
    SELECT t.chat, t.id, t.created,
           CASE WHEN json_type(t.content,'$.text')='text'
                THEN json_extract(t.content,'$.text') END AS prompt,
           CASE WHEN json_type(t.content,'$.answer')='text'
                THEN json_extract(t.content,'$.answer') END AS answer,
           CASE WHEN json_type(t.content,'$.steers')='array'
                THEN json_extract(t.content,'$.steers') END AS steers,
           CASE WHEN json_type(t.content,'$.proposed')='text'
                THEN json_extract(t.content,'$.proposed') END AS proposal,
           CASE WHEN json_type(t.content,'$.replies')='array'
                THEN json_extract(t.content,'$.replies') END AS replies
    FROM turns t JOIN chats c ON c.id=t.chat WHERE c.archived=? AND json_valid(t.content)
"""


def prepare_search(store):
    # Called once at startup, before the server accepts requests. SQLite's
    # implicit rowid suffix also supplies the tie-breaker for equal timestamps.
    store.db.execute("CREATE INDEX IF NOT EXISTS by_turn_time ON turns(created)")


def _reader(store):
    # A WAL snapshot can scan history without taking Store.lock or reading
    # uncommitted turns. It must close before the HTTP response is written.
    uri = (store.root / "jarvis.db").as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    db.row_factory = sqlite3.Row
    return closing(db)


def _parts(row):
    # A damaged legacy fragment must not hide other turns. Keep the original
    # array offsets so search results still refer to the right message.
    for source in ("prompt", "answer", "proposal"):
        yield source, 0, row[source]
    if row["steers"]:
        for index, steer in enumerate(json.loads(row["steers"])):
            if isinstance(steer, dict):
                yield "steer", index, steer.get("text")
    if row["replies"]:
        replies = json.loads(row["replies"])
        items = (item for reply in replies if isinstance(reply, dict) and isinstance(reply.get("items"), list)
                 for item in reply["items"])
        for index, item in enumerate(items):
            if isinstance(item, dict):
                yield "question", index, item.get("question")
                yield "reply", index, item.get("answer")


def search_history(store, term, archived):
    """Keep the original one-result-per-chat response for older clients."""
    query = clean(term, 140)
    if not query:
        return []
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    found = {}
    with _reader(store) as db:
        rows = db.execute(_FIELDS + " ORDER BY c.updated DESC,t.created DESC,t.rowid DESC", (int(archived),))
        for row in rows:
            if row["chat"] in found:
                continue
            for _, _, value in _parts(row):
                hit = pattern.search(value) if isinstance(value, str) else None
                if not hit:
                    continue
                start = max(0, hit.start() - 26)
                snippet = ("…" if start else "") + " ".join(value[start:hit.end() + 54].split())
                found[row["chat"]] = dict(chat=row["chat"], turn=row["id"], snippet=snippet)
                break
            if len(found) == 50:
                break
    return list(found.values())


def _cursor(high, turn, scope):
    # Catch accidental reuse after changing a filter. The cursor grants no
    # permissions; every page re-applies the project and archive predicates.
    data = json.dumps([high, turn, scope]).encode()
    return f"{high}-{turn}-" + hashlib.sha256(data).hexdigest()[:16]


def _message(row, pattern):
    for source, index, value in _parts(row):
        if not isinstance(value, str):
            continue
        hit = pattern.search(value)
        if hit:
            # Match against the original string so Unicode case expansion
            # cannot shift the snippet past the actual occurrence.
            start = max(0, hit.start() - 26)
            end = min(len(value), hit.end() + 54)
            excerpt = ("…" if start else "") + value[start:end] + ("…" if end < len(value) else "")
            return dict(chat=row["chat"], turn=row["id"], created=row["created"],
                        source=source, part=index, snippet=excerpt)
    return None


def search_messages(store, params):
    """Return the newest matching turns using a stable keyset cursor."""
    require(set(params) <= {"view", "q", "archived", "project", "cursor"})
    require(all(len(values) == 1 for values in params.values()))
    require(params.get("view") == ["messages"])
    term = clean(params.get("q", [""])[0], 140)
    archived = params.get("archived", ["0"])[0]
    require(archived in ("0", "1"))
    project = params.get("project", [""])[0]
    cursor = params.get("cursor", [""])[0]
    invalid = "搜索条件已变化或分页位置无效，请重新搜索"
    sql, values = _FIELDS, [int(archived)]
    with _reader(store) as db:
        db.execute("BEGIN")
        if project:
            require(re.fullmatch("[a-f0-9]{32}", project) and
                    db.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone(), "项目不存在")
            sql += " AND c.project=?"
            values.append(project)
        if cursor:
            match = re.fullmatch(r"([1-9][0-9]{0,18})-([a-f0-9]{32})-[a-f0-9]{16}", cursor)
            require(match and term, invalid)
            high, turn = int(match[1]), match[2]
            require(high < 2**63, invalid)
            # SQLite can reuse the highest rowids after project deletion. Bind
            # the ceiling to its original turn as well as its numeric value.
            ceiling = db.execute("SELECT id FROM turns WHERE rowid=?", (high,)).fetchone()
            require(ceiling, invalid)
            scope = (term, archived, project, ceiling[0])
            require(cursor == _cursor(high, turn, scope), invalid)
            anchor = db.execute("SELECT created,rowid FROM turns WHERE id=? AND rowid<=?",
                                (turn, high)).fetchone()
            require(anchor, invalid)
            # Branches may copy *older* timestamps after the first page. A
            # rowid ceiling excludes those inserts as well as brand-new turns.
            sql += " AND (t.created,t.rowid) < (?,?) AND t.rowid<=?"
            values.extend((*anchor, high))
        else:
            high, last = db.execute("SELECT rowid,id FROM turns ORDER BY rowid DESC LIMIT 1").fetchone() or (0, "")
            scope = (term, archived, project, last)
        hits = []
        if term and high:
            pattern = re.compile(re.escape(term), re.IGNORECASE)
            for row in db.execute(sql + " ORDER BY t.created DESC,t.rowid DESC", values):
                message = _message(row, pattern)
                if message:
                    if len(hits) == PAGE_SIZE:
                        return dict(matches=hits, next=_cursor(high, hits[-1]["turn"], scope))
                    hits.append(message)
        return dict(matches=hits, next="")
