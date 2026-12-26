"""Read HEAD, index and disk separately for the project review panel.

Only Git plumbing that reads names, object bytes, attributes or configuration is
used. No status/diff invocation (these can start repository-specific filters).
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import time
from dataclasses import dataclass, field
from itertools import islice

from ..projects import workspace as ws


@dataclass
class Snapshot:
    public: dict
    # Only for the local writer, never part of an HTTP response.
    pairs: dict = field(default_factory=dict)


def _digest(*parts):
    result = hashlib.sha256()
    for part in parts:
        if not isinstance(part, bytes):
            part = (part or "").encode()
        result.update(len(part).to_bytes(8, "big"))
        result.update(part)
    return result.hexdigest()


def _blank():
    return Snapshot(dict(available=False, canInit=False, branch="", ref="", head="",
                         version=_digest("unavailable"), staged=[], unstaged=[],
                         truncated=False, blocked="", commitBlock="", canCommit=False,
                         name="Jarvis", email="jarvis@localhost"))


def _visible(path):
    return path.isprintable() and ws._allowed(path) and not ws._KEY.search(path.encode())


def _config(git):
    # --local excludes the service account and our command-line Git overrides.
    raw = git("config", "--local", "--no-includes", "--null", "--get-regexp",
              r"^(user\.(name|email)|commit\.gpgsign|include(if)?\.|"
              r"extensions\.|core\.(hookspath|filemode|autocrlf|safecrlf|eol|bare|"
              r"sparsecheckout|splitindex|attributesfile|worktree))", missing=True, limit=65536)
    return {k.decode().lower(): v.decode() if sep else "true"
            for entry in raw.split(b"\0") if entry
            for k, sep, v in [entry.partition(b"\n")]}


def _enabled(cfg, key):
    return cfg.get(key, "").lower() not in ("", "0", "no", "false", "off")


def _guards(repo, out, cfg, git):
    for key in ("name", "email"):
        value = cfg.get("user."+key, "").strip()
        if (0 < len(value) <= 200 and value.isprintable() and not re.search(r"[<>]", value)
                and not ws._KEY.search(value.encode())):
            out[key] = value
    if not out["ref"].startswith("refs/heads/"):
        out["blocked"] = "当前未检出本地分支，请先切换到分支"
    elif (next(repo.glob("sharedindex.*"), None) is not None
          and git("rev-parse", "--shared-index-path").strip()):
        out["blocked"] = "此仓库使用拆分索引，请在终端操作"
    elif any(os.path.lexists(repo / name) for name in (
            "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply",
            "rebase-merge", "sequencer", "BISECT_LOG", "AUTO_MERGE")):
        out["blocked"] = "正在合并、变基或执行其他 Git 操作，请先在终端完成"
    elif (any(_enabled(cfg, k) for k in ("core.bare", "core.sparsecheckout",
                                        "core.splitindex", "extensions.worktreeconfig"))
          or "core.worktree" in cfg or any(k.startswith(("include.", "includeif.")) for k in cfg)):
        out["blocked"] = "此仓库使用特殊工作树、索引或外部配置，请在终端操作"
    elif "core.attributesfile" in cfg:
        out["blocked"] = "仓库使用外部 Git 属性，请在终端操作"
    if out["ref"].startswith("refs/heads/"):
        for base in (repo, repo / "logs"):
            p = base
            for part in ("", *out["ref"].split("/")):
                p = p / part
                if not os.path.lexists(p):
                    break
                if ws._linked(p.lstat()):
                    out["blocked"] = "分支或日志路径已重定向，请在终端检查"
                    break
    hooks = repo / "hooks"
    if os.path.lexists(hooks) and ws._linked(hooks.lstat()):
        out["blocked"] = "Git 钩子目录已重定向，请在终端操作"
    elif os.access(hooks / "post-index-change", os.X_OK):
        out["blocked"] = "仓库配置了索引钩子，请在终端操作"
    elif "core.hookspath" in cfg or any(os.access(hooks / f, os.X_OK) for f in (
            "pre-commit", "prepare-commit-msg", "commit-msg", "post-commit",
            "reference-transaction")):
        out["commitBlock"] = "仓库配置了 Git 钩子，请在终端提交以运行钩子"
    elif _enabled(cfg, "commit.gpgsign"):
        out["commitBlock"] = "仓库要求签名，请在终端提交"


def _head(git):
    ref = git("symbolic-ref", "--quiet", "HEAD", missing=True).strip().decode()
    head = git("rev-parse", "--verify", "--quiet", "HEAD", missing=True).strip()
    if not (ws._ID.fullmatch(head) or (not head and ref)):
        raise ws._Unavailable
    return ref, head.decode()


def _base(git, head):
    # A deleted gitlink is also a staged change. Do not silently skip it.
    base = {}
    if head:
        for line in git("ls-tree", "-rz", head).split(b"\0"):
            if not line:
                continue
            meta, sep, path = line.partition(b"\t")
            mode, kind, oid = meta.split()
            if not sep or not ws._ID.fullmatch(oid):
                raise ws._Unavailable
            base[path.decode(errors="surrogateescape")] = (mode.decode(), oid)
    return base


_STATS = re.compile(rb"(?:[^\n]*\n){4}  size: \d+\tflags: ([0-9a-fA-F]+)\n")


def _index(git, out):
    raw = git("ls-files", "-v", "--stage", "--debug", "-z", limit=ws._LIST_BYTES*2)
    entries, special, signatures = {}, set(), []
    at = 0
    while at < len(raw):
        # A path can include tabs and newlines. Only NUL ends a path.
        end = raw.index(b"\0", at)
        row = raw[at:end]
        stats = _STATS.match(raw, end+1)
        if not stats:
            raise ws._Unavailable
        at = stats.end()
        flags = int(stats[1], 16)
        prefix, sep, name = row.partition(b"\t")
        tag, mode, oid, stage = prefix.split()
        if not sep or not ws._ID.fullmatch(oid):
            raise ws._Unavailable
        path = name.decode(errors="surrogateescape")
        # Include logical index flags, never ctime/mtime or filesystem ids.
        signatures.extend((row, stats[1]))
        if stage != b"0":
            out["blocked"] = "存在未解决的合并冲突，请先在终端解决"
            special.add(path)
        elif tag != b"H" or flags & 0x60008000:
            out["blocked"] = out.get("blocked") or "索引含意向添加或跳过检查的文件，请在终端操作"
            special.add(path)
        else:
            entries[path] = (mode.decode(), oid)
    return entries, special, b"\0".join(signatures)


def _matches(body, oid):
    algorithm = "sha1" if len(oid) == 40 else "sha256"
    h = hashlib.new(algorithm, usedforsecurity=False)
    h.update(b"blob %d\0" % len(body))
    h.update(body)
    return h.hexdigest().encode() == oid


def _attributes(git, names):
    if not names:
        return {}
    tokens = git("check-attr", "--stdin", "-z", "--all",
                 data=b"".join(n.encode()+b"\0" for n in names)).split(b"\0")
    if tokens.pop() or len(tokens) % 3:
        raise ws._Unavailable
    attrs = {}
    for i in range(0, len(tokens), 3):
        path, key, val = tokens[i:i+3]
        attrs.setdefault(path.decode(), {})[key] = val
    return attrs


def _checkout_eol(attrs, cfg):
    """Resolve Git's checkout rule without invoking a repository filter."""
    if attrs.get(b"text") == b"unset":
        return None
    eol = attrs.get(b"eol")
    if eol in (b"lf", b"crlf"):
        return b"\n" if eol == b"lf" else b"\r\n"
    if _enabled(cfg, "core.autocrlf"):
        return b"\n" if cfg["core.autocrlf"].lower() == "input" else b"\r\n"
    if attrs.get(b"text") in (b"set", b"auto"):
        native = b"\r\n" if os.name == "nt" else b"\n"
        return {"crlf": b"\r\n", "lf": b"\n"}.get(cfg.get("core.eol", "").lower(), native)
    return None


