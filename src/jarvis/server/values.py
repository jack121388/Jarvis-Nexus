"""Identifiers, text and filenames shared by requests and stored records."""
import re
import secrets
import unicodedata


def uid():
    return secrets.token_hex(16)


def require(test, message="请求内容有误"):
    if not test:
        raise ValueError(message)


def validate_request_id(value):
    require(isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value),
            "无效的请求编号")

def clean(value, length, default=""):
    if value is None:
        return default
    require(isinstance(value, str))
    value = value.strip()
    require(len(value) <= length and "\x00" not in value, "内容过长或包含无效字符")
    return value


def filename(value):
    name = unicodedata.normalize("NFC", clean(value, 160))
    require(name and len(name.encode("utf-8")) <= 255 and name not in (".", "..") and not any(
        ord(c) < 32 or c in '<>:"/\\|?*' for c in name), "请更换文件或项目名称")
    return name
