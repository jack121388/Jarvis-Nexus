"""Content-free Task Center status for the desktop's conversation index."""


_STATES = ("queued", "running", "waiting_device", "waiting_user", "paused", "cancelled")
_CODES = ("started", "online", "offline", "answered", "question", "review", "uncertain",
          "unbound", "paused", "interrupted", "resumed", "cancelled")
_CONTROLS = ("pause", "cancel", "lost", "changed", "restart")


def revised_turn(db, cid, tid, created, body):
    """An older desktop may have cached a different body for this same ID."""
    task = db.execute("""
        SELECT status, code, started, confirmed FROM task_center
        WHERE id=? AND chat=? AND kind='turn' AND turn=id""", (tid, cid)).fetchone()
    if not task:
        return False
    if body.get("_revised") is True:
        return True
    # Older databases have no marker. Inspection may have replaced the
    # result with a success, a verified failure or an interruption.
    if ((task["status"] == "completed" and task["code"] == "recovered")
            or task["confirmed"] in ("failed", "interrupted")):
        return True
    # Ordinary activations use exactly the turn's creation timestamp. Only
    # a later start needs a journal lookup to distinguish an online wait
    # from a restart. If the journal has rolled over, replay conservatively.
    if task["started"] is None or task["started"] == created:
        return False
    event = db.execute("""
        SELECT code, chat FROM task_events WHERE task=? AND turn=?
        AND kind='status' AND status='running' AND code IN ('started','resumed')
        ORDER BY seq DESC LIMIT 1""", (tid, tid)).fetchone()
    return not event or (event["chat"] == cid and event["code"] == "resumed")


def project_tasks(db, chats):
    """Read under Store.lock, alongside the matching chat and turn snapshot.

    A stopped or failed local turn can still be waiting for a device or
    verification. Never substitute an agent or a queued follow-up for it.
    Completed conversations already have an unambiguous terminal state.
    """
    heads = {chat["latestTurn"]: chat for chat in chats
             if chat["latestTurn"] and chat["status"] in ("running", "stopped", "error")}
    ids = list(heads)
    # Seek by primary key, even when a project has years of completed work.
    for offset in range(0, len(ids), 400):
        batch = ids[offset:offset + 400]
        marks = ",".join("?" for _ in batch)
        for row in db.execute(f"""
                SELECT id, chat, status, code, submitted, control, target, started
                FROM task_center WHERE kind='turn' AND turn=id AND id IN ({marks})""", batch):
            chat = heads[row["id"]]
            if (row["chat"] != chat["id"] or row["status"] not in _STATES
                    or row["submitted"] not in (0, 1)):
                continue
            # No task names, answers, remote identifiers, grants or free text.
            state = dict(turn=row["id"], status=row["status"], submitted=bool(row["submitted"]))
            if row["code"] in _CODES:
                state["code"] = row["code"]
            if row["control"] in _CONTROLS:
                state["control"] = row["control"]
            if row["target"] in ("windows", "mac"):
                state["target"] = row["target"]
            started = row["started"]
            if (row["status"] == "running" and row["submitted"]
                    and type(started) in (int, float) and 0 < started < 253402300800):
                state["started"] = started
            chat["taskState"] = state