_AUTO_CONTROLS = bytes(i for i in range(32) if i not in (8, 9, 10, 12, 13, 27)) + b"\x7f"


def _auto_binary(normalized):
    # Automatic text conversion leaves bare CR and control-heavy content
    # alone. Count bytes, ignoring LF and a single DOS end-of-file marker.
    if b"\r" in normalized:
        return True
    count = len(normalized) - len(normalized.translate(None, _AUTO_CONTROLS))
    if not count:
        return False
    printable = len(normalized) - count - normalized.count(b"\n")
    if normalized.endswith(b"\x1a"):
        count -= 1
    return count * 128 > printable


def _clean(body, attrs, cfg):
    if (b"filter" in attrs or b"working-tree-encoding" in attrs or
            attrs.get(b"ident", b"unset") != b"unset" or b"crlf" in attrs):
        return body, _CONVERSION
    ending = _checkout_eol(attrs, cfg)
    if ending and b"\0" not in body:
        normalized = body.replace(b"\r\n", b"\n")
        if _auto_eol(attrs) and _auto_binary(normalized):
            return body, ""
        # Our writer stages the reviewed bytes with --no-filters. Enforce the
        # repository's safecrlf policy here, including LF-only inputs on a
        # CRLF checkout. Keep the diff visible even when staging is blocked.
        if (_enabled(cfg, "core.safecrlf") and cfg["core.safecrlf"].lower() != "warn"
                and normalized.replace(b"\n", ending) != body):
            return normalized, _CONVERSION
        return normalized, ""
    return body, ""


