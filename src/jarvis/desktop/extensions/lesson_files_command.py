"""Resolve local file requests into menu choices. No argument is a path or executable text."""
from __future__ import annotations

import re
import unicodedata

from ..i18n import tr
from . import lesson_files_engine as files
from .lesson_model import NO_MATCH, name_of, resolve
from .teaching_common import TeachingError


_BAD = "操作参数无效"
_PAIR = re.compile(r"([a-z_]+)\s*=\s*(\.?[a-z0-9]+°?)")
_QUOTE = re.compile(r'[“「《"]([^”」》"]+)[”」》"]')
_REPEAT = re.compile(r"上次(?:教给?你)?的(?:方法|方式|做法|操作|步骤|流程)|\blast (?:method|recipe|demonstration)\b")
_GROUP = re.compile(r"批量|这批|文件夹|目录|\b(?:batch|folder|directory)\b")
_MULTIPLE = re.compile(r"多选文件|选择多个文件(?!夹)|\b(?:selected|multiple) files\b")
_SINGLE = re.compile(r"单个文件|这个文件(?!夹)|这份文件|导入文件(?!夹)|\b(?:this|single|one|import) file\b")
_CONVERT = re.compile(
    r"(?:转(?:换)?[为成]|导出为|保存为|\b(?:to|as)\s+(?=\.?(?:json|csv|tsv|crlf|lf|bom|txt|md|mp4|mov|m4v)\b))"
    r"\s*\.?([a-z0-9]+)(?![a-z0-9_])"
)
_DISPLAY = re.compile(r"(?:显示方向|display orientation)\s*(?:调为|设为|改为|to)?\s*(\d+)\s*(?:°|度|degrees?)")
_EXT = re.compile(r"(?<![a-z0-9_])(?:txt|md|csv|tsv|mp4|m4v|mov)(?![a-z0-9_])")


def family(ext):
    return next(group for group in (files.TEXT, files.TABLE, files.MOVIE) if ext in group)


def _set(values, key, value):
    if key in values and values[key] != value:
        raise TeachingError(_BAD)
    values[key] = value


def _split(phrase):
    """Only enum bindings at the end of the phrase are accepted."""
    values = {}
    if "=" in phrase:
        start = re.search(r"(?<![a-z0-9_])[a-z_]+\s*=", phrase)
        if not start or "=" in phrase[:start.start()]:
            raise TeachingError(_BAD)
        tail = phrase[start.start():]
        phrase = phrase[:start.start()].rstrip(" ,")
        for pair in re.split(r"\s*,\s*|\s+(?=[a-z_]+\s*=)", tail):
            match = _PAIR.fullmatch(pair)
            if not match or match[1] in values:
                raise TeachingError(_BAD)
            key, value = match.groups()
            if key == "ext":
                value = value.removeprefix(".")
            elif key == "display":
                value = value.removesuffix("°")
            values[key] = value
    return phrase, values


def _lesson(items, phrase):
    """A last-taught reference must never override a conflicting named method."""
    for i, row in enumerate(items):
        if name_of(row["name"]) == phrase:
            return i, ""
    quotes = _QUOTE.findall(phrase)
    localized = unicodedata.normalize("NFKC", tr("上次教你的方法")).strip().casefold()
    if len(quotes) > 1 or any(c in _QUOTE.sub("", phrase) for c in '“「《"”」》'):
        raise TeachingError(NO_MATCH)
    if quotes:
        names = [i for i, row in enumerate(items) if name_of(row["name"]) == quotes[0]]
        if len(names) == 1:
            context = _QUOTE.sub(" ", phrase)
            index = names[0]
        elif quotes[0] == localized or _REPEAT.fullmatch(quotes[0]):
            context = _QUOTE.sub("上次教你的方法", phrase)
            index = 0
        else:
            raise TeachingError(NO_MATCH)
    else:
        context = _REPEAT.sub("上次教你的方法", phrase)
        index, _ = resolve(items, context)
        context = context.replace(name_of(items[index]["name"]), " ")
    repeat = (_REPEAT.search(context) or localized and localized in context or "上次示范" in context
              or re.search(r"\blast lesson\b", context))
    if repeat:
        if index:
            raise TeachingError(NO_MATCH)
        remaining = _REPEAT.sub(" ", context).replace("上次示范", " ")
        if localized:
            remaining = remaining.replace(localized, " ")
        for row in items[1:]:
            if re.search(r"(?<![a-z0-9_])" + re.escape(name_of(row["name"])) + r"(?![a-z0-9_])", remaining):
                raise TeachingError(NO_MATCH)
    return index, context


def command(items, text):
    """Return the selected method, optional native picker type, and validated per-run settings."""
    phrase = unicodedata.normalize("NFKC", text.strip()).casefold().rstrip(".。!")
    if not items or not phrase or len(phrase) > 512 or not phrase.isprintable():
        raise TeachingError(NO_MATCH)
    if any(c in phrase for c in "/\\;|$\x60<>") or "&&" in phrase:
        raise TeachingError(_BAD)
    phrase, values = _split(phrase)
    index, context = _lesson(items, phrase)
    ext, *defaults = files.parameters(items[index]["steps"])
    if _GROUP.search(context) or tr("文件夹").casefold() in context:
        _set(values, "input", "folder")
    if _MULTIPLE.search(context) or tr("多选文件").casefold() in context:
        _set(values, "input", "files")
    if _SINGLE.search(context) or tr("导入文件").casefold() in context.replace("导入文件夹", ""):
        _set(values, "input", "file")
    if tr("视频").casefold() in context or re.search(r"\bvideos?\b", context):
        if ext not in files.MOVIE:
            raise TeachingError(_BAD)
    for angle in _DISPLAY.findall(context):
        _set(values, "display", angle)
    for target in _CONVERT.findall(_DISPLAY.sub(" ", context)):
        _set(values, "format", target)
    for suffix in _EXT.findall(_CONVERT.sub(" ", context)):
        _set(values, "ext", suffix)
    mode = values.pop("input", "")
    source = "." + values.pop("ext", ext[1:])
    if mode not in ("", "file", "files", "folder") or source not in family(ext):
        raise TeachingError(_BAD)
    selected = [values.pop(action, default)
                for (action, _), default in zip(files.options(source), defaults)]
    if values:
        raise TeachingError(_BAD)
    return index, mode, files.parameters(files.steps(source, *selected))


def usage(ext):
    """The language-neutral enum tokens are identical to the stored action values."""
    lines = [f'{tr("导入文件")}   input=file   ·   {tr("多选文件")}   input=files   ·   {tr("选择文件夹")}   input=folder']
    if ext:
        lines.append(tr("来源文件") + "   " + "   ".join("ext=" + value[1:] for value in family(ext)))
        for title, (key, values) in zip(("处理方式", "处理选项", "导出命名"), files.options(ext)):
            lines.append(tr(title) + "   " + "   ".join(key + "=" + value for value in values))
    return tr("运行参数") + "\n" + "\n".join(lines)
