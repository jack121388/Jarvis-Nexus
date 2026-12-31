"""Local file lessons. Recipes contain only typed options, never a path or file contents."""
from __future__ import annotations

from contextlib import nullcontext
import csv
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import tempfile
import unicodedata

from . import lesson_docx, lesson_files_movie
from .lesson_model import name_of
from .teaching_common import CANCELLED, TeachingError


TEXT = (".txt", ".md")
TABLE = (".csv", ".tsv")
MOVIE = (".mp4", ".mov", ".m4v")
TYPES = TEXT + TABLE + MOVIE
MAX_FILES = 100
_BLOCK = 1024 * 1024
_BAD = "操作参数无效"
_PATH = "请选择本机普通文件或文件夹。不能使用链接、隐藏文件或特殊路径。"
_CHANGED = "文件已变化，请重新预览。"
_SEPARATE = "请另选导出文件夹，避免与来源文件混在一起。"
_OUTPUT_CHANGED = "已导出的文件已变化或不在原位置。为保护修改，已停止操作。"
_RECOVERY = "撤销期间文件发生变化，请检查导出目录中的 Jarvis Undo 文件夹。"
_FORMAT = "请选择 UTF-8 文本、CSV、TSV 或非分片的 MP4、MOV、M4V 文件。"
_COUNT = "每批最多 100 个同扩展名文件。请选择较小的文件夹。"
_SIZE = "单个文档限 4 MB，视频限 16 GB。每批文档限 128 MB，视频限 64 GB。"
_EXISTING = "导出名称重复或文件已存在，请更改命名方式或更换导出文件夹。"
_CSV = "表格格式无效。请检查引号、列数或单元格长度。"
_MOVIE = "无法安全处理此视频。仅支持单视频轨、数据内嵌且未分片的常规 MP4 或 MOV。"
_ORIENTATION = "无法确定原视频的显示方向。请保留原方向，或指定 0°、90°、180°、270°。"
_VERIFY = "导出校验失败，已停止。"
_FAILED = "无法读取或导出文件，请检查权限和可用空间。"

_NAMING = {
    "done": "原名后加 -done", "index": "序号在前 · 001-name",
    "tail": "序号在后 · name-001", "keep": "保留原名",
}
_TEXT = (
    ("format", {"lf": "UTF-8 · LF", "crlf": "UTF-8 · CRLF", "bom": "UTF-8 BOM · CRLF"}),
    ("lines", {"keep": "保留空白", "trim": "移除行尾空格", "compact": "移除行尾空格并合并连续空行"}),
)
_TABLE = (
    ("format", {"json": "JSON · 行数组", "csv": "CSV · UTF-8 BOM", "tsv": "TSV · UTF-8 BOM"}),
    ("cells", {"keep": "保留单元格空白", "trim": "移除单元格首尾空白"}),
)
_MOVIE_OPTIONS = (
    ("index", {"fast": "将播放索引前置", "keep": "保留索引位置", "mute": "移除音轨并前置索引"}),
    ("display", {"keep": "保留显示方向", "0": "显示方向 · 0°", "90": "显示方向 · 90°",
                 "180": "显示方向 · 180°", "270": "显示方向 · 270°",
                 "cw": "顺时针旋转 90°", "ccw": "逆时针旋转 90°"}),
)


def options(ext):
    if ext not in TYPES:
        raise TeachingError(_FORMAT)
    mode = _TEXT if ext in TEXT else _TABLE if ext in TABLE else _MOVIE_OPTIONS
    return (*mode, ("export", _NAMING))


def steps(ext, first, second, naming):
    result = [{"action": "import", "value": ext}]
    for (action, choices), value in zip(options(ext), (first, second, naming)):
        if type(value) is not str or value not in choices:
            raise TeachingError(_BAD)
        result.append({"action": action, "value": value})
    result.append({"action": "verify", "value": "sha256"})
    return result


def parameters(actions):
    if (type(actions) is not list or len(actions) != 5
            or not all(type(step) is dict and set(step) == {"action", "value"}
                       and type(step["value"]) is str for step in actions)):
        raise TeachingError(_BAD)
    values = tuple(step["value"] for step in actions[:4])
    if steps(*values) != actions:
        raise TeachingError(_BAD)
    return values


