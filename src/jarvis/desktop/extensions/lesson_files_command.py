"""Resolve local file requests into menu choices. No argument is a path or executable text."""
from __future__ import annotations

import re
import unicodedata

from ..i18n import tr
from . import lesson_files_engine as files
from .lesson_model import BAD_ARGUMENTS, NO_MATCH, REPEAT as _REPEAT, name_of, resolve
from .teaching_common import TeachingError, parameters


_BAD = "操作参数无效"
_PAIR = re.compile(r"([a-z_]+)\s*=\s*(\.?[a-z0-9]+°?)")
_QUOTE = re.compile(r'[“「《"]([^”」》"]+)[”」》"]')
_GROUP = re.compile(r"文件夹|目录|\b(?:folder|directory)\b")
_BATCH = re.compile(r"批量|这批|\bbatch\b")
_MULTIPLE = re.compile(r"多选文件|选择多个文件(?!夹)|\b(?:selected|multiple) files\b")
_SINGLE = re.compile(r"单个文件|这个文件(?!夹)|这份文件|导入文件(?!夹)|\b(?:this|single|one|import) file\b")
_CONVERT = re.compile(
    r"(?:转(?:换)?[为成]|导出为|导出(?=\s*\.?docx(?![a-z0-9_]))|保存为|"
    r"\b(?:to|as)\s+(?=\.?(?:json|csv|tsv|crlf|lf|bom|txt|md|mp4|mov|m4v|docx)(?![a-z0-9_])))"
    r"\s*\.?([a-z0-9]+)(?![a-z0-9_])"
)
_DISPLAY = re.compile(r"(?:显示方向|display orientation)\s*(?:调为|设为|改为|to)?\s*(\d+)\s*(?:°|度|degrees?)")
_DIRECTION = r"(?:顺时针|逆时针|向右旋转|向左旋转|\b(?:(?:counter|anti)[ -]?)?clockwise\b)"
_TURN = re.compile(
    rf"({_DIRECTION})\s*(?:旋转|转)?\s*(\d+)\s*(?:°|度|degrees?)|"
    rf"(\d+)\s*(?:°|度|degrees?)\s*({_DIRECTION})"
)
_NEGATION = re.compile(r"不|别|勿|取消|无需|禁止|\b(?:not|don['’]t|never|except)\b")
_REMOVE_AUDIO = re.compile(
    r"静音|(?:移除|去除|去掉|删除|去)(?:视频的?)?(?:所有|全部)?(?:音轨|音频|原声|声音)|"
    r"\b(?:mute|(?:remove|strip) (?:all |the )?(?:audio(?: tracks?)?|sound))\b"
)
_KEEP_AUDIO = re.compile(r"保留(?:所有|全部)?(?:音轨|音频|原声|声音)|\bkeep (?:the )?(?:audio|sound)\b")
_AUDIO = re.compile(r"音轨|音频|原声|声音|静音|\b(?:audio|sound|mute|unmute)\b")
_AMBIGUOUS_AUDIO = re.compile(
    r"第.+轨|音轨\s*\d|声道|一条|片段|部分|一段|选段|片头|片尾|开头|结尾|前半|后半|秒|分钟|"
    r"配音|人声|旁白|音乐|背景|对白|伴奏|"
    r"\d+:\d+|\d+\s*(?:%|ms\b|s\b|min\b)|"
    r"\b(?:only|track\s*\d+|channels?|music|vocals?|voice|parts?|segments?|seconds?|minutes?|"
    r"first\s+\d+|last\s+\d+)\b"
)
_EXT = re.compile(r"(?<![a-z0-9_])(?:txt|md|csv|tsv|mp4|m4v|mov)(?![a-z0-9_])")
_DOCX = re.compile(r"(?<![a-z0-9_])docx(?![a-z0-9_])")
_FILE_REQUEST = re.compile(r"文件|目录|视频|(?a:\b(?:videos?|folder|directory|files?)\b|\binput\s*=)")


