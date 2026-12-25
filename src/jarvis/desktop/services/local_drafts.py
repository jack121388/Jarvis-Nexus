"""Device-local edits, isolated by workspace and guarded by snapshot revisions."""
import base64
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import unicodedata

from ..i18n import tr
from .connection import settings_directory
from .transport import normalize_base


_LIMIT = 16 << 20
_MAX_BYTES = 96 << 20
_ID = re.compile("[0-9a-f]{32}")
_CHAT = "Jarvis/3"
_ANSWERS = "Jarvis/Answers/1"
_EFFORTS = ("", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")
_STALE = "本机草稿已变化，请重新查看后再操作"


class DraftError(ValueError):
    """Safe to display without disclosing paths, names or draft data."""


@dataclass(frozen=True)
class Snapshot:
    scope: str
    version: str
    records: dict = field(repr=False)
    revisions: dict = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class GitSnapshot:
    scope: str
    version: str
    records: dict = field(repr=False)


@dataclass(frozen=True)
class AnswerSnapshot:
    scope: str
    version: str
    records: dict = field(repr=False)


def _check(ok):
    if not ok:
        raise ValueError


def _id(value):
    return isinstance(value, str) and _ID.fullmatch(value)


def scope(base, device, initial_project):
    """Bind drafts to the active server and workspace, never a pending rebind."""
    try:
        base = normalize_base(base)
        dev = device == "dev" and base.startswith(("http://127.0.0.1:", "http://[::1]:"))
        _check((device in ("windows", "mac") or dev) and _id(initial_project))
        return hashlib.sha256(f"{base}\0{device}\0{initial_project}".encode()).hexdigest()
    except ValueError:
        raise DraftError(tr("无法确认草稿所属的设备和工作区，请先重新连接")) from None


def _validate(project, chat, record, *, legacy=False):
    _check(_id(project) and (chat == "" or _id(chat)))
    fields = {"text", "files", "cursor", "options"}
    _check(type(record) is dict and set(record) == (fields | {"link", "dirty"} if legacy else fields))
    # Version 1 could contain only a link after all the text was deleted.
    # Validate it when reading, but never return it to an editor or write it back.
    link = record["link"] if legacy else {}
    if legacy:
        _check(type(record["dirty"]) is bool and type(link) is dict and (not link or
               (set(link) == {"draftId", "draftVersion"} and all(_id(v) for v in link.values()))))
    text, cursor, files = record["text"], record["cursor"], record["files"]
    options = record["options"]
    _check(text or files or link)
    _check(type(text) is str and len(text) <= 150_000 and not re.search(r"[\0\r\u2028\u2029]", text))
    _check(type(cursor) in (tuple, list) and len(cursor) == 2)
    encoded = text.encode("utf-16-le")
    for pos in cursor:
        _check(type(pos) is int and 0 <= pos <= len(encoded) // 2)
        encoded[:pos * 2].decode("utf-16-le")  # Never split a surrogate pair.
    _check(type(options) is dict and set(options) == {"target", "model", "effort", "collaboration"})
    _check(options["target"] in ("auto", "server", "windows", "mac") and
           options["collaboration"] in ("default", "plan") and options["effort"] in _EFFORTS)
    model = options["model"]
    _check(type(model) is str and len(model) <= 100 and model.isprintable())
    model.encode()
    _check(type(files) is list and len(files) <= 8)
    remaining = _LIMIT
    for item in files:
        _check(type(item) is dict and set(item) == {"name", "data"})
        name, data = item["name"], item["data"]
        _check(type(name) is str and 0 < len(name) <= 160 and name not in (".", "..")
               and name == unicodedata.normalize("NFC", name.strip()) and len(name.encode()) <= 255
               and not re.search(r'[\x00-\x1f<>:"/\\|?*]', name))
        _check(type(data) is str and len(data) <= (remaining + 2) // 3 * 4)
        raw = base64.b64decode(data, validate=True)
        remaining -= len(raw)
        _check(remaining >= 0 and base64.b64encode(raw).decode("ascii") == data)
    return dict(text=text, cursor=tuple(cursor), options=options.copy(),
                files=[item.copy() for item in files])


def _path(token, *, git=False, answers=False):
    _check(type(token) is str and re.fullmatch("[0-9a-f]{64}", token))
    _check(not (git and answers))
    root = settings_directory()
    # macOS exposes its standard temporary directories through these aliases.
    if sys.platform == "darwin" and root.parts[:2] in (("/", "var"), ("/", "tmp")):
        root = "/private" / root.relative_to("/")
    folder = root / ("answer-drafts" if answers else "git-drafts" if git else "local-drafts")
    _check(folder.is_absolute() and folder.resolve() == folder)
    if folder.exists():
        info = folder.lstat()
        _check(stat.S_ISDIR(info.st_mode) and not _linked(info))
        if hasattr(os, "getuid"):
            _check(info.st_uid == os.getuid() and not info.st_mode & 0o077)
    return folder / (token + ".drafts")


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _file_info(path):
    info = path.lstat()
    _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not _linked(info))
    if hasattr(os, "getuid"):
        _check(info.st_uid == os.getuid() and not info.st_mode & 0o077)
    return info


@contextmanager
def _writer(path, *, git=False, answers=False):
    """Lock a separate, stable file because the data file is atomically replaced."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check(_path(path.stem, git=git, answers=answers) == path)
    lock = path.with_suffix(".lock")
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        _file_info(lock)
    except FileNotFoundError:
        flags |= os.O_CREAT | os.O_EXCL
    with os.fdopen(os.open(lock, flags, 0o600), "r+b") as stream:
        _check(os.path.samestat(_file_info(lock), os.fstat(stream.fileno())))
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise DraftError(tr("本机草稿正在使用，请稍后重试")) from None
        yield


def _unique(items):
    result = dict(items)
    _check(len(result) == len(items))
    return result


def _read_body(path, *schemas):
    try:
        info = _file_info(path)
    except FileNotFoundError:
        return "", None, None
    _check(65 < info.st_size <= _MAX_BYTES)
    with path.open("rb") as stream:
        _check(os.path.samestat(info, os.fstat(stream.fileno())))
        version = stream.read(65)
        data = stream.read(info.st_size)
        _check(len(data) + 65 == info.st_size)
    digest = hashlib.sha256(data).hexdigest()
    _check(version == (digest + "\n").encode())
    body = json.loads(data.decode(), object_pairs_hook=_unique)
    _check(type(body) is list and len(body) == 4)
    schema, token, nonce, rows = body
    _check(schema in schemas and token == path.stem and _id(nonce))
    return digest, rows, schema


def _read(path):
    digest, rows, schema = _read_body(path, _CHAT, "Jarvis/2", "Jarvis/1")
    if not digest:
        return Snapshot(path.stem, "", {})
    _check(type(rows) is list and len(rows) <= 100)
    records, revisions = {}, {}
    for row in rows:
        _check(type(row) is list and len(row) == (4 if schema == _CHAT else 3))
        key = row[0], row[1]
        _check(key not in records)
        records[key] = _validate(*key, row[-1], legacy=schema == "Jarvis/1")
        if schema == _CHAT:
            revision = row[2]
            _check(type(revision) is str and re.fullmatch("[0-9a-f]{64}", revision))
        else:
            # Older files have a fresh nonce per write. Two windows reading
            # the same file must agree before either one upgrades it.
            revision = hashlib.sha256(f"{digest}\0{key[0]}\0{key[1]}".encode()).hexdigest()
        revisions[key] = revision
    _check(len(set(revisions.values())) == len(revisions))
    records = {k: v for k, v in records.items() if v["text"] or v["files"]}
    return Snapshot(path.stem, digest, records, {k: revisions[k] for k in records})


def load(scope):
    """Reading an unused workspace creates no files or directories."""
    try:
        return _read(_path(scope))
    except (OSError, ValueError, TypeError, RuntimeError, MemoryError):
        raise DraftError(tr("无法读取本机草稿，请检查文件完整性和目录权限")) from None


def is_current(scope, snapshot):
    """Check just the revision of a previously loaded chat snapshot.

    This is a cache hint. Every load and locked write still verifies the full body.
    """
    if not isinstance(snapshot, Snapshot) or snapshot.scope != scope:
        return False
    try:
        path = _path(scope)
        try:
            info = _file_info(path)
        except FileNotFoundError:
            return snapshot.version == "" and not snapshot.records
        _check(65 < info.st_size <= _MAX_BYTES)
        with path.open("rb", buffering=0) as stream:
            _check(os.path.samestat(info, os.fstat(stream.fileno())))
            header = stream.read(65)
        _check(re.fullmatch(rb"[0-9a-f]{64}\n", header))
        return header[:64].decode("ascii") == snapshot.version
    except (OSError, ValueError, TypeError, RuntimeError, MemoryError):
        raise DraftError(tr("无法核对本机草稿版本，请检查文件完整性和目录权限")) from None


def _write_body(path, schema, rows):
    # Keep a fresh generation even after consuming the last item. A stale
    # client with an older empty snapshot must not recreate a consumed draft.
    body = [schema, path.stem, secrets.token_hex(16), rows]
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
    temporary = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temporary:
            temporary.seek(65)
            for chunk in encoder.iterencode(body):
                data = chunk.encode()
                if temporary.tell() + len(data) > _MAX_BYTES:
                    if schema == _ANSWERS:
                        raise DraftError(tr("本机回答草稿合计过大，请减少内容后重试"))
                    raise DraftError(tr("本机草稿合计过大，请减少附件后重试"))
                digest.update(data)
                temporary.write(data)
            temporary.seek(0)
            temporary.write((digest.hexdigest() + "\n").encode())
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary.name, path)
    except BaseException:
        os.unlink(temporary.name)
        raise
    return digest.hexdigest()


def _commit(path, records, revisions):
    rows = [[pid, cid, revisions[pid, cid], record] for (pid, cid), record in records.items()]
    return Snapshot(path.stem, _write_body(path, _CHAT, rows), records, revisions)


def _change(token, snapshot, additions, removals, *, receipt=False, missing_ok=False):
    try:
        path = _path(token)
        _check(isinstance(snapshot, Snapshot) and snapshot.scope == token)
        _check(type(snapshot.records) is dict and type(snapshot.revisions) is dict)
        if receipt:
            removals = tuple(removals)
            _check(0 < len(removals) <= 100 and re.fullmatch("[0-9a-f]{64}", snapshot.version))
            _check(snapshot.records.keys() == snapshot.revisions.keys())
            _check(type(missing_ok) is bool and (not missing_ok or len(removals) == 1))
            if missing_ok:
                key = removals[0]
                _check(type(snapshot.records.get(key)) is dict
                       and re.fullmatch("[0-9a-f]{64}", snapshot.revisions[key]))
        with _writer(path):
            current = _read(path)
            # A receipt may arrive after a different conversation was saved.
            # Start from the latest map, but consume only the exact revisions sent.
            if not receipt and current != snapshot:
                raise DraftError(tr(_STALE))
            records, revisions = current.records, current.revisions
            for key in removals:
                _check(type(key) is tuple and len(key) == 2)
                _check(_id(key[0]) and (key[1] == "" or _id(key[1])))
                # A second window can retire this edit before our receipt arrives.
                # Only a verified file can establish absence. A lost file cannot.
                if missing_ok and current.version and key not in records:
                    return current
                if (key not in records or revisions[key] != snapshot.revisions.get(key)
                        or records[key] != snapshot.records.get(key)):
                    raise DraftError(tr(_STALE))
                del records[key]
                del revisions[key]
            _check(type(additions) is dict)
            if len(records) + len(additions) > 100:
                raise DraftError(tr("本机最多保留 100 份草稿，请先处理已有草稿"))
            for key, record in additions.items():
                _check(type(key) is tuple and len(key) == 2)
                if key in records:
                    raise DraftError(tr("同一对话已有本机草稿，请先处理原稿"))
                records[key] = _validate(*key, record)
                # Explicit replacement is a new edit even when its bytes match.
                revisions[key] = secrets.token_hex(32)
            return _commit(path, records, revisions)
    except DraftError:
        raise
    except (OSError, ValueError, TypeError, RuntimeError, MemoryError):
        raise DraftError(tr("无法更新本机草稿，请检查草稿内容、磁盘空间和目录权限")) from None


def save(scope, snapshot, records, *, replace=()):
    """Atomically update only the named prior edits and append new ones."""
    return _change(scope, snapshot, records, replace)


def consume(scope, snapshot, keys, *, missing_ok=False):
    """Retire the original edits. A single confirmed receipt can be idempotent."""
    return _change(scope, snapshot, {}, keys, receipt=True, missing_ok=missing_ok)


def _git_records(records):
    # The 8,000-character submission limit must not truncate a work in progress.
    _check(type(records) is dict)
    if len(records) > 100:
        raise DraftError(tr("本机最多保留 100 份 Git 提交说明"))
    for pid, text in records.items():
        _check(_id(pid) and type(text) is str and text.strip() and "\0" not in text)
        if len(text) > 150_000:
            raise DraftError(tr("每份 Git 提交说明在本机最多保留 150,000 字，请缩短后重试"))
        text.encode()
    return records.copy()


def _read_git(path):
    version, records, _ = _read_body(path, "Jarvis/Git/1")
    return GitSnapshot(path.stem, version, _git_records(records) if version else {})


def load_git(scope):
    """Read saved commit messages without touching conversation drafts."""
    try:
        return _read_git(_path(scope, git=True))
    except (OSError, ValueError, TypeError, RuntimeError, MemoryError):
        raise DraftError(tr("无法读取本机 Git 提交说明，请检查文件完整性和目录权限")) from None


def save_git(scope, snapshot, records):
    """Replace the complete project map only if the caller still owns this revision."""
    try:
        path = _path(scope, git=True)
        _check(isinstance(snapshot, GitSnapshot) and snapshot.scope == scope)
        records = _git_records(records)
        with _writer(path, git=True):
            current = _read_git(path)
            if current != snapshot:
                raise DraftError(tr("本机 Git 提交说明已变化，请重新核对后再操作"))
            if records == current.records:
                return current
            version = _write_body(path, "Jarvis/Git/1", records)
            return GitSnapshot(scope, version, records)
    except DraftError:
        raise
    except (OSError, ValueError, TypeError, RuntimeError, MemoryError):
        raise DraftError(tr("无法保存本机 Git 提交说明，请检查内容、磁盘空间和目录权限")) from None


def _answer_records(records):
    """Validate and detach every page, including text hidden by a radio selection."""
    _check(type(records) is dict)
    if len(records) > 100:
        raise DraftError(tr("本机最多保留 100 份回答草稿，请先处理已有草稿"))
    result = {}
    for key, record in records.items():
        _check(type(key) is tuple and len(key) == 5)
        _check(all(type(value) is str and _id(value) for value in key[:4]))
        _check(type(key[4]) is str and re.fullmatch("[0-9a-f]{64}", key[4]))
        _check(type(record) is dict and set(record) == {"index", "pages", "uncertain"})
        pages, index = record["pages"], record["index"]
        _check(type(pages) is list and 1 <= len(pages) <= 3)
        _check(type(index) is int and 0 <= index < len(pages) and type(record["uncertain"]) is bool)
        for page in pages:
            _check(type(page) is dict and set(page) == {"prompt", "choice", "label", "text"})
            choice = page["choice"]
            _check(type(choice) is int and -1 <= choice <= 0x7fffffff)
            for value in (page["prompt"], page["label"], page["text"]):
                _check(type(value) is str and "\0" not in value)
                # Long, unfinished answers can exceed the submission limit.
                if len(value) > 150_000:
                    raise DraftError(tr("回答草稿的单项内容超过 150,000 字，请缩短后重试"))
                value.encode()
            _check(page["prompt"].strip())
            _check(page["label"] == "" if choice == -1 else page["label"].strip())
        result[key] = dict(record, pages=[page.copy() for page in pages])
    return result


def _read_answers(path):
    version, rows, _ = _read_body(path, _ANSWERS)
    if not version:
        return AnswerSnapshot(path.stem, "", {})
    _check(type(rows) is list and len(rows) <= 100)
    records = {}
    for row in rows:
        _check(type(row) is list and len(row) == 6)
        key = tuple(row[:5])
        _check(key not in records)
        records[key] = row[5]
    return AnswerSnapshot(path.stem, version, _answer_records(records))


def load_answers(scope):
    """Read this workspace's answers without creating any directories."""
    try:
        return _read_answers(_path(scope, answers=True))
    except (OSError, ValueError, TypeError, RuntimeError, MemoryError):
        raise DraftError(tr("无法读取本机回答草稿，请检查文件完整性和目录权限")) from None


def save_answers(scope, snapshot, records):
    """Replace the complete answer map only if the saved revision is unchanged."""
    try:
        path = _path(scope, answers=True)
        _check(type(snapshot) is AnswerSnapshot and snapshot.scope == scope)
        records = _answer_records(records)
        with _writer(path, answers=True):
            current = _read_answers(path)
            if current != snapshot:
                raise DraftError(tr("本机回答草稿已变化，请重新核对后再操作"))
            if current.records == records:
                return current
            rows = [[*key, record] for key, record in records.items()]
            version = _write_body(path, _ANSWERS, rows)
            return AnswerSnapshot(scope, version, records)
    except DraftError:
        raise
    except (OSError, ValueError, TypeError, RuntimeError, MemoryError):
        raise DraftError(tr("无法保存本机回答草稿，请检查内容、磁盘空间和目录权限")) from None
