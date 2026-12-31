"""One-way, version-checked file operations over the enrolled resource channel."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re

from ...resources.files_paths import CHUNK, require
from ...resources.protocol import ResourceError
from ._step_paths import child, native, parts, path
from ._step_receipts import Receipts, fingerprint


_LIMIT = 16 << 30
_ENTRIES = 4096
_DEPTH = 64
_SHA = re.compile("[0-9a-f]{64}")


def _token(value):
    return type(value) is str and bool(_SHA.fullmatch(value))


def _child(role, parent, name):
    try:
        return child(role, parent, name)
    except ValueError:
        # A listing can contain names unrepresentable on the receiving system.
        raise ResourceError("file_unsupported") from None


def _entry(role, expected, value):
    require(type(value) is dict and value.get("kind") in ("file", "dir"), "file_unsupported")
    require(_token(value.get("version")) and type(value.get("size")) is int
            and value["size"] >= 0 and value.get("name") == native(role, expected).name, "uncertain")
    try:
        require(path(role, value.get("path")) == expected, "uncertain")
    except ValueError:
        raise ResourceError("uncertain") from None
    # Keep only bounded, validated metadata. Never retain arbitrary RPC fields.
    result = dict(path=expected, kind=value["kind"], name=value["name"],
                  version=value["version"], size=value["size"])
    if value["kind"] == "dir":
        require(_token(value.get("identity")) and not value["size"], "uncertain")
        result["identity"] = value["identity"]
    return result


def _stat(scope, role, name, optional=False):
    try:
        value, _ = scope.call(role, "files.stat", {"path": name})
    except ResourceError as exc:
        if optional and exc.code == "not_found":
            return None
        raise
    return _entry(role, name, value)


def _digest(scope, role, entry):
    require(entry["size"] <= _LIMIT, "file_limit")
    query = {"path": entry["path"], "version": entry["version"]}
    value, _ = scope.call(role, "files.digest", query)
    require(_token(value.get("sha256")), "checksum")
    return value["sha256"]


def _read(scope, entry, offset):
    size = entry["size"]
    while offset < size:
        count = min(size - offset, CHUNK)
        args = dict(path=entry["path"], version=entry["version"], offset=offset, limit=count)
        value, data = scope.call(scope.role, "files.read", args)
        require(type(value.get("offset")) is int and value["offset"] == offset
                and len(data) == count and value.get("eof") is (offset + count == size), "checksum")
        yield offset, data
        offset += count


def verify_file(scope):
    source = _stat(scope, scope.role, scope.params["path"])
    require(source["kind"] == "file", "file_unsupported")
    require(source["size"] <= _LIMIT, "file_limit")
    expected = scope.params.get("sha256")
    if not expected:
        # With no known digest, independently hash the versioned byte stream.
        checksum = hashlib.sha256()
        for _, data in _read(scope, source, 0):
            checksum.update(data)
        expected = checksum.hexdigest()
    require(_digest(scope, scope.role, source) == expected, "checksum")
    return dict(status="completed", code="verify_ok", report={"files": 1, "bytes": source["size"]})


def _children(scope, folder):
    role, parent = scope.role, folder["path"]
    cursor, count = "", 0
    while True:
        value, _ = scope.call(role, "files.list", dict(path=parent, cursor=cursor, limit=256))
        require(value.get("omitted") is False, "file_unsupported")
        require(value.get("path") == parent and value.get("identity") == folder["identity"], "changed")
        items = value.get("items")
        require(type(items) is list and len(items) <= 256, "uncertain")
        for item in items:
            require(type(item) is dict, "uncertain")
            expected = _child(role, parent, item.get("name"))
            yield _entry(role, expected, item)
        count += len(items)
        cursor = value.get("next")
        if cursor == "":
            break
        require(items and cursor == f'{folder["version"]}.{count}', "changed")
    require(_stat(scope, role, parent)["version"] == folder["version"], "changed")


@dataclass
class _Item:
    source: dict
    output: str
    parent: str
    digest: str = ""

    @property
    def directory(self):
        return not self.source or self.source["kind"] == "dir"


class _Transfer:
    def __init__(self, scope):
        self.scope = scope
        self.target = scope.params["target"]
        self.base = scope.params["destination"]
        self.backup = scope.step["action"] == "backup"
        self.items, self.source_dirs = [], set()
        self.parents = {}
        self.proofs = None
        self.size = self.files = self.count = 0
        self.discovered = 1

    def _scan(self):
        root = _stat(self.scope, self.target, self.base)
        require(root["kind"] == "dir", "file_unavailable")
        self.parents[self.base] = root["identity"]
        parent = self.base
        if self.backup:
            parent = _child(self.target, self.base, "Jarvis-" + self.scope.ctx.key)
            self.items.append(_Item({}, parent, self.base))
        role = self.scope.role
        source = _stat(self.scope, role, self.scope.params["source"])
        self._visit(source, parent, 1)
        self.manifest = fingerprint(self.scope.ctx.key, self.scope.pins, self.scope.params,
                                    root["identity"], [(i.output, i.source.get("version"), i.digest)
                                                       for i in self.items])

    def _visit(self, entry, parent, depth):
        self.count += 1
        self.size += entry["size"]
        require(self.count <= _ENTRIES and depth <= _DEPTH and self.size <= _LIMIT, "file_limit")
        target = _child(self.target, parent, entry["name"])
        item = _Item(entry, target, parent)
        self.items.append(item)
        if not item.directory:
            self.files += 1
            item.digest = _digest(self.scope, self.scope.role, entry)
            return
        identity = entry["identity"]
        require(identity not in self.source_dirs, "file_unsupported")
        if self.scope.role == self.target:
            require(self.parents[self.base] != identity, "file_conflict")
        self.source_dirs.add(identity)
        nested = {}
        for member in _children(self.scope, entry):
            self.discovered += 1
            require(self.discovered <= _ENTRIES, "file_limit")
            key = parts(self.target, _child(self.target, target, member["name"]))[-1]
            require(key not in nested, "file_conflict")
            nested[key] = member
        for key in sorted(nested):
            self._visit(nested[key], target, depth + 1)

    def _directory(self, entry):
        require(entry and entry["kind"] == "dir", "file_conflict")
        if self.scope.role == self.target:
            require(entry["identity"] not in self.source_dirs, "file_conflict")
        return entry["identity"]

    def _current(self, item):
        current = _stat(self.scope, self.target, item.output, True)
        if current:
            require((current["kind"] == "dir") == item.directory, "file_conflict")
        return current

    def _source(self, item):
        if item.source:
            current = _stat(self.scope, self.scope.role, item.source["path"])
            require(current["version"] == item.source["version"], "changed")

    @staticmethod
    def _link(previous, item, entry):
        return fingerprint(previous, item.output, entry["identity" if item.directory else "version"])

    def _prefix(self, state, *, final=False):
        # A fixed-size proof pins every processed directory and file version.
        # It also detects replacement of an earlier sibling during a long run.
        self.parents = {self.base: self.parents[self.base]}
        actual = _stat(self.scope, self.target, self.base)
        require(self._directory(actual) == self.parents[self.base], "file_conflict")
        chain = self.manifest
        for item in self.items[:state["done"]]:
            if final:
                self._source(item)
            current = self._current(item)
            require(current, "file_conflict")
            if item.directory:
                self.parents[item.output] = self._directory(current)
            elif not final:
                require(current["size"] == item.source["size"]
                        and _digest(self.scope, self.target, current) == item.digest, "file_conflict")
            chain = self._link(chain, item, current)
        require(chain == state["chain"], "file_conflict")

    def _state(self):
        state = self.scope.state
        if not state:
            return dict(manifest=self.manifest, done=0, chain=self.manifest, unchanged=0, pending={})
        require(state.keys() == {"manifest", "done", "chain", "unchanged", "pending"}
                and type(state["done"]) is int and 0 <= state["done"] <= len(self.items)
                and type(state["unchanged"]) is int and 0 <= state["unchanged"] <= self.files
                and type(state["pending"]) is dict and _token(state["chain"]), "uncertain")
        require(state["manifest"] == self.manifest, "changed")
        self._prefix(state)
        pending = state["pending"]
        if pending:
            # mkdir has no installed-object receipt. Never retry an unknown mkdir.
            require(state["done"] < len(self.items) and pending.get("phase") in ("write", "commit")
                    and pending.keys() == {"phase", "replace", "parent", "prior"}
                    and _token(pending["parent"]) and ((pending["replace"] == pending["prior"] == "")
                    or (_token(pending["replace"]) and _token(pending["prior"]))), "uncertain")
            item = self.items[state["done"]]
            require(not item.directory and self.parents[item.parent] == pending["parent"], "uncertain")
            current = self._current(item)
            if pending["phase"] != "commit" or not current or current["version"] == pending["replace"]:
                self._prior(current, pending)
            else:
                require(_digest(self.scope, self.target, current) == item.digest, "file_conflict")
        return state

    def _prior(self, current, pending):
        require((current["version"] if current else "") == pending["replace"], "file_conflict")
        if current:
            require(_digest(self.scope, self.target, current) == pending["prior"], "file_conflict")

    def _plan(self, state):
        """Detect known conflicts before installing the next batch of files."""
        known = dict(self.parents)
        plan = {}
        size = 0
        for index in range(state["done"], len(self.items)):
            item = self.items[index]
            if index == state["done"] and state["pending"]:
                continue
            current = self._current(item) if item.parent in known else None
            if not current:
                plan[item.output] = ""
                continue
            require(not self.backup, "file_conflict")
            if item.directory:
                identity = known[item.output] = self._directory(current)
                plan[item.output] = identity
            else:
                size += current["size"]
                require(size <= _LIMIT, "file_limit")
                prior = _digest(self.scope, self.target, current)
                owned = self.proofs.matches(item.output, known[item.parent], current["version"], prior)
                require(owned or prior == item.digest, "file_conflict")
                plan[item.output] = current["version"]
        return plan

    def _mkdir(self, item, state):
        self.scope.save(dict(state, pending={"phase": "mkdir"}))
        args = dict(parent=item.parent, parentIdentity=self.parents[item.parent],
                    name=native(self.target, item.output).name)
        try:
            receipt, _ = self.scope.call(self.target, "files.mkdir", args)
        except ResourceError as exc:
            if exc.code in ("offline", "denied", "exists", "invalid", "not_found", "unsupported"):
                self.scope.save(state)
            raise
        return _entry(self.target, item.output, receipt)

    def _stage(self, item, transfer, pending):
        args = dict(parent=item.parent, parentIdentity=pending["parent"],
                    name=native(self.target, item.output).name, size=item.source["size"],
                    transfer=transfer, replace=pending["replace"])
        reply, _ = self.scope.call(self.target, "files.begin", args)
        offset = reply.get("offset")
        require(type(offset) is int and 0 <= offset <= item.source["size"], "uncertain")
        checksum = hashlib.sha256() if not offset else None
        for start, data in _read(self.scope, item.source, offset):
            if checksum is not None:
                checksum.update(data)
            ack, _ = self.scope.call(self.target, "files.write",
                                     {"transfer": transfer, "offset": start}, data)
            require(type(ack.get("offset")) is int and ack["offset"] == start + len(data), "checksum")
        require(checksum is None or checksum.hexdigest() == item.digest, "checksum")

    def _install(self, item, state, pending):
        transfer = fingerprint("workflow", self.scope.ctx.key, self.manifest, state["done"])[:32]
        if pending["phase"] == "write":
            self._prior(self._current(item), pending)
            self._stage(item, transfer, pending)
            self._source(item)
            self._prior(self._current(item), pending)
            pending = dict(pending, phase="commit")
            self.scope.save(dict(state, pending=pending))
        # After commit intent only the original receipt may publish or confirm
        # this target. Starting another transfer here could recreate a deletion.
        self._source(item)
        try:
            result, _ = self.scope.call(self.target, "files.commit",
                                        {"transfer": transfer, "sha256": item.digest})
        except ResourceError as exc:
            if exc.code == "not_found":
                raise ResourceError("uncertain") from None
            raise
        result = _entry(self.target, item.output, result)
        require(result["kind"] == "file" and result["size"] == item.source["size"]
                and _digest(self.scope, self.target, result) == item.digest, "checksum")
        if self.proofs:
            self.proofs.record(item.output, pending["parent"], result["version"], item.digest)
        return result

    def _put(self, item, state, plan):
        self._source(item)
        parent = self.parents[item.parent]
        require(self._directory(_stat(self.scope, self.target, item.parent)) == parent, "file_conflict")
        pending, same = state["pending"], 0
        if pending:
            installed = self._install(item, state, pending)
        else:
            current = self._current(item)
            stamp = current["identity" if item.directory else "version"] if current else ""
            require(stamp == plan[item.output], "file_conflict")
            if item.directory:
                installed = current or self._mkdir(item, state)
                self.parents[item.output] = self._directory(installed)
            else:
                prior = _digest(self.scope, self.target, current) if current else ""
                if prior == item.digest:
                    # Identical pre-existing bytes confer no overwrite permission.
                    require(current["size"] == item.source["size"], "checksum")
                    installed, same = current, 1
                else:
                    if current:
                        require(self.proofs and self.proofs.matches(
                            item.output, parent, current["version"], prior), "file_conflict")
                    pending = dict(phase="write", parent=parent, replace=stamp, prior=prior)
                    self.scope.save(dict(state, pending=pending))
                    installed = self._install(item, state, pending)
        state = dict(state, done=state["done"] + 1, pending={},
                     chain=self._link(state["chain"], item, installed),
                     unchanged=state["unchanged"] + same)
        self.scope.save(state)
        return state

    def run(self, verifying):
        if verifying and not self.scope.state:
            return dict(status="ready")
        self._scan()
        state = self._state()
        if state["done"] < len(self.items):
            if verifying:
                return dict(status="ready")
            if not self.backup:
                self.proofs = Receipts(self.scope)
            plan = self._plan(state)
            for item in self.items[state["done"]:]:
                state = self._put(item, state, plan)
        self._prefix(state, final=True)
        return dict(status="completed", code="backup_ok" if self.backup else "sync_ok",
                    report={"files": self.files, "directories": self.count - self.files,
                            "bytes": self.size, "unchanged": state["unchanged"]})


def transfer(scope, verifying):
    return _Transfer(scope).run(verifying)
