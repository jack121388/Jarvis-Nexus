"""Turn-scoped server project snapshots. Clients select immutable IDs only."""
from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
import re
import sqlite3
import threading
import time

from ...resources import files_paths as fs
from ..values import uid
from . import _snapshot_checkpoint as checkpoints, _snapshot_files as files, _snapshot_store as storage
from . import _snapshot_receipts as receipts
from ._snapshot_restore import publish, recover


_PAGE = 100
_INVALID = "快照请求无效"
_MISSING = "找不到可用快照，请刷新列表"
_BUSY = "项目正在执行任务或写入文件，请稍后再试"
_CHANGED = "快照已更新，请重新核对后再回退"
_CONFLICT = "文件、目录或访问权限已变化，未执行回退"
_UNCERTAIN = "无法确认所有文件均已回退，请检查项目文件，避免重复操作"


class _Rejected(ValueError):
    pass


def _check(condition, message=_INVALID):
    if not condition:
        raise _Rejected(message)


@dataclass
class _Capture:
    project: str
    root: Path
    identity: str = ""
    index: files.Inventory | None = None
    overlap: bool = False
    hidden: bool = False
    budget: int = 0
    seen: set = field(default_factory=set)


class Snapshots:
    """No project scan or SQLite snapshot write runs under the Store lock."""

    def __init__(self, store):
        self.store = store
        self._database = storage.Database(store.root)
        self._gate = threading.Lock()
        self._slots = threading.BoundedSemaphore(2)
        # Guarded by store.lock. Store callbacks never wait for the DB gate.
        self._active = {}
        self._restoring = set()
        self._wake = threading.Event()
        self._closed = False
        self._worker = None
        self._recovered = False
        self._pending = {}
        self._reviews = True
        checkpoints.install(store)

    def start(self):
        if not self._worker and not self._closed:
            with suppress(Exception), self._gate, self._database.open() as db:
                self._recover(db)
            with self.store.lock:
                self._launch()

    def _launch(self):
        if not self._worker and not self._closed:
            self._worker = threading.Thread(target=self._maintain, name="snapshot-retention", daemon=True)
            self._worker.start()

    def close(self):
        self._closed = True
        self._wake.set()
        if self._worker:
            self._worker.join()
        with self._gate:
            pass  # Wait for a restore to release its project reservation.

    def _maintain(self):
        while True:
            self._wake.clear()
            with self.store.lock:
                pending, self._pending = self._pending, {}
            for tid, (capture, marks) in pending.items():
                with suppress(Exception):
                    self._seal(tid, capture, marks)
            if self._closed:
                with self.store.lock:
                    if not self._pending:
                        return
                continue
            with suppress(Exception):
                with self._gate, self._database.open() as db:
                    self._recover(db)
                    storage.prune(db, self._projects())
                    self._review(db)
            if not self._closed:
                self._wake.wait(300)

    def checkpoint(self, tid, tool):
        """Called outside Store.lock immediately after a completed file tool."""
        if files.redacted({"tools": [tool]}):
            self.redact(tid)
            return
        with self.store.lock:
            capture = self._active.get(tid)
            key = tool.get("id")
            if (self._closed or not capture or not capture.index or capture.hidden or capture.overlap
                    or not isinstance(key, str) or not 0 < len(key) <= 256
                    or key in capture.seen or len(capture.seen) >= 4 * files.MAX_CHANGES):
                return
            capture.seen.add(key)
        marks = checkpoints.observe(capture, tool)
        with self.store.lock:
            if (not marks or self._closed or capture.hidden or capture.overlap
                    or self._active.get(tid) is not capture or len(self._pending) >= 64):
                return
            pending = self._pending.setdefault(tid, (capture, {}))[1]
            for name, mark in marks.items():
                if name in pending or len(pending) < files.MAX_CHANGES:
                    pending[name] = mark
            self._launch()
            self._wake.set()

    def _seal(self, tid, capture, marks):
        with self._slots:
            with self.store.lock:
                if self._active.get(tid) is not capture or capture.hidden or capture.overlap:
                    return
            rows = checkpoints.seal(capture, marks)
        with self._gate:
            with self.store.lock:
                if self._active.get(tid) is not capture or capture.hidden or capture.overlap:
                    return
            with self._database.open() as db:
                checkpoints.save(db, tid, capture, rows)

    def inspected(self, tid, outcome):
        """Inside the existing Store transaction, never enter the snapshot gate."""
        checkpoints.inspected(self.store, tid, outcome)
        self._reviews = True
        self._wake.set()

    def _deny(self, tid, capture, decision):
        self._pending.pop(tid, None)
        if capture.seen:
            try:
                with self.store._interactive_write(reject=False):
                    checkpoints.decide(self.store, tid, decision)
            except sqlite3.Error:
                # A privacy correction must still reach the other services.
                # No snapshot SQL or project data is accessed on this path.
                with suppress(Exception):
                    self._database.deny(tid)
            self._reviews = True
            self._wake.set()

    def _review(self, db):
        # A concurrent privacy correction wins even if it commits while the
        # previous review is still materializing a large snapshot.
        for _ in range(3):
            with self.store.lock:
                if not self._reviews:
                    return
                decisions = self.store.db.execute("SELECT task,decision FROM snapshot_reviews").fetchall()
                self._reviews = False
            try:
                for tid, decision in decisions:
                    task = db.execute("SELECT * FROM records WHERE id=?", (tid,)).fetchone()
                    if task and not checkpoints.reconcile(self.store, db, task, decision):
                        continue
                    with self.store.lock, self.store._interactive_write(reject=False):
                        self.store.db.execute("DELETE FROM snapshot_reviews WHERE task=? AND decision=?",
                                              (tid, decision))
            except Exception:
                self._reviews = True
                raise
        _check(not self._reviews, _CHANGED)

    def _visible(self, tid, result=None):
        with self.store.lock:
            if self._reviews:
                _check(not self.store.db.execute("SELECT 1 FROM snapshot_reviews "
                                                 "WHERE task=? AND decision IN ('hidden','busy')",
                                                 (tid,)).fetchone(), _CHANGED)
        return result

    def _recover(self, db):
        if self._recovered:
            return
        tasks = db.execute("SELECT * FROM records WHERE state IN ('ready','applying') "
                           "AND id IN (SELECT task FROM pending_restore)").fetchall()
        projects = self._projects() if tasks else {}
        for task in tasks:
            pid = task["project"]
            if pid not in projects:
                continue
            try:
                with self._reserve(pid) as root:
                    recover(root, db, task)
                    if task["state"] == "applying":
                        self.store.files_changed(pid)
            except Exception:
                # Never revisit a project after a conflicting user edit or
                # project replacement. Keep the snapshot for manual review.
                storage.settle(db, task["id"], {}, uncertain=True)
        self._recovered = True

    def _projects(self):
        with self.store.lock:
            return {row[0]: row[1] for row in self.store.db.execute(
                "SELECT id,name FROM projects WHERE id<>?", (self.store.unscoped,))}

    def forget(self, pid):
        # The Store calls this after committing a deletion. Never let a busy
        # snapshot database make the project deletion appear to have failed.
        if not self._closed and self._gate.acquire(blocking=False):
            try:
                with self._database.open() as db, db:
                    db.execute("DELETE FROM records WHERE project=?", (pid,))
                return
            except Exception:
                pass
            finally:
                self._gate.release()
        self._wake.set()

    def writing(self, pid):
        """Called under store.lock before reserving a project editor/Git write."""
        _check(pid not in self._restoring, _BUSY)
        for tid, capture in self._active.items():
            if capture.project == pid and not capture.overlap:
                capture.overlap = True
                self._deny(tid, capture, "busy")

    def redact(self, tid):
        """Preserve a child tool restriction even after its event has flushed."""
        with self.store.lock:
            capture = self._active.get(tid)
            if capture and not capture.hidden:
                capture.hidden = True
                self._deny(tid, capture, "hidden")

    def _busy(self, pid, except_chat=""):
        if pid in self.store.writing or any(c.project == pid for c in self._active.values()):
            return True
        return any(row[0] in self.store.running or row[1] == "running" for row in self.store.db.execute(
            "SELECT id,status FROM chats WHERE project=? AND id<>?", (pid, except_chat)))

    def _budget(self):
        with self._gate, self._database.open() as db:
            _check(not self._closed, _MISSING)
            self._recover(db)
            return min(files.SCAN_LIMIT, (storage.policy(db)["mib"] << 20) // 4)

    def begin(self, cid, tid, cwd):
        """Runs before engine submission. Never turn a capture fault into a retry."""
        created = time.time()
        try:
            with self.store.changed:
                row = self.store.db.execute("SELECT c.project FROM chats c JOIN turns t ON t.chat=c.id "
                                            "WHERE c.id=? AND t.id=?", (cid, tid)).fetchone()
                if not row or row[0] == self.store.unscoped:
                    return
                pid = row[0]
                self.store.changed.wait_for(lambda: pid not in self._restoring)
                root = Path(self.store.project_path(pid))
                if self._closed or root != Path(cwd) or tid in self._active:
                    return
                overlap = self._busy(pid, cid)
                self.writing(pid)
                capture = self._active[tid] = _Capture(pid, root, overlap=overlap)
            state, before = "busy", {}
            if not overlap:
                try:
                    with self._slots:
                        with fs.directory(root) as folder:
                            capture.identity = folder.id
                        capture.budget = self._budget()
                        capture.index, before = files.scan(root, capture.identity, capture.budget)
                    state = "active"
                except Exception:
                    state = "failed"
            with self._gate, self._database.open() as db:
                if not self._closed:
                    storage.start(db, tid, pid, capture.identity, created, state, before)
        except Exception:
            # This optional service cannot safely expose any raw OS/DB message.
            return

    def _finish(self, tid, capture, turn):
        with self._slots:
            with self._gate, self._database.open() as db:
                if not db.execute("SELECT 1 FROM records WHERE id=? AND state='active'", (tid,)).fetchone():
                    return
                before = {row[0]: tuple(row[1:]) for row in db.execute(
                    "SELECT path,before,old_mode,parent FROM entries WHERE task=?", (tid,))}
            last, after = files.scan(capture.root, capture.identity, self._budget())
            return files.changes(capture.root, turn, before, capture.index, after, last)

    def finish(self, tid, turn):
        with self.store.lock:
            capture = self._active.get(tid)
        if not capture:
            return
        entries, limited, state = (), False, "failed"
        try:
            if capture.hidden or files.redacted(turn):
                self.redact(tid)
                state = "hidden"
            elif capture.index and not capture.overlap and not self._closed:
                result = self._finish(tid, capture, turn)
                if result is not None:
                    entries, limited = result
                    state = "ready" if entries else "empty"
        except Exception:
            pass
        finally:
            with self.store.lock:
                self._active.pop(tid, None)
                self._pending.pop(tid, None)
                if capture.hidden:
                    entries, state = (), "hidden"
                elif capture.overlap:
                    entries, state = (), "busy"
            if not self._closed:
                with suppress(Exception):
                    with self._gate, self._database.open() as db:
                        storage.finish(db, tid, state, entries, limited)
                if capture.hidden or capture.overlap:
                    self._reviews = True
                    self._wake.set()

    @contextmanager
    def _reserve(self, pid):
        with self.store.changed:
            _check(not self._busy(pid) and pid not in self._restoring, _BUSY)
            root = Path(self.store.project_path(pid))
            self._restoring.add(pid)
            self.store.writing[pid] = 1
        try:
            yield root
        finally:
            with self.store.changed:
                self.store.writing[pid] -= 1
                if not self.store.writing[pid]:
                    del self.store.writing[pid]
                self._restoring.remove(pid)
                self.store.changed.notify_all()

    def _restore(self, db, task, req, authorize):
        _check(task["state"] == "ready" and task["version"] == req["version"], _CHANGED)
        rows = db.execute("SELECT * FROM entries WHERE task=? AND restored=0 AND (? IS NULL OR id=?) "
                          "ORDER BY path", (task["id"], req.get("file"), req.get("file"))).fetchall()
        _check(0 < len(rows) <= files.MAX_CHANGES, _CHANGED)
        pid, journal = task["project"], storage.Journal(db, task)
        revoked = False

        def recheck():
            nonlocal revoked
            try:
                if authorize:
                    authorize()
                self._visible(task["id"])
            except PermissionError:
                revoked = True
                raise

        with self._reserve(pid) as root:
            try:
                publish(root, task["root_id"], rows, journal, recheck)
            except Exception:
                if journal.tracked and not journal.settled:
                    self._recovered = False
                if revoked:
                    raise PermissionError from None
                if not journal.started or journal.compensated:
                    raise _Rejected(_CONFLICT) from None
                raise _Rejected(_UNCERTAIN) from None
            finally:
                if journal.started:
                    self.store.files_changed(pid)
        return dict(restored=len(rows))

    @staticmethod
    def _list(db, projects, req):
        # Paging limits the response, never how many snapshots are retained.
        selected = req.get("project")
        where, args = (" WHERE project=?", (selected,)) if selected else ("", ())
        total = db.execute("SELECT COUNT(*) FROM records" + where, args).fetchone()[0]
        offset = min(req.get("offset", 0), max(total - 1, 0)) // _PAGE * _PAGE
        if "focus" in req:
            anchor = db.execute("SELECT created,id,project FROM records WHERE id=?", (req["focus"],)).fetchone()
            if anchor and (not selected or anchor["project"] == selected):
                rank = db.execute("SELECT COUNT(*) FROM records" + where + (" AND " if selected else " WHERE ")
                                  + "(created,id)>(?,?)", (*args, anchor["created"], anchor["id"])).fetchone()[0]
                offset = rank // _PAGE * _PAGE
        page = "SELECT * FROM records" + where + " ORDER BY created DESC,id DESC LIMIT ? OFFSET ?"
        rows = db.execute(f"""
            SELECT r.id,r.project,r.created,r.state,r.limited,r.version,
                   CASE WHEN r.state IN ('ready','applying','uncertain') THEN COUNT(e.task) ELSE 0 END AS count,
                   CASE WHEN r.state IN ('ready','applying','uncertain') THEN COALESCE(SUM(e.restored),0)
                        ELSE 0 END AS restored FROM ({page}) AS r
            LEFT JOIN entries e ON e.task=r.id GROUP BY r.id ORDER BY r.created DESC,r.id DESC
        """, (*args, _PAGE, offset))
        tasks = [dict(row, name=projects[row["project"]]) for row in rows if row["project"] in projects]
        names = {r[0]: projects[r[0]] for r in db.execute("SELECT DISTINCT project FROM records")
                 if r[0] in projects}
        return dict(tasks=tasks, projects=names, offset=offset, total=total, settings=storage.policy(db))

    @staticmethod
    def _detail(db, task):
        result = dict(task=task["id"], state=task["state"], version=task["version"],
                      limited=bool(task["limited"]), files=[])
        if task["state"] in ("ready", "uncertain", "applying"):
            result["files"] = [dict(row) for row in db.execute("""
                SELECT id,path,reported,restored,length(before) AS oldSize,length(after) AS newSize,
                       CASE WHEN before IS NULL THEN 'A' WHEN after IS NULL THEN 'D' ELSE 'M' END AS status
                FROM entries WHERE task=? ORDER BY path
            """, (task["id"],)) if files.eligible(row["path"])]
        return result

    @staticmethod
    def _configure(db, req):
        days, mib = req["days"], req["mib"]
        _check(type(days) is int and 1 <= days <= 365 and type(mib) is int and 16 <= mib <= 4096)
        with db:
            _check(db.execute("UPDATE policy SET days=?,mib=?,revision=? WHERE revision=?",
                              (days, mib, uid(), req["revision"])).rowcount == 1,
                   "保留设置已更新，请刷新后重试")
        storage.prune(db)
        return storage.policy(db)

    def _handle(self, device, req, authorize):
        _check(device in ("mac", "windows") and isinstance(req, dict) and isinstance(req.get("action"), str))
        action = req["action"]
        fields = {"list": set(), "detail": {"task"}, "diff": {"task", "file"},
                  "settings": {"days", "mib", "revision", "confirm"},
                  "restore": {"task", "version", "confirm"}}
        _check(action in fields)
        if action == "list":
            fields[action].update({"project", "offset", "focus"} & req.keys())
            _check(type(req.get("offset", 0)) is int and 0 <= req.get("offset", 0) < 2**31)
        if action == "restore" and "file" in req:
            fields[action].add("file")
        _check(set(req) == fields[action] | {"action"})
        if "confirm" in req:
            _check(req["confirm"] is True)
        for field in ("task", "file", "version", "revision", "project", "focus"):
            if field in req:
                _check(isinstance(req[field], str) and re.fullmatch("[0-9a-f]{32}", req[field]))
        with self._gate, self._database.open() as db:
            _check(not self._closed, _MISSING)
            if authorize is not None and (not callable(authorize) or authorize() is False):
                raise PermissionError
            self._recover(db)
            projects = self._projects()
            storage.prune(db, projects)
            self._review(db)
            if action == "list":
                result = self._list(db, projects, req)
                if "focus" in req and authorize:
                    task = next((t for t in result["tasks"] if t["id"] == req["focus"]), None)
                    with suppress(Exception):
                        receipts.attach(self.store, result, task)
                    if authorize() is False:
                        raise PermissionError
                return result
            if action == "settings":
                if authorize:
                    authorize()
                return self._configure(db, req)
            task = db.execute("SELECT * FROM records WHERE id=?", (req["task"],)).fetchone()
            _check(task and task["project"] in projects, _MISSING)
            if action == "detail":
                result = self._detail(db, task)
                if result["files"] and authorize:
                    with suppress(Exception):
                        receipts.attach(self.store, result, task, db)
                    if authorize() is False:
                        raise PermissionError
                return self._visible(task["id"], result)
            if action == "restore":
                return self._restore(db, task, req, authorize)
            _check(task["state"] in ("ready", "uncertain", "applying"), _MISSING)
            row = db.execute("SELECT * FROM entries WHERE task=? AND id=?", (task["id"], req["file"])).fetchone()
            _check(row, _MISSING)
            return self._visible(task["id"], files.patch(row))

    def handle(self, device, req, *, authorize=None):
        try:
            return self._handle(device, req, authorize)
        except (_Rejected, PermissionError):
            raise
        except Exception:
            raise ValueError("快照暂不可用，请检查项目和存储空间") from None
