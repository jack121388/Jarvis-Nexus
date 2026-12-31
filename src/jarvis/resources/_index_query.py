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
    "presentation": (r"幻灯片|演示文稿|演示稿|简报|投影片|"
                     r"(?:ppt[xm]?|power[ -]?point)(?:[ -]+(?:presentations?|(?:slide[ -]*)?decks?|slides?))?|"
                     r"presentations?|(?:(?:pitch|slide)[ -]*)?decks?|slides?"),
    "spreadsheet": r"电子表格|表格|excel|xlsx?|spreadsheets?",
    "document": r"文档|文稿|word|docx?|documents?",
    "pdf": r"pdf(?:\s*文档|\s+documents?)?", "image": r"图片|照片|图像|相片|images?|photos?|pictures?",
    "audio": r"音乐|音频|录音|audio|music", "video": r"视频|影片|录像|videos?",
    "archive": r"压缩包|压缩文件|archives?", "text": r"文本文件|纯文本|txt",
    "code": r"源代码|代码文件|源文件|source code",
}
# Avoid eating a suffix or an English word inside a literal filename.
_KIND = re.compile("|".join(rf"(?P<{key}>(?<![a-z0-9.])(?:{pattern})(?![a-z0-9]))"
                            for key, pattern in _KINDS.items()))
# Device routing and host-side filters must protect the same literal spans.
# The apostrophe in "last month's" does not start a quoted phrase.
_QUOTED = (r'"[^"]+"|＂[^＂]+＂|“[^”]+”|‘[^’]+’|「[^」]+」|『[^』]+』'
           r"|(?<![a-zA-Z0-9])(?:'[^']+'|＇[^＇]+＇)")
_LITERAL = re.compile(
    r"(?:(?P<field>文件名|正文|内容|文中|里面)(?:中|里(?:面)?)?\s*(?:包含|含有?|有|提到|写着|写有)了?"
    r"""|(?:包含|含有|提到)了?(?=\s*["'＂＇“‘「『]))\s*"""
    rf"(?:(?P<quoted>{_QUOTED})|"
    r"""(?P<plain>[^\s,，。！？!?、"'＂＇“”‘’「」『』]+?)(?=的\s*(?:文件|""" + "|".join(_KINDS.values()) +
    r")|[\s,，。！？!?、]|$))"
    rf"|(?P<phrase>{_QUOTED})")
_BARE_FILE = re.compile(r"""[^\s,，。！？!?、"'＂＇“”‘’「」『』/\\:]+\.([a-z0-9]+)(?=[\s,，。！？!?、]|$)""")
_COLORS = {
    "dark": "深色 暗色 暗黑 深底 暗底 dark", "light": "浅色 亮色 浅底 light",
    "black": "黑色 黑底 纯黑色 纯黑 深黑色 黑 black", "white": "白色 白底 纯白色 纯白 白 white",
    "gray": "灰色 灰底 灰 gray grey", "red": "红色 红底 红 red", "orange": "橙色 橙底 橙 orange",
    "yellow": "黄色 黄底 黄 yellow", "green": "绿色 绿底 绿 green", "cyan": "青色 青底 青 cyan",
    "blue": "蓝色 蓝底 蓝 blue", "purple": "紫色 紫底 紫 purple", "pink": "粉色 粉底 粉 pink",
    "landscape": "横版 横向 横屏 landscape", "portrait": "竖版 竖向 纵向 竖屏 portrait", "square": "正方形 square",
}
_ALIASES = {word: tag for tag, words in _COLORS.items() for word in words.split()}
_COLOR = re.compile(r"(?<![a-z])(?:(?:背景(?:颜色|色)?|底色)\s*[是为:]?\s*|"
                    r"[以用](?=\S{1,4}[为做当]背景))?(" +
                    "|".join(sorted(_ALIASES, key=len, reverse=True)) +
                    r")(?![a-z])(?:[ -]*(?:[的为做当]?背景色?|的?主题(?![是为])|底色|底图|底|back(?:ground|drop)))?")
_CN_NUMBER = r"(?:[0-9]{1,2}|[一二三]?十[一二三四五六七八九]?|[一二三四五六七八九])"
_END_DAY = re.compile(rf"({_CN_NUMBER})\s*[日号]")
_END_WEEKDAY = re.compile(r"(?:星期|周)([一二三四五六日天])")
_DATE = re.compile(
    r"(?P<calendar>(?:(?P<year>(?:19|20|21)[0-9]{2}\s*年|前年|去年|今年)\s*)?"
    rf"(?<![0-9])(?P<month>{_CN_NUMBER})\s*月份?|(?P<relative_month>(?:上上?|本|这)个?月份?))"
    rf"(?:\s*(?P<day>{_CN_NUMBER})\s*[日号]|(?(year)(?P<bare_day>[0-9]{{1,2}})(?![0-9a-z])))?"
    r"|(?P<absolute>(?:19|20|21)[0-9]{2}(?:[-/.年][0-9]{1,2}(?:[-/.月][0-9]{1,2}[日号]?|月)?|年))"
    r"|(?P<recent>(?:过去|近|最近|last\s+|past\s+)\s*(?P<count>[0-9]{1,3}|[一二两三四五六七八九十])"
    r"\s*(?P<unit>天|日|周|个月|月|days?|weeks?|months?))"
    r"|(?P<relative>今天|今日|昨天|昨日|前天|(?:上上?|本|这)(?:个?星期|周)(?P<weekday>[一二三四五六日天])?|前年|去年|今年|"
    r"(?<![a-z])(?:today|yesterday|(?:this|last)\s+(?:week|month|year))(?![a-z]))")
