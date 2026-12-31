"""Conditional publication and crash recovery of a reviewed snapshot set."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import re

from ...resources import files_paths as fs, files_native as native
from ...resources.protocol import ResourceError
from ..projects import editing
from ..values import uid
from . import _snapshot_files as files, _snapshot_store as storage


class Replacement:
    def __init__(self, parent, row, *, recover=False):
        self.parent, self.row = parent, row
        self.name = Path(row["path"]).name
        self.nonce = row["nonce"] if recover else uid()
        fs.require(re.fullmatch("[0-9a-f]{32}", self.nonce), "denied")
        self.temp = ".jarvis-snapshot-" + self.nonce + ".tmp"
        self.backup = ".jarvis-snapshot-" + self.nonce + ".bak"
        self.original = self.original_mtime = self.staged = self.staged_mtime = ""
        self.saved = self.published = self.prepared = ""
        self.attempted = recover
        if recover:
            self.original, self.original_mtime = row["original"], row["original_mtime"]
            self.staged, self.staged_mtime = row["staged"], row["staged_mtime"]
            self.saved = row["backup_stamp"]

    def verify(self):
        row = self.row
        self.parent.check(row["parent"])
        current = self.parent.maybe(self.name)
        if row["after"] is None:
            fs.require(current is None, "changed")
            if not self.prepared and row["stamp"].startswith("absent:"):
                # A restarted task cannot otherwise distinguish two deletions.
                # Check before allocating our own temporary sibling.
                fs.verify(self.parent.info, row["stamp"].removeprefix("absent:"))
        else:
            fs.require(current is not None, "changed")
            fs.verify(current, row["stamp"])
            fs.require(files.read(self.parent, self.name, current) == row["after"], "changed")
            self.original = fs.identity(current)
            self.original_mtime = str(current.st_mtime_ns)

    def allocate(self):
        if self.row["before"] is None:
            return
        fs.require(0 < self.row["old_mode"] <= 0o777, "denied")
        # Persist each empty object's identity before writing project bytes.
        with self.parent.file(self.temp, "create") as fd:
            self.staged = fs.identity(native.snapshot(fd))
        info = self.parent.stat(self.temp)
        fs.require(fs.identity(info) == self.staged and not info.st_size, "changed")
        self.prepared = fs.version(info)

    def prepare(self):
        old = self.row["before"]
        if old is None:
            return
        with self.parent.file(self.temp, "append") as fd:
            fs.verify(native.snapshot(fd), self.prepared)
            fs.write_all(fd, old)
            if os.name != "nt":
                os.fchmod(fd, self.row["old_mode"])
                os.fsync(fd)
        info = self.parent.stat(self.temp)
        fs.require(fs.identity(info) == self.staged and files.read(self.parent, self.temp, info) == old, "changed")
        self.staged_mtime = str(info.st_mtime_ns)
        self.prepared = fs.version(info)
        self.parent.sync()

    def apply(self):
        self.verify()
        self.attempted = True
        if self.original:
            held = self.parent.move(self.name, self.parent, self.backup, self.row["stamp"])
            self.saved = fs.version(held)
            self._match(self.backup, held, original=True)
        if self.staged:
            current = self.parent.move(self.temp, self.parent, self.name, self.prepared)
            self.published = fs.version(current)

    def check_result(self):
        self.parent.check(self.row["parent"])
        if self.published:
            current = fs.verify(self.parent.stat(self.name), self.published)
            self._match(self.name, current)
        else:
            fs.require(self.parent.maybe(self.name) is None, "changed")
        if self.saved:
            fs.verify(self.parent.stat(self.backup), self.saved)

    def _match(self, name, info, *, original=False):
        # A rename changes ctime/USN. Match the object, its retained mtime,
        # permissions and bytes independently before using its new version.
        body = self.row["after" if original else "before"]
        mode = self.row["new_mode" if original else "old_mode"]
        identity = self.original if original else self.staged
        mtime = self.original_mtime if original else self.staged_mtime
        fs.require(info is not None and fs.identity(info) == identity and str(info.st_mtime_ns) == mtime
                   and info.st_mode & 0o777 == mode and files.read(self.parent, name, info) == body, "changed")

    def undo(self):
        """Infer completed moves only from journaled objects, never just names."""
        self.parent.check(self.row["parent"])
        held = self.parent.maybe(self.backup)
        current = self.parent.maybe(self.name)
        if held is not None:
            if self.saved:
                fs.verify(held, self.saved)
            self._match(self.backup, held, original=True)
        elif self.original:
            # Still untouched, or already compensated before a second crash.
            # A later editor must never receive a fresh valid restore stamp.
            fs.require(current is not None and fs.identity(current) == self.original, "changed")
            return
        if current is not None:
            if self.published:
                fs.verify(current, self.published)
            self._match(self.name, current)
            self.parent.move(self.name, self.parent, self.temp, fs.version(current))
        elif self.staged:
            # If both names disappeared, the user may have deleted a published
            # file after the crash. Never resurrect a backup in that case.
            self._match(self.temp, self.parent.maybe(self.temp))
        if held is not None:
            moved = self.parent.move(self.backup, self.parent, self.name, fs.version(held))
            self._match(self.name, moved, original=True)
            return fs.version(moved)

    def cleanup(self, committed):
        self.parent.check(self.row["parent"])
        if self.staged:
            info = self.parent.maybe(self.temp)
            if info is not None:
                fs.require(fs.identity(info) == self.staged, "changed")
                # A short write may have stopped in the middle of the file.
                if self.staged_mtime:
                    self._match(self.temp, info)
                else:
                    fs.require(self.row["before"].startswith(files.read(self.parent, self.temp, info)), "changed")
                self.parent.discard(self.temp, fs.version(info))
        if committed and self.saved:
            info = self.parent.maybe(self.backup)
            if info is not None:
                self._match(self.backup, fs.verify(info, self.saved), original=True)
                self.parent.discard(self.backup, self.saved)


@contextmanager
def _locked(root, expected, rows, *, recover=False):
    fs.require(0 < len(rows) <= files.MAX_CHANGES, "denied")
    for row in rows:
        fs.require(files.eligible(row["path"]) and any(row[key] is not None for key in ("before", "after"))
                   and all(row[key] is None or files.public(row[key], row["path"])
                           for key in ("before", "after")), "denied")
    paths = {(root / row["path"]).parent for row in rows}
    with ExitStack() as stack:
        for i in sorted({hash(p) % len(editing._LOCKS) for p in paths}):
            stack.enter_context(editing._LOCKS[i])
        stack.enter_context(fs.MUTATION)
        base = stack.enter_context(fs.directory(root))
        base.check(expected)
        parents = {path: stack.enter_context(fs.directory(path)) for path in paths}
        replacements = []
        for row in rows:
            parent = parents[(root / row["path"]).parent]
            fs.require(files.usable(parent.info, base.info.st_dev), "denied")
            parent.check(row["parent"])
            replacements.append(Replacement(parent, row, recover=recover))
        yield base, replacements


def _finish(items, *, undo, committed):
    stamps, uncertain = {}, False
    for item in reversed(items):
        try:
            if undo and item.attempted:
                stamp = item.undo()
                if stamp:
                    stamps[item.row["id"]] = stamp
            item.cleanup(committed)
        except (OSError, ResourceError):
            # Leave ambiguous names alone. Compensate other independent files.
            uncertain = True
    return stamps, uncertain


def recover(root, db, task):
    """Run once on startup, before pruning or accepting project mutations."""
    tid = task["id"]
    rows = db.execute("SELECT e.*,p.nonce,p.original,p.original_mtime,p.staged,p.staged_mtime,p.backup_stamp "
                      "FROM pending_restore p JOIN entries e ON e.task=p.task AND e.id=p.id "
                      "WHERE p.task=? ORDER BY e.path", (tid,)).fetchall()
    undo = task["state"] == "applying"
    with _locked(root, task["root_id"], rows, recover=True) as (_, items):
        committed = all(row["restored"] for row in rows)
        fs.require((committed and not undo) or not any(row["restored"] for row in rows), "changed")
        if undo:
            files.check_visibility(root, rows, recovering=True)
        stamps, uncertain = _finish(items, undo=undo, committed=committed)
        storage.settle(db, tid, stamps, uncertain)


def publish(root, expected, rows, journal, authorize):
    """Keep verified originals until the durable completion receipt commits."""
    with _locked(root, expected, rows) as (base, items):
        files.check_visibility(root, rows)
        for item in items:
            item.verify()
        authorize()
        journal.preflight(items)
        try:
            for item in items:
                item.allocate()
            journal.stage(items)
            for item in items:
                item.prepare()
            files.check_visibility(root, rows)
            base.check(expected)
            authorize()
            journal.begin(items)
            for item in items:
                authorize()
                item.apply()
            for item in items:
                item.check_result()
            base.check(expected)
            authorize()
            journal.commit(items)
        finally:
            undo = journal.started and not journal.committed
            stamps, uncertain = _finish(items, undo=undo, committed=journal.committed)
            if journal.tracked:
                journal.finish(stamps, uncertain)