def application(items, text):
    """Resolve an app lesson to foreground review or an inert DOCX setup, never both."""
    index, values = resolve(items, text)
    row = items[index]
    phrase = unicodedata.normalize("NFKC", text.strip()).casefold().rstrip(".。!")
    if phrase == name_of(row["name"]):
        return index, values, ""
    if _DOCX.search(phrase):
        # A document request must have one explicit destination. Never infer
        # an input path or treat an unsupported conversion as a toolbar replay.
        conversions = list(_CONVERT.finditer(phrase))
        sources = set(_EXT.findall(phrase))
        if (row["app"] not in ("word", "libreoffice") or len(conversions) != 1 or conversions[0][1] != "docx"
                or len(_DOCX.findall(phrase)) != 1 or len(sources) > 1
                or _NEGATION.search(phrase) or _AUDIO.search(phrase)
                or tr("视频").casefold() in phrase or re.search(r"视频|(?a:\bvideos?\b)", phrase)):
            raise TeachingError(NO_MATCH)
        if not sources:
            # An omitted input type can use the file panel default. Do not
            # reinterpret an unrecognized format before the conversion as TXT.
            before = phrase[:conversions[0].start()].rstrip(' ,”」》"')
            if not (before.endswith(name_of(row["name"])) or before.endswith("上次示范")
                    or any(alias.end() == len(before) for alias in _REPEAT.finditer(before))):
                raise TeachingError(NO_MATCH)
        source = "." + next(iter(sources), "txt")
        if source not in files.TEXT:
            raise TeachingError(NO_MATCH)
        if parameters(row["steps"]) and not values:
            raise TeachingError(BAD_ARGUMENTS)
        return index, values, source
    if (_FILE_REQUEST.search(phrase) or _EXT.search(phrase) or _CONVERT.search(phrase)
            or _AUDIO.search(phrase) or _DISPLAY.search(phrase) or _TURN.search(phrase)
            or any(tr(label).casefold() in phrase for label in ("文件夹", "多选文件", "导入文件", "视频"))):
        raise TeachingError(NO_MATCH)
    return index, values, ""


def family(ext):
    return next(group for group in (files.TEXT, files.TABLE, files.MOVIE) if ext in group)


def _set(values, key, value):
    if key in values and values[key] != value:
        raise TeachingError(_BAD)
    values[key] = value


def _audio(context, values, ext, default):
    """Only explicit, unambiguous whole-track requests can change a movie recipe."""
    if _AUDIO.search(context):
        if (_NEGATION.search(context) or _AMBIGUOUS_AUDIO.search(context)
                or _AUDIO.search(_KEEP_AUDIO.sub(" ", _REMOVE_AUDIO.sub(" ", context)))):
            raise TeachingError(_BAD)
        if _REMOVE_AUDIO.search(context):
            _set(values, "audio", "remove")
        if _KEEP_AUDIO.search(context):
            _set(values, "audio", "keep")
    if "audio" not in values:
        return
    audio = values.pop("audio")
    if ext not in files.MOVIE or audio not in ("remove", "keep"):
        raise TeachingError(_BAD)
    if audio == "remove":
        if values.get("index", "fast") not in ("mute", "fast"):
            raise TeachingError(_BAD)
        values["index"] = "mute"
    elif values.get("index") == "mute":
        raise TeachingError(_BAD)
    elif default == "mute":
        values.setdefault("index", "fast")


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
            elif key == "display" and value.removesuffix("°").isdigit():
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
        index, _ = resolve(items, phrase)
        context = phrase.replace(name_of(items[index]["name"]), " ")
    repeat = (_REPEAT.search(context) or localized and localized in context or "上次示范" in context)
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
    if _DOCX.search(context):
        raise TeachingError(NO_MATCH)
    ext, *defaults = files.parameters(items[index]["steps"])
    if "保留索引位置" in context:
        _set(values, "index", "keep")
    _audio(context, values, ext, defaults[0])
    if _GROUP.search(context) or tr("文件夹").casefold() in context:
        _set(values, "input", "folder")
    if _MULTIPLE.search(context) or tr("多选文件").casefold() in context:
        _set(values, "input", "files")
    if _SINGLE.search(context) or tr("导入文件").casefold() in context.replace("导入文件夹", ""):
        _set(values, "input", "file")
    if _BATCH.search(context):
        # A batch may be a selection of files or a folder. Explicit choices win.
        if values.get("input") == "file":
            raise TeachingError(_BAD)
        values.setdefault("input", "folder")
    if tr("视频").casefold() in context or re.search(r"\bvideos?\b", context):
        if ext not in files.MOVIE:
            raise TeachingError(_BAD)
    for angle in _DISPLAY.findall(context):
        _set(values, "display", angle)
    turns = _TURN.findall(context)
    if len(turns) > 1 or re.search(_DIRECTION, _TURN.sub(" ", context)):
        raise TeachingError(_BAD)
    for before, first, second, after in turns:
        if (first or second) != "90" or _NEGATION.search(context):
            raise TeachingError(_BAD)
        _set(values, "display", "cw" if (before or after) in ("顺时针", "向右旋转", "clockwise") else "ccw")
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
        if ext in files.MOVIE:
            lines.append("audio=remove   ·   audio=keep")
    return tr("运行参数") + "\n" + "\n".join(lines)
