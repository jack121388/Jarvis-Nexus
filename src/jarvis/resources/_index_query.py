"""Small deterministic search grammar. Explicit fields always remain literal."""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
import re
import unicodedata

from .files_paths import number, require
from .protocol import ResourceError


_TYPES = {
    "presentation": "ppt pptx pptm pot potx pps ppsx odp key",
    "document": "doc docx docm dot dotx odt pages rtf epub",
    "spreadsheet": "xls xlsx xlsm xlsb ods numbers csv tsv",
    "image": "png jpg jpeg heic heif tif tiff bmp gif apng webp avif svg ico dng raw psd",
    "video": "mp4 mov mkv avi m4v webm mpeg mpg wmv flv ts m2ts",
    "audio": "mp3 m4a wav flac aac ogg opus aif aiff wma",
    "archive": "zip rar tar gz tgz bz2 7z xz zst jar war dmg iso",
    "text": "txt md markdown rst log adoc tex srt vtt",
    "code": "py js jsx mjs tsx vue css html htm java c cc cpp h hpp go rs rb php swift kt sh ps1 "
            "bat lua sql yaml yml xml json jsonl toml ini cs dart scala r",
    "pdf": "pdf",
}
_EXTENSIONS = {ext: kind for kind, names in _TYPES.items() for ext in names.split()}
_KINDS = {
    "presentation": r"幻灯片|演示文稿|演示稿|简报|投影片|pptx?|presentations?|(?:(?:pitch|slide)[ -]*)?decks?|slides?",
    "spreadsheet": r"电子表格|表格|excel|xlsx?|spreadsheets?",
    "document": r"文档|文稿|word|docx?|documents?",
    "pdf": r"pdf", "image": r"图片|照片|图像|相片|images?|photos?|pictures?",
    "audio": r"音乐|音频|录音|audio|music", "video": r"视频|影片|录像|videos?",
    "archive": r"压缩包|压缩文件|archives?", "text": r"文本文件|纯文本|txt",
    "code": r"源代码|代码文件|源文件|source code",
}
# Avoid eating a suffix or an English word inside a literal filename.
_KIND = re.compile("|".join(rf"(?P<{key}>(?<![a-z0-9.])(?:{pattern})(?![a-z0-9]))"
                            for key, pattern in _KINDS.items()))
_COLORS = {
    "dark": "深色 暗色 暗黑 深底 暗底 dark", "light": "浅色 亮色 浅底 light",
    "black": "黑色 黑底 纯黑 黑 black", "white": "白色 白底 纯白 白 white",
    "gray": "灰色 灰底 灰 gray grey", "red": "红色 红底 红 red", "orange": "橙色 橙底 橙 orange",
    "yellow": "黄色 黄底 黄 yellow", "green": "绿色 绿底 绿 green", "cyan": "青色 青底 青 cyan",
    "blue": "蓝色 蓝底 蓝 blue", "purple": "紫色 紫底 紫 purple", "pink": "粉色 粉底 粉 pink",
    "landscape": "横版 横向 横屏 landscape", "portrait": "竖版 竖向 纵向 竖屏 portrait", "square": "正方形 square",
}
_ALIASES = {word: tag for tag, words in _COLORS.items() for word in words.split()}
_COLOR = re.compile(r"(?<![a-z])(" + "|".join(sorted(_ALIASES, key=len, reverse=True)) +
                    r")(?![a-z])(?:[ -]*(?:的?背景|底色|底图|底|back(?:ground|drop)))?")
_DATE = re.compile(
    r"(?P<absolute>(?:19|20|21)[0-9]{2}(?:[-/.年][0-9]{1,2}(?:[-/.月][0-9]{1,2}[日号]?|月)?|年))"
    r"|(?P<recent>(?:过去|近|最近|last\s+|past\s+)\s*([0-9]{1,3}|[一二两三四五六七八九十])"
    r"\s*(天|日|周|个月|月|days?|weeks?|months?))"
    r"|(?P<relative>今天|今日|昨天|昨日|前天|(?:上上?|本|这)(?:个?月|(?:个?星期|周)[一二三四五六日天]?)|去年|今年|"
    r"(?<![a-z])(?:today|yesterday|(?:this|last)\s+(?:week|month|year))(?![a-z]))")
