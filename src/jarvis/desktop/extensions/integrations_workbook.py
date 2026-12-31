"""Worker-only, bounded UTF-8 table to one inert SpreadsheetML worksheet."""
from __future__ import annotations

import csv
from io import BytesIO, StringIO
import re
import zipfile

from . import manifest as spec
from .adapters import AdapterError


_FORMAT = "请选择 UTF-8 CSV 或 TSV，检查引号和各行列数。"
_LIMIT = "表格最多 20000 行、256 列、100000 个单元格。每格最多 32767 个 UTF-16 代码单元和 253 个换行符。"
_INVALID = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_ESCAPE = re.compile(r"_(?=[xX][a-fA-F0-9]{4}_)")
_CREDENTIAL = re.compile(r"(?:authorization|cookie|token|secret|otp|pwd|credentials?|令牌|凭证|配对码)", re.I)
_SHEET = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE = "http://schemas.openxmlformats.org/package/2006"
_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml."
_HEADER = b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
_PARTS = {
    "[Content_Types].xml": (
        f'<Types xmlns="{_PACKAGE}/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/xl/workbook.xml" ContentType="{_TYPE}sheet.main+xml"/>'
        f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{_TYPE}worksheet+xml"/></Types>'),
    "_rels/.rels": (
        f'<Relationships xmlns="{_PACKAGE}/relationships">'
        f'<Relationship Id="rId1" Type="{_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>'),
    "xl/workbook.xml": (
        f'<workbook xmlns="{_SHEET}" xmlns:r="{_REL}">'
        '<sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets></workbook>'),
    "xl/_rels/workbook.xml.rels": (
        f'<Relationships xmlns="{_PACKAGE}/relationships">'
        f'<Relationship Id="rId1" Type="{_REL}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'),
}


def _column(index):
    # The largest supported column is IV.
    high, low = divmod(index, 26)
    return (chr(64 + high) if high else "") + chr(65 + low)


def _text(value):
    if _INVALID.search(value):
        raise AdapterError(_FORMAT)
    if len(value.encode("utf-16-le")) > 65534 or value.count("\n") > 253:
        raise AdapterError(_LIMIT)
    spec.reject_secrets(value)
    # Escape literal Excel control sequences before XML metacharacters. XML
    # normalizes raw carriage returns, so a quoted CRLF needs a reference.
    value = _ESCAPE.sub("_x005F_", value)
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\r", "&#13;")


def _sheet(output, rows):
    output.write(_HEADER + (
        f'<worksheet xmlns="{_SHEET}"><sheetFormatPr defaultColWidth="18" defaultRowHeight="15"/>'
        '<sheetData>').encode())
    height = width = cells = 0
    for height, row in enumerate(rows, 1):
        cells += len(row)
        if height > 20_000 or len(row) > 256 or cells > 100_000:
            raise AdapterError(_LIMIT)
        if width and row and len(row) != width:
            raise AdapterError(_FORMAT)
        if not width and any(_CREDENTIAL.fullmatch(value.strip()) for value in row):
            raise spec.PluginError(spec.INPUT)
        width = width or len(row)
        line = [f'<row r="{height}">']
        for i, value in enumerate(row):
            # Inline strings only. Even =, @, URLs and long numbers are text.
            line.append(f'<c r="{_column(i)}{height}" t="inlineStr"><is>'
                        f'<t xml:space="preserve">{_text(value)}</t></is></c>')
        line.append("</row>")
        output.write("".join(line).encode("utf-8"))
    if not width:
        raise AdapterError(_FORMAT)
    output.write(b"</sheetData></worksheet>")
    return height, width


def workbook(stream, size, suffix):
    source = stream.read(size + 1)
    if len(source) != size:
        raise ValueError
    output = BytesIO()
    try:
        data = StringIO(source.decode("utf-8-sig"), newline="")
        rows = csv.reader(data, delimiter="," if suffix == ".csv" else "\t", strict=True)
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, body in _PARTS.items():
                archive.writestr(name, _HEADER + body.encode())
            with archive.open("xl/worksheets/sheet1.xml", "w") as sheet:
                height, width = _sheet(sheet, rows)
    except (UnicodeError, csv.Error):
        raise AdapterError(_FORMAT) from None
    payload = output.getvalue()
    spec.require(len(payload) <= spec.MAX_WORKBOOK, spec.TOO_LONG)
    return {"已新建工作簿": ".xlsx", "表格行数": height, "表格列数": width,
            "工作簿大小": f"{len(payload):,} B"}, payload
