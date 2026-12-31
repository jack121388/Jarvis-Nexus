"""Rank chat tasks and workflow executions in one read-only task-center snapshot."""

from .journal import ACTIVE, STATES, public


def _runs(query, role):
    source = " FROM workflow_runs t WHERE 1"
    args = []
    if query:
        source += " AND (instr(t.id,?) OR instr(t.workflow,?) OR instr(fold(t.name),?))"
        args.extend([query] * 3)
    if role:
        # A multi-device run contributes one row even if several steps use this role.
        source += " AND EXISTS(SELECT 1 FROM workflow_steps s WHERE s.run=t.id AND s.role=?)"
        args.append(role)
    return "'run:' || t.id", source, args


def page(db, tasks, query, role, kind, status, offset, limit, anchor):
    """Use namespaced keys so a request ID cannot shadow a workflow run."""
    sources = [_runs(query, role)]
    if kind != "workflow":
        sources.append(("t.id", *tasks))
    counts = dict.fromkeys(STATES, 0)
    parts, values = [], []
    for key, source, args in sources:
        for state, amount in db.execute("SELECT t.status,count(*)" + source + " GROUP BY t.status", args):
            counts[state] += amount
        values.extend(args)
        if status == "active":
            source += " AND t.status IN (" + ",".join("?" for _ in ACTIVE) + ")"
            values.extend(ACTIVE)
        elif status:
            source += " AND t.status=?"
            values.append(status)
        parts.append("SELECT " + key + " AS row_key,t.updated AS changed" + source)
    total = (sum(counts[k] for k in ACTIVE) if status == "active" else
             counts[status] if status else sum(counts.values()))
    rows = " FROM (" + " UNION ALL ".join(parts) + ")"
    found = False
    if anchor:
        offset = 0
        record = db.execute("SELECT changed" + rows + " WHERE row_key=?", (*values, anchor)).fetchone()
        if record:
            found = True
            rank = db.execute("SELECT count(*)" + rows + " WHERE (changed,row_key)>(?,?)",
                              (*values, record[0], anchor)).fetchone()[0]
            offset = rank // limit * limit
    keys = [r[0] for r in db.execute("SELECT row_key" + rows +
                                     " ORDER BY changed DESC,row_key DESC LIMIT ? OFFSET ?",
                                     (*values, limit, offset))]
    return keys, dict(total=total, counts=counts, offset=offset, anchorFound=found)


def summaries(db, keys):
    """The list never includes definitions, file paths, grants or executable actions."""
    ids = [key[4:] for key in keys if key.startswith("run:")]
    runs = {}
    if ids:
        marks = ",".join("?" for _ in ids)
        for row in db.execute(f"""
            SELECT r.id,r.workflow,r.version,r.owner,r.name,r.updated,r.trigger,r.status,r.reason,
                   r.done,r.total,(SELECT group_concat(DISTINCT s.role)
                                   FROM workflow_steps s WHERE s.run=r.id) AS roles
            FROM workflow_runs r WHERE r.id IN ({marks})
        """, ids):
            key = "run:" + row["id"]
            roles = (row["roles"] or "").split(",")
            runs[key] = dict(id=key, kind="workflow", workflow=row["workflow"], version=row["version"],
                             owner=row["owner"], name=public(row["name"], 80), updated=row["updated"],
                             trigger=row["trigger"], status=row["status"], reason=row["reason"],
                             roles=[r for r in ("server", "windows", "mac", "auto") if r in roles],
                             progress=dict(done=row["done"], total=row["total"]))
    return runs
