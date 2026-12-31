"""Conditional publication of one snapshot file or a complete reviewed set."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack, suppress
import os
from pathlib import Path

from ...resources import files_paths as fs, files_native as native
from ...resources.protocol import ResourceError
from ..projects import editing
from ..values import uid
from . import _snapshot_files as files


class Replacement:
    def __init__(self, parent, row):
        self.parent, self.row = parent, row
        self.name = Path(row["path"]).name
        self.temp = ".jarvis-snapshot-" + uid() + ".tmp"
        self.backup = ".jarvis-snapshot-" + uid() + ".bak"
        self.staged = self.saved = self.published = None

    def verify(self):
        row = self.row
        self.parent.check(row["parent"])
        current = self.parent.maybe(self.name)
        if row["after"] is None:
            fs.require(current is None, "changed")
        else:
            fs.require(current is not None, "changed")
            fs.verify(current, row["stamp"])
            fs.require(files.read(self.parent, self.name, current) == row["after"], "changed")

    def prepare(self):
        self.verify()
        old = self.row["before"]
        if old is None:
            return
        mode = self.row["old_mode"]
        fs.require(0 < mode <= 0o777 and files.public(old, self.row["path"]), "denied")
        made = None
        try:
            with self.parent.file(self.temp, "create") as fd:
                made = fs.identity(native.snapshot(fd))
                fs.write_all(fd, old)
                if os.name != "nt":
                    os.fchmod(fd, mode)
                    os.fsync(fd)
        finally:
            # Even a short write or a full disk may have left a partial file.
            if made:
                info = self.parent.stat(self.temp)
                fs.require(fs.identity(info) == made, "changed")
                self.staged = fs.version(info)
        fs.require(files.read(self.parent, self.temp, info) == old, "changed")

    def _move(self, name, target, version):
        identity = fs.identity(fs.verify(self.parent.stat(name), version))
        try:
            return self.parent.move(name, self.parent, target, version)
        except (OSError, ResourceError):
            # A directory fsync may fail *after* publication. Try to put back
            # that exact object, exclusively, before undoing earlier changes.
            with suppress(OSError, ResourceError):
                moved = self.parent.stat(target)
                if fs.identity(moved) == identity and self.parent.maybe(name) is None:
                    backed = self.parent.move(target, self.parent, name, fs.version(moved))
                    if name == self.temp:
                        self.staged = fs.version(backed)
            raise

    def apply(self):
        self.verify()
        if self.row["after"] is not None:
            held = self._move(self.name, self.backup, self.row["stamp"])
            self.saved = fs.version(held)
            fs.require(files.read(self.parent, self.backup, held) == self.row["after"], "changed")
        if self.staged:
            current = self._move(self.temp, self.name, self.staged)
            self.published = fs.version(current)
            self.staged = None

    def check_result(self):
        self.parent.check(self.row["parent"])
        if self.published:
            current = fs.verify(self.parent.stat(self.name), self.published)
            fs.require(files.read(self.parent, self.name, current) == self.row["before"], "changed")
        else:
            fs.require(self.parent.maybe(self.name) is None, "changed")
        if self.saved:
            fs.verify(self.parent.stat(self.backup), self.saved)

    def undo(self):
        # Every move is exclusive. Never destroy a file an external editor
        # published after the preflight, even while compensating a failed batch.
        if self.published:
            info = self.parent.move(self.name, self.parent, self.temp, self.published)
            self.staged = fs.version(info)
            self.published = None
        if self.saved:
            self.parent.move(self.backup, self.parent, self.name, self.saved)
            self.saved = None

    def cleanup(self, committed):
        if self.staged:
            self.parent.discard(self.temp, self.staged)
        if committed and self.saved:
            self.parent.discard(self.backup, self.saved)


@contextmanager
def publish(root, expected, rows, begin):
    """Keep verified originals until the durable completion receipt commits."""
    for row in rows:
        fs.require(files.eligible(row["path"]) and
                   (row["after"] is None or files.public(row["after"], row["path"])), "denied")
    paths = {(root / row["path"]).parent for row in rows}
    with ExitStack() as stack:
        for i in sorted({hash(p) % len(editing._LOCKS) for p in paths}):
            stack.enter_context(editing._LOCKS[i])
        stack.enter_context(fs.MUTATION)
        base = stack.enter_context(fs.directory(root))
        base.check(expected)
        files.check_visibility(root, rows)
        parents = {path: stack.enter_context(fs.directory(path)) for path in paths}
        replacements = []
        for row in rows:
            parent = parents[(root / row["path"]).parent]
            fs.require(files.usable(parent.info, base.info.st_dev), "denied")
            replacements.append(Replacement(parent, row))
        committed = False
        try:
            # No target is touched until all bytes, identities and destinations
            # have been verified and enough space for all staged files exists.
            for item in replacements:
                item.prepare()
            files.check_visibility(root, rows)
            base.check(expected)
            begin()
            for item in replacements:
                item.apply()
            for item in replacements:
                item.check_result()
            base.check(expected)
            yield
            committed = True
        except BaseException:
            for item in reversed(replacements):
                with suppress(OSError, ResourceError):
                    item.undo()
            raise
        finally:
            for item in replacements:
                with suppress(OSError, ResourceError):
                    item.cleanup(committed)
