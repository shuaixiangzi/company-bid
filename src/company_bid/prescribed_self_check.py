"""Fill only prescribed self-check criteria that the issuer explicitly cross-references."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from unicodedata import normalize

import pdfplumber
from pdfplumber.utils.exceptions import PdfminerException
from pypdfium2 import PdfDocument, PdfiumError

from .models import TableBlock
from .pdf_table_geometry import discover_pdf_tables
from .pdf_text_lines import pdf_page_text_lines
from .response_outline import format_key
from .source_format_rendering import recover_review_source_tables


_SOURCE_HEADING = re.compile(r"(?:[第]?[\d一二三四五六七八九十]+(?:[.、]|\s+))?([\u3400-\u9fff]{2,12}审查表)")
_CRITERIA_HEADER = re.compile(r"(?:磋商|招标|采购|谈判|询价)文件要求审查内容详见[^《》]{1,40}:《([^《》]+)》")
_COPY_INSTRUCTION = re.compile(r"注:(?:供应商|投标人|响应人)(?:应|须)按照[^《》]{1,18}《([^《》]+)》中的内容逐条在上表中填写[，,。].*")
_PAGE_SLOT = re.compile(r"见(?:响应|投标|应答)文件第\(\)页")
_PAGE_LOCATOR = re.compile(r"pdf/page\[([1-9]\d*)\]/table\[(\d+)\]")
_GENERIC_SLOT_REASON = "原表空白格无唯一、允许使用的明确事实值。"
_GENERIC_SLOT_ACTION = "补充本项目明确输入；保持原表标签、单位和行列结构。"


def _key(text):
    return re.sub(r"\s+", "", normalize("NFKC", text))


def _grid(text, refs, sources, cache):
    layout = recover_review_source_tables(text, refs, sources, cache)
    if layout["status"] == "restored" and len(layout["proofs"]) == 1:
        table, = (part for part in layout["fragments"] if part["kind"] == "table")
        return table
    return None


def _physical_page(table):
    return int(_PAGE_LOCATOR.fullmatch(table["proof"]["locator"])[1])


def _same_original(refs, sources, original):
    return all((source := sources[ref]).kind == "tender" and source.provenance == "original"
               and (source.path, source.sha256) == (original.path, original.sha256) for ref in refs)


def _native_lines(original):
    """Check the number and physical position of exact issuer headings independently of N2."""
    data = original.path.read_bytes()
    if sha256(data).hexdigest() != original.sha256:
        return ()
    with PdfDocument(data) as document:
        result = []
        for page_no in range(len(document)):
            page = document[page_no]
            try:
                text_page = page.get_textpage()
                try:
                    result.append(text_page.get_text_range().splitlines())
                finally:
                    text_page.close()
            finally:
                page.close()
        return result


def _printed_heading_and_note(original, table, heading, note=""):
    """Confirm that the issuer caption and optional instruction flank this native grid."""
    if not re.fullmatch(r"pdf/page\[\d+\]/line\[\d+\]", heading[0]):
        return False
    page_no, table_index = map(int, _PAGE_LOCATOR.fullmatch(table["proof"]["locator"]).groups())
    try:
        with pdfplumber.open(original.path) as pdf:
            page = pdf.pages[page_no - 1]
            tables = discover_pdf_tables(page).tables
            target = tables[table_index]
            lines = list(pdf_page_text_lines(page, [item.bbox for item in tables]))
            above = [(line_no, text) for line_no, text, box, *_ in lines if box[3] <= target.bbox[1]]
            below = [text for _, text, box, *_ in lines if target.bbox[3] <= box[1]]
    except (OSError, ValueError, IndexError, PdfminerException):
        return False
    return bool(above and (f"pdf/page[{page_no}]/line[{above[-1][0]}]", above[-1][1]) == heading
                and (not note or below[:len(note.splitlines())] == note.splitlines()))


def _extension_row(row):
    number, criterion, conclusion, proof = row
    return not (criterion or conclusion or proof) and set(number) <= {".", "…"}


def _template_rows(rows):
    """Require rectangular printed numbering and preserve every extra row."""
    numbered = {}
    for row, values in enumerate(rows[1:], 1):
        if _extension_row(values):
            return numbered if all(_extension_row(rest) for rest in rows[row:]) else {}
        number, criterion, conclusion, proof = values
        if number != str(row) or criterion or conclusion != "□通过□不通过" or not _PAGE_SLOT.fullmatch(proof):
            return {}
        numbered[number] = row
    return numbered


def _source_rows(table):
    rows = table["rows"]
    if not rows or len(rows[0]) != 2 or [_key(c) for c in rows[0]] != ["序号", "评审内容"]:
        return {}
    numbered = {}
    for row, (number, criterion) in enumerate(rows[1:], 1):
        number = _key(number)
        if (row == len(rows) - 1 and not criterion and number.startswith("说明:")
                and table["merges"] == [{"row": row, "column": 0, "row_span": 1, "col_span": 2}]):
            break
        if number != str(row) or not criterion.strip():
            return {}
        # PDF line wrapping within this single cell is presentational.
        numbered[number] = criterion.replace("\n", "").replace("\r", "")
    if any(merge["row"] <= len(numbered) for merge in table["merges"]):
        return {}
    return numbered


@dataclass(frozen=True)
class SelfCheckFill:
    table_id: str
    slot_text: dict[int, str]
    reserved_rows: tuple[int, ...]
    extension_rows: tuple[int, ...]
    template_proof: dict
    criterion_proof: dict

    def evidence(self):
        return {"table_id": self.table_id, "rule": "issuer_numbered_self_check_v1",
                "template": self.template_proof, "criteria": self.criterion_proof,
                "filled_rows": list(self.slot_text), "reserved_rows": list(self.reserved_rows),
                "extension_rows": list(self.extension_rows),
                "page_reference_status": "not_bound", "conclusion_status": "not_checked"}


def _lookup_criteria(name, template, original, requirements, sources, cache, native_lines):
    headings = [(index + 1, line) for index, lines in enumerate(native_lines) for line in lines
                if (match := _SOURCE_HEADING.fullmatch(line.strip())) and match[1] == name]
    if len(headings) != 1:
        return None
    page, heading = headings[0]
    if page >= _physical_page(template):
        return None
    matches = {}
    for requirement in requirements:
        if not requirement.text.startswith(heading + "\n") or requirement.category == "fixed_table":
            continue
        if not _same_original(requirement.source_refs, sources, original):
            continue
        table = _grid(requirement.text, requirement.source_refs, sources, cache)
        # The frozen citation must start at the issuer heading, and the quote
        # must contain exactly the target grid rather than any adjacent table.
        if table and _physical_page(table) == page:
            proof = table["proof"]
            locator = sources[proof["source_ref"]].locator
            if (locator.startswith(f"pdf/page[{page}]/line[") and proof["start"] == len(heading) + 1
                    and proof["end"] == len(requirement.text)
                    and _printed_heading_and_note(original, table, (locator.split(";", 1)[0], heading))):
                matches[proof["locator"]] = table
    if len(matches) == 1:
        return next(iter(matches.values()))
    return None


def prescribed_self_checks(package, sections, sources):
    requirements = {entry.requirement_id: entry for entry in package.requirements}
    cache, native_line_cache = {}, {}
    for section in sections:
        for block in section.blocks:
            if not isinstance(block, TableBlock):
                continue
            spec = block.table
            key = format_key(spec.title)
            if (not key.endswith("审查自查表") or spec.header_from_columns or spec.proposal_note or spec.merges
                    or len(spec.columns) != 4):
                continue
            rows = [[cell.text for cell in row] for row in spec.rows]
            header = [_key(cell) for cell in rows[0]]
            target = _CRITERIA_HEADER.fullmatch(header[1])
            if not target or [header[i] for i in (0, 2, 3)] != ["序号", "自查结论", "证明资料"]:
                continue
            slots = _template_rows([[_key(cell) for cell in row] for row in rows])
            if not slots or any(cell.fact_refs for row in spec.rows for cell in row):
                continue
            grid_text = "\n".join("\t".join(row) for row in rows)
            if len(spec.source_refs) != 1:
                continue
            original = sources[spec.source_refs[0]]
            if original.kind != "tender" or original.provenance != "original":
                continue
            template_notes = {}
            for identity in spec.requirement_refs:
                requirement = requirements[identity]
                if (requirement.category != "fixed_table"
                        or not _same_original(requirement.source_refs, sources, original)):
                    continue
                prefix = spec.title + "\n" + grid_text + "\n"
                if not requirement.text.startswith(prefix):
                    continue
                note = requirement.text[len(prefix):]
                instruction = _COPY_INSTRUCTION.fullmatch(_key(note))
                if instruction and instruction[1] == target[1]:
                    template_notes[note] = requirement
            if len(template_notes) != 1:
                continue
            note, requirement = next(iter(template_notes.items()))
            template = _grid(requirement.text, requirement.source_refs, sources, cache)
            if (not template or template["rows"] != rows or template["merges"]
                    or not original.locator.startswith(template["proof"]["locator"] + "; ")
                    or f"quote_sha256={sha256(grid_text.encode()).hexdigest()};" not in original.locator):
                continue
            origin = (original.path, original.sha256)
            if origin not in native_line_cache:
                try:
                    native_line_cache[origin] = _native_lines(original)
                except (OSError, PdfiumError):
                    native_line_cache[origin] = ()
            native_lines = native_line_cache[origin]
            page = _physical_page(template)
            locator = sources[template["proof"]["source_ref"]].locator.split(";", 1)[0]
            if page > len(native_lines) or not _printed_heading_and_note(original, template, (locator, spec.title), note):
                continue
            criteria = _lookup_criteria(target[1], template, original, requirements.values(), sources, cache, native_lines)
            verified = _source_rows(criteria) if criteria else {}
            if verified and verified.keys() <= slots.keys():
                yield SelfCheckFill(spec.table_id, {slots[number]: text for number, text in verified.items()},
                                    tuple(slots[number] for number in slots if number not in verified),
                                    tuple(range(len(slots) + 1, len(rows))),
                                    template["proof"], criteria["proof"])


def self_check_false_slot_issues(fills, sections, issues):
    """Only remove the planner's generic missing-text observations for proved slots."""
    issues = {item.issue_id: item for item in issues}
    by_table = {fill.table_id: fill for fill in fills}
    resolved = defaultdict(set)
    for section in sections:
        for block in section.blocks:
            if not isinstance(block, TableBlock) or block.table.table_id not in by_table:
                continue
            spec = block.table
            fill = by_table[spec.table_id]
            coordinates = [(row, 1) for row in fill.slot_text]
            coordinates.extend((row, col) for row in fill.reserved_rows for col in (1, 3))
            coordinates.extend((row, col) for row in fill.extension_rows for col in (1, 2, 3))
            for row, col in coordinates:
                for issue_id in spec.rows[row][col].issue_refs:
                    issue = issues[issue_id]
                    if (issue.reason == _GENERIC_SLOT_REASON and issue.action == _GENERIC_SLOT_ACTION
                            and issue.section_id == section.section_id and issue.severity == "missing"
                            and issue.title == f"{spec.title}原表第{row + 1}行第{col + 1}列待填写"
                            and set(issue.requirement_refs) <= set(spec.requirement_refs)):
                        resolved[spec.table_id, row, col].add(issue_id)
    return resolved