def _auto_eol(attrs):
    return attrs.get(b"text") == b"auto" or (
        attrs.get(b"text") != b"set" and attrs.get(b"eol") not in (b"lf", b"crlf"))


def _matches_clean(raw, clean, rules, oid):
    # Only automatic conversion may retain CRLF already stored in the blob.
    return _matches(clean, oid) or (clean != raw and _auto_eol(rules) and _matches(raw, oid))


def _objects(git, ids):
    if not ids:
        return {}
    rows = git("cat-file", "--batch-check", data=b"".join(oid+b"\n" for oid in ids)).splitlines()
    if len(rows) != len(ids):
        raise ws._Unavailable
    wanted, left = {}, ws._MAX_BLOBS
    for oid, line in zip(ids, rows):
        fields = line.split()
        if len(fields) != 3 or fields[:2] != [oid, b"blob"]:
            continue
        size = int(fields[2])
        if 0 <= size <= min(left, ws._MAX_TEXT):
            wanted[oid] = size
            left -= size
    return ws._read_blobs(git, wanted)


_PLAIN = {"100644", "100755"}
_MISSING = (None, None)
_CONVERSION = "此文件使用 Git 转换规则，请在终端暂存"


def _candidates(git, root, index, special, out, deadline, cfg):
    budget = ws._MAX_READ
    names = ws._names(git)
    for i, path in enumerate(sorted(index.keys() | names.keys())):
        if i >= ws._MAX_PATHS or time.monotonic() >= deadline:
            out["truncated"] = True
            break
        if path in special or not _visible(path):
            continue
        old_mode, oid = index.get(path, _MISSING)
        if old_mode and old_mode not in _PLAIN:
            continue
        mode, body, reason = None, b"", ""
        try:
            item = ws._regular(root, path)
            if item is None and not old_mode:
                continue
            if item is not None:
                info = item[1]
                mode = old_mode or "100644"
                if os.name != "nt" and cfg.get("core.filemode", "true").lower() not in ("0", "false", "no", "off"):
                    mode = "100755" if info.st_mode & stat.S_IXUSR else "100644"
                if info.st_size > min(budget, 8 << 20):
                    out["truncated"] = True
                    if oid and old_mode == mode:
                        continue
                    reason = "文件过大，无法完整读取"
                else:
                    body = ws._read(item, info.st_size)
                    budget -= len(body)
                    # New text/eol attributes can change an otherwise identical CRLF blob.
                    if mode == old_mode and b"\r\n" not in body and _matches(body, oid):
                        continue
        except (OSError, ws._Unavailable):
            if not old_mode:
                continue
            mode, reason = old_mode, "文件不可读或已重定向"
        yield path, old_mode, oid, mode, body, reason


def _worktree(git, root, index, special, out, deadline, cfg):
    # A clean checkout may have thousands of files whose only difference
    # from the index is CRLF. Count changes after applying Git attributes.
    candidates = _candidates(git, root, index, special, out, deadline, cfg)
    shown = 0
    while pending := list(islice(candidates, ws._MAX_FILES)):
        attrs = _attributes(git, [p for p, _, _, mode, _, _ in pending if mode])
        for path, old_mode, oid, mode, raw, reason in pending:
            rules = attrs.get(path, {})
            body, rule = _clean(raw, rules, cfg)
            if not reason and mode == old_mode and _matches_clean(raw, body, rules, oid):
                continue
            if shown >= ws._MAX_FILES:
                out["truncated"] = True
                return
            shown += 1
            yield (path, old_mode, oid, mode, None, body, reason or rule, raw, _auto_eol(rules))


