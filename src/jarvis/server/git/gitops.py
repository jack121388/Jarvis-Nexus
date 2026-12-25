"""Local Git operations against the exact index and file versions reviewed in Jarvis."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import threading

from ..projects import workspace
from .gitview import snapshot
from .hunks import hunk_count, select_hunk

_LOCKS = [threading.Lock() for _ in range(64)]
_DIGEST = re.compile(r"[0-9a-f]{64}")
_STALE = "文件、分支或暂存区已变化，请查看新差异后再试。"


class GitConflict(ValueError):
    """A stale request or an already locked index. Never retry automatically."""


def _require(condition, message="无效的 Git 请求"):
    if not condition:
        raise ValueError(message)


def describe(cwd):
    view = snapshot(cwd)
    status = view.public
    for group, action in (("unstaged", "stage"), ("staged", "unstage")):
        for item in status.get(group, ()):
            pair = view.pairs.get((action, item["path"]))
            item["hunks"] = (hunk_count(pair, item["patch"]) if pair and item.get("allowed") and
                             not item.get("truncated") and not item.get("binary") else 0)
    return status


def _validate(req):
    _require(isinstance(req, dict))
    act = req.get("action")
    _require(act in ("stage", "unstage", "commit", "init"))
    if act == "init":
        _require(set(req) == {"action", "project"})
        return act
    _require(isinstance(req.get("version"), str) and _DIGEST.fullmatch(req["version"]))
    if act == "commit":
        _require(set(req) == {"action", "project", "version", "message"})
        msg = req["message"]
        _require(isinstance(msg, str) and msg.strip() and len(msg) <= 8000 and
                 all(ch in "\t\r\n" or ord(ch) >= 32 for ch in msg), "请填写有效的提交说明（最多 8000 字）。")
    else:
        _require(set(req) == {"action", "project", "version", "files"})
        items = req["files"]
        _require(isinstance(items, list) and 0 < len(items) <= workspace._MAX_FILES)
        seen = set()
        for item in items:
            _require(isinstance(item, dict) and set(item) in
                     ({"path", "version"}, {"path", "version", "hunk"}))
            path = item["path"]
            _require(isinstance(path, str) and path.isprintable() and workspace._allowed(path) and path not in seen)
            seen.add(path)
            _require(isinstance(item["version"], str) and _DIGEST.fullmatch(item["version"]))
            chunk = item.get("hunk")
            _require(chunk is None or (type(chunk) is int and chunk >= 0))
    return act


def _init(root):
    if os.path.lexists(root / ".git"):
        raise GitConflict("此项目已存在仓库，请刷新。")
    _require(snapshot(str(root)).public.get("canInit"), "此项目无法初始化 Git。")
    # Prepare an empty repository next to the project. Publish only its .git
    # directory; the initial branch has no commits, index or tracked files.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    executable = shutil.which("git")
    _require(executable, "找不到 Git。")
    with tempfile.TemporaryDirectory(prefix=".jarvis-init-", dir=root.parent) as tmp:
        subprocess.run([executable, "init", "--template=", "-q", "--initial-branch=main", tmp],
                       cwd=tmp, env=env, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=8)
        if os.path.lexists(root / ".git") or workspace._root(root) != root:
            raise GitConflict(_STALE)
        os.rename(Path(tmp) / ".git", root / ".git")
    return {"ok": True}


def _read_index(repo):
    if not os.path.lexists(repo / "index"):
        return None
    file = workspace._regular(repo, "index")
    _require(file and file[1].st_size <= 32 << 20, "无法读取这个索引。")
    return workspace._read(file, 32 << 20)


@contextmanager
def _locked_index(repo):
    lock = repo / "index.lock"
    try:
        stream = lock.open("xb")
    except FileExistsError:
        raise GitConflict("Git 索引正在使用中，请稍后刷新再试。") from None
    own = os.fstat(stream.fileno())
    try:
        with stream:
            yield stream, own
    finally:
        try:
            if os.path.samestat(own, lock.lstat()):
                lock.unlink()
        except FileNotFoundError:
            pass


def _check_publish(root, repo, own, original, git, status):
    if (workspace._root(root) != root or workspace._root(repo) != repo or
            not os.path.samestat(own, (repo / "index.lock").lstat()) or _read_index(repo) != original):
        raise GitConflict(_STALE)
    ref = git("symbolic-ref", "-q", "HEAD", missing=True).decode().strip()
    head = git("rev-parse", "--verify", "--quiet", "HEAD", missing=True).decode().strip()
    if ref != status["ref"] or head != status["head"]:
        raise GitConflict(_STALE)


def _edits(view, req):
    act = req["action"]
    files = {entry["path"]: entry for entry in view.public["unstaged" if act == "stage" else "staged"]}
    updates = {}
    for item in req["files"]:
        path = item["path"]
        entry = files.get(path)
        if not entry or entry["version"] != item["version"]:
            raise GitConflict(_STALE)
        pair = view.pairs.get((act, path))
        _require(entry.get("allowed") and pair and not entry.get("truncated"),
                 entry.get("reason") or "此文件无法在这里操作。")
        if item.get("hunk") is not None:
            _require(not entry.get("binary"))
            updates[path] = select_hunk(pair, entry["patch"], item["hunk"], reverse=act == "unstage")
        else:
            updates[path] = pair[2:] if act == "stage" else pair[:2]
    return updates


def _update(git, updates, zeros):
    selected = {path.encode() for path in updates}

    def unselected():
        rows = git("ls-files", "--stage", "-z", limit=workspace._LIST_BYTES * 2)
        return [row for row in rows.split(b"\0") if row and row.partition(b"\t")[2] not in selected]

    preserved = unselected()
    removals, changes = [], []
    for path, (mode, body) in updates.items():
        name = path.encode() + b"\0"
        if mode is None:
            removals.append(b"0 " + zeros + b"\t" + name)
        else:
            _require(mode in ("100644", "100755"))
            oid = git("hash-object", "-w", "--stdin", "--no-filters", data=body).strip()
            _require(workspace._ID.fullmatch(oid))
            changes.append(mode.encode() + b" " + oid + b"\t" + name)
    # Explicit index-info records never interpret a path as a pathspec, option
    # or glob. Removals first also handles file/directory replacements.
    git("update-index", "-z", "--index-info", data=b"".join(removals + changes))
    # Git can implicitly remove an ancestor file or every indexed child when
    # a directory changes into a file (or vice versa). Never publish that
    # private index unless the removals were also explicitly selected.
    if unselected() != preserved:
        raise GitConflict("此操作会移除其他暂存项，请先处理同名文件或目录。")


def _write(root, req, act):
    repo = root / ".git"
    workspace._git(root, 2)  # reject gitfiles, redirected metadata and non-repos before locking
    with _locked_index(repo) as (lock, own), tempfile.TemporaryDirectory(
            dir=repo, prefix="jarvis-index-") as tmp:
        original = _read_index(repo)
        view = snapshot(str(root))
        s = view.public
        if not s["available"] or s["version"] != req["version"]:
            raise GitConflict(_STALE)
        _require(not s["blocked"], s["blocked"])
        index = Path(tmp) / "index"
        if original is not None:
            index.write_bytes(original)
        identity = (s["name"], s["email"]) if act == "commit" else None
        git = workspace._git(root, 12, private_index=index, identity=identity)
        fmt = git("rev-parse", "--show-object-format").strip()
        _require(fmt in (b"sha1", b"sha256"))
        zeros = b"0" * (40 if fmt == b"sha1" else 64)
        if act == "commit":
            _require(s["canCommit"] and s["staged"], s["commitBlock"] or "没有已暂存的文件。")
            _require(s["ref"].startswith("refs/heads/"), "请先切换到本地分支。")
            _require(all(isinstance(v, str) and v and v.isprintable() and not re.search(r"[<>]", v)
                         for v in identity), "仓库提交身份无效。")
            tree = git("write-tree").strip()
            _require(workspace._ID.fullmatch(tree))
            parents = ["-p", s["head"]] if s["head"] else []
            message = req["message"].strip().replace("\r\n", "\n").replace("\r", "\n") + "\n"
            oid = git("commit-tree", tree.decode(), *parents, "-F", "-", data=message.encode()).strip()
            _require(workspace._ID.fullmatch(oid))
            _check_publish(root, repo, own, original, git, s)
            try:
                git("update-ref", "--no-deref", "-m", "commit: Jarvis", s["ref"], oid.decode(),
                    s["head"] or zeros.decode())
            except workspace._Unavailable:
                raise GitConflict("未能确认分支更新，请刷新并检查提交历史。") from None
            return {"ok": True, "commit": oid.decode()}
        edits = _edits(view, req)
        _update(git, edits, zeros)
        result = _read_index(index.parent)
        _require(result is not None)
        lock.write(result)
        lock.flush()
        if original is not None and hasattr(os, "fchmod"):
            os.fchmod(lock.fileno(), stat.S_IMODE((repo / "index").stat().st_mode) & 0o777)
        os.fsync(lock.fileno())
        _check_publish(root, repo, own, original, git, s)
        lock.close()
        os.replace(repo / "index.lock", repo / "index")
        return {"ok": True}


def apply(cwd, req):
    action = _validate(req)
    try:
        root = workspace._root(cwd)
        with _LOCKS[hash(root) % len(_LOCKS)]:
            return _init(root) if action == "init" else _write(root, req, action)
    except (workspace._Unavailable, OSError, subprocess.SubprocessError):
        raise ValueError("Git 操作无法完成，请刷新检查仓库和文件状态。") from None