_RANGE_KEYS = {f"{kind}_{end}" for kind in ("created", "modified") for end in ("from", "to")}
_FIELDS = ("name", "body", "description")
_DATE_ACTION = r"(?:修改|更改|编辑|更新|保存|创建|新建|生成|制作|完成)(?:时间|过)?|[做写改][过的了]"
_PRODUCTS = ("产品介绍", "产品简介", "产品演示", "产品概述", "产品展示", "产品说明")
# Two-line slide titles are stored with a single space between paragraphs.
_PRODUCTS += tuple("产品 " + phrase[2:] for phrase in _PRODUCTS)
_PRODUCTS += tuple("product" + sep + word for sep in (" ", "-", "_")
                   for word in ("overview", "intro", "pitch", "presentation"))


def classify(path):
    ext = path.suffix[1:].casefold()
    return _EXTENSIONS.get(ext, "other"), ext


def normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def outside_literals(text, rewrite):
    """Rewrite only natural language, retaining quotes and explicit field values."""
    parts, start = [], 0
    for match in _LITERAL.finditer(text):
        parts.extend((rewrite(text[start:match.start()]), match[0]))
        start = match.end()
    parts.append(rewrite(text[start:]))
    return "".join(parts)


def _without_request(text):
    text = re.sub(r"^(?:(?:can|could|would) you )?(?:please )?(?:help (?:me|us) )?"
                  r"(?=(?:find|show|search|look for)\b)", "", text.strip())
    return re.sub(r"^(?:(?:请|麻烦|给我|帮我|帮忙|我想|我要|我|找出|找到|找找|搜搜|"
                  r"(?:查找|搜索|找)(?:一?下)?|[搜查]一?下|"
                  r"please |find |show |search |look for |me |for )\s*)+", "", text.strip())


def _period_tail(tail):
    # A time suffix must not consume the start of a keyword like 内审 or 内容.
    if suffix := re.match(r"\s*(?:[以之]?内|期间)", tail):
        rest = tail[suffix.end():]
        if (not rest or _KIND.match(rest)
                or re.match(rf"[\s的,，。！？!?、]|(?:我(?:们)?)?(?:{_DATE_ACTION})", rest)):
            return rest
    return re.sub(r"^['’]s\b", "", tail)


