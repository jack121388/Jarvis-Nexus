"""Local file lessons. Recipes contain only typed options, never a path or file contents."""
from __future__ import annotations

import csv
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import tempfile
import unicodedata

from . import lesson_files_movie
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
_FORMAT = "请选择 UTF-8 文本、CSV、TSV 或非分片的 MP4、MOV、M4V 文件。"
_COUNT = "每批最多 100 个同扩展名文件。请选择较小的文件夹。"
_SIZE = "单个文档限 4 MB，视频限 16 GB。每批文档限 128 MB，视频限 64 GB。"
_EXISTING = "导出名称重复或文件已存在，请更改命名方式或更换导出文件夹。"
_CSV = "表格格式无效。请检查引号、列数或单元格长度。"
_MOVIE = "无法安全处理此视频。仅支持单视频轨、数据内嵌且未分片的常规 MP4 或 MOV。"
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
    ("index", {"fast": "将播放索引前置", "keep": "保留索引位置"}),
    ("display", {"keep": "保留显示方向", "0": "显示方向 · 0°", "90": "显示方向 · 90°",
                 "180": "显示方向 · 180°", "270": "显示方向 · 270°"}),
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


@dataclass(frozen=True)
class Plan:
    values: tuple
    folder: tuple
    rows: tuple


def _abort(cancel):
    if cancel.is_set():
        raise TeachingError(CANCELLED)


def _stat(path, folder=False):
    if (not path.is_absolute() or path.drive.startswith("\\") or ".." in path.parts
            or any(unicodedata.category(ch) in ("Cc", "Cf", "Cs") for ch in str(path))
            or os.name == "nt" and ":" in str(path)[2:]):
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
    suffix = "." + first if ext in TABLE else path.suffix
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


def _document(source, values, cancel):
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


def _movie(source, size, values, cancel, *, verify=False):
    try:
        return lesson_files_movie.layout(source, size, values[1] == "fast", values[2], lambda: _abort(cancel),
                                         verify=verify)
    except TeachingError:
        raise
    except (ValueError, struct.error, IndexError):
        raise TeachingError(_VERIFY if verify else _MOVIE) from None


def _read(path):
    # Refuse a swapped symlink or FIFO before reading, even if it appeared after preflight.
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    return os.fdopen(os.open(path, flags), "rb")


def _unchanged(source, file, stamp):
    if _stamp(os.fstat(file.fileno())) != stamp or _stamp(_stat(source)) != stamp:
        raise TeachingError(_CHANGED)


def prepare(actions, source, destination, batch, cancel, progress):
    """Probe every input and resolve every target without creating anything."""
    values = parameters(actions)
    ext = values[0]
    video = ext in MOVIE
    _abort(cancel)
    destination = Path(destination)
    folder = _folder(destination)
    sources = _sources(Path(source), ext, batch, cancel)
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
        _vacant(target)
        with _read(path) as stream:
            _unchanged(path, stream, stamp)
            if video:
                _movie(stream, size, values, cancel)
                digest = b""
            else:
                content = _document(stream, values, cancel)
                size, digest = len(content), sha256(content).digest()
            _unchanged(path, stream, stamp)
        rows.append(Row(path, target, stamp, size, digest))
    if sum(row.size for row in rows) > shutil.disk_usage(destination).free:
        raise TeachingError(_FAILED)
    _abort(cancel)
    return Plan(values, folder, tuple(rows))


def _parts(file, row, values, cancel):
    if values[0] not in MOVIE:
        yield _document(file, values, cancel)
        return
    for part in _movie(file, row.size, values, cancel):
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


def _preflight(row, folder):
    if _stamp(_stat(row.source)) != row.stamp or _folder(row.target.parent) != folder:
        raise TeachingError(_CHANGED)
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
                _movie(result, row.size, plan.values, cancel, verify=True)
        _preflight(row, plan.folder)
        if _stamp(_stat(path)) != verified:
            raise TeachingError(_CHANGED)
        _abort(cancel)
        if os.name == "nt":
            os.rename(path, row.target)
        else:
            os.link(path, row.target, follow_symlinks=False)
            path.unlink()
        path = None
        if _stamp(_stat(row.target))[:4] != verified[:4]:
            raise TeachingError(_VERIFY)
    finally:
        if path is not None:
            try:
                if os.path.samestat(path.lstat(), original):
                    path.unlink()
            except FileNotFoundError:
                pass


def run(plan, cancel, progress):
    """Stop on the first error. Completed files remain available and are counted."""
    for i, row in enumerate(plan.rows, 1):
        _abort(cancel)
        _preflight(row, plan.folder)
    for i, row in enumerate(plan.rows, 1):
        _abort(cancel)
        _write(row, plan, cancel, lambda state: progress(i, len(plan.rows), state))
        progress(i, len(plan.rows), "verified")
