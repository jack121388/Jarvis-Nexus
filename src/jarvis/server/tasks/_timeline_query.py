"""A read-only merge of the task journal and workflow run log."""

import sqlite3

from ..values import require
from ..workflows._workflow_state import _STEP_CODES
from ..workflows.steps import _ACTIONS
from .timeline import _BAD_EVENT, _BAD_FILTER, _CODES, _ID, _ROLES, _STATES, _event


# A run's current status is not evidence of its status at an earlier time.
# Only show the recorded transition or result. Never select step identifiers,
# names, definitions, paths, receipts, reports or free-form error messages.
_RUN_CODES = (*_STATES, "pause", "resume", "cancel", "review", "retry")
_STEP = " LEFT JOIN workflow_steps s ON s.run=l.run AND s.id=l.step "

# Wildcard triggers do not persist a per-run task ID. A manually started run
# can also have a task trigger in its definition. Neither proves a link.
_LINK = """
    task_center t ON t.id=CASE WHEN r.trigger='task' AND json_valid(r.definition)
        THEN CASE WHEN json_extract(r.definition,'$.trigger.kind')='task'
            AND json_type(r.definition,'$.trigger.task')='text'
            THEN json_extract(r.definition,'$.trigger.task') END END
        AND t.kind='turn' AND t.turn=t.id AND t.agent='' AND t.status='completed'
"""


def _role(history):
    # The filter and projection must use the same role. Only a legacy NULL
    # may fall back to the current assignment. An unresolved event stays so.
    value = "coalesce(l.event_role,s.role)" if history else "s.role"
    return f"CASE WHEN l.step<>'' AND {value} IN ('server','mac','windows') THEN {value} ELSE '' END"


def _workflow(row):
    seq, at, run, flow, step, action, role, code, task, chat, recorded = row
    require(type(seq) is int and 0 < seq < 2**53 and type(at) in (int, float)
            and 0 <= at <= 253402300799 and role in _ROLES
            and all(isinstance(x, str) and _ID.fullmatch(x) for x in (run, flow))
            and ((task, chat) == (None, None) or all(isinstance(x, str) and _ID.fullmatch(x)
                                                   for x in (task, chat))), _BAD_EVENT)
    if step:
        action = action if action in _ACTIONS else "unknown"
        if code != "running" and code not in _STEP_CODES:
            code = "unknown"
    else:
        action, role = "", ""
        if code not in _RUN_CODES:
            code = "unknown"
    item = dict(kind="workflow", seq=seq, at=at, run=run, workflow=flow, action=action,
                role=role, code=code, task=task or "", chat=chat or "")
    if recorded is not None:
        item["roleAtEvent"] = bool(step and recorded)
    return item


def _logs(req):
    role, task, chat = (req.get(k, "") for k in ("device", "task", "chat"))
    source = "workflow_logs l"
    where = ["l.at>=?", "l.at<?"]
    values = [req.get("start", 0), req.get("end", 253402300800)]
    if role:
        source += _STEP
        where.append(_role(req.get("eventRoles")) + "=?")
        values.append("" if role == "unknown" else role)
    if task or chat:
        linked = "SELECT r.id FROM workflow_runs r JOIN " + _LINK + " WHERE r.trigger='task'"
        if task:
            linked += " AND t.id GLOB ?"
            values.append(task + "*")
        if chat:
            linked += " AND t.chat=?"
            values.append(chat)
        where.append("l.run IN (" + linked + ")")
    return source, where, values


def _keys(db, req, kind, clauses, params, limit, cursor):
    # Sort only keys. A large journal never brings all matching events or
    # their payloads into Python. Cap both sequences at the first page, so
    # later writes with a backdated clock do not enter an ongoing traversal.
    ceilings = cursor[3:] if cursor else list(db.execute("""
        SELECT coalesce((SELECT max(seq) FROM task_events),0),
               coalesce((SELECT max(seq) FROM workflow_logs),0)
    """).fetchone())
    require(all(type(x) is int and 0 <= x < 2**53 for x in ceilings), _BAD_EVENT)
    parts, args = [], []
    for rank, (table, where, values) in enumerate((("task_events e", clauses, params), _logs(req))):
        if kind and rank != int(kind == "workflow"):
            continue
        if not rank and kind in _CODES:
            where.append("kind=?")
            values.append(kind)
        alias = "l" if rank else "e"
        where.append(f"{alias}.seq<=?")
        values.append(ceilings[rank])
        if cursor:
            where.append(f"({alias}.at,{rank},{alias}.seq)<(?,?,?)")
            values.extend(cursor[:3])
        parts.append(f"SELECT {alias}.at AS at,{rank} AS source,{alias}.seq AS seq FROM {table} WHERE "
                     + " AND ".join(where))
        args.extend(values)
    sql = " UNION ALL ".join(parts) + " ORDER BY at DESC,source DESC,seq DESC LIMIT ?"
    keys = [tuple(row) for row in db.execute(sql, (*args, limit + 1))]
    return keys[:limit], [*keys[limit - 1], *ceilings] if len(keys) > limit else None


def _read(db, keys, history):
    events = {}
    recorded = "l.event_role IS NOT NULL" if history else "NULL"
    for rank, sql in enumerate((
        "SELECT seq,at,task,chat,turn,kind,status,role,agent,code,files FROM task_events WHERE seq IN ",
        f"""SELECT l.seq,l.at,l.run,r.workflow,l.step<>'',s.action,{_role(history)},l.code,t.id,t.chat,{recorded}
            FROM workflow_logs l JOIN workflow_runs r ON r.id=l.run
            {_STEP} LEFT JOIN {_LINK} WHERE l.seq IN """,
    )):
        ids = [seq for _, source, seq in keys if source == rank]
        if ids:
            marks = ",".join("?" for _ in ids)
            for row in db.execute(sql + f"({marks})", ids):
                events[rank, row[0]] = tuple(row)
    require(len(events) == len(keys), _BAD_EVENT)
    return [(rank, events[rank, seq]) for _, rank, seq in keys]


def page(store, device, authorize, req, clauses, params, limit):
    kind, cursor = req.get("kind", ""), req.get("cursor")
    require(kind in ("", "task", "workflow", *_CODES), _BAD_FILTER)
    if "cursor" in req:
        require(type(cursor) is list and len(cursor) == 5 and type(cursor[0]) in (int, float)
                and 0 <= cursor[0] <= 253402300799
                and all(type(x) is int and 0 <= x < 2**53 for x in cursor[1:])
                and cursor[1] in (0, 1) and 0 < cursor[2] <= cursor[3 + cursor[1]], _BAD_FILTER)
    try:
        with store.lock:
            service = getattr(store, "workflows", None)
            require(service is not None, _BAD_FILTER)
            binding = service._viewer(device, authorize)[1][device]
            keys, following = _keys(store.db, req, kind, clauses, params, limit, cursor)
            rows = _read(store.db, keys, req.get("eventRoles"))
        items = [_workflow(row) if rank else _event(row) for rank, row in rows]
        with store.lock:
            require(service is store.workflows and service._viewer(device, authorize)[1][device] == binding,
                    "设备授权已失效")
        return dict(items=items, more=following is not None, cursor=following)
    except sqlite3.Error:
        raise ValueError(_BAD_EVENT) from None
