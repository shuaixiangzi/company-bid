"""Bounded, read-only native XLSX evidence. Formulae are never evaluated."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from pathlib import PurePosixPath
import re

from .platform.uploads import LibraryProblem, _office_archive, _xml


_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_P = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_A1 = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})\Z")
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d{1,3})?\Z", re.ASCII)
_DECIMAL_FORMAT = re.compile(r"([#0,]*0)(?:\.(0{1,12}))?(%)?\Z")
_MAX_SHEETS = 64
_MAX_ROWS = 20_000
_MAX_COLUMNS = 512
_MAX_CELLS = 120_000
_MAX_TEXT = 16 * 1024 * 1024
_MAX_MERGES = 65_536
_EXCEL_MAX_ROWS = 1_048_576
_EXCEL_MAX_COLUMNS = 16_384
_BUILTIN_FORMATS = {1: "0", 2: "0.00", 3: "#,##0", 4: "#,##0.00", 9: "0%", 10: "0.00%"}


def _require(condition, code="upload_corrupted"):
    if not condition:
        raise LibraryProblem(code)


def _bounded_int(value, maximum, minimum=0):
    _require(isinstance(value, str) and re.fullmatch(r"[0-9]{1,8}", value))
    number = int(value)
    _require(minimum <= number <= maximum, "upload_archive_unsafe")
    return number


def _column_name(column):
    name = ""
    while column:
        column, remainder = divmod(column - 1, 26)
        name = chr(65 + remainder) + name
    return name


def _parse_excel_coords(address, *, max_row=_MAX_ROWS, max_col=_MAX_COLUMNS):
    match = _A1.fullmatch(address) if isinstance(address, str) else None
    _require(match is not None)
    column = 0
    for char in match[1]:
        column = column * 26 + ord(char) - 64
    row = int(match[2])
    _require(1 <= row <= max_row and 1 <= column <= max_col, "upload_archive_unsafe")
    return row, column


def cell_position(address):
    return _parse_excel_coords(address, max_row=_MAX_ROWS, max_col=_MAX_COLUMNS)


def _xml_root(archive, part, expected):
    root = _xml(archive, part)
    _require(root.tag == expected)
    return root


def _relationships(archive):
    root = _xml_root(archive, "xl/_rels/workbook.xml.rels", _P + "Relationships")
    relationships = {}
    for element in root.findall(_P + "Relationship"):
        identifier = element.get("Id")
        _require(identifier and identifier not in relationships)
        relationships[identifier] = element
    return relationships


def _part(relationship, kind):
    _require(relationship.get("Type") == _R + "/" + kind
             and relationship.get("TargetMode", "Internal") == "Internal")
    target = relationship.get("Target", "")
    relative = target.removeprefix("/")
    _require(relative and re.fullmatch(r"[\w./-]+\.xml", relative) is not None
             and all(component not in {"", ".", ".."} for component in relative.split("/")))
    part = PurePosixPath(relative if target.startswith("/") else "xl/" + relative)
    expected_parent = PurePosixPath("xl/worksheets" if kind == "worksheet" else "xl")
    _require(part.parent == expected_parent)
    return part.as_posix()


def _optional_part(relationships, kind):
    matches = [rel for rel in relationships.values() if rel.get("Type") == _R + "/" + kind]
    _require(len(matches) <= 1)
    return _part(matches[0], kind) if matches else None


def _rich_text(element):
    parts = []
    for node in element:
        if node.tag == _S + "t":
            parts.append(node.text or "")
        elif node.tag == _S + "r":
            parts.extend(text.text or "" for text in node.findall(_S + "t"))
    text = "".join(parts)
    _require(len(text) <= 32_767, "upload_archive_unsafe")
    return text


def _shared_strings(archive, part):
    if part is None:
        return []
    items = _xml_root(archive, part, _S + "sst").findall(_S + "si")
    _require(len(items) <= _MAX_CELLS, "upload_archive_unsafe")
    return [_rich_text(item) for item in items]


def _styles(archive, part):
    if part is None:
        return [0], _BUILTIN_FORMATS
    node = _xml_root(archive, part, _S + "styleSheet")
    formats = dict(_BUILTIN_FORMATS)
    for custom in node.findall(_S + "numFmts/" + _S + "numFmt"):
        identifier = _bounded_int(custom.get("numFmtId"), 65_535)
        value = custom.get("formatCode")
        _require(identifier not in formats and value is not None and len(value) <= 1024)
        formats[identifier] = value
    styles = node.findall(_S + "cellXfs/" + _S + "xf")
    _require(len(styles) <= 4096, "upload_archive_unsafe")
    return [_bounded_int(style.get("numFmtId", "0"), 65_535) for style in styles] or [0], formats


def _format_kind(identifier, pattern):
    if identifier in {18, 19, 20, 21, 45, 47}:
        return "time"
    if identifier == 22:
        return "datetime"
    if identifier in {14, 15, 16, 17, *range(27, 37), *range(50, 59)}:
        return "date"
    # Elapsed durations, literal labels and locale/condition directives differ from calendar dates.
    if identifier == 46 or re.search(r"\[(?:h+|m+|s+)\]", pattern, re.I):
        return None
    pattern = re.sub(r'"(?:[^"]|"")*"|\\.|_.|\*.|\[[^]]*]', "", pattern).lower()
    has_date = "y" in pattern or "d" in pattern
    has_time = "h" in pattern or "s" in pattern
    if has_date:
        return "datetime" if has_time else "date"
    return "time" if has_time else ("date" if pattern and re.fullmatch(r"m+", pattern) else None)


def _display_serial(number, kind, mac_epoch):
    day = int(number.to_integral_value(rounding=ROUND_FLOOR))
    if not 0 <= day <= 2_958_465:
        return None
    micros = int((number - day) * 86_400_000_000)
    epoch = datetime(1904, 1, 1) if mac_epoch else datetime(1899, 12, 31)
    try:
        stamp = epoch + timedelta(days=day - (not mac_epoch and day > 60), microseconds=micros)
    except OverflowError:
        return None
    day_text = "1900-02-29" if not mac_epoch and day == 60 else stamp.date().isoformat()
    time_text = stamp.time().isoformat(timespec="seconds")
    return {"date": day_text, "time": time_text, "datetime": day_text + "T" + time_text}[kind]


def _number_value(raw, identifier, formats, mac_epoch):
    _require(len(raw) <= 100 and _NUMBER.fullmatch(raw))
    number = Decimal(raw)
    _require(number.is_finite() and abs(number.adjusted()) <= 500)
    pattern = formats.get(identifier, "").split(";", 1)[0]
    kind = _format_kind(identifier, pattern)
    if kind and (display := _display_serial(number, kind, mac_epoch)) is not None:
        return display, kind
    if match := _DECIMAL_FORMAT.fullmatch(pattern):
        if match[3]:
            return f"{number:.{len(match[2] or '')}%}", "number"
        spec = "," if "," in match[1] else ""
        formatted = f"{number:{spec}.{len(match[2] or '')}f}"
        if not spec:
            sign = "-" if formatted.startswith("-") else ""
            digits, point, decimals = formatted.removeprefix("-").partition(".")
            formatted = sign + digits.zfill(match[1].count("0")) + point + decimals
        return formatted, "number"
    return raw, "number"


def _cell_value(cell, strings, style_ids, formats, mac_epoch):
    raw = cell.findtext(_S + "v")
    native_type = cell.get("t", "n")
    style = _bounded_int(cell.get("s", "0"), len(style_ids) - 1)
    _require(native_type in {"n", "s", "str", "inlineStr", "b", "e", "d"})
    inline = cell.find(_S + "is")
    if native_type == "inlineStr":
        _require(inline is not None and raw is None)
        value = raw = _rich_text(inline)
        kind = "string"
    elif raw in {None, ""}:
        value, kind = None, "empty"
    elif native_type == "s":
        value, kind = strings[_bounded_int(raw, len(strings) - 1)], "string"
    elif native_type == "n":
        value, kind = _number_value(raw, style_ids[style], formats, mac_epoch)
    elif native_type == "b":
        _require(raw in {"0", "1"})
        value, kind = ("TRUE" if raw == "1" else "FALSE"), "boolean"
    else:
        value, kind = raw, {"str": "string", "e": "error", "d": "date"}[native_type]
    _require(value is None or len(value) <= 32_767, "upload_archive_unsafe")
    output = {"value": value, "raw_value": raw, "value_type": kind}
    formula = cell.find(_S + "f")
    if formula is not None:
        raw_formula = formula.text
        _require(raw_formula is None or len(raw_formula) <= 8192, "upload_archive_unsafe")
        output.update(formula=raw_formula, formula_cache_status="cached" if value is not None else "missing")
        for attribute, field in (("t", "formula_type"), ("si", "formula_shared_index"), ("ref", "formula_range")):
            if (entry := formula.get(attribute)) is not None:
                _require(len(entry) <= 80)
                output[field] = entry
    return output


def _worksheet(archive, path, name, strings, style_ids, formats, mac_epoch, available, materialize):
    root = _xml_root(archive, path, _S + "worksheet")
    data = root.find(_S + "sheetData")
    _require(data is not None)
    rows, row_number, row_count, column_count = [], 0, 0, 0
    cell_count = text_count = 0
    for row in data.findall(_S + "row"):
        number = _bounded_int(row.get("r", str(row_number + 1)), _MAX_ROWS, 1)
        _require(number > row_number)
        row_number, row_count = number, number
        column, cells = 0, []
        for cell in row.findall(_S + "c"):
            address = cell.get("r", _column_name(column + 1) + str(number))
            parsed_row, next_column = cell_position(address)
            _require(parsed_row == number and next_column > column)
            column = next_column
            values = _cell_value(cell, strings, style_ids, formats, mac_epoch)
            cell_count += 1
            text_count += len(values["value"] or "") + len(values.get("formula") or "")
            _require(cell_count <= available[0] and text_count <= available[1], "upload_archive_unsafe")
            if materialize:
                cells.append({"cell": address, "coordinate": f"{name}!{address}", "row": number, "column": column, **values})
        if materialize:
            rows.append({"row": number, "cells": cells})
        column_count = max(column_count, column)
    merges = []
    ranges = root.findall(_S + "mergeCells/" + _S + "mergeCell")
    _require(len(ranges) <= _MAX_MERGES, "upload_archive_unsafe")
    for merge in ranges:
        address = merge.get("ref", "")
        _require(address.count(":") == 1)
        start, end = (
            _parse_excel_coords(cell, max_row=_EXCEL_MAX_ROWS, max_col=_EXCEL_MAX_COLUMNS)
            for cell in address.split(":")
        )
        _require(start[0] <= end[0] and start[1] <= end[1] and start != end)
        # Skip empty trailing template merges beyond the bounded sheet area (common in Excel whole-row formatting to XFD)
        if start[0] > _MAX_ROWS or start[1] > _MAX_COLUMNS:
            continue
        bounded_end = (min(end[0], _MAX_ROWS), min(end[1], _MAX_COLUMNS))
        if start == bounded_end:
            continue
        merges.append((start, bounded_end, address))
        row_count, column_count = max(row_count, bounded_end[0]), max(column_count, bounded_end[1])
    active = []
    for start, end, _ in sorted(merges):
        active = [(left, right) for left, right in active if right[0] >= start[0]]
        _require(all(right[1] < start[1] or left[1] > end[1] for left, right in active))
        active.append((start, end))
    return {"name": name, "row_count": row_count, "column_count": column_count,
            "merges": [address for _, _, address in merges], "rows": rows}, cell_count, text_count


def _parse_archive(archive, *, materialize):
    workbook = _xml_root(archive, "xl/workbook.xml", _S + "workbook")
    relationships = _relationships(archive)
    strings = _shared_strings(archive, _optional_part(relationships, "sharedStrings"))
    style_ids, formats = _styles(archive, _optional_part(relationships, "styles"))
    properties = workbook.find(_S + "workbookPr")
    epoch = properties.get("date1904", "false") if properties is not None else "false"
    _require(epoch in {"0", "1", "true", "false"})
    sheets = workbook.findall(_S + "sheets/" + _S + "sheet")
    _require(0 < len(sheets) <= _MAX_SHEETS, "upload_archive_unsafe")
    names, used_paths, result = set(), set(), []
    available = [_MAX_CELLS, _MAX_TEXT]
    for entry in sheets:
        name = entry.get("name")
        _require(isinstance(name, str) and 0 < len(name) <= 31 and not re.search(r"[\[\]:*?/\\]", name)
                 and name.casefold() not in names)
        identifier = entry.get("{" + _R + "}id")
        _require(identifier in relationships)
        visibility = entry.get("state", "visible")
        _require(visibility in {"visible", "hidden", "veryHidden"})
        path = _part(relationships[identifier], "worksheet")
        _require(path not in used_paths)
        try:
            sheet, size, chars = _worksheet(archive, path, name, strings, style_ids, formats,
                                            epoch in {"1", "true"}, available, materialize)
        except (InvalidOperation, ValueError) as exc:
            if isinstance(exc, LibraryProblem):
                raise
            raise LibraryProblem("upload_corrupted") from None
        result.append({**sheet, "visibility": visibility})
        names.add(name.casefold())
        used_paths.add(path)
        available[0] -= size
        available[1] -= chars
    return result


def read_workbook(source, *, materialize=True):
    """Return native rows and physical coordinates in original sheet order."""
    with _office_archive(source) as (kind, archive):
        _require(kind == "xlsx", "upload_extension_mismatch")
        return _parse_archive(archive, materialize=materialize)
