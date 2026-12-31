"""Bounded, read-only workspace inspection. Never ask Git to run a worktree diff.

ls-tree supplies the committed tree, ls-files supplies only file names, and
cat-file reads raw blobs. In particular we never invoke clean filters, textconv,
external diff programs or a credentials helper to fetch an absent object.
"""
from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import threading
import time

_MAX_PATHS = 12_000
_LIST_BYTES = 3 << 20
_MAX_FILES = 120
_MAX_TEXT = 256 << 10
_MAX_LINES = 4000
_MAX_READ = 48 << 20
_MAX_PATCH = 768 << 10
_MAX_FILE_PATCH = 120 << 10
_MAX_BLOBS = 5 << 20

_PRIVATE = re.compile(
    r"(?:\.env(?:[.-].*)?|\.?(?:netrc|npmrc|pypirc|git-credentials|htpasswd)|"
    r"(?:id|ssh_host)_(?:rsa|dsa|ecdsa|ed25519)(?:_key)?(?:\..*)?|"
    r"(?:credentials?|secrets?|auth|tokens?|api[-_]?key|private[-_]?key|service[-_]?account)"
    r"(?:[.-](?!py$|go$|rs$|js$|ts$|tsx$|java$).*)?|"
    r".*\.(?:pem|key|p12|pfx|jks|keystore|kdbx|der|ppk|gpg))$", re.I)
_IGNORE_DIRS = {".git", ".aws", ".ssh", ".gnupg", ".kube", ".docker", ".azure",
                ".config", ".codex", ".secrets", "node_modules", "__pycache__", ".venv"}
_ID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_LINK = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
_KEY = re.compile(rb"-----BEGIN (?:[A-Z0-9 ]{0,24})PRIVATE KEY-----|\bsk-[A-Za-z0-9_-]{24,}")


class _Unavailable(Exception):
    pass


class _Limit(_Unavailable):
    pass


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & _LINK


def _root(cwd):
    p = Path(cwd)
    st = p.lstat()
    if not stat.S_ISDIR(st.st_mode) or _linked(st):
        raise _Unavailable
    return p.resolve(strict=True)


def _allowed(path, *, mention=False):
    parts = path.split("/")
    if len(parts) > 60 or len(path) > 2048 or "\\" in path or ":" in path:
        return False
    for part in parts:
        if (part in ("", ".", "..") or part.casefold() in _IGNORE_DIRS
                or _PRIVATE.fullmatch(part) or (mention and part.startswith("."))):
            return False
        if os.name == "nt" and (part.rstrip(" .") != part or (
                os.path.isreserved(part) if hasattr(os.path, "isreserved") else Path(part).is_reserved())):
            return False
    return not mention or path.isprintable()


def _regular(root, name):
    """Return (path, stat) or None for a deletion. Never follow a link."""
    p = root
    for part in name.split("/"):
        p /= part
        try:
            entry = p.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return None
        if _linked(entry):
            raise _Unavailable
    if stat.S_ISDIR(entry.st_mode):
        return None  # file replaced by a directory
    if not stat.S_ISREG(entry.st_mode) or entry.st_nlink > 1:
        raise _Unavailable
    return p, entry, root


def _open_leaf(root, path):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if os.open not in os.supports_dir_fd:
        if path.resolve(strict=True) != path:
            raise _Unavailable
        return os.open(path, flags)
    # Resolve each directory via an already-open descriptor. A parent replaced
    # by a link between the inventory and this read cannot escape the root.
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, directory)
    try:
        for part in path.relative_to(root).parts[:-1]:
            new_fd = os.open(part, directory, dir_fd=fd)
            os.close(fd)
            fd = new_fd
        return os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    finally:
        os.close(fd)


def _read(file, limit):
    p, info, root = file
    if info.st_size > limit:
        raise _Unavailable
    with os.fdopen(_open_leaf(root, p), "rb") as stream:
        live = os.fstat(stream.fileno())
        if live.st_nlink > 1 or not stat.S_ISREG(live.st_mode) or not os.path.samestat(info, live):
            raise _Unavailable
        body = stream.read(info.st_size + 1)
    if len(body) != info.st_size:
        raise _Unavailable
    return body


