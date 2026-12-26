"""CSV / XLSX 表格读取。仅使用 Python 标准库，金额保持字符串。"""

from __future__ import annotations

import csv
import io
import zipfile
from typing import Any
from xml.etree import ElementTree as ET

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


class TabularError(ValueError):
    """表格无法解析。"""


def read_table(filename: str, content: bytes) -> tuple[list[str], list[dict[str, str]]]:
    name = (filename or "").lower()
    if name.endswith(".csv") or name.endswith(".txt"):
        return _read_csv(content)
    if name.endswith(".xlsx"):
        return _read_xlsx(content)
    if name.endswith(".xls"):
        raise TabularError("不支持旧版 .xls，请另存为 .xlsx 或 .csv")
    # 尝试按内容识别
    if content[:2] == b"PK":
        return _read_xlsx(content)
    return _read_csv(content)


def _read_csv(content: bytes) -> tuple[list[str], list[dict[str, str]]]:
    text = _decode(content)
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    rows = list(reader)
    if not rows:
        raise TabularError("文件为空")
    headers = [h.strip() for h in rows[0]]
    if not any(headers):
        raise TabularError("缺少表头")
    records: list[dict[str, str]] = []
    for raw in rows[1:]:
        if not any(str(cell).strip() for cell in raw):
            continue
        item: dict[str, str] = {}
        for idx, header in enumerate(headers):
            if not header:
                continue
            item[header] = raw[idx].strip() if idx < len(raw) else ""
        records.append(item)
    return headers, records


def _decode(content: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise TabularError("无法解码文件，请使用 UTF-8 CSV 或 XLSX")


def _read_xlsx(content: bytes) -> tuple[list[str], list[dict[str, str]]]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise TabularError("XLSX 文件损坏") from exc
    shared = _shared_strings(archive)
    sheet_name = _first_sheet_path(archive)
    try:
        xml = archive.read(sheet_name)
    except KeyError as exc:
        raise TabularError("XLSX 缺少工作表") from exc
    root = ET.fromstring(xml)
    rows_xml = root.findall("m:sheetData/m:row", NS)
    matrix: list[list[str]] = []
    for row in rows_xml:
        cells: dict[int, str] = {}
        max_idx = -1
        for cell in row.findall("m:c", NS):
            ref = cell.get("r") or ""
            idx = _col_index(ref)
            max_idx = max(max_idx, idx)
            cells[idx] = _cell_value(cell, shared)
        if max_idx < 0:
            continue
        matrix.append([cells.get(i, "") for i in range(max_idx + 1)])
    if not matrix:
        raise TabularError("工作表为空")
    headers = [h.strip() for h in matrix[0]]
    records: list[dict[str, str]] = []
    for raw in matrix[1:]:
        if not any(str(cell).strip() for cell in raw):
            continue
        item = {}
        for idx, header in enumerate(headers):
            if not header:
                continue
            item[header] = raw[idx].strip() if idx < len(raw) else ""
        records.append(item)
    return headers, records


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        xml = archive.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = ET.fromstring(xml)
    values: list[str] = []
    for si in root.findall("m:si", NS):
        texts = [node.text or "" for node in si.findall(".//m:t", NS)]
        values.append("".join(texts))
    return values


def _first_sheet_path(archive: zipfile.ZipFile) -> str:
    names = archive.namelist()
    if "xl/worksheets/sheet1.xml" in names:
        return "xl/worksheets/sheet1.xml"
    for name in names:
        if name.startswith("xl/worksheets/sheet") and name.endswith(".xml"):
            return name
    raise TabularError("XLSX 缺少工作表")


def _col_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha())
    if not letters:
        return 0
    value = 0
    for ch in letters:
        value = value * 26 + (ord(ch.upper()) - 64)
    return value - 1


def _cell_value(cell: ET.Element, shared: list[str]) -> str:
    cell_type = cell.get("t")
    if cell_type == "s":
        raw = cell.find("m:v", NS)
        if raw is None or raw.text is None:
            return ""
        idx = int(raw.text)
        return shared[idx] if 0 <= idx < len(shared) else ""
    if cell_type == "inlineStr":
        texts = [node.text or "" for node in cell.findall(".//m:t", NS)]
        return "".join(texts)
    raw = cell.find("m:v", NS)
    if raw is None or raw.text is None:
        return ""
    return raw.text


def write_csv(headers: list[str], rows: list[list[Any]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(headers)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


def write_xlsx(headers: list[str], rows: list[list[Any]]) -> bytes:
    """写出最小 XLSX（共享字符串），便于模板下载。"""
    shared: list[str] = []
    index: dict[str, int] = {}

    def sid(text: str) -> int:
        if text not in index:
            index[text] = len(shared)
            shared.append(text)
        return index[text]

    sheet_rows = []
    all_rows = [headers, *[[("" if v is None else str(v)) for v in row] for row in rows]]
    for r_idx, row in enumerate(all_rows, start=1):
        cells = []
        for c_idx, value in enumerate(row):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            cells.append(f'<c r="{ref}" t="s"><v>{sid(value)}</v></c>')
        sheet_rows.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
    shared_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="{0}" uniqueCount="{0}">'.format(len(shared))
        + "".join(f"<si><t>{_xml_escape(text)}</t></si>" for text in shared)
        + "</sst>"
    )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows)}</sheetData></worksheet>'
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
        "</Relationships>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        "</Types>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", rels)
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        archive.writestr("xl/worksheets/sheet1.xml", sheet_xml)
        archive.writestr("xl/sharedStrings.xml", shared_xml)
    return buffer.getvalue()


def _col_letter(index: int) -> str:
    result = ""
    n = index + 1
    while n:
        n, rem = divmod(n - 1, 26)
        result = chr(65 + rem) + result
    return result


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
