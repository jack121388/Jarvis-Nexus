"""Compare a public commit to local recipe inputs without extracting or running it."""
from __future__ import annotations

from collections import deque
from contextlib import closing, contextmanager
import hashlib
import http.client
import json
import re
import ssl
import stat
import struct
import tempfile
import threading
import time
import unicodedata
import zipfile
import zlib

from ...resources import _recipe_sources as sources, protocol
from . import _github_archive as sparse, _trigger_github as github


_REVISION = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_DOWNLOAD = sparse.SPOOL
_EXPANDED = 64 << 20
_ENTRIES = sparse.ENTRIES
_LARGE_SLOTS = threading.BoundedSemaphore(2)
_LARGE_STARTS = deque()
_LARGE_LOCK = threading.Lock()
_LIMIT = "github_fetch_limited"
_INVALID = "github_source_invalid"
_UNAVAILABLE = "github_fetch_unavailable"


class Failure(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _valid(condition):
    if not condition:
        raise Failure(_INVALID)


@contextmanager
def _budget(large):
    """Additional per-service admission limits never consume ordinary slots."""
    if not large:
        yield
        return
    if not _LARGE_SLOTS.acquire(blocking=False):
        raise Failure("github_archive_busy")
    try:
        with _LARGE_LOCK:
            now = time.monotonic()
            while _LARGE_STARTS and _LARGE_STARTS[0] <= now - 3600:
                _LARGE_STARTS.popleft()
            if len(_LARGE_STARTS) >= 8:
                raise Failure("github_archive_budget")
            _LARGE_STARTS.append(now)
        yield
    finally:
        _LARGE_SLOTS.release()


def _limit(stream, size=0, *, expanded=False):
    large = isinstance(stream, sparse.Archive)
    normal, maximum = (_EXPANDED, sparse.EXPANDED) if expanded else (_DOWNLOAD, sparse.WIRE)
    if size > maximum:
        raise Failure("github_archive_limit")
    if not large and size > normal:
        raise Failure("github_archive_optin")
    return maximum if large else normal


def _download(repo, commit, stream, allowed, deadline):
    # An archive URL is never taken from a redirect, event, or API response.
    host = github._ARCHIVES
    path = "/" + repo + "/zip/" + commit
    github._check(allowed, deadline)
    github._reserve()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_default_certs()
    with closing(http.client.HTTPSConnection(host, timeout=4, context=context)) as client:
        client.auto_open = False
        client.sock = github._connect(context, allowed, deadline, archives=True)
        client.sock.settimeout(github._check(allowed, deadline))
        client.request("GET", path, headers={"Accept": "application/zip",
                                             "Accept-Encoding": "identity",
                                             "User-Agent": "Jarvis-Workflow",
                                             "Connection": "close"})
        client.sock.settimeout(github._check(allowed, deadline))
        with client.getresponse() as response:
            if response.status in (403, 429):
                raise Failure(_LIMIT)
            if response.status != 200:
                raise Failure(_UNAVAILABLE)
            _valid(response.getheader("Content-Encoding", "identity").lower() == "identity")
            length = response.getheader("Content-Length")
            if length is not None:
                _valid(re.fullmatch("[0-9]{1,9}", length) and int(length) > 0)
                _limit(stream, int(length))
            limit = _limit(stream)
            written = 0
            while True:
                github._check(allowed, deadline)
                data = response.read1(min(65536, limit + 1 - written))
                if not data:
                    break
                written += len(data)
                _limit(stream, written)
                if stream.write(data) != len(data):
                    raise Failure(_UNAVAILABLE)
            if not written or length is not None and written != int(length):
                raise Failure(_UNAVAILABLE)


def _directory(stream, commit):
    """Bound the directory before ZipFile allocates one object per entry."""
    length = stream.seek(0, 2)
    _valid(length >= 22)
    _limit(stream, length)
    stream.seek(max(0, length - 22 - len(commit)))
    tail = stream.read()
    start = tail.rfind(b"PK\x05\x06")
    _valid(start >= 0 and start + 22 <= len(tail))
    disk, index, local, count, size, offset, comment = struct.unpack_from("<4H2IH", tail, start + 4)
    _valid(not disk and not index and local == count and 0 < count <= _ENTRIES
           and size <= 4 << 20 and offset + size + 22 + comment == length
           and comment == len(tail) - start - 22 and tail[start + 22:] in (b"", commit.encode("ascii")))
    stream.seek(offset)
    for _ in range(count):
        header = stream.read(46)
        _valid(len(header) == 46 and header.startswith(b"PK\x01\x02"))
        fields = struct.unpack_from("<3H", header, 28)
        _valid(0 < fields[0] <= 1280 and stream.seek(sum(fields), 1) <= offset + size)
    _valid(stream.tell() == offset + size)
    return count


def _hash(archive, entry, check, capture=None):
    digest = hashlib.sha256()
    total = 0
    with archive.open(entry) as source:
        while True:
            check()
            data = source.read(65536)
            if not data:
                break
            total += len(data)
            _valid(total <= entry.file_size)
            digest.update(data)
            if capture is not None:
                capture.extend(data)
    _valid(total == entry.file_size)
    return digest.digest()


def _included(name, native):
    parts = name.split("/")[1:]
    return (bool(parts) and bool(parts[-1]) and not any(map(sources.omitted_name, parts))
            and sources.recipe_file(parts[-1], native))


def _manifest(stream, repo, commit, recipe, check, *, files=None):
    count = _directory(stream, commit)
    prefix = repo.split("/")[1].lower() + "-" + commit
    native = recipe.startswith("cmake-")
    seen, hashes = set(), []
    expanded = size = 0
    with zipfile.ZipFile(stream) as archive:
        _valid(len(archive.infolist()) == count and archive.comment in (b"", commit.encode("ascii")))
        if isinstance(stream, sparse.Archive):
            stream.check_index(archive)
        for entry in archive.infolist():
            check()
            expanded += entry.file_size
            _limit(stream, expanded, expanded=True)
            mode = stat.S_IFMT(entry.external_attr >> 16)
            folder = entry.is_dir()
            _valid(not entry.flag_bits & 1
                   and entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                   and mode in (0, stat.S_IFDIR if folder else stat.S_IFREG)
                   and (not folder or not entry.file_size))
            # Never pass an archive name to the filesystem, even for ignored files.
            name = entry.orig_filename
            _valid(name == entry.filename and name.isprintable() and "\\" not in name and ":" not in name)
            root, *parts = name.removesuffix("/").split("/")
            _valid(root.lower() == prefix and (folder or parts)
                   and len(parts) <= (24 if folder else 25)
                   and all(p not in ("", ".", "..") and len(p.encode()) <= 255 for p in parts))
            relative = "/".join(parts)
            key = unicodedata.normalize("NFC", relative.casefold())
            _valid(key not in seen and len(relative.encode()) <= 1024)
            seen.add(key)
            if not _included(name, native):
                continue
            size += entry.file_size
            _valid(len(hashes) < sources.MAX_FILES and entry.file_size <= 8 << 20
                   and size <= sources.MAX_BYTES)
            capture = bytearray() if files is not None else None
            hashes.append((relative, _hash(archive, entry, check, capture)))
            if files is not None:
                files.append((relative, bytes(capture)))
    _valid(hashes and (not native or any(name == "CMakeLists.txt" for name, _ in hashes)))
    python_tests = not native and any(name.rsplit("/", 1)[-1].startswith("test") for name, _ in hashes)
    return dict(digest=sources.source_digest(hashes), files=len(hashes), bytes=size, python_tests=python_tests)


def _fetch(repo, commit, recipe, allowed, *, files=None, large=False):
    _valid(type(large) is bool)
    deadline = time.monotonic() + (180 if large else 35)

    def check():
        github._check(allowed, deadline)

    try:
        check()
        # Only the compressed, anonymous file exists on disk. All files are
        # hashed as streams and the private directory is removed on every exit.
        with _budget(large), tempfile.TemporaryDirectory(prefix="jarvis-review-") as private:
            with tempfile.TemporaryFile(dir=private) as spool:
                stream = spool
                if large:
                    native = recipe.startswith("cmake-")
                    stream = sparse.Archive(spool, lambda name: _included(name, native))
                _download(repo, commit, stream, allowed, deadline)
                check()
                if large:
                    stream.finish()
                result = _manifest(stream, repo, commit, recipe, check, files=files)
                check()
                return result
    except sparse.TooLarge:
        raise Failure("github_archive_limit") from None
    except github.Unavailable as exc:
        if exc.code == "trigger_denied":
            raise protocol.ResourceError("denied") from None
        raise Failure(_LIMIT if exc.code == "trigger_rate_limit" else _UNAVAILABLE) from None
    except (OSError, http.client.HTTPException):
        raise Failure(_UNAVAILABLE) from None
    except (ValueError, OverflowError, EOFError, struct.error, zipfile.BadZipFile, zipfile.LargeZipFile,
            NotImplementedError, RuntimeError, zlib.error):
        raise Failure(_INVALID) from None


def review_files(repo, commit, recipe, snapshot, allowed, *, large=False):
    """Re-read a pinned revision only on request. Never write extracted paths."""
    try:
        github.validate(dict(repo=repo))
        _valid(type(commit) is str and _REVISION.fullmatch(commit)
               and recipe in sources.RECIPES and commit == snapshot["commit"])
        files = []
        actual = _fetch(repo, commit, recipe, allowed, files=files, large=large)
    except Failure as exc:
        if exc.code.startswith("github_archive_"):
            raise protocol.ResourceError(exc.code) from None
        code = {_LIMIT: "rate_limit", _INVALID: "invalid"}.get(exc.code, "unavailable")
        raise protocol.ResourceError(code) from None
    except (TypeError, ValueError, KeyError):
        raise protocol.ResourceError("invalid") from None
    if dict(actual, origin=snapshot["origin"], commit=commit) != snapshot:
        raise protocol.ResourceError("checksum")
    return tuple(sorted(files))


def _completed_source(ctx, origin, commit):
    """Build and test in one run can reuse the same *digest*, never a grant."""
    if not getattr(ctx, "run", ""):
        return None
    with ctx.store.lock:
        rows = ctx.repo.steps(ctx.run)
    for row in rows:
        if (row["action"] not in ("build", "test") or row["status"] != "completed"
                or row["reason"] != "recipe_ok"):
            continue
        saved = json.loads(row["checkpoint"]).get("snapshot")
        if type(saved) is dict and saved.get("origin") == origin and saved.get("commit") == commit:
            return saved
    return None


def for_step(ctx, saved, allowed):
    """Only scheduler-supplied event metadata can select the immutable source."""
    trigger, commit = getattr(ctx, "trigger", None), getattr(ctx, "github_revision", "")
    if (type(trigger) is not dict or trigger.get("kind") != "github"
            or type(commit) is not str or not _REVISION.fullmatch(commit)):
        raise Failure("github_event_required")
    try:
        event = github.validate(trigger)
    except ValueError:
        raise Failure("github_event_required") from None
    repo = event["repo"]
    recipe = ctx.step["params"]["recipe"]
    # Each recipe family has its own inclusion rules, shared by build and test.
    scope = (repo, event["branch"], recipe.partition("-")[0])
    origin = hashlib.sha256("\0".join(scope).encode("ascii")).hexdigest()
    if saved is None:
        saved = _completed_source(ctx, origin, commit)
    if saved is not None:
        # A damaged checkpoint must never authorize a fresh request or retry.
        if (type(saved) is not dict
                or saved.keys() != {"origin", "commit", "digest", "files", "bytes", "python_tests"}
                or saved["origin"] != origin or saved["commit"] != commit
                or not protocol.valid_binding(saved["digest"])
                or type(saved["python_tests"]) is not bool
                or type(saved["files"]) is not int or not 1 <= saved["files"] <= sources.MAX_FILES
                or type(saved["bytes"]) is not int or not 0 <= saved["bytes"] <= sources.MAX_BYTES):
            raise protocol.ResourceError("uncertain")
    else:
        if "large_archive" in trigger:
            _valid(trigger["large_archive"] is True and ctx.step["params"].get("fetch") == "github")
            value = _fetch(repo, commit, recipe, allowed, large=True)
        else:
            value = _fetch(repo, commit, recipe, allowed)
        saved = dict(value, origin=origin, commit=commit)
    # No local approval could ever make a source tree without test*.py
    # eligible for the Python test recipe.
    if recipe == "python-test" and not saved["python_tests"]:
        raise Failure(_INVALID)
    return saved