def _git(root, seconds, *, private_index=None, identity=None):
    """Use only an ordinary repository rooted here, never a parent or a gitfile."""
    repo = root / ".git"
    for p in (repo, repo / "objects", repo / "refs", repo / "config",
              repo / "HEAD", repo / "index", repo / "objects/info"):
        if os.path.lexists(p) and _linked(p.lstat()):
            raise _Unavailable
    if (not repo.is_dir() or (repo / "commondir").exists()
            or (repo / "objects/info/alternates").exists()):
        raise _Unavailable
    executable = shutil.which("git")
    if not executable:
        raise _Unavailable
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0",
               GIT_ALLOW_PROTOCOL="", GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1")
    if private_index is not None:
        env["GIT_INDEX_FILE"] = str(private_index)
    if identity is not None:
        name, email = identity
        env.update(GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
                   GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
    command = [executable, "--no-pager", f"--git-dir={repo}", f"--work-tree={root}",
               "-c", "core.fsmonitor=false", "-c", "core.hooksPath="+os.devnull,
               "-c", "core.excludesFile="+os.devnull, "-c", "core.untrackedCache=false",
               "-c", "core.attributesFile="+os.devnull,
               "-c", "maintenance.auto=false", "-c", "gc.auto=0"]
    if private_index is not None:
        command += ["-c", "core.splitIndex=false", "-c", "commit.gpgsign=false"]
    deadline = time.monotonic() + seconds

    def run(*args, data=None, limit=_LIST_BYTES, missing=False):
        left = deadline - time.monotonic()
        if left <= 0:
            raise _Limit
        with subprocess.Popen([*command, *args], cwd=root, env=env,
                              stdin=subprocess.PIPE if data else subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            chunks = []

            def receive():
                block = proc.stdout.read(limit + 1)
                chunks.append(block)
                if len(block) > limit:
                    proc.kill()

            # Bound both bytes and time even with large listings / batch output.
            reader = threading.Thread(target=receive, daemon=True)
            reader.start()
            try:
                if data:
                    proc.stdin.write(data)
                    proc.stdin.close()
                proc.wait(timeout=left)
            except subprocess.TimeoutExpired:
                raise _Limit from None
            finally:
                if proc.poll() is None:
                    proc.kill()
                reader.join()
            if not chunks or len(chunks[0]) > limit:
                raise _Limit
            if missing and proc.returncode == 1:
                return b""
            if proc.returncode:
                raise _Unavailable
            return chunks[0]
    return run


def _names(git):
    data = git("ls-files", "-t", "-z", "--cached", "--others", "--exclude-standard")
    entries = {}
    for line in data.split(b"\0"):
        if not line or line.endswith(b"/"):
            continue
        try:
            name = line[2:].decode()
        except UnicodeError:
            continue
        entries[name] = line[:1]
    return entries


def _tree(git):
    commit = git("rev-parse", "--verify", "--quiet", "HEAD", missing=True).strip()
    branch = git("symbolic-ref", "-q", "--short", "HEAD", missing=True).decode().strip()
    base = {}
    if not commit and branch:
        return branch, base
    if not _ID.fullmatch(commit):
        raise _Unavailable
    for item in git("ls-tree", "-rzl", commit.decode()).split(b"\0"):
        if not item:
            continue
        meta, sep, name = item.partition(b"\t")
        mode, kind, oid, size = meta.split()
        if kind != b"blob" or not sep or not _ID.fullmatch(oid):
            continue
        base[name.decode()] = (mode.decode(), oid, int(size))
    return branch or "HEAD · "+commit[:8].decode(), base


def _read_blobs(git, sizes):
    if not sizes:
        return {}
    raw = git("cat-file", "--batch", data=b"".join(oid+b"\n" for oid in sizes),
              limit=_MAX_BLOBS + 128 * _MAX_FILES)
    blobs, pos = {}, 0
    for oid, size in sizes.items():
        header = oid + b" blob " + str(size).encode() + b"\n"
        if not raw.startswith(header, pos):
            raise _Unavailable
        pos += len(header)
        blobs[oid] = raw[pos:pos+size]
        pos += size + 1
    return blobs


def _review_matcher(git, paths):
    # Keep the HEAD review and index review on the same conversion rules.
    # gitview itself uses the low-level Git readers in this module.
    from ..git.gitview import _attributes, _auto_eol, _clean, _config, _matches, _matches_clean

    cfg, attrs, end = None, {}, 0

    def compare(i, body, oid):
        nonlocal cfg, attrs, end
        if b"\r\n" not in body or b"\0" in body:
            return _matches(body, oid), body
        if cfg is None:
            cfg = _config(git)
        if i >= end:
            stop = min(i + _MAX_FILES, _MAX_PATHS)
            attrs = _attributes(git, [p for p in paths[i:stop] if _allowed(p)])
            end = stop
        rules = attrs.get(paths[i], {})
        clean, _ = _clean(body, rules, cfg)
        # Use the forced LF representation so an EOL-only change gets a note.
        return _matches_clean(body, clean, rules, oid), body if _auto_eol(rules) else clean

    return compare


def _label(text):
    return text if text.isprintable() and '"' not in text else json.dumps(text, ensure_ascii=False)


def _patch(file, before, after, old_mode, new_mode, room):
    if b"\0" in before or b"\0" in after:
        file["binary"] = True
        return
    if _KEY.search(before) or _KEY.search(after):
        file["truncated"] = True
        return
    try:
        a, b = (s.decode("utf-8").replace("\r\n", "\n").splitlines(keepends=True)
                for s in (before, after))
    except UnicodeError:
        file["binary"] = True
        return
    if len(a) + len(b) > _MAX_LINES or room <= 0:
        file["truncated"] = True
        return
    if file["status"] == "M" and a == b and before != after:
        file["note"] = "换行符已改变"
    src, dst = (_label(side+"/"+file["path"]) for side in ("a", "b"))
    lines = [f"diff --git {src} {dst}\n"]
    if file["status"] == "A":
        src = "/dev/null"
        lines.append(f"new file mode {new_mode}\n")
    elif file["status"] == "D":
        dst = "/dev/null"
        lines.append(f"deleted file mode {old_mode}\n")
    elif old_mode != new_mode:
        lines.append(f"old mode {old_mode}\nnew mode {new_mode}\n")
    room = min(room, _MAX_FILE_PATCH) - sum(len(t.encode()) for t in lines)
    for idx, line in enumerate(difflib.unified_diff(a, b, fromfile=src, tofile=dst)):
        if idx > 1:
            file["additions"] += int(line.startswith("+"))
            file["deletions"] += int(line.startswith("-"))
        if not line.endswith("\n"):
            line += "\n\\ No newline at end of file\n"
        room -= len(line.encode())
        if room < 0:
            file["truncated"] = True
        else:
            lines.append(line)
    file["patch"] = "".join(lines)


def review(cwd: str) -> dict:
    """Compare HEAD directly to on-disk contents, counting staged changes once."""
    out = dict(available=False, branch="", files=[], truncated=False)
    try:
        deadline = time.monotonic()+6
        root = _root(cwd)
        git = _git(root, 6)
        branch, base = _tree(git)
        names = _names(git)
    except _Limit:
        out["truncated"] = True
        return out
    except (OSError, ValueError, _Unavailable):
        return out
    out.update(available=True, branch=branch)
    pending, sizes = [], {}
    budget, blob_left = _MAX_READ, _MAX_BLOBS
    paths = sorted(base.keys() | names.keys())
    compare = _review_matcher(git, paths)
    for i, name in enumerate(paths):
        if (i >= _MAX_PATHS or len(out['files']) >= _MAX_FILES
                or time.monotonic() >= deadline):
            out["truncated"] = True
            break
        if not _allowed(name) or names.get(name) == b"S":
            continue
        mode, oid, size = base.get(name, (None, None, 0))
        if mode == "120000":
            continue
        try:
            file = _regular(root, name) if name in names else None
        except (OSError, _Unavailable):
            continue
        if not file and not oid:
            continue
        new_mode, body, skipped = None, b"", False
        if file:
            st = file[1]
            new_mode = ("100755" if st.st_mode & stat.S_IXUSR else "100644")
            if os.name == "nt":
                new_mode = mode or "100644"
            if st.st_size > min(budget, 8 << 20):
                out["truncated"] = skipped = True
                if oid and size == st.st_size and mode == new_mode:
                    continue  # cannot prove a change without reading this file
            else:
                budget -= st.st_size
                try:
                    body = _read(file, st.st_size)
                    if oid and mode == new_mode:
                        same, body = compare(i, body, oid)
                        if same:
                            continue
                except (OSError, ValueError, _Unavailable):
                    out["truncated"] = True
                    continue
        status = "A" if not oid else "M" if file else "D"
        info = dict(path=name, status=status, patch="", additions=0,
                    deletions=0, binary=False, truncated=False)
        out["files"].append(info)
        if skipped or len(body) > _MAX_TEXT or size > _MAX_TEXT or size > blob_left:
            info["truncated"] = out["truncated"] = True
            continue
        if oid and oid not in sizes:
            sizes[oid] = size
            blob_left -= size
        pending.append((info, oid, body, mode, new_mode))
    try:
        blobs = _read_blobs(git, sizes)
    except (OSError, _Unavailable):
        blobs = {}
        out["truncated"] = True
    room = _MAX_PATCH
    for info, oid, body, mode, new_mode in pending:
        if time.monotonic() >= deadline or (oid and oid not in blobs):
            info["truncated"] = out["truncated"] = True
            continue
        _patch(info, blobs.get(oid,b""), body, mode, new_mode, room)
        out["truncated"] |= info["truncated"]
        room -= len(info["patch"].encode())
    return out


def _ignore_rules(parent):
    """Use positive ignore rules in plain folders not yet initialized as Git."""
    try:
        f = _regular(parent, ".gitignore")
        if not f:
            return []
        patterns = _read(f, 32 * 1024).decode("utf-8-sig").splitlines()
    except (OSError, UnicodeError, _Unavailable):
        raise _Unavailable from None
    if len(patterns) > 512:
        raise _Unavailable
    return [(parent, p.strip("/")) for p in patterns if p and p[0] not in "#!"]


def _ignored(path, rules):
    for directory, pattern in rules:
        name = path.relative_to(directory).as_posix() if "/" in pattern else path.name
        if fnmatch.fnmatchcase(name, pattern):
            return True
    return False


def _walk(root, deadline):
    todo, count = [(root, [])], 0
    while todo:
        parent, rules = todo.pop()
        try:
            if _linked(parent.lstat()) or (parent / ".git").exists():
                continue
            rules = rules + _ignore_rules(parent)
            with os.scandir(parent) as stream:
                for entry in stream:
                    count += 1
                    if count > _MAX_PATHS or time.monotonic() >= deadline:
                        return
                    p = parent / entry.name
                    rel = p.relative_to(root).as_posix()
                    if not _allowed(rel, mention=True) or _ignored(p, rules):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if _linked(st):
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        todo.append((p, rules))
                    elif stat.S_ISREG(st.st_mode) and st.st_nlink <= 1:
                        yield rel
        except (OSError, _Unavailable):
            continue


def _score(path, q):
    p = path.casefold()
    base = p.rsplit("/",1)[-1]
    if not q or base == q:
        return 0
    if base.startswith(q):
        return 1
    if q in base:
        return 2
    if q in p:
        return 3
    chars = iter(p)
    return 4 if all(c in chars for c in q) else None


def suggest(cwd: str, query: str) -> list[str]:
    if not isinstance(query, str) or len(query) > 256:
        return []
    q = query.strip().removeprefix("@").replace("\\", "/").casefold()
    ranked = []
    try:
        deadline = time.monotonic()+2.5
        root = _root(cwd)
        repo = os.path.lexists(root / ".git")
        paths = _names(_git(root, 2.5)) if repo else _walk(root, deadline)
        for i, path in enumerate(paths):
            if i >= _MAX_PATHS or time.monotonic() >= deadline:
                break
            if not _allowed(path, mention=True):
                continue
            rank = _score(path, q)
            if rank is not None:
                ranked.append((rank, path.count("/"), len(path), path.casefold(), path))
        result = []
        for *_, path in sorted(ranked):
            if len(result) == 32 or time.monotonic() >= deadline:
                break
            try:
                if _regular(root, path):
                    result.append(path)
            except (OSError, _Unavailable):
                continue
        return result
    except (OSError, ValueError, _Unavailable):
        return []


def visible_artifact(cwd: str, path: str):
    """Select one visible regular file. Readers must still pin the descriptor."""
    try:
        if not isinstance(path, str) or not _allowed(path, mention=True):
            raise _Unavailable
        root = _root(cwd)
        file = _regular(root, path)
        if not file:
            raise _Unavailable
        if os.path.lexists(root / ".git"):
            git = _git(root, 3)
            # A literal pathspec includes tracked files and unignored new files.
            listed = git("--literal-pathspecs", "ls-files", "-z", "--cached",
                         "--others", "--exclude-standard", "--", path)
            if path.encode() not in listed.split(b"\0"):
                raise _Unavailable
        else:
            parent, rules = root, []
            for part in path.split("/"):
                if os.path.lexists(parent / ".git"):
                    raise _Unavailable
                rules.extend(_ignore_rules(parent))
                parent /= part
                if _ignored(parent, rules):
                    raise _Unavailable
        return file
    except (OSError, ValueError, _Unavailable):
        raise ValueError("文件不存在、无法访问或超过 24 MB") from None


def read_artifact(cwd: str, path: str) -> bytes:
    """Return a visible project file only. All errors share a public message."""
    try:
        payload = _read(visible_artifact(cwd, path), 24 << 20)
        if _KEY.search(payload):
            raise _Unavailable
        return payload
    except (OSError, ValueError, _Unavailable):
        raise ValueError("文件不存在、无法访问或超过 24 MB") from None
