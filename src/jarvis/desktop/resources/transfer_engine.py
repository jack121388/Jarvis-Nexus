"""Versioned tree copy and move. All I/O is delegated to the authenticated hub."""
from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3

from ...resources.protocol import MAX_JSON, ROLES, ResourceError
from .browser_data import absolute, path_module, read_page, same_path, validate_entry
from .transfer_store import Entry, key

_CHUNK = 1 << 20


def require(test, code="invalid"):
    if not test:
        raise ResourceError(code)


def _name(folder, name):
    mod = path_module(folder)
    require(isinstance(name, str) and name not in ("", ".", "..") and "\0" not in name
            and mod.basename(name) == name and not mod.splitdrive(name)[0])
    value = mod.join(folder, name)
    require(absolute(value) and mod.dirname(value) == folder)
    return value


def _numbered(folder, stem, extension, index):
    # Leave space for the suffix on a 255-byte Unix or 255-code-unit NTFS name.
    encoding, limit = ("utf-16-le", 510) if path_module(folder).sep == "\\" else ("utf-8", 255)
    marker = f" ({index})"
    if len((marker + extension).encode(encoding)) > limit - 4:
        stem, extension = stem + extension, ""
    suffix = marker + extension
    remaining = limit - len(suffix.encode(encoding))
    prefix = stem.encode(encoding)[:remaining].decode(encoding, "ignore")
    require(prefix)
    return _name(folder, prefix + suffix)


def _path(value):
    require(absolute(value))
    mod = path_module(value)
    require(".." not in value.replace(mod.sep, "/").split("/"))
    return mod.normpath(value)


def validate(job):
    require(job.source in ROLES and job.target in ROLES and type(job.move) is bool)
    require(job.policy in ("ask", "skip", "replace", "rename"))
    require(0 < len(job.paths) <= 4096)
    size = 0
    for path in job.paths:
        _path(path)
        size += len(path.encode())
        require(size <= MAX_JSON)
    job.directory = _path(job.directory)
    if job.name:
        require(len(job.paths) == 1)
        _name(job.directory, job.name)
    require(isinstance(job.versions, dict) and set(job.versions).issubset(job.paths)
            and all(isinstance(v, str) and 0 < len(v) <= 1024 for v in job.versions.values()))
    require(set(job.pins) == {job.target, job.source})
    require(len({key(job.source, p) for p in job.paths}) == len(job.paths))


def _entry(item, path):
    validate_entry(item)
    require(same_path(item["path"], path))
    if item["kind"] == "dir":
        require(isinstance(item.get("identity"), str) and 0 < len(item["identity"]) <= 1024)
    return item


