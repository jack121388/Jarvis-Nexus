"""Shared limits for the ordered employee roster and its optional profiles."""

from unicodedata import category, normalize


MAX_NAMES = 256
MAX_NAME_LENGTH = 32
MAX_SPECIALTIES = 256
MAX_INSTRUCTIONS = 2000
MAX_AVATAR = 12
OCCUPATIONS = ("auto", "engineer", "designer", "qa", "operations", "product", "reviewer")
EMPLOYEE_TOOLS = ("files", "shell", "git", "web", "testing", "design")


def clean_employee_text(value: str, *, instructions=False) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid employee text")
    maximum = MAX_INSTRUCTIONS if instructions else MAX_SPECIALTIES
    if instructions:
        value = value.replace("\r\n", "\n")
    if len(value) > maximum:
        raise ValueError("invalid employee text")
    for char in value:
        if instructions and char in "\n\t":
            continue
        if category(char) in ("Cc", "Cs", "Zl", "Zp") or "\u202a" <= char <= "\u202e":
            raise ValueError("invalid employee text")
    return value.strip()


def name_key(value: str) -> str:
    """Use one slot for case and compatibility variants, preserving display spelling."""
    return normalize("NFKC", value).strip().casefold()


def clean_name(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid name")
    value = normalize("NFC", value.strip())
    if not 1 <= len(value) <= MAX_NAME_LENGTH or not name_key(value):
        raise ValueError("invalid name")
    # A character assigned in a newer Unicode version can still be "Cn"
    # on a working Mac or Linux host. Do not disable its entire roster.
    for char in value:
        if char.isprintable():
            continue
        point = ord(char)
        if category(char) != "Cn" or (point & 0xFFFF) >= 0xFFFE or 0xFDD0 <= point <= 0xFDEF:
            raise ValueError("invalid name")
    return value


def clean_names(values: list[str]) -> list[str]:
    if not isinstance(values, list) or len(values) > MAX_NAMES:
        raise ValueError("invalid name list")
    result = []
    seen = set()
    for value in values:
        name = clean_name(value)
        key = name_key(name)
        if key in seen:
            raise ValueError("duplicate name")
        seen.add(key)
        result.append(name)
    return result