def _scan(root, result):
    out = result.public
    git = ws._git(root, 8)
    deadline = time.monotonic()+8
    cfg = _config(git)
    ref, head = _head(git)
    base = _base(git, head)
    index, special, signature = _index(git, out)
    branch = ref.removeprefix("refs/heads/") or "HEAD · "+head[:8]
    out.update(available=True, branch=branch, ref=ref, head=head)
    _guards(root / ".git", out, cfg, git)
    out["version"] = _digest(os.fsencode(root), ref, head, signature, out["name"], out["email"])
    staged = []
    for path in sorted(base.keys() | index.keys()):
        left, right = base.get(path, _MISSING), index.get(path, _MISSING)
        if left == right or path in special:
            continue
        if not _visible(path) or len(staged) >= ws._MAX_FILES:
            out["commitBlock"] = "暂存区包含未展示的改动，请先在终端检查"
            out["truncated"] = True
            continue
        staged.append((path, *left, *right, b"", "", b"", False))
    changes = list(_worktree(git, root, index, special, out, deadline, cfg))
    ids = dict.fromkeys(oid for _, m, a, n, b, *_ in staged + changes
                        for mode, oid in ((m, a), (n, b)) if oid and mode in _PLAIN)
    blobs = _objects(git, ids)
    room = ws._MAX_PATCH
    for action, changeset in (("unstage", staged), ("stage", changes)):
        group = out["staged" if action == "unstage" else "unstaged"]
        for path, m, a, n, b, disk, reason, raw, auto_eol in changeset:
            if time.monotonic() >= deadline:
                raise ws._Limit
            old = blobs.get(a, b"")
            new = blobs.get(b, b"") if b else disk
            # Like git add, automatic conversion leaves existing CRLF blobs
            # alone. Only explicit text/eol rules force their normalization.
            if auto_eol and new != raw and b"\r\n" in old:
                new = raw
                # Existing CRLF in the index suppressed the conversion. Other
                # unsupported attributes always return raw bytes from _clean.
                if reason == _CONVERSION:
                    reason = ""
            status = "A" if not m else "D" if not n else "M"
            file = dict(path=path, status=status, patch="", additions=0, deletions=0,
                        binary=False, truncated=False, allowed=False, reason="",
                        version=_digest(action, path, m, a, n, b, old, new, raw))
            group.append(file)
            if (m and m not in _PLAIN) or (n and n not in _PLAIN):
                reason = "符号链接或子模块，请在终端操作"
                file["truncated"] = True
            elif (a and a not in blobs) or (b and b not in blobs) or len(new) > ws._MAX_TEXT:
                reason = "文件过大或对象不可读，无法完整预览"
                file["truncated"] = True
            elif reason and reason != _CONVERSION:
                file["truncated"] = True
            else:
                ws._patch(file, old, new, m, n, room)
                room -= len(file["patch"].encode())
                notes = []
                if status == "M" and m != n:
                    notes.append("文件模式由 "+m+" 变为 "+n)
                if action == "stage" and new != raw:
                    notes.append("Git 将换行符规范为 LF")
                elif status == "M" and (b"\r\n" in old) != (b"\r\n" in new):
                    notes.append("换行符已改变")
                if notes:
                    file["note"] = " · ".join(notes)
            if file["truncated"]:
                out["truncated"] = True
                reason = reason or "内容过大或含敏感信息，无法完整预览"
            if file["binary"] and action == "stage":
                reason = "二进制文件请在终端暂存"
            if action == "unstage" and (file["truncated"] or file["binary"]):
                out["commitBlock"] = "暂存区包含无法完整预览的内容，请先在终端检查"
            file["reason"] = out["blocked"] or reason
            file["allowed"] = not file["reason"]
            if file["allowed"]:
                result.pairs[action, path] = (m, old, n, new)
    if _head(git) != (ref, head) or _index(git, {})[2] != signature:
        raise ws._Unavailable
    out["commitBlock"] = out["blocked"] or out["commitBlock"]
    out["canCommit"] = bool(out["staged"] and not out["commitBlock"])


def snapshot(cwd):
    result = _blank()
    out = result.public
    try:
        root = ws._root(cwd)
        if not shutil.which("git"):
            out["blocked"] = "服务器未安装 Git"
        elif not os.path.lexists(root / ".git"):
            if ((root / "HEAD").is_file() and (root / "objects").is_dir() and (root / "refs").is_dir()):
                out["blocked"] = "裸仓库没有可编辑的工作区"
            elif os.access(root, os.W_OK | os.X_OK):
                out["canInit"] = True
                out["version"] = _digest("plain", os.fsencode(root))
            else:
                out["blocked"] = "当前项目目录不可写"
        else:
            _scan(root, result)
        return result
    except (OSError, ValueError, ws._Unavailable) as exc:
        result = _blank()
        out = result.public
        out["truncated"] = isinstance(exc, ws._Limit)
        out["blocked"] = "仓库过大或读取超时，请在终端检查" if out["truncated"] else "暂时无法读取此仓库，请刷新或在终端检查"
        return result