_RANGE_KEYS = {f"{kind}_{end}" for kind in ("created", "modified") for end in ("from", "to")}
_FIELDS = ("name", "body", "description")
_PRODUCTS = ("产品介绍", "产品简介", "产品演示", "产品概述", "产品展示", "产品说明", "product overview",
             "product introduction", "product pitch", "product presentation")


def classify(path):
    ext = path.suffix[1:].casefold()
    return _EXTENSIONS.get(ext, "other"), ext


def normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _month(day, delta):
    year, month = divmod(day.year * 12 + day.month - 1 + delta, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def _dates(match, today):
    day = timedelta(days=1)
    if match["absolute"]:
        parts = [int(x) for x in re.findall(r"[0-9]+", match[0])]
        start = date(*(parts + [1] * (3 - len(parts))))
        return start, (_month(start, 12) if len(parts) == 1 else
                       _month(start, 1) if len(parts) == 2 else start + day)
    if match["recent"]:
        value, unit = match[3], match[4]
        count = int(value) if value.isascii() else "〇一二三四五六七八九十".index(value.replace("两", "二"))
        require(count > 0)
        end = today + day
        if unit in ("月", "个月") or unit.startswith("month"):
            return _month(end, -count), end
        return end - count * day * (7 if unit == "周" or unit.startswith("week") else 1), end
    text = match[0]
    if text in ("今天", "今日", "昨天", "昨日", "前天", "today", "yesterday"):
        offset = 2 if text == "前天" else int(text not in ("今天", "今日", "today"))
        return today - offset * day, today - (offset - 1) * day
    back = 2 if text.startswith("上上") else int(text.startswith(("上", "去", "last")))
    if "周" in text or "星期" in text or text.endswith("week"):
        start = today - (today.weekday() + 7 * back) * day
        if text[-1] in "一二三四五六日天":
            start += "一二三四五六日".index(text[-1].replace("天", "日")) * day
            return start, start + day
        return start, start + 7 * day
    if text.endswith(("年", "year")):
        return date(today.year - back, 1, 1), date(today.year - back + 1, 1, 1)
    start = _month(today.replace(day=1), -back)
    return start, _month(start, 1)


def _period(match, today):
    try:
        return tuple(datetime.combine(day, datetime.min.time()).timestamp() for day in _dates(match, today))
    except (OverflowError, ValueError, OSError):
        raise ResourceError("invalid") from None


class Query:
    def __init__(self, values, today=None):
        require(not values.keys() - {"query", "name", "content", "type", "tags", "cursor", "limit"} - _RANGE_KEYS)
        self.limit = number(values.get("limit", 40), 1, 100)
        self.cursor = values.get("cursor", "")
        require(type(self.cursor) is str and len(self.cursor) <= 128)
        self.where, self.args, self.terms, self.candidates = [], [], [], []

        def field(key):
            value = values.get(key, "")
            require(type(value) is str and len(value) <= 512 and "\0" not in value)
            return normalize(value)

        kind = field("type").removeprefix(".")
        if kind and kind != "all":
            require(re.fullmatch(r"[a-z0-9_+-]{1,24}", kind))
            self._add("kind=?" if kind in _TYPES or kind == "other" else "ext=?", kind)
        for key, column in (("created", "created"), ("modified", "mtime")):
            bounds = (values.get(key + "_from"), values.get(key + "_to"))
            for bound, op in zip(bounds, (">=", "<")):
                if bound is not None:
                    require(type(bound) in (int, float) and -62135596800 <= bound <= 253402300800)
                    self._add(f"{column}{op}?", bound)
            require(None in bounds or bounds[0] < bounds[1])
        self._term(("name",), field("name"))
        self._term(("body",), field("content"))
        if tags := field("tags"):
            for word in self._colors(tags, explicit=True).split():
                self._term(("description",), word)
        self._natural(field("query"), today or date.today())

    def _add(self, condition, *args):
        self.where.append(condition)
        self.args.extend(args)

    def _term(self, fields, *words):
        if not words[0]:
            return
        require(len(self.terms) < 32)
        self.terms.append((fields, words))
        conditions, args = [], []
        for column in fields:
            for word in words:
                conditions.append(f"instr({column},?)")
                args.append(word)
        self._add("(" + " OR ".join(conditions) + ")", *args)
        # Only use safe trigrams as a prefilter. Verify all literal substrings
        # in SQLite, including punctuation, short Chinese words and FTS syntax.
        if fields != ("tags",) and all(len(x) >= 3 for x in words):
            phrases = sorted({'"' + word[:3].replace('"', '""') + '"' for word in words})
            self.candidates.append("(" + " OR ".join(phrases) + ")")

    def _colors(self, text, explicit=False):
        def color(match):
            value = match[1]
            if not explicit and value == match[0] and len(value) == 1:
                return match[0]
            self._term(("tags",), " " + _ALIASES[value] + " ")
            return " "
        return _COLOR.sub(color, text)

    def _natural(self, text, today):
        if not text:
            return
        if text.startswith('"') and text.endswith('"') and len(text) > 2:
            self._term(_FIELDS, text[1:-1])
            return
        if match := _DATE.search(text):
            start, end = _period(match, today)
            tail = text[match.end():]
            if separator := re.match(r"\s*(?:至|到|~|—|through|to)\s*", tail):
                if other := _DATE.match(tail, separator.end()):
                    end = _period(other, today)[1]
                    require(end > start)
                    tail = tail[other.end():]
            columns = ("mtime", "created")
            if re.search(r"修改|更改|编辑|更新|保存|modified|edited|updated", text):
                columns = ("mtime",)
            elif re.search(r"创建|新建|生成|created", text):
                columns = ("created",)
            self._add("(" + " OR ".join(f"({col}>=? AND {col}<?)" for col in columns) + ")",
                      *((start, end) * len(columns)))
            text = text[:match.start()].removesuffix("从") + " " + re.sub(r"^['’]s\b", "", tail)
            text = re.sub(r"(?:修改|更改|编辑|更新|保存|创建|新建|生成|制作|完成)(?:时间)?|做过|做的|写的|"
                          r"\b(?:modified|edited|updated|created|made|from|in|during|on)\b", " ", text)
        text = re.sub(r"\bproduct[ -](?:pitch|introduction|overview)\b", " 产品介绍 ", text)
        if match := _KIND.search(text):
            self._add("kind=?", match.lastgroup)
            text = text[:match.start()] + " " + text[match.end():]
        text = self._colors(text)
        text = re.sub(r"^(?:(?:请|麻烦|给我|帮我|帮忙|我想|我要|我|查找|搜索|找出|找到|找一下|找找|找|"
                      r"please |find |show |search |me |for )\s*)+", "", text.strip())
        text = re.sub(r"(?:那一?|这一?|一)(?:个|份|张|本|套|些)|关于|包含|带有|"
                      r"\b(?:the|a|an|with|that|my)\b", " ", text)
        for word in re.split(r"[\s,，。！？!?、]+", text):
            word = word.strip("的了“”\"'")
            if word and word not in ("文件", "file", "files"):
                self._term(_FIELDS, *(_PRODUCTS if word in _PRODUCTS else (word,)))

    def select(self, fts, before, *, ocr=False):
        clauses, args = self.where.copy(), self.args.copy()
        if fts and self.candidates:
            terms = " AND ".join(self.candidates)
            matches = "SELECT rowid FROM terms WHERE terms MATCH ?"
            args.append(terms)
            if ocr:
                matches += " UNION ALL SELECT rowid FROM image_terms WHERE image_terms MATCH ?"
                args.append(terms)
            clauses.append("id IN (" + matches + ")")
        if before:
            clauses.append("(mtime,id)<(?,?)")
            args.extend(before)
        sql = "SELECT * FROM searchable" if ocr else "SELECT * FROM documents"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        return sql + " ORDER BY mtime DESC, id DESC LIMIT ?", args + [max(64, self.limit + 1)]

    def describe(self, row):
        matched, at = set(), None
        for fields, words in self.terms:
            for column in fields:
                for word in words:
                    pos = row[column].find(word)
                    if pos >= 0:
                        matched.add({"body": "content", "description": "tags"}.get(column, column))
                        if column == "body" and at is None:
                            at = pos
                        break
        start = max(0, (at or 0) - 50)
        snippet = row["original"] or row["body"]
        return dict(type=row["kind"], tags=row["tags"].split(), matched=sorted(matched),
                    snippet=("…" if start else "") + snippet[start:start + 180] +
                            ("…" if len(snippet) > start + 180 else ""))
