"""Project prescribed self-check criteria and printed scoring-index grids."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from unicodedata import normalize

import pdfplumber
from pdfplumber.utils.exceptions import PdfminerException
from pypdfium2 import PdfDocument, PdfiumError

from .models import IssueBlock, ParagraphBlock, TableBlock, TableSpec, context_digest
from .pdf_table_geometry import discover_pdf_tables
from .pdf_text_lines import pdf_page_text_lines
from .response_outline import format_key
from .source_format_rendering import _TABLE_QUOTE, _ReviewNativeGridUnsupported, _review_native_table, recover_review_source_tables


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


_TITLE = re.compile(r"(?:评审|评分|评标)索引表")
_FACTOR = re.compile(r"(?:评审|评分)(?:分项|因素|项目)(?:名称)?")
_LOCATION = re.compile(r"(?:在)?(?:投标|响应|应答)文件(?:中(?:的)?)?(?:所在|对应|索引|响应|应答)?页码(?:位置)?(?:\(.{2,48}\))?")
_NOTE = re.compile(r"注:(?:供应商|投标人|响应人)(?:应|须)按照[^《》]{1,18}《[^《》]{1,18}》"
                   r"[^。]{1,95}列明[^。]{1,80}(?:所在位置|所在页码)[^。]*。")
_STRICT_LINES = {axis + "_strategy": "lines_strict" for axis in ("horizontal", "vertical")}


def _row_text(rows):
    return "\n".join("\t".join(row) for row in rows)


def _header(cells):
    return len(cells) == 2 and _FACTOR.fullmatch(_key(cells[0])) and _LOCATION.fullmatch(_key(cells[1]))


def _scope(spec, source, requirements, sources):
    if source.kind != "tender" or source.provenance != "original":
        return None
    match = _TABLE_QUOTE.fullmatch(source.locator)
    rows = [[cell.text for cell in row] for row in spec.rows]
    text = _row_text(rows)
    cells = [f"r{i}c{j}" for i, row in enumerate(rows) for j, value in enumerate(row) if value]
    if (not match or not _header([cell for cell in rows[0] if cell]) or any(any(row) for row in rows[1:])
            or (int(match[4]), match[5], match[6].split(",")) != (len(text), sha256(text.encode()).hexdigest(), cells)):
        return None
    prefix = spec.title + "\n" + text + "\n"
    notes = set()
    for identity in spec.requirement_refs:
        requirement = requirements[identity]
        if requirement.category != "fixed_table" or not requirement.text.startswith(prefix):
            continue
        digest = sha256(requirement.text.encode()).hexdigest()
        scoped_sources = [sources[ref] for ref in requirement.source_refs]
        note = requirement.text[len(prefix):]
        if (_NOTE.fullmatch(_key(note)) and len(scoped_sources) == 1
                and (proof := scoped_sources[0]).kind == "tender" and proof.provenance == "original"
                and (proof.path, proof.sha256) == (source.path, source.sha256)
                and proof.locator.startswith(f"pdf/page[{match[2]}]/line[")
                and f"quote_sha256={digest};" in proof.locator):
            notes.add((note, proof.locator.split(";", 1)[0]))
    if len(notes) == 1:
        note, heading_locator = notes.pop()
        return match[1], int(match[2]), int(match[3]), note, heading_locator
    return None


def _intersects(box, item):
    x0, top, x1, bottom = box
    return item["x0"] < x1 and item["x1"] > x0 and item["top"] < bottom and item["bottom"] > top


def _inspect_grid(source, scope, title):
    locator, page_no, index, note, heading_locator = scope
    try:
        data = source.path.read_bytes()
        if sha256(data).hexdigest() != source.sha256:
            return None
        with pdfplumber.open(BytesIO(data)) as pdf:
            page = pdf.pages[page_no - 1]
            if page.rotation != 0 or page.page_obj.attrs.get("UserUnit", 1) != 1:
                return None
            frozen = discover_pdf_tables(page).tables[index]
            candidates = [table for table in page.find_tables(_STRICT_LINES) if all(
                abs(a - b) <= 2 for a, b in zip(table.bbox, frozen.bbox, strict=True))]
            if len(candidates) != 1:
                return None
            table = candidates[0]
            box = table.bbox
            if any(_intersects(box, obj) for obj in [*page.images, *page.curves]):
                return None
            # The filled white rectangles are word-cell backgrounds. Other
            # vector art may itself carry printable edges or block contents.
            if any(_intersects(box, rect) and (rect.get("stroke") or not rect.get("fill")
                   or rect.get("non_stroking_color") not in {1, (1, 1, 1), (0, 0, 0, 0)})
                   for rect in page.rects):
                return None
            for line in page.lines:
                if (box[0] - 1 <= line["x0"] <= line["x1"] <= box[2] + 1 and
                        box[1] - 1 <= line["top"] <= line["bottom"] <= box[3] + 1 and
                        (not line.get("stroke") or not line.get("linewidth") or
                         line.get("stroking_color") in {1, (1, 1, 1), (0, 0, 0, 0)})):
                    return None
            lines = list(pdf_page_text_lines(page, [item.bbox for item in discover_pdf_tables(page).tables]))
            above = [(f"pdf/page[{page_no}]/line[{i}]", text) for i, text, bbox, *_ in lines if bbox[3] <= box[1]]
            below = [text for _, text, bbox, *_ in lines if bbox[1] >= box[3]]
            if not above or above[-1] != (heading_locator, title) or below[:len(note.splitlines())] != note.splitlines():
                return None
            return _review_native_table(page, table, source.source_id, locator, measure_rows=True)
    except (OSError, ValueError, IndexError, PdfminerException, _ReviewNativeGridUnsupported):
        return None


def _generic_slot_ids(spec, section, all_issues):
    items = {}
    for i, row in enumerate(spec.rows):
        for j, cell in enumerate(row):
            if cell.fact_refs:
                return {}
            for issue_id in cell.issue_refs:
                issue = all_issues[issue_id]
                if (i == 0 or cell.text or issue.reason != _GENERIC_SLOT_REASON or issue.action != _GENERIC_SLOT_ACTION
                        or issue.section_id != section.section_id or issue.severity != "missing"
                        or issue.title != f"{spec.title}原表第{i + 1}行第{j + 1}列待填写"
                        or not set(issue.requirement_refs) <= set(spec.requirement_refs) or issue_id in items):
                    return {}
                items[issue_id] = [i, j]
    return items


def _outside_use(sections, section_id, table_id, issue_refs, issues):
    for section in sections:
        for block in section.blocks:
            if issue_refs.intersection(block.issue_refs):
                return True
            if isinstance(block, TableBlock) and block.table.table_id != table_id:
                if any(issue_refs.intersection(c.issue_refs) for r in block.table.rows for c in r):
                    return True
            if isinstance(block, IssueBlock) and block.issue_id in issue_refs:
                if (section.section_id != section_id or block.source_refs or block.fact_refs or
                        set(block.requirement_refs) - set(issues[block.issue_id].requirement_refs)):
                    return True
    return False


@dataclass(frozen=True)
class ScoreIndex:
    spec: TableSpec
    retained_issue: str
    original_slots: dict[str, list[int]]
    heights: tuple[float, ...]
    evidence: dict


def _repairs(package):
    sources = {s.source_id: s for s in package.sources}
    requirements = {r.requirement_id: r for r in package.requirements}
    issues = {issue.issue_id: issue for issue in package.issues}
    for section in package.sections:
        if section.document_role != "response" or section.native_format is not None:
            continue
        tables = [block.table for block in section.blocks if isinstance(block, TableBlock)]
        if len(tables) != 1 or not _TITLE.fullmatch(format_key(section.title)):
            continue
        spec = tables[0]
        if spec.title != section.title or spec.header_from_columns or spec.proposal_note or len(spec.source_refs) != 1:
            continue
        slots = _generic_slot_ids(spec, section, issues)
        if not slots or _outside_use(package.sections, section.section_id, spec.table_id, set(slots), issues):
            continue
        source = sources[spec.source_refs[0]]
        if not (scope := _scope(spec, source, requirements, sources)):
            continue
        note_lines = scope[3].splitlines()
        actual = [block.text for block in section.blocks if isinstance(block, ParagraphBlock)]
        if actual != note_lines:
            continue
        grid = _inspect_grid(source, scope, spec.title)
        if (not grid or grid["rows"][0] != [cell.text for cell in spec.rows[0] if cell.text]
                or len(grid["rows"]) < 2 or any(any(row) for row in grid["rows"][1:])
                or len(grid["column_widths"]) != 2 or any(merge["row_span"] != 1 or merge["col_span"] != 2 or
                    merge["row"] == 0 for merge in grid["merges"])):
            continue
        key = next(iter(slots))
        restored = TableSpec.model_validate(spec.model_dump() | {"columns": ["C1", "C2"], "repeat_header_rows": 1,
            "rows": [[{"text": cell} for cell in row] for row in grid["rows"]], "merges": grid["merges"],
            "column_widths": grid["column_widths"]})
        geometry = {name: grid[name] for name in ("column_widths", "row_heights_pt", "merges")}
        yield ScoreIndex(restored, key, slots, tuple(grid["row_heights_pt"]), {
            "rule": "prescribed_blank_score_index_strokes_v1", "table_id": spec.table_id, "source_ref": source.source_id,
            "source_sha256": source.sha256, "locator": scope[0], "geometry_sha256": context_digest(geometry),
            "verified_geometry": geometry, "original_slot_coordinates": slots, "operator_issue_id": key,
            "factor_and_page_status": "pending_manual"})


def project_prescribed_score_indexes(package, repairs=None):
    repairs = tuple(_repairs(package)) if repairs is None else repairs
    if not repairs:
        return package, repairs
    by_section = {item.spec.section_id: item for item in repairs}
    all_removed = {issue_id for repair in repairs for issue_id in repair.original_slots if issue_id != repair.retained_issue}
    issues = []
    for issue in package.issues:
        if issue.issue_id in all_removed:
            continue
        if (repair := by_section.get(issue.section_id)) and issue.issue_id == repair.retained_issue:
            issue = issue.model_copy(update={"title": repair.spec.title + "分项与页码待核填",
                "reason": "采购人指定的评分索引原表留空，评分分项与成稿位置须逐项核定。",
                "action": "按原评审标准核定应列分项及实际响应章节，定稿后填入节点和实际页码。"})
        issues.append(issue)
    sections = []
    for section in package.sections:
        if repair := by_section.get(section.section_id):
            blocks = [block.model_copy(update={"table": repair.spec}) if isinstance(block, TableBlock) else block
                      for block in section.blocks if not isinstance(block, IssueBlock) or block.issue_id not in repair.original_slots]
            issue = next(item for item in issues if item.issue_id == repair.retained_issue)
            blocks.append(IssueBlock(kind="issue", issue_id=issue.issue_id, requirement_refs=issue.requirement_refs))
            section = section.model_copy(update={"blocks": blocks, "start_on_new_page": True})
        sections.append(section)
    return package.model_copy(update={"sections": sections, "issues": issues}), repairs
