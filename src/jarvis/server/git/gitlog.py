"""Read a bounded, first-parent history without evaluating worktree content."""

from __future__ import annotations

import re
import time

from ..projects import workspace as ws


_COUNT = 30
_SECONDS = 6
_MODES = {b"100644", b"100755"}
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_AUTHOR = re.compile(rb"^author ([^<>\n]*) <[^<>\n]*> ([0-9]{1,12}) [+-]\d{4}$", re.M)
_PRIVATE_PATH = re.compile(r"""[^\s"'()\[\]{}<>:;,`]+""")


def _display(value, limit):
    if ws._KEY.search(value):
        return "已隐藏敏感信息"
    label = "".join(c if c.isprintable() else " " for c in value[:limit * 4 + 4].decode("utf-8", "replace"))
    label = " ".join(label.split())
    for word in _PRIVATE_PATH.findall(label):
        if ("." in word or "/" in word) and any(
                ws._PRIVATE.fullmatch(part) or part.casefold() in ws._IGNORE_DIRS
                for part in word.split("/")):
            return "已隐藏敏感信息"
    return label if len(label) <= limit else label[:limit-1] + "…"


def _recent(git):
    head = git("rev-parse", "--verify", "--quiet", "HEAD", missing=True).strip()
    if not head:
        return [], [], False
    if not ws._ID.fullmatch(head):
        raise ws._Unavailable
    ids = git("rev-list", "--first-parent", "--max-count="+str(_COUNT+1),
              head.decode(), "--", limit=(_COUNT+1)*65).splitlines()
    if not ids or ids[0] != head or not all(ws._ID.fullmatch(oid) for oid in ids):
        raise ws._Unavailable
    # Read commit objects directly. No pretty printer, mailmap or signature
    # verifier should be involved, even if the repository enables them.
    raw = git("cat-file", "--batch", data=b"".join(oid+b"\n" for oid in ids[:_COUNT]))
    entries, parents, pos = [], [], 0
    for i, oid in enumerate(ids[:_COUNT]):
        end = raw.index(b"\n", pos)
        key, kind, length = raw[pos:end].split()
        if key != oid or kind != b"commit" or not length.isdigit():
            raise ws._Unavailable
        pos = end + 1 + int(length)
        if raw[pos:pos+1] != b"\n":
            raise ws._Unavailable
        header, _, message = raw[end+1:pos].partition(b"\n\n")
        pos += 1
        match = re.search(rb"^parent (.*)$", header, re.M)
        parent = match.group(1) if match else None
        if parent is not None and not ws._ID.fullmatch(parent):
            raise ws._Unavailable
        if i+1 < len(ids) and parent != ids[i+1]:
            raise ws._Unavailable
        author = _AUTHOR.search(header)
        subject = message.lstrip().partition(b"\n")[0]
        entries.append(dict(id=oid.decode(), subject=_display(subject, 150) or "无标题",
                            author=_display(author[1], 72) if author else "未知",
                            time=int(author[2]) if author else 0))
        parents.append(parent)
    # A shallow boundary can still have a parent in the raw commit. Never
    # present the entire tree as an initial commit at such a boundary.
    return entries, parents, bool(parents[-1])


def _tree_at(git, oid):
    if not oid:
        return {}
    tree = {}
    for row in git("ls-tree", "-rzl", oid).split(b"\0"):
        if not row:
            continue
        metadata, sep, name = row.partition(b"\t")
        mode, kind, blob, size = metadata.split()
        if not sep or not ws._ID.fullmatch(blob):
            raise ws._Unavailable
        # Retain special entries for comparison, never load their objects.
        tree[name] = (mode, blob, int(size) if kind == b"blob" else -1)
    return tree


def _changes(git, oid, parent, deadline):
    before = _tree_at(git, parent.decode() if parent else None)
    after = _tree_at(git, oid)
    files, sizes, pending = [], {}, []
    budget = ws._MAX_BLOBS
    truncated = False
    for i, key in enumerate(sorted(before.keys() | after.keys())):
        if i >= ws._MAX_PATHS or len(files) >= ws._MAX_FILES or time.monotonic() >= deadline:
            truncated = True
            break
        old, new = before.get(key), after.get(key)
        if old == new:
            continue
        sides = [item for item in (old, new) if item]
        try:
            path = key.decode()
        except UnicodeError:
            truncated = True
            continue
        if (not ws._allowed(path) or ws._KEY.search(key) or
                any(mode not in _MODES or size < 0 for mode, _, size in sides)):
            truncated = True
            continue
        status = "M" if old and new else "D" if old else "A"
        info = dict(path=path, status=status, patch="", additions=0, deletions=0,
                    binary=False, truncated=False)
        files.append(info)
        extra = {blob: size for _, blob, size in sides if blob not in sizes}
        # Unlike workspace.review both sides come from Git. Count each batch
        # header too so two blobs per file fit the shared read limit.
        needed = sum(size + 96 for size in extra.values())
        if needed > budget or any(size > ws._MAX_TEXT for _, _, size in sides):
            info["truncated"] = truncated = True
            continue
        budget -= needed
        sizes.update(extra)
        pending.append((info, old, new))
    blobs = ws._read_blobs(git, sizes)
    room = ws._MAX_PATCH
    for info, old, new in pending:
        if time.monotonic() >= deadline or room <= 0:
            info["truncated"] = truncated = True
            continue
        ws._patch(info, blobs[old[1]] if old else b"", blobs[new[1]] if new else b"",
                  old[0].decode() if old else None, new[0].decode() if new else None, room)
        truncated |= info["truncated"]
        room -= len(info["patch"].encode())
    return files, truncated


def history(cwd, commit=""):
    """Only select full commit IDs reachable on the current first-parent page."""
    if not isinstance(commit, str) or (commit and not _COMMIT.fullmatch(commit)):
        raise ValueError("请选择有效的提交")
    deadline = time.monotonic() + _SECONDS
    entry = None
    try:
        git = ws._git(ws._root(cwd), _SECONDS)
        entries, parents, truncated = _recent(git)
        if not commit:
            return dict(commits=entries, truncated=truncated)
        for item, parent in zip(entries, parents):
            if item["id"] == commit:
                entry = item
                files, partial = _changes(git, commit, parent, deadline)
                return dict(commit=entry, files=files, truncated=partial)
    except ws._Limit:
        if entry:
            return dict(commit=entry, files=[], truncated=True)
        raise ValueError("提交历史过大或读取超时，请在本机查看") from None
    except (ws._Unavailable, OSError, ValueError):
        raise ValueError("无法读取提交记录，请确认本地 Git 仓库完整") from None
    raise ValueError("此提交不在最近的历史记录中，请刷新后重试")