def _month(day, delta):
    year, month = divmod(day.year * 12 + day.month - 1 + delta, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def _numeral(value):
    if value.isascii():
        return int(value)
    digits = "〇一二三四五六七八九"
    tens, sep, ones = value.replace("两", "二").partition("十")
    if not sep:
        return digits.index(tens)
    return 10 * digits.index(tens or "一") + digits.index(ones or "〇")


def _weekday(value):
    return "一二三四五六日".index(value.replace("天", "日"))


def _dates(match, today, anchor=None):
    day = timedelta(days=1)
    if match["calendar"]:
        if relative := match["relative_month"]:
            start = _month(today.replace(day=1), -relative.count("上"))
        else:
            month = _numeral(match["month"])
            # A bare month means its most recent occurrence. The second
            # month of a range inherits the first year, including rollovers.
            if year := match["year"]:
                year = int(year[:4]) if year[0].isdigit() else today.year - ("今年", "去年", "前年").index(year)
            elif anchor:
                year = anchor.year + int(month < anchor.month)
            else:
                year = today.year - int(month > today.month)
            start = date(year, month, 1)
        if value := match["day"] or match["bare_day"]:
            start = start.replace(day=_numeral(value))
            return start, start + day
        return start, _month(start, 1)
    if match["absolute"]:
        parts = [int(x) for x in re.findall(r"[0-9]+", match[0])]
        start = date(*(parts + [1] * (3 - len(parts))))
        return start, (_month(start, 12) if len(parts) == 1 else
                       _month(start, 1) if len(parts) == 2 else start + day)
    if match["recent"]:
        count, unit = _numeral(match["count"]), match["unit"]
        require(count > 0)
        end = today + day
        if unit in ("月", "个月") or unit.startswith("month"):
            return _month(end, -count), end
        return end - count * day * (7 if unit == "周" or unit.startswith("week") else 1), end
    text = match[0]
    if text in ("今天", "今日", "昨天", "昨日", "前天", "today", "yesterday"):
        offset = 2 if text == "前天" else int(text not in ("今天", "今日", "today"))
        return today - offset * day, today - (offset - 1) * day
    back = 2 if text.startswith(("上上", "前年")) else int(text.startswith(("上", "去", "last")))
    if "周" in text or "星期" in text or text.endswith("week"):
        start = today - (today.weekday() + 7 * back) * day
        if match["weekday"]:
            start += _weekday(match["weekday"]) * day
            return start, start + day
        return start, start + 7 * day
    if text.endswith(("年", "year")):
        return date(today.year - back, 1, 1), date(today.year - back + 1, 1, 1)
    start = _month(today.replace(day=1), -back)
    return start, _month(start, 1)


def _period(match, today, other=None):
    try:
        start, end = _dates(match, today)
        if other:
            if other.re is _END_DAY:
                end = start.replace(day=_numeral(other[1])) + timedelta(days=1)
            elif other.re is _END_WEEKDAY:
                # An unqualified weekday ends the range at its first occurrence
                # on or after the anchor, including across a week boundary.
                end = start + timedelta(days=1 + (_weekday(other[1]) - start.weekday()) % 7)
            else:
                end = _dates(other, today, start)[1]
            require(end > start)
        return tuple(datetime.combine(day, datetime.min.time()).timestamp() for day in (start, end))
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
        if not words[0] or (fields, words) in self.terms:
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

        def literal(match):
            if match["phrase"]:
                self._term(_FIELDS, match["phrase"][1:-1])
            else:
                phrase = match["plain"] or match["quoted"][1:-1].strip()
                if not phrase:
                    return match[0]
                self._term(("name",) if match["field"] == "文件名" else ("body",), phrase)
            return " "

        def filename(match):
            token = match[0]
            if match[1] not in _EXTENSIONS:
                return token
            stem = token.rsplit(".", 1)[0]
            # Keep a preceding qualifier ("昨天修改的红色.xlsx") outside
            # the literal. A date or colour in the basename is not a filter.
            prefix, sep, tail = stem.rpartition("的")
            if sep and (_DATE.search(prefix) or _COLOR.search(prefix)):
                stem = tail
            if not (_DATE.search(stem) or _COLOR.search(stem)):
                return token
            name = stem + "." + match[1]
            self._term(_FIELDS, name)
            return token.removesuffix(name) + " "

        # Keep dots inside filenames. A sentence-ending period must not
        # turn into a required substring after removing the date or type.
        text = text.rstrip(".") or text
        text = _LITERAL.sub(literal, text)
        if "." in text:
            request = _without_request(text)
            protected = _BARE_FILE.sub(filename, request)
            if protected != request:
                text = protected
        if match := _DATE.search(text):
            tail, other = text[match.end():], None
            if separator := re.match(r"\s*(?:至|到|~|—|through|to)\s*", tail):
                other = _DATE.match(tail, separator.end())
                if not other and (match["calendar"] or match["absolute"]):
                    other = _END_DAY.match(tail, separator.end())
                if not other and match["weekday"]:
                    other = _END_WEEKDAY.match(tail, separator.end())
                if other:
                    tail = tail[other.end():]
            start, end = _period(match, today, other)
            columns = ("mtime", "created")
            if re.search(r"修改|更改|改[过的了]|编辑|更新|保存|modified|edited|updated", text):
                columns = ("mtime",)
            elif re.search(r"创建|新建|生成|created", text):
                columns = ("created",)
            self._add("(" + " OR ".join(f"({col}>=? AND {col}<?)" for col in columns) + ")",
                      *((start, end) * len(columns)))
            text = text[:match.start()].removesuffix("从") + " " + _period_tail(tail)
            text = re.sub(_DATE_ACTION + r"|"
                          r"\b(?:(?:(?:i|we) )?(?:modified|edited|updated|created|made)|"
                          r"from|in|during|on)\b", " ", text)
        text = re.sub(r"\bproduct[ -](?:pitch|intro(?:duction)?|overview)\b", " 产品介绍 ", text)
        if match := _KIND.search(text):
            self._add("kind=?", match.lastgroup)
            prefix, suffix = text[:match.start()], text[match.end():].lstrip()
            # Excel 表格 and Word文档 each express one type. A different
            # kind or an intervening keyword still belongs to the query.
            while (alias := _KIND.match(suffix)) and alias.lastgroup == match.lastgroup:
                suffix = suffix[alias.end():].lstrip()
            if match.lastgroup == "presentation":
                prefix = re.sub(r"\bproduct[ -]+$", " 产品介绍 ", prefix)
            text = prefix + " " + suffix
        text = self._colors(text)
        text = _without_request(text)
        text = re.sub(r"(?:那一?|这一?|一)(?:个|份|张|本|套|些)|关于|主题[是为]|包含|带有|"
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
        matched, at, description_at = set(), None, None
        for fields, words in self.terms:
            for column in fields:
                for word in words:
                    pos = row[column].find(word)
                    if pos >= 0:
                        matched.add({"body": "content", "description": "tags"}.get(column, column))
                        if column == "body" and at is None:
                            at = pos
                        elif column == "description" and description_at is None:
                            description_at = pos
                        break
        snippet = row["original"] or row["body"]
        if at is None and description_at is not None:
            snippet, at = row["description"], description_at
        start = max(0, (at or 0) - 50)
        return dict(type=row["kind"], tags=row["tags"].split(), matched=sorted(matched),
                    snippet=("…" if start else "") + snippet[start:start + 180] +
                            ("…" if len(snippet) > start + 180 else ""))
