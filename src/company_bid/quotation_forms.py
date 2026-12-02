"""Read the issued workbook as evidence for an already frozen quotation grid."""
from __future__ import annotations

import posixpath
import re
import unicodedata
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from .decision_trace import record_decision
from .review_index_targets import quoted_tender_origins


_TABLE_NUMBER = re.compile(r"表[\d一二三四五六七八九十]+(?:[.\-][\d一二三四五六七八九十]+)*")
_ANALYSIS = re.compile(r"(?:综合)?单价(?:组成|构成|分析)表$")
_BILL_HEADERS = ({"清单编号", "项目编码", "清单编码"}, {"项目名称", "清单项目名称"},
                 {"计量单位", "单位"}, {"工程量", "数量"}, {"综合单价", "单价"}, {"合价", "总价"})


def quotation_key(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def quotation_table_number(title):
    match = _TABLE_NUMBER.match(quotation_key(title))
    return match[0] if match else ""


def bill_columns(table):
    """Return the uniquely named code, item, unit, quantity and price columns."""
    row = table.columns if table.header_from_columns else [cell.text for cell in table.rows[0]]
    keys = [quotation_key(value) for value in row]
    matches = [[i for i, key in enumerate(keys) if key in labels] for labels in _BILL_HEADERS]
    if all(len(columns) == 1 for columns in matches):
        return tuple(columns[0] for columns in matches)
    return None


def item_code(text):
    return bool(re.fullmatch(r"(?=[A-Za-z0-9.-]*\d)[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*", quotation_key(text)))


def frozen_quotation_grid(table, sources):
    if table.proposal_note:
        return ()
    cells = [[cell.text for cell in row] for row in table.rows]
    if table.header_from_columns:
        cells.insert(0, table.columns)
    quote = "\n".join("\t".join(row) for row in cells)
    origins = quoted_tender_origins(quote, table.source_refs, sources)
    return tuple(ref for ref in table.source_refs if (sources[ref].path, sources[ref].sha256) in origins)


def verified_source_bytes(source):
    try:
        raw = source.path.read_bytes()
    except FileNotFoundError:
        return None, "source_file_missing"
    except OSError:
        return None, "source_unreadable"
    if sha256(raw).hexdigest() != source.sha256:
        return None, "source_hash_mismatch"
    return raw, None


def _xlsx_column(letters):
    result = 0
    for letter in letters:
        result = result * 26 + ord(letter) - ord("A") + 1
    return result - 1


def xlsx_column(index):
    label = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        label = chr(65 + remainder) + label
    return label


def _spreadsheet_sheets(raw):
    with ZipFile(BytesIO(raw)) as archive:
        def xml(part):
            return ET.fromstring(archive.read(part))

        workbook = xml("xl/workbook.xml")
        links = {rel.attrib["Id"]: rel.attrib["Target"] for rel in xml("xl/_rels/workbook.xml.rels")
                 if rel.attrib.get("Type", "").endswith("/worksheet") and rel.attrib.get("TargetMode") != "External"}
        strings = []
        if "xl/sharedStrings.xml" in archive.namelist():
            strings = ["".join(node.text or "" for node in cell.iterfind(".//{*}t"))
                       for cell in xml("xl/sharedStrings.xml").findall("{*}si")]
        for sheet in workbook.findall("./{*}sheets/{*}sheet"):
            name = sheet.attrib["name"]
            if sheet.attrib.get("state", "visible") != "visible" or not _TABLE_NUMBER.match(quotation_key(name)):
                continue
            sheet_id = next(value for key, value in sheet.attrib.items() if key.endswith("}id"))
            target = links[sheet_id]
            part = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join("xl", target))
            if not part.startswith("xl/worksheets/"):
                raise ValueError("unsupported worksheet relationship")
            grid = xml(part)
            values = {}
            for cell in grid.findall("./{*}sheetData/{*}row/{*}c"):
                if not (address := re.fullmatch(r"([A-Z]+)([1-9]\d*)", cell.attrib["r"])):
                    continue
                kind = cell.attrib.get("t")
                value = cell.findtext("{*}v", "")
                if kind == "s" and value:
                    value = strings[int(value)]
                elif kind == "inlineStr":
                    value = "".join(node.text or "" for node in cell.iterfind("./{*}is//{*}t"))
                elif cell.find("{*}f") is not None:
                    value = "=" + cell.findtext("{*}f", "")
                values[int(address[2]), _xlsx_column(address[1])] = value
            merges = {node.attrib["ref"] for node in grid.findall("./{*}mergeCells/{*}mergeCell")}
            yield name, values, merges


@dataclass(frozen=True)
class IssuedQuotationSheet:
    source_ref: str
    worksheet: str
    number: str
    first_grid_row: int
    rows: tuple[tuple[str, ...], ...]
    project_caption: str = ""

    def cell_range(self, row, start, end):
        number = self.first_grid_row + row
        return f"发行工作簿 {self.number} 第{number}行 {xlsx_column(start)}{number}:{xlsx_column(end)}{number}"


