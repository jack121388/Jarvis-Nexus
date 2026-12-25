"""Project file listings and literal, line-oriented search for the file panel."""
from __future__ import annotations

import os
import re
import stat
import time

from .workspace import (_KEY, _Limit, _Unavailable, _allowed, _git, _ignore_rules,
                       _ignored, _linked, _names, _read, _regular, _root)

_MAX_PATHS = 12_000
_LIST_BYTES = 2 << 20
_FILE_BYTES = 1 << 20
_TOTAL_BYTES = 32 << 20
_MAX_HITS = 300
_SNIPPET = 260
_SECONDS = 4.0
_BINARY = re.compile(rb"[\x00-\x08\x0b\x0e-\x1f\x7f]")


def _check(deadline):
    if time.monotonic() >= deadline:
        raise _Limit


def _plain_paths(root, deadline):
    # Count *all* entries, including skipped files and directories. Yielding
    # only visible paths would hide a partial walk from the client.
    todo, seen = [(root, [])], 0
    while todo:
        parent, rules = todo.pop()
        _check(deadline)
        if _linked(parent.lstat()) or os.path.lexists(parent / ".git"):
            continue
        rules = rules + _ignore_rules(parent)
        with os.scandir(parent) as entries:
            for entry in entries:
                seen += 1
                if seen > _MAX_PATHS:
                    raise _Limit
                _check(deadline)
                path = parent / entry.name
                name = path.relative_to(root).as_posix()
                if not _allowed(name, mention=True) or _ignored(path, rules):
                    continue
                info = entry.stat(follow_symlinks=False)
                if _linked(info):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    todo.append((path, rules))
                # Windows DirEntry can report a zero link count. _regular()
                # obtains the authoritative count via a fresh lstat below.
                elif stat.S_ISREG(info.st_mode) and info.st_nlink <= 1:
                    yield name


def _catalog(cwd, deadline):
    files, left, limited = [], _LIST_BYTES, False
    try:
        root = _root(cwd)
        if os.path.lexists(root / ".git"):
            names = _names(_git(root, deadline - time.monotonic()))
            paths = (name for name, flag in names.items() if flag != b"S")
        else:
            paths = _plain_paths(root, deadline)
        for i, name in enumerate(paths):
            _check(deadline)
            if i >= _MAX_PATHS:
                raise _Limit
            if not _allowed(name, mention=True):
                continue
            try:
                file = _regular(root, name)
            except (OSError, _Unavailable):
                continue
            if not file:
                continue
            # Reserve space for metadata and JSON quoting as well as the name.
            left -= len(name.encode()) + name.count('"') + 96
            if left < 0:
                raise _Limit
            files.append((name, file))
    except _Limit:
        limited = True
    except (OSError, TypeError, ValueError, _Unavailable):
        raise ValueError("无法读取项目文件列表") from None
    files.sort(key=lambda f: (f[0].casefold(), f[0]))
    return files, limited


def inventory(cwd) -> dict:
    """List visible files without loading their contents. Times are Unix ms."""
    files, limited = _catalog(cwd, time.monotonic() + _SECONDS)
    return {"files": [dict(path=name, size=info.st_size, mtime=info.st_mtime_ns // 1_000_000)
                      for name, (_, info, _) in files], "truncated": limited}


def _snippet(line, start):
    if len(line) <= _SNIPPET:
        return line
    width = _SNIPPET - 2
    lo = min(max(0, start - 48), len(line) - width)
    hi = lo + width
    return ("…" if lo else "") + line[lo:hi] + ("…" if hi < len(line) else "")


def _lines(body, needle, case, deadline):
    if _BINARY.search(body) or _KEY.search(body):
        return
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return
    if needle not in (text if case else text.casefold()):
        return
    for number, line in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), 1):
        if number % 512 == 0:
            _check(deadline)
        subject = line if case else line.casefold()
        pos = subject.find(needle)
        if pos < 0:
            continue
        if len(subject) != len(line):
            # Unicode case folding can expand characters before the hit.
            # Map back to the original file's one-based code-point column.
            offset = 0
            for col, ch in enumerate(line):
                offset += len(ch.casefold())
                if offset > pos:
                    pos = col
                    break
        yield number, pos + 1, _snippet(line, pos)


def search_files(cwd, query, case=False) -> dict:
    """Return the first literal match on each line in visible UTF-8 files."""
    if (not isinstance(query, str) or not 1 <= len(query) <= 160 or not query.strip()
            or not query.isprintable() or type(case) is not bool):
        raise ValueError("请输入 1 到 160 个可见字符")
    deadline = time.monotonic() + _SECONDS
    files, limited = _catalog(cwd, deadline)
    hits, left = [], _TOTAL_BYTES
    needle = query if case else query.casefold()
    try:
        for name, file in files:
            _check(deadline)
            size = file[1].st_size
            if not size:
                continue
            if size > min(_FILE_BYTES, left):
                limited = True
                continue
            left -= size
            try:
                body = _read(file, size)
            except (OSError, _Unavailable):
                limited = True
                continue
            for number, column, snippet in _lines(body, needle, case, deadline):
                if len(hits) >= _MAX_HITS:
                    raise _Limit
                hits.append(dict(path=name, line=number, column=column, snippet=snippet))
    except _Limit:
        limited = True
    return {"hits": hits, "truncated": limited}