def checked(item):
    if type(item) is not dict or set(item) != {"name", "steps"}:
        raise TeachingError(_BAD)
    name_of(item["name"])
    parameters(item["steps"])
    return item


@dataclass(frozen=True)
class Row:
    source: Path
    target: Path
    stamp: tuple
    size: int
    digest: bytes
    source_digest: bytes
    styles: tuple = ()
    angles: tuple = ()


@dataclass(frozen=True)
class Plan:
    values: tuple
    folder: tuple
    rows: tuple


@dataclass(frozen=True)
class Receipt:
    stamp: tuple
    digest: bytes


def _abort(cancel):
    if cancel.is_set():
        raise TeachingError(CANCELLED)


def _stat(path, folder=False):
    if (not path.is_absolute() or path.drive.startswith("\\") or ".." in path.parts
            or any(unicodedata.category(ch) in ("Cc", "Cf", "Cs") for ch in str(path))
            or os.name == "nt" and ":" in str(path)[2:]):
        raise TeachingError(_PATH)
    if os.name == "nt":
        import ctypes
        # UNC paths are already blocked. Reject mapped drives before probing a file.
        if (ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 5, 6)
                or any(part.rstrip(" .") != part or re.fullmatch(
                    r"(?i)(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", part)
                       for part in path.parts[1:])):
            raise TeachingError(_PATH)
    # Stop at the first link or junction, before following it to a child.
    for parent in reversed(path.parents):
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise TeachingError(_PATH)
    info = path.lstat()
    if (not (stat.S_ISDIR if folder else stat.S_ISREG)(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or path.resolve(strict=True) != path
            or not folder and (info.st_nlink != 1 or path.name.startswith(".")
                               or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_HIDDEN)):
        raise TeachingError(_PATH)
    return info


def _folder(path):
    info = _stat(path, True)
    return info.st_dev, info.st_ino


def _stamp(info):
    # On Windows fstat and lstat can disagree on the meaning of ctime.
    changed = info.st_ctime_ns if os.name != "nt" else 0
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed


def _vacant(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise TeachingError(_EXISTING)


def _key(name):
    return unicodedata.normalize("NFC", name).casefold()


def _sources(source, ext, batch, cancel):
    if not batch:
        if source.suffix.lower() != ext:
            raise TeachingError(_FORMAT)
        return [source]
    if isinstance(source, tuple):
        if not 1 <= len(source) <= MAX_FILES:
            raise TeachingError(_COUNT)
        paths = [Path(item) for item in source]
        if (any(path.suffix.lower() != ext or path.parent != paths[0].parent for path in paths)
                or len({_key(path.name) for path in paths}) != len(paths)):
            raise TeachingError(_FORMAT)
        return sorted(paths, key=lambda p: (_key(p.name), p.name))
    _folder(source)
    result = []
    with os.scandir(source) as children:
        for i, entry in enumerate(children):
            _abort(cancel)
            if i >= 4096:
                raise TeachingError(_COUNT)
            if (not entry.name.startswith(".") and Path(entry.name).suffix.lower() == ext
                    and not entry.is_dir(follow_symlinks=False)):
                result.append(Path(entry.path))
                if len(result) > MAX_FILES:
                    raise TeachingError(_COUNT)
    if not result:
        raise TeachingError("文件夹中没有与示范扩展名相同的文件。")
    return sorted(result, key=lambda p: (_key(p.name), p.name))


def _name(path, values, index):
    ext, first, _, naming = values
    suffix = "." + first if ext in TABLE or first == "docx" else path.suffix
    stem = path.stem
    name = {"done": stem + "-done", "index": f"{index:03}-{stem}",
            "tail": f"{stem}-{index:03}", "keep": stem}[naming] + suffix
    if len(name.encode()) > 255 or any(c in name for c in '<>:"/\\|?*'):
        raise TeachingError(_PATH)
    return name


def _safe_cell(value):
    # Prefix formula-like cells when opening the export in a spreadsheet.
    # Preserve ordinary signed numbers, whitespace and multiline text.
    token = value.strip()
    if token.startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        if not re.fullmatch(r"[+-](?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?", token):
            return "'" + value
    return value


def _table(text, ext, target, trim, cancel):
    output = StringIO(newline="")
    rows = csv.reader(StringIO(text, newline=""), delimiter="," if ext == ".csv" else "\t", strict=True)
    writer = csv.writer(output, delimiter="," if target == "csv" else "\t")
    as_json = target == "json"
    width = 0
    if as_json:
        output.write("[\n")
    for index, row in enumerate(rows):
        _abort(cancel)
        if not row:
            continue
        if len(row) > 256 or index >= 200000 or width and width != len(row):
            raise TeachingError(_CSV)
        if trim:
            row = [value.strip() for value in row]
        if as_json:
            if width:
                output.write(",\n")
            output.write(json.dumps(row, ensure_ascii=False))
        else:
            writer.writerow([_safe_cell(v) for v in row])
        width = len(row)
        if output.tell() > 16 * _BLOCK:
            raise TeachingError(_SIZE)
    if not width:
        raise TeachingError(_CSV)
    if as_json:
        output.write("\n]\n")
    return output.getvalue().encode("utf-8" if as_json else "utf-8-sig")


def _document(source, values, cancel, styles=()):
    ext, first, second, _ = values
    raw = source.read(4 * _BLOCK + 1)
    if len(raw) > 4 * _BLOCK:
        raise TeachingError(_SIZE)
    if b"\0" in raw:
        raise TeachingError(_FORMAT)
    try:
        text = raw.decode("utf-8-sig")
        if ext in TABLE:
            return _table(text, ext, first, second == "trim", cancel)
    except UnicodeError:
        raise TeachingError(_FORMAT) from None
    except csv.Error:
        raise TeachingError(_CSV) from None
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if first == "docx":
        return lesson_docx.render(text, styles, second, lambda: _abort(cancel))
    if second != "keep":
        output = StringIO()
        previous_blank = False
        for i, line in enumerate(StringIO(text)):
            if not i % 4096:
                _abort(cancel)
            blank = not line.strip(" \t\n")
            if second != "compact" or not (blank and previous_blank):
                output.write(line.rstrip(" \t\n"))
                if line.endswith("\n"):
                    output.write("\n")
            previous_blank = blank
        text = output.getvalue()
    if first != "lf":
        text = text.replace("\n", "\r\n")
    return text.encode("utf-8-sig" if first == "bom" else "utf-8")


def _movie(source, size, values, cancel, *, verify=False, describe=None):
    try:
        return lesson_files_movie.layout(source, size, values[1] in ("fast", "mute"), values[2],
                                         lambda: _abort(cancel), verify=verify, mute=values[1] == "mute",
                                         describe=describe)
    except TeachingError:
        raise
    except lesson_files_movie.UnknownOrientation:
        raise TeachingError(_VERIFY if verify else _ORIENTATION) from None
    except (ValueError, struct.error, IndexError):
        raise TeachingError(_VERIFY if verify else _MOVIE) from None


def _read(path):
    # Refuse a swapped symlink or FIFO before reading, even if it appeared after preflight.
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    return os.fdopen(os.open(path, flags), "rb")


def _unchanged(source, file, stamp):
    if _stamp(os.fstat(file.fileno())) != stamp or _stamp(_stat(source)) != stamp:
        raise TeachingError(_CHANGED)


def prepare(actions, source, destination, batch, cancel, progress, *, completed=0):
    """Probe every input and resolve every target without creating anything."""
    return _prepare(parameters(actions), source, destination, batch, cancel, progress, completed=completed)


def prepare_documents(recipe, ext, scope, naming, source, destination, batch, cancel, progress, *, completed=0):
    if (not isinstance(recipe, lesson_docx.Recipe) or ext not in TEXT
            or scope not in lesson_docx._SCOPE or naming not in _NAMING):
        raise TeachingError(_BAD)
    return _prepare((ext, "docx", scope, naming), source, destination, batch, cancel, progress, recipe,
                    completed=completed)


def _consume(stream, size, cancel, digest, exported=None):
    while size:
        _abort(cancel)
        part = stream.read(min(size, _BLOCK))
        if not part:
            raise TeachingError(_CHANGED)
        size -= len(part)
        digest.update(part)
        if exported is not None:
            exported.update(part)


def _hash(stream, size, cancel):
    digest = sha256()
    stream.seek(0)
    _consume(stream, size, cancel, digest)
    if stream.read(1):
        raise TeachingError(_CHANGED)
    return digest.digest()


def _preview_muted(stream, size, layout, cancel):
    """Hash the expected compact export in the same sequential pass as the source."""
    source, exported = sha256(), sha256()
    position = length = 0
    stream.seek(0)
    for part in layout:
        _abort(cancel)
        if isinstance(part, bytearray):
            exported.update(part)
            length += len(part)
        else:
            start, end = part
            if not position <= start < end <= size:
                raise TeachingError(_MOVIE)
            _consume(stream, start - position, cancel, source)
            _consume(stream, end - start, cancel, source, exported)
            length += end - start
            position = end
    _consume(stream, size - position, cancel, source)
    if stream.read(1):
        raise TeachingError(_CHANGED)
    return length, exported.digest(), source.digest()


def _prepare(values, source, destination, batch, cancel, progress, recipe=None, *, completed=0):
    ext = values[0]
    video = ext in MOVIE
    _abort(cancel)
    destination = Path(destination)
    folder = _folder(destination)
    paths = source if batch and isinstance(source, tuple) else Path(source)
    sources = _sources(paths, ext, batch, cancel)
    if type(completed) is not int or not 0 <= completed < len(sources):
        raise TeachingError(_CHANGED)
    if _folder(sources[0].parent) == folder:
        raise TeachingError(_SEPARATE)
    styles = (recipe.for_files(len(sources), names=tuple(path.name for path in sources))
              if recipe else [()] * len(sources))
    rows = []
    names = set()
    total = 0
    for i, path in enumerate(sources, 1):
        _abort(cancel)
        progress(i, len(sources), "inspect")
        stamp = _stamp(_stat(path))
        size = stamp[2]
        total += size
        if size > (16384 if video else 4) * _BLOCK or total > (65536 if video else 128) * _BLOCK:
            raise TeachingError(_SIZE)
        target = destination / _name(path, values, i)
        key = _key(target.name)
        if key in names:
            raise TeachingError(_EXISTING)
        names.add(key)
        if i > completed:
            _vacant(target)
        angles = []
        with _read(path) as stream:
            _unchanged(path, stream, stamp)
            if video:
                layout = _movie(stream, size, values, cancel, describe=angles.extend)
                if values[1] == "mute":
                    size, digest, source_digest = _preview_muted(stream, size, layout, cancel)
                else:
                    # Preserve the existing checkpoint signature for metadata-only edits.
                    digest = b""
                    source_digest = _hash(stream, size, cancel)
            else:
                raw = stream.read(size + 1)
                if len(raw) != size:
                    raise TeachingError(_CHANGED)
                source_digest = sha256(raw).digest()
                content = _document(BytesIO(raw), values, cancel, styles[i - 1])
                size, digest = len(content), sha256(content).digest()
            _unchanged(path, stream, stamp)
        rows.append(Row(path, target, stamp, size, digest, source_digest, styles[i - 1], tuple(angles)))
    if sum(row.size for row in rows[completed:]) > shutil.disk_usage(destination).free:
        raise TeachingError(_FAILED)
    _abort(cancel)
    return Plan(values, folder, tuple(rows))


def _parts(file, row, values, cancel):
    if values[0] not in MOVIE:
        raw = file.read(row.stamp[2] + 1)
        if sha256(raw).digest() != row.source_digest:
            raise TeachingError(_CHANGED)
        yield _document(BytesIO(raw), values, cancel, row.styles)
        return
    for part in _movie(file, row.stamp[2], values, cancel):
        _abort(cancel)
        if isinstance(part, bytearray):
            yield part
            continue
        start, end = part
        file.seek(start)
        while start < end:
            _abort(cancel)
            chunk = file.read(min(_BLOCK, end - start))
            if not chunk:
                raise TeachingError(_CHANGED)
            start += len(chunk)
            yield chunk


def _preflight(row, folder, *, copied=False):
    if _stamp(_stat(row.source)) != row.stamp or _folder(row.target.parent) != folder:
        raise TeachingError(_CHANGED)
    if not copied:
        _vacant(row.target)


def _write(row, plan, cancel, stage):
    """Only publish the same verified file. Atomic no-clobber even after a stale preview."""
    _preflight(row, plan.folder)
    pending = tempfile.NamedTemporaryFile(mode="w+b", dir=row.target.parent, delete=False)
    path = Path(pending.name)
    original = os.fstat(pending.fileno())
    try:
        with pending, _read(row.source) as file:
            if _folder(row.target.parent) != plan.folder:
                raise TeachingError(_CHANGED)
            _unchanged(row.source, file, row.stamp)
            digest = sha256()
            stage("export")
            for part in _parts(file, row, plan.values, cancel):
                _abort(cancel)
                pending.write(part)
                digest.update(part)
            if pending.tell() != row.size or row.digest and digest.digest() != row.digest:
                raise TeachingError(_CHANGED)
            _unchanged(row.source, file, row.stamp)
            stage("verify")
            pending.flush()
            os.fsync(pending.fileno())
        if not os.path.samestat(_stat(path), original):
            raise TeachingError(_CHANGED)
        with _read(path) as result:
            verified = _stamp(os.fstat(result.fileno()))
            if verified[:2] != _stamp(original)[:2] or verified[2] != row.size:
                raise TeachingError(_CHANGED)
            actual = sha256()
            while True:
                _abort(cancel)
                chunk = result.read(_BLOCK)
                if not chunk:
                    break
                actual.update(chunk)
            if digest.digest() != actual.digest():
                raise TeachingError(_VERIFY)
            if plan.values[0] in MOVIE:
                values = plan.values
                if values[2] in ("cw", "ccw"):
                    # Check each output against that source's resolved target.
                    # Applying another quarter turn would validate the wrong angle.
                    if len(row.angles) != 2:
                        raise TeachingError(_VERIFY)
                    values = (values[0], values[1], row.angles[1], values[3])
                _movie(result, row.size, values, cancel, verify=True)
        # Detect same-size edits with restored mtimes even during output validation.
        _verify_source(row, plan.folder, cancel)
        if _stamp(_stat(path)) != verified:
            raise TeachingError(_CHANGED)
        _abort(cancel)
        if os.name == "nt":
            os.rename(path, row.target)
        else:
            os.link(path, row.target, follow_symlinks=False)
            path.unlink()
        path = None
        published = _stamp(_stat(row.target))
        if published[:4] != verified[:4]:
            raise TeachingError(_VERIFY)
        return Receipt(published, actual.digest())
    finally:
        if path is not None:
            try:
                if os.path.samestat(path.lstat(), original):
                    path.unlink()
            except FileNotFoundError:
                pass


def _verify_source(row, folder, cancel, *, copied=False):
    try:
        _preflight(row, folder, copied=copied)
        with _read(row.source) as stream:
            _unchanged(row.source, stream, row.stamp)
            if _hash(stream, row.stamp[2], cancel) != row.source_digest:
                raise TeachingError(_CHANGED)
            _unchanged(row.source, stream, row.stamp)
    except FileNotFoundError:
        raise TeachingError(_CHANGED) from None


def _check_receipt(row, receipt, folder, cancel):
    try:
        if _folder(row.target.parent) != folder or _stamp(_stat(row.target)) != receipt.stamp:
            raise TeachingError(_OUTPUT_CHANGED)
        with _read(row.target) as stream:
            _unchanged(row.target, stream, receipt.stamp)
            if _hash(stream, receipt.stamp[2], cancel) != receipt.digest:
                raise TeachingError(_OUTPUT_CHANGED)
            _unchanged(row.target, stream, receipt.stamp)
    except (TeachingError, OSError) as error:
        if isinstance(error, TeachingError) and error.key == CANCELLED:
            raise
        raise TeachingError(_OUTPUT_CHANGED) from None


def recovered_receipt(row, plan, cancel):
    """Reconstruct the expected export from the chosen inputs, never from a journal."""
    try:
        stamp = _stamp(_stat(row.target))
        if stamp[2] != row.size:
            raise TeachingError(_OUTPUT_CHANGED)
        digest = row.digest
        if not digest:
            # Large videos are transformed lazily instead of storing a rendered copy.
            expected = sha256()
            with _read(row.source) as stream:
                _unchanged(row.source, stream, row.stamp)
                for part in _parts(stream, row, plan.values, cancel):
                    _abort(cancel)
                    expected.update(part)
                _unchanged(row.source, stream, row.stamp)
            digest = expected.digest()
        receipt = Receipt(stamp, digest)
        _check_receipt(row, receipt, plan.folder, cancel)
        return receipt
    except OSError:
        raise TeachingError(_OUTPUT_CHANGED) from None


def _move_copy(row, receipt, folder, archive, archive_id, cancel):
    """Withdraw a verified copy without deleting or replacing any user data."""
    target = archive / row.target.name
    _check_receipt(row, receipt, folder, cancel)
    if (_folder(archive) != archive_id or _folder(row.target.parent) != folder
            or _stamp(_stat(row.target)) != receipt.stamp):
        raise TeachingError(_OUTPUT_CHANGED)
    _vacant(target)
    _abort(cancel)
    if os.name == "nt":
        os.rename(row.target, target)  # Windows rename is no-clobber.
    else:
        # link creates the second name exclusively. Check both names before
        # dropping the old one. A failed check leaves the extra copy intact.
        os.link(row.target, target, follow_symlinks=False)
        source_info = row.target.lstat()
        if (not os.path.samestat(source_info, target.lstat()) or source_info.st_nlink != 2
                or _stamp(source_info)[:4] != receipt.stamp[:4]):
            raise TeachingError(_RECOVERY)
        row.target.unlink()
    if _stamp(_stat(target))[:4] != receipt.stamp[:4]:
        raise TeachingError(_RECOVERY)


@dataclass
class Batch:
    """An immutable plan and contiguous, verified prefix owned by one worker at a time.

    An optional local journal records proofs. Proofs from a prior session can
    skip work after revalidation, but never authorize moving an existing file.
    """
    plan: Plan
    journal: object = field(default=None, repr=False)
    restored: int = field(default=0, init=False)
    receipts: list = field(default_factory=list, init=False)
    archive: Path | None = field(default=None, init=False)
    archive_id: tuple | None = field(default=None, init=False)

    @property
    def done(self):
        return len(self.receipts)

    @property
    def undoable(self):
        return self.done - self.restored

    @property
    def retryable(self):
        return self.archive is None and self.done < len(self.plan.rows)

    def run(self, cancel, progress):
        if not self.retryable:
            raise TeachingError(_BAD)
        rows = self.plan.rows
        # Do not re-enumerate a folder on retry. Rebinding a different file
        # to the same row number would change its parameters and destination.
        for index, row in enumerate(rows):
            _abort(cancel)
            progress(index + 1, len(rows), "recheck")
            # A completed copy does not prove its original is still the one
            # reviewed. In-session retries and restored batches agree here.
            copied = index < self.done
            _verify_source(row, self.plan.folder, cancel, copied=copied)
            if copied:
                _check_receipt(row, self.receipts[index], self.plan.folder, cancel)
        if sum(row.size for row in rows[self.done:]) > shutil.disk_usage(rows[0].target.parent).free:
            raise TeachingError(_FAILED)
        _abort(cancel)
        writer = self.journal.writer(self) if self.journal else nullcontext()
        with writer:
            for i, row in enumerate(rows[self.done:], self.done + 1):
                _abort(cancel)
                receipt = _write(row, self.plan, cancel, lambda state: progress(i, len(rows), state))
                self.receipts.append(receipt)
                if self.journal:
                    self.journal.commit(self)
                progress(i, len(rows), "verified")

    def undo(self, cancel, progress):
        if not self.undoable:
            raise TeachingError(_BAD)
        rows = self.plan.rows
        total = self.undoable
        for i, receipt in enumerate(self.receipts[self.restored:]):
            _abort(cancel)
            progress(i + 1, total, "recheck")
            _check_receipt(rows[self.restored + i], receipt, self.plan.folder, cancel)
        _abort(cancel)
        if self.journal:
            self.journal.discard()
            self.journal = None
        if self.archive is None:
            folder = rows[0].target.parent
            if _folder(folder) != self.plan.folder:
                raise TeachingError(_OUTPUT_CHANGED)
            self.archive = Path(tempfile.mkdtemp(prefix="Jarvis Undo-", dir=folder))
            self.archive_id = _folder(self.archive)
        # Reverse order preserves a consistent prefix even if interrupted.
        for i in range(total, 0, -1):
            _abort(cancel)
            progress(total - i + 1, total, "undo")
            _move_copy(rows[self.restored + i - 1], self.receipts[-1], self.plan.folder,
                       self.archive, self.archive_id, cancel)
            self.receipts.pop()
            progress(total - i + 1, total, "withdrawn")


def run(plan, cancel, progress):
    """One-shot compatibility entry point. For retry or undo, retain a Batch."""
    Batch(plan).run(cancel, progress)