def _sheet_grid(table, name, values, merges, project_name, source_ref):
    title = quotation_key(table.title)
    captions = [row for row in range(1, 6) if quotation_key(values.get((row, 0), "")) == title]
    if len(captions) != 1 or quotation_table_number(name) != quotation_table_number(title):
        return None
    caption = captions[0]
    count = len(table.columns)
    row_count = len(table.rows) + int(table.header_from_columns)
    frozen = [tuple(cell.text for cell in row) for row in table.rows]
    if table.header_from_columns:
        frozen.insert(0, tuple(table.columns))
    project_key = quotation_key(project_name)
    for start in range(caption + 1, caption + 5):
        rows = tuple(tuple(values.get((start + index, col), "") for col in range(count))
                     for index in range(row_count))
        # The source merge map is checked at its own sheet positions before any
        # apparent heading text is allowed to change in the Word projection.
        expected_merges = {f"{xlsx_column(merge.column)}{start + merge.row + int(table.header_from_columns)}:"
                           f"{xlsx_column(merge.column + merge.col_span - 1)}"
                           f"{start + merge.row + int(table.header_from_columns) + merge.row_span - 1}"
                           for merge in table.merges}
        if not expected_merges.issubset(merges):
            continue
        normalized = tuple(tuple(map(quotation_key, row)) for row in rows)
        observed = [tuple(map(quotation_key, row)) for row in frozen]
        project_caption = ""
        if _ANALYSIS.search(title) and len(observed) > 2:
            analysis_caption = values.get((start - 1, 0), "")
            project_marker = quotation_key(analysis_caption)
            printed_name = project_marker.removeprefix("工程名称:")
            project_matches = (project_marker.startswith("工程名称:") and len(printed_name) >= 4 and
                               project_key.startswith(printed_name))
            fragments = []
            for original, recovered in zip(frozen[0], normalized[0], strict=True):
                parts = original.splitlines()
                if len(parts) > 1 and recovered and quotation_key(parts[-1]) == recovered:
                    fragments.append("".join(parts[:-1]))
                else:
                    break
            if fragments and project_matches and quotation_key("".join(fragments)) == project_marker:
                observed[0] = normalized[0][:len(fragments)] + observed[0][len(fragments):]
            if (project_matches and {"项目名称", "工程量", "综合单价", "合价"}.issubset(normalized[0]) and
                    {"人工费", "材料费", "机械费"}.issubset(normalized[1])):
                project_caption = analysis_caption
        if tuple(observed) == normalized:
            return IssuedQuotationSheet(source_ref, name, quotation_table_number(name), start, rows, project_caption)
    return None


def issued_quotation_sheets(package, *, failures=None):
    sources = {source.source_id: source for source in package.sources}
    table_types = {}
    for section in package.sections:
        for block in section.blocks:
            if block.kind != "table":
                continue
            table = block.table
            key = quotation_key(table.title)
            if (quotation_table_number(key) and (bill_columns(table) or _ANALYSIS.search(key) or "汇总表" in key)
                    and frozen_quotation_grid(table, sources)):
                table_types[table.table_id] = table
    if not table_types:
        return {}
    origins, candidates = set(), {}
    for source in package.sources:
        identity = source.path, source.sha256
        if (identity in origins or source.provenance != "original" or source.path.suffix.lower() != ".xlsx" or
                not (source.kind == "tender" or source.kind == "manual_input" and "发行" in source.title and "清单" in source.title)):
            continue
        origins.add(identity)
        raw, reason = verified_source_bytes(source)
        sheets = ()
        if reason is None:
            try:
                sheets = tuple(_spreadsheet_sheets(raw))
            except (BadZipFile, ET.ParseError, IndexError, KeyError, StopIteration, ValueError):
                reason = "source_workbook_unreadable"
        if reason:
            record_decision("N6", "quotation_workbook", source.source_id, "rejected", reason, source_ref=source.source_id)
            if failures is not None:
                failures.append((source.source_id, reason))
        for name, values, merges in sheets:
            for table_id, table in table_types.items():
                match = _sheet_grid(table, name, values, merges, package.project.name, source.source_id)
                if match:
                    candidates.setdefault(table_id, []).append(match)
    return {table_id: matches[0] for table_id, matches in candidates.items() if len(matches) == 1}


def analysis_entry_rows(sheet):
    if sheet and sheet.project_caption and len(sheet.rows) > 2 and all(not any(row) for row in sheet.rows[2:]):
        return range(2, len(sheet.rows))
    return range(0)


def quotation_grid_display(table, sheet, sources):
    """Project worksheet heading placement and drop only the affected cell markers."""
    entry_rows = analysis_entry_rows(sheet)
    if entry_rows and not table.header_from_columns:
        rows = [[cell.model_copy(update={"text": sheet.rows[row][col]}) if row < 2 else cell
                 for col, cell in enumerate(cells)] for row, cells in enumerate(table.rows)]
        display = table.model_copy(update={"rows": rows, "repeat_header_rows": 2})
        covered = {(row, col) for row in entry_rows for col, cell in enumerate(table.rows[row]) if cell.issue_refs}
        return display, sheet.project_caption, covered
    columns = bill_columns(table)
    if not columns or not frozen_quotation_grid(table, sources):
        return table, "", set()
    code, name, unit, quantity, _, _ = columns
    coded = [index for index, row in enumerate(table.rows) if item_code(row[code].text) and row[name].text.strip() and
             row[unit].text.strip() and row[quantity].text.strip()]
    if not coded:
        return table, "", set()
    first_row = max(1, table.repeat_header_rows) - int(table.header_from_columns)
    covered = set()
    for index, row in enumerate(table.rows[first_row:], first_row):
        filled = [i for i, cell in enumerate(row) if cell.text.strip() or cell.fact_refs]
        spare = index > coded[-1] and not filled
        label = quotation_key(row[filled[0]].text) if len(filled) == 1 else ""
        separator = (bool(label) and filled[0] in {code, name} and not item_code(label) and
                     (index < coded[-1] or re.search(r"措施|分部|分项", label)) and
                     not re.search(r"合计|总计|小计", label))
        if spare or separator:
            covered.update((index, col) for col, cell in enumerate(row) if cell.issue_refs)
    return table, "", covered