class Engine:
    def __init__(self, owner, job):
        self.owner = owner
        self.job = job
        self.store = owner.store

    def _call(self, role, action, params, data=b""):
        return self.owner.call(self.job, role, "files." + action, params, data)

    def _stat(self, role, path, optional=False):
        try:
            return _entry(self._call(role, "stat", {"path": path})[0], path)
        except ResourceError as exc:
            if optional and exc.code == "not_found":
                return None
            raise

    def _source(self, item, *, after_children=False):
        role = self.job.source
        if after_children:
            try:
                reply, _ = self._call(role, "check_move", {"path": item.path})
                info = _entry(reply, item.path)
            except ResourceError as exc:
                if exc.code != "unsupported":
                    raise
                # A pre-guard source must never receive a deletion request.
                info = dict(self._stat(role, item.path), retire="move_legacy")
        else:
            info = self._stat(role, item.path)
        require(info["kind"] == item.kind, "changed")
        if item.kind == "dir":
            require(info["identity"] == item.identity, "changed")
        else:
            require(info["size"] == item.size, "changed")
        if not after_children or item.kind != "dir":
            require(info["version"] == item.version, "changed")
        return info

    def _add(self, parent, rows):
        job = self.job
        entries = []
        for info, path in rows:
            _entry(info, path)
            require(info["kind"] in ("file", "dir"), "unsupported")
            if job.versions.get(path):
                require(job.versions[path] == info["version"], "changed")
            if info["kind"] == "dir" and job.source == job.target:
                # Identity catches aliases even where string normalization cannot.
                require(info["identity"] != job.parent_id, "invalid")
            size = info["size"] if info["kind"] == "file" else 0
            entries.append(Entry(job.count, parent, path, info["kind"], info["version"], size,
                                 info.get("mtime", 0), info.get("identity", "")))
            job.size += size
            job.count += 1
        try:
            self.store.append(job, entries)
        except sqlite3.IntegrityError:
            # Duplicate members include selecting a folder and one of its children.
            raise ResourceError("invalid") from None

    def _children(self, item):
        cursor = ""
        while True:
            page = read_page(lambda role, action, params: self.owner.call(self.job, role, action, params),
                             self.job.source, item.path, cursor)
            require(same_path(page["path"], item.path))
            require(page.get("identity", item.identity) == item.identity, "changed")
            require(not page.get("omitted"), "incomplete_tree")
            yield page["items"]
            cursor = page["next"]
            if not cursor:
                break

    def _scan(self):
        job = self.job
        parent = self._stat(job.target, job.directory)
        require(parent["kind"] == "dir", "invalid")
        require(not job.parent_id or job.parent_id == parent["identity"], "changed")
        if not job.parent_id:
            job.parent_id = parent["identity"]
            self.store.save(job)
        self.store.restart_scan(job)
        job.size = job.count = job.position = 0
        for path in job.paths:
            job.current = path
            require(path_module(path).basename(_path(path)))
            self._add(-1, [(self._stat(job.source, path), path)])
        while job.position < job.count:
            self.owner.checkpoint(job)
            item = self.store.get(job, job.position)
            if item.kind == "dir":
                job.current = item.path
                for page in self._children(item):
                    self._add(item.number, ((info, _name(_path(item.path), info["name"])) for info in page))
                    item.children += len(page)
                self._source(item)
                self.store.save(job, item)
            job.position += 1
        for index, (old, current) in enumerate(self.store.observations(job)):
            if index % 256 == 0:
                self.owner.checkpoint(job)
            require(current and current.version == old.version and current.identity == old.identity
                    and current.kind == old.kind and current.size == old.size, "changed")
        self.store.finish_scan(job)
        self.owner.checkpoint(job)
        job.position = 0
        job.current = ""
        job.phase = "copy"
        if job.move:
            job.status = "confirm"
            job.prompt = {"token": secrets.token_hex(16)}
        self.store.save(job)

    def _mutate(self, role, action, params):
        # Save a write-ahead marker for operations without replay receipts. If
        # the process dies after sending, a retry must not repeat this request.
        job = self.job
        self.owner.checkpoint(job)
        job.intent = action
        self.store.save(job)
        try:
            return self.owner.call(job, role, "files." + action, params, intent=True)[0]
        except ResourceError as exc:
            if exc.code not in ("uncertain", "io", "timeout"):
                job.intent = ""
            raise

    def _claimed(self, path, stamp):
        job = self.job
        if self.store.claimed(job, stamp, self.owner.checkpoint):
            return True
        # Editing can change both a version and the underlying file identity.
        # Re-stat matching spellings, including pre-upgrade rename records.
        for (alias,) in self.store.aliases(job, path):
            if alias == path:
                return True
            current = self._stat(job.target, alias, True)
            if current and current["identity" if current["kind"] == "dir" else "version"] == stamp:
                return True
        return False

    def _collision(self, item, path, existing):
        job = self.job
        stamp = existing["identity" if existing["kind"] == "dir" else "version"]
        kind = item.kind if (existing["kind"] == item.kind and not self.store.reserved(job, path)
                             and not self._claimed(path, stamp)) else ""
        choice = job.policies.get(kind, job.policy)
        if choice == "replace":
            choice = {"file": "replace", "dir": "merge"}.get(kind, "ask")
        if job.choice:
            # A dialog grants permission only for the version shown.
            require(job.prompt.get("path") == path and job.prompt.get("version") == existing["version"]
                    and job.prompt.get("kind") == kind, "changed")
            choice = job.choice
        if choice == "ask":
            self.owner.checkpoint(job)
            job.status = "conflict"
            job.prompt = dict(path=path, kind=kind, version=existing["version"], size=existing["size"],
                              mtime=existing.get("mtime", 0), source_size=item.size,
                              source_mtime=item.mtime, token=secrets.token_hex(16))
            self.store.save(job)
            return False
        if choice == "skip":
            item.state = "skip"
        elif choice == "merge" and kind == "dir":
            item.destination, item.installed, item.state = path, existing["identity"], "merged"
        elif choice == "replace" and kind == "file":
            item.destination, item.replace = path, existing["version"]
        elif choice == "rename":
            mod = path_module(path)
            folder, name = mod.split(path)
            stem, ext = mod.splitext(name) if item.kind == "file" else (name, "")
            index = 2
            while True:
                other = _numbered(folder, stem, ext, index)
                if not self.store.reserved(job, other) and not self._stat(job.target, other, True):
                    item.destination = other
                    break
                index += 1
                self.owner.checkpoint(job)
        else:
            raise ResourceError("invalid")
        job.choice, job.prompt = "", {}
        return True

    def _choose(self, item, folder):
        job = self.job
        if item.destination or item.state == "skip":
            return True
        name = job.name if item.parent == -1 and job.name else path_module(item.path).basename(_path(item.path))
        path = _name(folder, name)
        existing = self._stat(job.target, path, True)
        if not existing and self.store.reserved(job, path):
            # A volume may distinguish spellings folded together by the
            # queue. Recheck the earlier publication before offering only
            # rename/skip. A missing original still stops the whole batch.
            prior = self.store.destination(job, path)
            require(prior and prior.destination != path and prior.installed, "changed")
            existing = self._destination(prior)
        if existing:
            if not self._collision(item, path, existing):
                return False
        else:
            require(not job.choice, "changed")
            item.destination = path
        self.store.save(job, item)
        return True

    def _digest(self, role, path, version):
        result, _ = self._call(role, "digest", {"path": path, "version": version})
        digest = result.get("sha256")
        require(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest), "checksum")
        return digest

    def _discard_stage(self):
        job = self.job
        result, _ = self._call(job.target, "abort", {"transfer": job.transfer})
        require(result.get("ok") is True, "uncertain")
        job.transfer, job.offset = "", 0

    def _file(self, item, params):
        job = self.job
        if item.state == "committing":
            # A begin can create a new stage if a lost receipt has expired.
            # Only replay the original commit, never recreate a deleted file.
            require(job.transfer and job.offset == item.size, "uncertain")
            self.owner.activity = "verifying"
            if not item.digest:  # A journal written before 2.3.
                item.digest = self._digest(job.source, item.path, item.version)
                self._source(item)
                self.store.save(job, item)
            self._publish(item, replay=True)
            return
        if item.state == "reset":
            self._discard_stage()
            item.state = ""
        if not job.transfer:
            job.transfer = secrets.token_hex(16)
            self.store.save(job, item)
        params.update(size=item.size, replace=item.replace, transfer=job.transfer)
        try:
            reply, _ = self._call(job.target, "begin", params)
        except ResourceError as exc:
            if exc.code == "changed":
                # Revalidate source, containing folder and overwrite grant
                # before retiring an invalid stage on explicit retry.
                item.state = "review_stage"
                self.store.save(job, item)
            raise
        offset = reply.get("offset")
        require(type(offset) is int and 0 <= offset <= item.size)
        job.offset = offset
        self.owner.transferred(job, 0)
        checksum = hashlib.sha256() if not offset else None
        while offset < item.size:
            limit = min(item.size - offset, _CHUNK)
            request = dict(path=item.path, version=item.version, offset=offset, limit=limit)
            info, data = self._call(job.source, "read", request)
            require(type(info.get("offset")) is int and info["offset"] == offset
                    and isinstance(data, bytes) and 0 < len(data) <= limit
                    and info.get("eof") is (offset + len(data) == item.size), "checksum")
            if checksum is not None:
                checksum.update(data)
            ack, _ = self._call(job.target, "write", {"transfer": job.transfer, "offset": offset}, data)
            offset += len(data)
            require(type(ack.get("offset")) is int and ack["offset"] == offset, "checksum")
            job.offset = offset
            self.owner.transferred(job, len(data))
        self.owner.activity = "verifying"
        try:
            # The source computes its digest independently, including an already
            # staged prefix on resume. The target rehashes before publication.
            digest = self._digest(job.source, item.path, item.version)
            require(checksum is None or checksum.hexdigest() == digest, "checksum")
            self._source(item)
        except ResourceError as exc:
            if exc.code == "checksum":
                item.state = "reset"
                self.store.save(job, item)
            raise
        # A pause/cancel may have arrived during the last source check.
        # Only mark publication uncertain once we are ready to dispatch it.
        self.owner.checkpoint(job)
        item.state, item.digest = "committing", digest
        self.store.save(job, item)
        self._publish(item, replay=False)

    def _publish(self, item, *, replay):
        job = self.job
        try:
            receipt, _ = self._call(job.target, "commit", {"transfer": job.transfer, "sha256": item.digest})
        except ResourceError as exc:
            if replay and exc.code == "not_found":
                raise ResourceError("uncertain") from None
            if not replay and exc.code in ("exists", "changed", "offline", "busy", "denied", "checksum"):
                item.state = "reset" if exc.code == "checksum" else ""
                item.digest = ""
                self.store.save(job, item)
            raise
        _entry(receipt, item.destination)
        require(receipt["kind"] == "file" and receipt["size"] == item.size, "checksum")
        item.installed = receipt["version"]
        self.owner.activity = ""
        job.transfer = ""
        job.verified += 1

    def _check_tree(self, root):
        # A directory's own version need not change when an existing descendant
        # is edited. Check the scanned membership and versions before renaming.
        pending = [root]
        while pending:
            parent = pending.pop()
            seen = set()
            for page in self._children(parent):
                for info in page:
                    child = self.store.source(self.job, info["path"])
                    require(child and child.parent == parent.number and child.number not in seen
                            and child.kind == info["kind"] and child.version == info["version"], "changed")
                    seen.add(child.number)
                    if child.kind == "dir":
                        pending.append(child)
            require(len(seen) == parent.children, "changed")
            self._source(parent)

    def _put(self, item, parent_id):
        job = self.job
        folder, name = path_module(item.destination).split(item.destination)
        params = dict(parent=folder, parentIdentity=parent_id, name=name)
        self._source(item)
        if item.state == "merged":
            current = self._stat(job.target, item.destination, True)
            require(current and current.get("identity") == item.installed, "changed")
            # Unlike mkdir/begin, merging an existing directory sends no
            # write with parentIdentity. Never adopt a replacement parent's
            # child as the trusted destination for the rest of this tree.
            require(self._stat(job.target, folder).get("identity") == parent_id, "changed")
            return
        if (job.move and job.target == job.source and item.parent == -1
                and not item.replace and not job.transfer):
            if item.kind == "dir":
                self._check_tree(item)
            try:
                result = self._mutate(job.target, "rename", dict(params, path=item.path, version=item.version))
            except ResourceError as exc:
                if exc.code != "cross_device":
                    raise
                self.store.save(job)
            else:
                require(_entry(result, item.destination)["kind"] == item.kind, "changed")
                if item.kind == "dir":
                    require(result["identity"] == item.identity, "changed")
                # A rename can change the file version. Pin the published
                # object so later members cannot overwrite it through an alias.
                item.installed = result["identity" if item.kind == "dir" else "version"]
                item.state = "renamed"
                job.moved += 1
                return
        if item.kind == "dir":
            result = self._mutate(job.target, "mkdir", params)
            require(_entry(result, item.destination)["kind"] == "dir", "changed")
            item.installed = result["identity"]
        else:
            self._file(item, params)
        item.state = "installed"

    def _review(self, item, folder, identity, *, revoke=False):
        # Only an explicit retry reaches this point. A changed source or
        # containing folder cannot be turned into a new overwrite decision.
        job = self.job
        self._source(item)
        require(self._stat(job.target, folder).get("identity") == identity, "changed")
        current = self._stat(job.target, item.destination, True)
        changed = revoke or (current["version"] if current else "") != item.replace
        if job.transfer and (changed or item.state == "review_stage"):
            self._discard_stage()
        if changed:
            item.replace = item.destination = ""
            # Forget the batch grant for this kind. Release the item's name
            # reservation before asking, so a fresh choice can include replace.
            job.policies[item.kind] = job.policies[""] = "ask"
        item.state = item.installed = ""
        self.store.save(job, item)

    def _copy(self):
        job = self.job
        while job.position < job.count:
            self.owner.checkpoint(job)
            item = self.store.get(job, job.position)
            job.current = item.path
            folder, identity = job.directory, job.parent_id
            if item.parent >= 0:
                parent = self.store.get(job, item.parent)
                folder, identity = parent.destination, parent.installed
                if parent.state == "skip":
                    item.state = "skip"
                elif parent.state == "renamed":
                    item.state = "renamed"
                    item.destination = _name(folder, path_module(item.path).basename(item.path))
                    job.moved += 1
            # An older queue may have approved an overwrite through an alias
            # before pausing. Revoke that grant before resuming any stage.
            grant = item.replace or (item.installed if item.state == "merged" else "")
            if grant and self._claimed(item.destination, grant):
                require(item.state != "committing", "uncertain")
                self._review(item, folder, identity, revoke=True)
            elif item.state in ("review", "review_stage"):
                self._review(item, folder, identity)
            if not self._choose(item, folder):
                return
            if item.state != "skip":
                if item.state != "renamed":
                    try:
                        self._put(item, identity)
                    except ResourceError as exc:
                        if not job.intent and item.state in ("", "merged") and exc.code in ("exists", "changed"):
                            item.state = "review"
                            self.store.save(job, item)
                        raise
                if item.parent == -1:
                    job.results.append(item.destination)
                    if len(job.paths) == 1:
                        job.output = item.destination
                job.copied += item.size
            else:
                job.skipped += 1
                job.skipped_size += item.size
            job.position += 1
            job.offset = job.attempts = 0
            job.intent = ""
            self.store.save(job, item)
        job.phase = "check" if job.move else "complete"
        job.position = 0
        self.store.save(job)

    def _destination(self, item):
        info = self._stat(self.job.target, item.destination)
        require(info["kind"] == item.kind and
                info["identity" if item.kind == "dir" else "version"] == item.installed, "changed")
        return info

    def _check_move(self):
        job = self.job
        # A pause or failure invalidates an earlier partial verification.
        # No source has been retired yet, so check the entire batch again.
        job.phase, job.position = "check", 0
        while job.position < job.count:
            self.owner.checkpoint(job)
            item = self.store.get(job, job.position)
            job.current = item.path
            if item.state not in ("skip", "renamed"):
                self._source(item)
                self._destination(item)
            job.position += 1
        job.phase = "remove"
        self.store.save(job)

    def _retire(self, item):
        job = self.job
        if item.kind == "file":
            require(self._digest(job.target, item.destination, item.installed) == item.digest,
                    "checksum")
        info = self._source(item, after_children=True)
        self._destination(item)
        reason = info.get("retire")
        if reason != "safe":
            return reason if reason in ("move_extra", "move_legacy") else "move_unverified"
        try:
            # The additional key is deliberately rejected by old hosts even
            # if the source was downgraded after the read-only inspection.
            params = dict(path=item.path, version=info["version"], recursive=False, intent="move")
            result = self._mutate(job.source, "remove", params)
        except ResourceError as exc:
            if exc.code not in ("move_extra", "move_unverified"):
                raise
            return exc.code
        require(result.get("ok") is True, "uncertain")
        job.moved += 1
        return ""

    def _remove(self):
        job = self.job
        while job.position:
            self.owner.checkpoint(job)
            item = self.store.get(job, job.position - 1)
            job.current = item.path
            modified = []
            keep = item.state == "skip" or item.keep
            if not keep and item.state != "renamed":
                reason = self._retire(item)
                if reason:
                    keep = True
                    # Collision prompts are over. Carry the first example in
                    # the existing journal through pauses and app restarts.
                    job.prompt.setdefault("retained", [item.path, reason])
            if keep and item.parent >= 0:
                parent = self.store.get(job, item.parent)
                parent.keep = True
                modified.append(parent)
            job.position -= 1
            job.intent = ""
            self.store.save(job, *modified)
        job.phase = "complete"

    def run(self):
        job = self.job
        validate(job)
        require(not job.intent, "uncertain")
        if job.phase == "scan":
            self._scan()
        if job.status == "running" and job.phase == "copy":
            self._copy()
        if job.phase == "check" or (job.phase == "remove" and job.position == job.count):
            self._check_move()
        if job.phase == "remove":
            self._remove()
        if job.phase == "complete":
            job.status, job.current = "done", ""
            if job.move and "retained" in job.prompt:
                job.current, job.error = job.prompt["retained"]
