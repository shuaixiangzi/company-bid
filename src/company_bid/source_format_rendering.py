"""Render measured editable response forms; never rasterize or shrink text."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
from statistics import median

from docx.enum.section import WD_ORIENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT, WD_TAB_LEADER
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt

from .bidder_form_slots import (bidder_address_context, bidder_authorization_form, bidder_form, bidder_form_slot,
                                bidder_form_slots, bidder_profile_form, commitment_form,
                                form_replacements, frozen_bidder_values, frozen_tender_form_values, historical_record_form,
                                TENDER_FORM_FIELDS)
from .decision_trace import decisions_active, record_decision


_TABLE_QUOTE = re.compile(
    r"(pdf/page\[([1-9]\d*)\]/table\[(\d+)\]); basis=table_rows_tsv_v1; chars\[0:(\d+)\]; "
    r"quote_sha256=([0-9a-f]{64}); cells=(r\d+c\d+(?:,r\d+c\d+)*)"
)

_LINE_QUOTE = re.compile(
    r"pdf/page\[([1-9]\d*)\]/line\[(\d+)\]; basis=native_block_text_v1; chars\[0:(\d+)\]; "
    r"quote_sha256=([0-9a-f]{64})"
)
_PROOF_LABEL = re.compile(
    r"(?:附[：:]?)?(?:(?:[^。；，！？：:()（）]{0,24}(?:证明|身份证|证件|照片|图片|截图|影印件|扫描件|复印件|"
    r"证书|附件)(?:材料|原件|扫描件|复印件)?)(?:正反面|正面|反面|[（(][^()（）]{1,12}[）)])?"
    r"(?:粘贴[处区栏框位])?"
    r"|(?:请在此处|在此处|此处)?粘贴[^。；，！？：:()]{0,20}(?:证明|证件|照片|图片|截图|扫描件|"
    r"复印件|证书|附件)(?:材料)?)(?:[。.]?)"
)
_SIGNATURE_LABEL = re.compile(r"(.{1,24}[：:])\s+([（(][^()（）]{0,20}(?:盖(?:单位|公|印)?章|签字|签名|签章)[^()（）]{0,20}[）)])")
_DATE_LABEL = re.compile(r"([^：:]{1,12}日期[：:]|日期[：:])\s+(年)\s+(月)\s+(日)")


@dataclass(frozen=True)
class PrescribedTablePage:
    source_sha256: str
    physical_page: int
    width_pt: float
    height_pt: float
    left_margin_pt: float
    right_margin_pt: float
    row_heights_pt: tuple[float, ...] = field(compare=False)
    line_spacing_pt: float | None = field(compare=False)


@dataclass(frozen=True)
class PasteLabel:
    row: int
    column: int
    row_span: int
    inset_left_pt: float
    inset_top_pt: float
    font_family: str
    font_size_pt: float
    bold: bool


@dataclass(frozen=True)
class PrescribedPasteArea:
    page_width_pt: float
    left_pt: float
    column_widths_pt: tuple[float, ...]
    rows: tuple[tuple[int, float], ...]
    labels: tuple[PasteLabel, ...]


@dataclass(frozen=True)
class PrescribedSigningLine:
    source_page_width_pt: float
    left_pt: float
    gap_pt: float
    font_family: str
    font_size_pt: float
    bold: bool
    words: tuple[str, ...]
    tabs_pt: tuple[float, ...]
    line_leader: bool


def _is_paste_label(text):
    text = re.sub(r"\s+", "", text)
    # Some original forms use an attachment caption alone, with the intended
    # use shown by the large empty rectangle beneath it.
    return not text.startswith(("须", "应", "需", "必须", "请提供", "提供", "提交", "上传", "不得", "按照")) and (
            text.startswith(("附：", "附:")) or "粘贴" in text or
            bool(re.search(r"照片|截图|正反面", text))) and bool(_PROOF_LABEL.fullmatch(text))


def _font_measurement(chars):
    from collections import Counter

    family, size = Counter((char["fontname"], round(char["size"], 2)) for char in chars).most_common(1)[0][0]
    family = re.sub(r"^[A-Z]{6}\+", "", family)
    return family.split(",", 1)[0], size, "bold" in family.lower()


def _signing_lines_after_table(page, page_box, tables, table, source, blocks, table_index, sources):
    from hashlib import sha256

    from .pdf_text_lines import horizontal_matrix, pdf_page_text_lines

    previous = table.bbox[3]
    left, _, right, bottom = page_box
    native_lines = None
    for index, block in enumerate(blocks[table_index + 1:], table_index + 1):
        if block.kind != "paragraph" or block.content_role != "neutral":
            break
        signature, date = _SIGNATURE_LABEL.fullmatch(block.text), _DATE_LABEL.fullmatch(block.text)
        if not signature and not date:
            break
        scopes = [scope for ref in dict.fromkeys(block.source_refs)
                  if (line := sources[ref]).kind == "tender" and line.provenance == "original" and
                  line.path == source.path and line.sha256 == source.sha256 and
                  (scope := _LINE_QUOTE.fullmatch(line.locator)) and int(scope[1]) == page.page_number]
        if len(scopes) != 1:
            break
        scope, = scopes
        if native_lines is None:
            native_lines = {number: (text, box, chars) for number, text, box, chars, _ in
                            pdf_page_text_lines(page, [item.bbox for item in tables])}
        native = native_lines.get(int(scope[2]))
        if native is None:
            break
        text, box, chars = native
        x0, y0, x1, y1 = box
        if (text != block.text or len(text) != int(scope[3]) or sha256(text.encode()).hexdigest() != scope[4]
                or not (left <= x0 < x1 <= right and previous <= y0 < y1 <= bottom)):
            break
        # Reuse only immediately adjoining native lines. An intervening note
        # or another table must keep its own position and page flow.
        if (any(previous < other[1][1] < y0 for other in native_lines.values()) or
                any(previous <= other.bbox[1] < y0 for other in tables if other is not table)):
            break
        visible = [char for char in chars if char["text"].strip()]
        baselines = [page.point2coord(matrix[4:])[1] for char in visible
                     if (matrix := horizontal_matrix(char)) is not None]
        if not baselines or len(baselines) != len(visible) or max(baselines) - min(baselines) > .15:
            break
        family, size, bold = _font_measurement(visible)
        words = (signature or date).groups()
        glyph_words = ["".join(word.split()) for word in words]
        if "".join(glyph_words) != "".join(char["text"] for char in visible):
            break
        split_points = [sum(map(len, glyph_words[:i])) for i in range(1, len(glyph_words))]
        if any(point >= len(visible) for point in split_points):
            break
        tabs = tuple(visible[point]["x0"] - left for point in split_points)
        if signature:
            prefix_end = visible[split_points[0] - 1]["x1"]
            suffix_start = visible[split_points[0]]["x0"]
            rules = [line for line in page.lines if abs(line["bottom"] - line["top"]) <= .15 and
                     min(abs(line["top"] - y1), abs(line["top"] - baselines[0])) <= size * .2 and
                     abs(line["x0"] - prefix_end) <= size * .25 and
                     abs(line["x1"] - suffix_start) <= size * .25 and line["x1"] - line["x0"] >= size]
            if len(rules) != 1:
                break
        elif any(visible[point]["x0"] - visible[point - 1]["x1"] < size * .5 for point in split_points):
            break
        yield index, PrescribedSigningLine(right - left, x0 - left, y0 - previous, family, size, bold, words, tabs,
                                           bool(signature))
        previous = y1


def _source_table_leading(cell_glyphs):
    from .pdf_text_lines import horizontal_matrix

    distances = []
    for chars in cell_glyphs:
        glyphs = [(round(matrix[5], 2), char["size"]) for char in chars if char["text"].strip()
                  and (matrix := horizontal_matrix(char)) is not None]
        baselines = sorted({baseline for baseline, _ in glyphs})
        if len(baselines) > 1:
            em = median(size for _, size in glyphs)
            distances.extend(b - a for a, b in zip(baselines, baselines[1:]) if b - a >= em)
    return median(distances) if distances else None


def _verified_source_table(page, tables, source, quote_scope, spec, *, measure_paste=False, measure_leading=False):
    from hashlib import sha256

    locator, _, table_index, quote_length, quote_hash, quote_cells = quote_scope.groups()
    if int(table_index) >= len(tables):
        record_decision("N6", "source_table_authentication", spec.table_id, "rejected", "source_table_index_missing",
                        source_ref=source.source_id, locator=locator, expected_table_index=int(table_index),
                        discovered_table_count=len(tables))
        return None
    table = tables[int(table_index)]
    # Independently reproduce the frozen quote and the grid from the verified
    # PDF stream. A different table, merge, or width cannot borrow this scope.
    original = _review_native_table(page, table, source.source_id, locator, measure_rows=True,
                                    measure_leading=measure_leading, measure_paste=measure_paste)
    original_rows = original["rows"]
    original_widths = original["column_widths"]
    quote = "\n".join("\t".join(row) for row in original_rows)
    cells = [f"r{r}c{c}" for r, row in enumerate(original_rows) for c, text in enumerate(row) if text]
    merges = set((m.row, m.column, m.row_span, m.col_span) for m in spec.merges)
    original_merges = {(m["row"], m["column"], m["row_span"], m["col_span"]) for m in original["merges"]}
    checks = (
        ("quote_length", len(quote) == int(quote_length)),
        ("quote_hash", sha256(quote.encode()).hexdigest() == quote_hash),
        ("cell_inventory", quote_cells.split(",") == cells),
        ("row_count", len(spec.rows) == len(original_rows)),
        ("column_widths", len(spec.column_widths) == len(original_widths) and
         all(abs(given - actual) <= .001 for given, actual in zip(spec.column_widths, original_widths, strict=True))),
        ("merged_ranges", merges == original_merges),
    )
    if not all(ok for _, ok in checks):
        record_decision("N6", "source_table_authentication", spec.table_id, "rejected", "original_geometry_or_quote_mismatch",
                        source_ref=source.source_id, locator=locator, failed_checks=[name for name, ok in checks if not ok],
                        expected_rows=len(spec.rows), original_rows=len(original_rows))
        return None
    if any(text != cell.text and (text or not cell.fact_refs)
           for original_row, row in zip(original_rows, spec.rows, strict=True)
           for text, cell in zip(original_row, row, strict=True)):
        record_decision("N6", "source_table_authentication", spec.table_id, "rejected", "original_cell_contents_changed",
                        source_ref=source.source_id, locator=locator)
        return None
    return table, original


def _landscape_table_page(page_box, table, original, source, physical_page):
    x0, y0, x1, y1 = table.bbox
    left, top, right, bottom = page_box
    width, height = right - left, bottom - top
    table_width = sum(original["column_widths"])
    if not (width > height and top <= y0 < y1 <= bottom and
            x0 < right and x1 > left and 0 < table_width <= width and abs(table_width - (x1 - x0)) <= .05):
        return None
    margin = x0 - left
    if margin < 0 or margin + table_width > width:
        # Retain measured columns when the original left offset would crop a
        # physically fitting grid. Center the whole table in the visible page.
        margin = (width - table_width) / 2
    return PrescribedTablePage(source.sha256, physical_page, width, height, margin, width - table_width - margin,
                               tuple(original["row_heights_pt"]), original["line_spacing_pt"])


def _paste_area(page_box, table, original):
    labels = tuple(original["paste_labels"])
    if not labels or any(measured < bound for measured, bound in zip(table.bbox[:2], page_box[:2])) or any(
            measured > bound for measured, bound in zip(table.bbox[2:], page_box[2:])):
        return None
    heights = original["row_heights_pt"]
    reserve_rows = sorted({row for label in labels for row in range(label.row, label.row + label.row_span)})
    return PrescribedPasteArea(page_box[2] - page_box[0], table.bbox[0] - page_box[0],
                               tuple(original["column_widths"]),
                               tuple((row, heights[row]) for row in reserve_rows), labels)


def prescribed_response_tables(sections, sources):
    """Recover independently proved landscape pages, paste areas and adjacent signing blanks."""
    from collections import defaultdict
    from hashlib import sha256
    from io import BytesIO

    from .models import TableBlock

    candidates = defaultdict(lambda: defaultdict(list))
    for section in sections:
        if section.native_format is not None:
            continue
        for index, block in enumerate(section.blocks):
            if not isinstance(block, TableBlock):
                continue
            spec = block.table
            if spec.header_from_columns or spec.proposal_note or not spec.column_widths:
                if decisions_active() and any(sources[ref].kind == "tender" for ref in spec.source_refs):
                    record_decision("N6", "source_table_geometry", spec.table_id, "not_measured",
                                    "scope_requires_prescribed_grid_with_widths", section_id=section.section_id,
                                    source_refs=spec.source_refs, separate_header=spec.header_from_columns,
                                    measured_widths=bool(spec.column_widths), proposal_note=bool(spec.proposal_note))
                continue
            scopes = [(source, scope) for ref in dict.fromkeys(spec.source_refs)
                      if (source := sources[ref]).kind == "tender" and source.provenance == "original" and
                      (scope := _TABLE_QUOTE.fullmatch(source.locator))]
            if len(scopes) == 1:
                source, scope = scopes[0]
                candidates[(source.path, source.sha256)][int(scope[2])].append((source, scope, spec, section, index))
            elif decisions_active() and any(sources[ref].kind == "tender" for ref in spec.source_refs):
                record_decision("N6", "source_table_geometry", spec.table_id, "not_measured", "unique_full_pdf_grid_scope_required",
                                section_id=section.section_id, source_refs=spec.source_refs, matching_scopes=len(scopes))

    landscape, paste, signing = {}, {}, {}
    if not candidates:
        return landscape, paste, signing
    import pdfplumber
    from pdfplumber.utils.exceptions import PdfminerException

    from .pdf_table_geometry import discover_pdf_tables, pdf_visible_bounds

    for (path, digest), selected_pages in candidates.items():
        try:
            raw = path.read_bytes()
            if sha256(raw).hexdigest() != digest or not raw.lstrip().startswith(b"%PDF-"):
                for selected in selected_pages.values():
                    for source, _, spec, section, _ in selected:
                        record_decision("N6", "source_table_geometry", spec.table_id, "rejected", "verified_pdf_bytes_required",
                                        section_id=section.section_id, source_ref=source.source_id)
                continue
            with pdfplumber.open(BytesIO(raw)) as pdf:
                for number, selected in selected_pages.items():
                    if number > len(pdf.pages):
                        for source, _, spec, section, _ in selected:
                            record_decision("N6", "source_table_geometry", spec.table_id, "rejected", "source_page_missing",
                                            section_id=section.section_id, source_ref=source.source_id, physical_page=number)
                        continue
                    page = pdf.pages[number - 1]
                    try:
                        page_box = pdf_visible_bounds(page)[0]
                        left, top, right, bottom = page_box
                        is_landscape = right - left > bottom - top
                        if page.rotation != 0 or page.page_obj.attrs.get("UserUnit", 1) != 1:
                            for source, _, spec, section, _ in selected:
                                record_decision("N6", "source_table_geometry", spec.table_id, "not_measured", "page_transform_unsupported",
                                                section_id=section.section_id, source_ref=source.source_id, physical_page=number)
                            continue
                        scoped = [(source, scope, spec, section, index, any(_is_paste_label(cell.text)
                                   for row in spec.rows for cell in row))
                                  for source, scope, spec, section, index in selected]
                        if not is_landscape:
                            for source, _, spec, section, _, measure_paste in scoped:
                                if not measure_paste:
                                    record_decision("N6", "source_table_geometry", spec.table_id, "not_measured",
                                                    "portrait_without_recognized_paste_area", section_id=section.section_id,
                                                    source_ref=source.source_id, physical_page=number)
                        if not is_landscape and not any(item[-1] for item in scoped):
                            continue
                        tables = discover_pdf_tables(page).tables
                        for source, scope, spec, section, index, measure_paste in scoped:
                            if not is_landscape and not measure_paste:
                                continue
                            try:
                                verified = _verified_source_table(page, tables, source, scope, spec,
                                                                  measure_paste=measure_paste,
                                                                  measure_leading=is_landscape)
                            except _ReviewNativeGridUnsupported as exc:
                                record_decision("N6", "source_table_geometry", spec.table_id, "rejected", "unsupported_native_grid",
                                                section_id=section.section_id, source_ref=source.source_id, physical_page=number,
                                                error_code=str(exc) if str(exc) in _REVIEW_NATIVE_GEOMETRY_ERRORS else "unknown")
                                continue
                            if verified is None:
                                continue
                            table, original = verified
                            if is_landscape and (layout := _landscape_table_page(page_box, table, original, source, number)):
                                landscape[spec.table_id] = layout
                            signing_positions = []
                            if measure_paste and (area := _paste_area(page_box, table, original)):
                                paste[spec.table_id] = area
                                for position, line in _signing_lines_after_table(
                                        page, page_box, tables, table, source, section.blocks, index, sources):
                                    signing[section.section_id, position] = line
                                    signing_positions.append(position)
                            measured = spec.table_id in landscape or spec.table_id in paste
                            record_decision("N6", "source_table_geometry", spec.table_id, "measured" if measured else "not_measured",
                                            "authenticated_original_geometry" if measured else "page_or_paste_bounds_rejected",
                                            section_id=section.section_id, source_ref=source.source_id, physical_page=number,
                                            landscape_applied=spec.table_id in landscape, paste_area_applied=spec.table_id in paste,
                                            signing_block_indices=signing_positions)
                    except (ValueError, PdfminerException) as exc:
                        for source, _, spec, section, _ in selected:
                            record_decision("N6", "source_table_geometry", spec.table_id, "rejected", "source_page_measurement_error",
                                            section_id=section.section_id, source_ref=source.source_id, physical_page=number,
                                            error_class=type(exc).__name__)
                        continue
                    finally:
                        page.close()
        except (OSError, ValueError, PdfminerException) as exc:
            for selected in selected_pages.values():
                for source, _, spec, section, _ in selected:
                    record_decision("N6", "source_table_geometry", spec.table_id, "rejected", "source_document_measurement_error",
                                    section_id=section.section_id, source_ref=source.source_id, error_class=type(exc).__name__)
            continue
    return landscape, paste, signing


def landscape_response_tables(sections, sources):
    return prescribed_response_tables(sections, sources)[0]


def render_paste_area(table, page, area, *, preserve_width):
    from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_ROW_HEIGHT_RULE, WD_TABLE_ALIGNMENT

    from .rendering import _font

    if preserve_width:
        width = sum(area.column_widths_pt)
        centered_left = (page.page_width.pt - width) / 2
        source_left = area.left_pt + (page.page_width.pt - area.page_width_pt) / 2
        physical_left = min(max(0., source_left), page.page_width.pt - width)
        if abs(physical_left - centered_left) < .05:
            table.alignment = WD_TABLE_ALIGNMENT.CENTER
        else:
            table.alignment = WD_TABLE_ALIGNMENT.LEFT
            indent = OxmlElement("w:tblInd")
            indent.set(qn("w:type"), "dxa")
            # Word positions the first cell's text edge at a left table's indent.
            first_label = next((label for label in area.labels if label.row == label.column == 0), None)
            if first_label is not None:
                inset_twips = round(first_label.inset_left_pt * 20)
            else:
                margins = table._tbl.tblPr.find(qn("w:tblCellMar"))
                inset_twips = int(margins.find(qn("w:left")).get(qn("w:w")))
            indent.set(qn("w:w"), str(round((physical_left - page.left_margin.pt) * 20) + inset_twips))
            table._tbl.tblPr.insert_element_before(indent, "w:tblBorders", "w:tblLayout", "w:tblCellMar")
    for index, height in area.rows:
        row = table.rows[index]
        row.height = max(row.height or Pt(0), Pt(height))
        row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
        if (repeat := row._tr.find("./" + qn("w:trPr") + "/" + qn("w:tblHeader"))) is not None:
            repeat.getparent().remove(repeat)
        for cell in row.cells:
            for paragraph in cell.paragraphs:
                paragraph.paragraph_format.keep_with_next = False
    for label in area.labels:
        cell = table.cell(label.row, label.column)
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
        margins = OxmlElement("w:tcMar")
        for edge, inset in (("top", 0), ("left", label.inset_left_pt), ("bottom", 0), ("right", 0)):
            margin = OxmlElement(f"w:{edge}")
            margin.set(qn("w:w"), str(round(inset * 20)))
            margin.set(qn("w:type"), "dxa")
            margins.append(margin)
        cell._tc.get_or_add_tcPr().insert_element_before(margins, "w:textDirection", "w:tcFitText", "w:vAlign", "w:hideMark")
        for index, paragraph in enumerate(cell.paragraphs):
            paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
            paragraph.paragraph_format.line_spacing = Pt(label.font_size_pt * 1.15)
            if index == 0:
                paragraph.paragraph_format.space_before = Pt(label.inset_top_pt)
            for run in paragraph.runs:
                _font(run, name=native_font(label.font_family), size=label.font_size_pt, bold=label.bold)


_DATE_ONLY = re.compile(r"(?:年\s*月\s*日|日\s*期\s*[:：].*|.{0,10}年\s*\d{0,2}\s*月\s*\d{0,2}\s*日)")


def render_signing_line(document, line, *, original="", package=None, section_title="", fills=()):
    from .rendering import _font, _indent

    slot = bidder_form_slot(original) if package is not None and bidder_authorization_form(section_title) else None
    if fills and (slot is None or slot[2:] != ("company_name", True) or len(fills) != 1 or fills[0][:2] != slot[:2]):
        return False
    printed_company = ""
    if slot and slot[2:] == ("company_name", True) and line.line_leader and len(line.words) == 2:
        sources = {item.source_id: item.model_dump() for item in package.sources}
        candidate = frozen_bidder_values((item.model_dump() for item in package.facts), sources,
                                         package.company.name).get("company_name", "")
        available = line.tabs_pt[0] - line.left_pt - _estimated_width(line.words[0], line.font_size_pt)
        # Leave a full five-character part of the measured rule for the seal.
        if _estimated_width(candidate, line.font_size_pt) + 5 * line.font_size_pt <= available:
            printed_company = candidate

    page = document.sections[-1]
    # The source offset is relative to the physical page, not the body column.
    shift = (page.page_width.pt - line.source_page_width_pt) / 2 - page.left_margin.pt
    end = line.tabs_pt[-1] + shift + page.left_margin.pt + _estimated_width(line.words[-1], line.font_size_pt)
    if line.left_pt + shift + page.left_margin.pt < 0 or end > page.page_width.pt:
        document.add_paragraph(" ".join(line.words))
        return True
    paragraph = document.add_paragraph()
    _indent(paragraph._p, 0, line.font_size_pt)
    pf = paragraph.paragraph_format
    pf.left_indent = Pt(line.left_pt + shift)
    pf.right_indent = Pt(0)
    pf.keep_together = True
    # A signature line must stay with the line that follows it (the other
    # signature, the date) instead of being left alone at the page bottom.
    pf.keep_with_next = not _DATE_ONLY.fullmatch(" ".join(line.words))
    family = native_font(line.font_family)
    pf.line_spacing = Pt(line.font_size_pt * 1.25)
    pf.space_before = Pt(max(0., line.gap_pt - line.font_size_pt * .25))
    for index, word in enumerate(line.words):
        if index:
            leader = WD_TAB_LEADER.LINES if line.line_leader else WD_TAB_LEADER.SPACES
            pf.tab_stops.add_tab_stop(Pt(line.tabs_pt[index - 1] + shift), WD_TAB_ALIGNMENT.LEFT, leader)
            paragraph.add_run("\t")
        _font(paragraph.add_run(word), name=family, size=line.font_size_pt, bold=line.bold)
        if index == 0 and printed_company:
            name = paragraph.add_run(printed_company)
            _font(name, name=family, size=line.font_size_pt, bold=line.bold)
            name.underline = True
    return True


_TERM_QUOTE = re.compile(
    r"pdf/page\[([1-9]\d*)\]/line\[(\d+)\]; basis=(?:native_block_text_v1|consecutive_blocks_lf_v1); "
    r"chars\[0:(\d+)\]; quote_sha256=([a-f0-9]{64}); through=pdf/page\[([1-9]\d*)\]/line\[(\d+)\]; blocks=[a-z0-9,-]+")
_TERM_HEADING = re.compile(r"^(?:\d+[、.．]\s*|[一二三四五六七八九十]+[、.．]\s*)?(?P<label>[^：:\n]{2,36})[：:\n]\s*(?P<value>.+)$", re.S)
_TERM_PERIOD = re.compile(r"自?合同(?:签订|签署|生效)(?:之)?日(?:起)?(?:至|到)(\d{4})年(\d{1,2})月(\d{1,2})日[。.]?")
_TERM_STANDARD_NAME = r"《[^《》；。]{2,100}》(?:（[A-Z][A-Z /0-9.\-]{1,35}）)?"
_TERM_STANDARDS = re.compile(
    rf"(?:满足|符合|执行|遵循|按照){_TERM_STANDARD_NAME}(?:(?:[、，]|以及|及|和){_TERM_STANDARD_NAME}){{0,12}}"
    r"(?:等)?(?:标准|规范|规程)?(?:的)?(?:要求)?(?:，详见技术方案)?[。.]?")
_TERM_ANNOUNCEMENT = re.compile(r"第[一二三四五六七八九十\d]+[章节](?:公开)?(?:招标|采购|询比采购|询比|询价|磋商)公告")
_TERM_PROJECT_GROUP = re.compile(r"(?:[一二三四五六七八九十]+[、.．])?(?:本)?(?:项目|采购|招标|服务)"
                                r"(?:概况(?:与|和|及)?)?(?:范围(?:(?:与|和|及)(?:相关)?要求)?|需求|要求)")
_TERM_NEXT = re.compile(r"^(?:第[一二三四五六七八九十\d]+[章节]|[一二三四五六七八九十]+[、.．]\s*|\d+[、.．]\s*[^\d])")
_TERM_SCOPE = re.compile(r"(?:划分|设置|分为)[^。；]{0,16}(?:标段|包件|标包|采购包)|"
                         r"(?:各|分|第[一二三四五六七八九十\d]+)(?:标段|包件|标包|采购包)|"
                         r"(?:标段|包件|标包|采购包)\s*[A-Z0-9一二三四五六七八九十]+")
_TERM_REVISION_OR_LOT = re.compile(
    r"(?:^|[。；])(?:本(?:招标|采购)?项目|本次(?:招标|采购))?(?:共)?(?:划分为?|设置|分为)[^。；]{0,16}(?:标段|包件|标包|采购包)|"
    r"^(?:(?:第)?[A-Z0-9一二三四五六七八九十]+(?:标段|包件|标包|采购包)|"
    r"(?:标段|包件|标包|采购包)[：:]?[A-Z0-9一二三四五六七八九十]+)(?:[：:、.]|$)|"
    r"^(?:第[一二三四五六七八九十\d]+号)?(?:招标|采购|询比|磋商|询价)?(?:澄清|补遗|更正|变更|答疑)"
    r"(?:公告|通知|说明|函|文件)(?:[：:].*|[（(].*[）)]|$)|"
    r"^关于[^。；]{1,100}(?:澄清|补遗|更正|变更|答疑)(?:的)?(?:公告|通知|说明|函)(?:[：:].*|$)|"
    r"^(?:本项目|本标段)?(?:服务期限|执行标准|适用标准)(?:现)?(?:调整|变更|修改|更正|改)(?:为|如下)")
_TERM_FORM = re.compile(r"(?:(?:投标|响应|应答|采购)?(?:总)?报价|总价)(?:一览|汇总)?表")
_EXAMPLE_FORM = re.compile(r"(?:分项|分项费用|设备|服务|货物)(?:投标)?(?:报价|价格)(?:明细|汇总)?表")
_EXAMPLE_NOTE = re.compile(r"(?:备注：)?(?:本|此)表(?:仅)?(?:为|是)(?:报价)?示例[。；，]?"
                           r"(?:请|可)?(?:根据|按)(?:本项目)?实际情况(?:适当)?(?:增减|调整)(?:项目|分项)(?:的)?(?:种类|类别|数量)"
                           r"(?:并进行报价|后报价)?[。.]?")
_QUOTE_COMPANY_SEAL = re.compile(
    r"(?P<prefix>(?P<owner>响应人|投标人|供应商|应答人)[：:])\s+"
    r"(?P<note>[（(](?:单位)?全称[、，,](?:加盖(?:单位|公)?章|盖(?:单位|公)?章)[）)])")
_QUOTE_SEAL_AMBIGUITY = re.compile(r"联合体|牵头(?:人|方|单位)|共同投标|分包单位|并列投标|多个(?:供应商|响应人|投标人)")


def _term_quote_value(field, text):
    heading = _TERM_HEADING.fullmatch(text)
    if not heading:
        return None
    value = re.sub(r"[ \t]*\r?\n[ \t]*", "", heading["value"])
    key = re.sub(r"\s+", "", unicodedata.normalize("NFKC", value))
    if field == "standards":
        return (key, value) if _TERM_STANDARDS.fullmatch(value) else None
    period = _TERM_PERIOD.fullmatch(key)
    if period:
        try:
            date(*map(int, period.groups()))
            return key.rstrip("。."), value
        except ValueError:
            return None
    return None


def _term_native_page(pdf, page_number, cache):
    from .pdf_table_geometry import discover_pdf_tables
    from .pdf_text_lines import pdf_page_text_lines

    if page_number not in cache:
        page = pdf.pages[page_number - 1]
        tables = discover_pdf_tables(page).tables
        lines = {line: text for line, text, *_ in pdf_page_text_lines(page, [table.bbox for table in tables])}
        cache[page_number] = page, tables, lines
    return cache[page_number]


def _matched_term_quote(pdf, requirement, ref, cache):
    match = _TERM_QUOTE.fullmatch(ref.locator)
    if not match:
        return None
    first, start, length, checksum, last, end = match.groups()
    first, start, length, last, end = map(int, (first, start, length, last, end))
    quote = requirement.text
    if (not first <= last <= min(first + 1, len(pdf.pages)) or len(quote) != length or
            sha256(quote.encode()).hexdigest() != checksum):
        return None
    lines = []
    following = None
    for number in range(first, min(last + 1, len(pdf.pages)) + 1):
        _, _, page_lines = _term_native_page(pdf, number, cache)
        for line, text in page_lines.items():
            if re.fullmatch(r"-?\s*\d{1,3}\s*-?", text):
                continue
            if (number, line) < (first, start):
                continue
            if (number, line) <= (last, end):
                lines.append(text)
            else:
                following = text
                break
        if following:
            break
    if "\n".join(lines) != quote or following is not None and not _TERM_NEXT.match(following):
        return None
    return first, start


def _tender_original(sources, refs):
    originals = [(source.path, source.sha256) for ref in refs if (source := sources[ref]).kind == "tender"
                 and source.provenance == "original" and not source.synthetic]
    return originals[0] if originals and len(originals) == len(refs) and len(set(originals)) == 1 else None


def _standalone_platform_grid(source, form):
    """Exception for a pure fill-in template, never for a general supplemental source."""
    from docx import Document
    from docx.text.paragraph import Paragraph

    from .reading import _docx_platform_inputs, _docx_specs
    from .response_outline import format_key

    if source.path.suffix.lower() != ".docx" or not form["title"] or not form["fields"]:
        return False
    title = format_key(form["title"])
    fields = {(field["label"], field["seal_wording"]) for field in form["fields"] if field["label"]}
    allowed = {title, "序号"}
    for label, seal in fields:
        allowed.add(label)
        if seal:
            allowed.add(f"{label}：（{seal}）")
            allowed.add(f"{label}:（{seal}）")
    source_document = Document(source.path)
    observed = 0
    for element, part, locator, _ in _docx_specs(source_document):
        if element.tag not in {qn("w:p"), qn("w:tbl")} or any(
                node.tag in {qn("w:drawing"), qn("w:pict"), qn("w:object"), qn("w:delText")} for node in element.iter()):
            return False
        for paragraph in element.iter(qn("w:p")):
            projected, actual_fields, _ = _docx_platform_inputs(source, paragraph, locator)
            observed += len(actual_fields)
            text = Paragraph(paragraph, part).text if projected is None else projected
            if text.strip() and format_key(text) not in allowed:
                return False
    return observed == len(form["fields"])


def _same_terms_context(sources, primary, companion_forms, raw):
    from pypdfium2 import PdfDocument

    tender_originals = {(source.path, source.sha256) for source in sources.values() if source.kind == "tender"
                        and not source.synthetic and source.provenance == "original"}
    extras = tender_originals - {primary}
    recognized = set()
    for form in companion_forms:
        source = sources[form["source_id"]]
        identity = (source.path, source.sha256)
        if identity in extras and _standalone_platform_grid(source, form):
            recognized.add(identity)
    if extras != recognized:
        return False
    with PdfDocument(raw) as doc:
        for page in doc:
            try:
                text_page = page.get_textpage()
                try:
                    if any(_TERM_REVISION_OR_LOT.search(re.sub(r"\s+", "", line))
                           for line in text_page.get_text_range().splitlines()):
                        return False
                finally:
                    text_page.close()
            finally:
                page.close()
    return True


def _matched_quote_form(pdf, section, spec, original, cache):
    from .pdf_text_lines import pdf_page_text_lines
    from .response_outline import format_key

    scope = _TABLE_QUOTE.fullmatch(original.locator)
    if scope is None or not 1 <= int(scope[2]) <= len(pdf.pages):
        return None
    number = int(scope[2])
    page, tables, _ = _term_native_page(pdf, number, cache)
    verified = _verified_source_table(page, tables, original, scope, spec)
    if not verified:
        return None
    table, data = verified
    lines = list(pdf_page_text_lines(page, [item.bbox for item in tables]))
    headings = [text for _, text, box, *_ in lines if box[3] <= table.bbox[1]]
    if not headings or format_key(headings[-1]) != format_key(section.title):
        return None
    stop = min((other.bbox[1] for other in tables if other.bbox[1] > table.bbox[3]), default=page.height)
    following = [(line, text, chars) for line, text, box, chars, _ in lines
                 if table.bbox[3] <= box[1] and box[3] <= stop]
    return number, data["rows"], following


def _quote_signing_issues(section, requirement, sign_lines, date_lines, issues):
    from .models import IssueBlock

    if not date_lines or not all(line in requirement.text.splitlines() for line in (*sign_lines, *date_lines)):
        return []
    members = []
    for block in section.blocks:
        if not isinstance(block, IssueBlock):
            continue
        issue = issues[block.issue_id]
        if (issue.section_id == section.section_id and issue.severity == "missing"
                and issue.title == "指定文字格式仍有待填写或签章字段"
                and issue.reason == "原文格式已保留，空白、日期和签章状态待核。"
                and issue.action == "按原格式填写明确输入，核对签章适用范围后办理。"
                and {requirement.requirement_id} <= set(issue.requirement_refs) == set(block.requirement_refs)
                and not (block.source_refs or block.fact_refs or block.issue_refs)
                and all(line in issue.source_requirement for line in (*sign_lines, *date_lines))):
            members.append(issue.issue_id)
    return members if len(members) == len(set(members)) == len(sign_lines) else []


def _bound_quote_signing_line(block, number, following, original, sources):
    if (block.fact_refs or block.issue_refs or len(block.source_refs) != 1
            or _tender_original(sources, block.source_refs) != (original.path, original.sha256)):
        return None
    source = sources[block.source_refs[0]]
    scope = _LINE_QUOTE.fullmatch(source.locator)
    if (not scope or int(scope[1]) != number or int(scope[3]) != len(block.text)
            or scope[4] != sha256(block.text.encode()).hexdigest()):
        return None
    return next(((source, chars) for line, text, chars in following if line == int(scope[2]) and text == block.text), None)


def _issuer_quote_seal(package, section, spec, original, number, rows, following, sources, requirements, issues):
    from .models import ParagraphBlock
    from .pdf_text_lines import horizontal_matrix
    from .review_index_targets import quoted_tender_origins
    from .slots import whole_cell_slot

    paragraphs = [(i, block) for i, block in enumerate(section.blocks)
                  if isinstance(block, ParagraphBlock) and block.content_role == "neutral"]
    identity = (original.path, original.sha256)
    templates = [req for rid in spec.requirement_refs if (req := requirements[rid]).mandatory and req.category == "fixed_table"
                 and quoted_tender_origins(req.text, req.source_refs, sources) == {identity}]
    if (len({req.text for req in templates}) != 1 or any(_QUOTE_SEAL_AMBIGUITY.search(cell) for row in rows for cell in row)
            or any(_QUOTE_SEAL_AMBIGUITY.search(block.text) for _, block in paragraphs)
            or any(_QUOTE_SEAL_AMBIGUITY.search(req.text) for req in templates)):
        return None
    candidates = [(i, block, match) for i, block in paragraphs if (match := _QUOTE_COMPANY_SEAL.fullmatch(block.text))]
    if len(candidates) != 1:
        return None
    index, block, match = candidates[0]
    bound = [req for req in templates if req.requirement_id in block.requirement_refs and block.text in req.text.splitlines()]
    confirmed = _bound_quote_signing_line(block, number, following, original, sources)
    if not bound or not confirmed:
        return None
    scope_source, chars = confirmed
    company_rows = [r for r, row in enumerate(rows) if re.sub(r"\s+", "", row[0]).rstrip("：:")
                    in {match["owner"] + "名称", match["owner"] + "全称"}]
    if len(company_rows) != 1:
        return None
    company_row, = company_rows
    cell = spec.rows[company_row][1]
    if len(cell.fact_refs) != 1 or cell.issue_refs or not whole_cell_slot(rows[company_row][1]):
        return None
    company = package.company.name
    mapped = {src.source_id: src.model_dump() for src in package.sources}
    facts = [fact.model_dump() for fact in package.facts]
    bound_fact = next(fact for fact in facts if fact["fact_id"] == cell.fact_refs[0])
    if (cell.text != company or frozen_bidder_values(facts, mapped, company).get("company_name") != company
            or frozen_bidder_values([bound_fact], mapped, company).get("company_name") != company):
        return None
    visible = [char for char in chars if char["text"].strip()]
    prefix, note = match["prefix"], match["note"]
    if "".join(char["text"] for char in visible) != prefix + note or any(horizontal_matrix(char) is None for char in visible):
        return None
    gap = visible[len(prefix)]["x0"] - visible[len(prefix) - 1]["x1"]
    if gap < 3 * median(char["size"] for char in visible):
        return None
    sign_lines = [text for _, text, _ in following if _SIGNATURE_LABEL.fullmatch(text)]
    date_lines = [text for _, text, _ in following if _DATE_LABEL.fullmatch(text)]
    contracted = [p.text for _, p in paragraphs if p.text in {*sign_lines, *date_lines}
                  and _bound_quote_signing_line(p, number, following, original, sources)]
    # Fixed template requirements often duplicate the same quote. Use any of
    # those certified requirements carrying the complete identical notices.
    grouped = (next((ids for req in bound if (ids := _quote_signing_issues(section, req, sign_lines, date_lines, issues))), [])
               if contracted == [*sign_lines, *date_lines] else [])
    return {"block_index": index, "original_text": block.text, "prefix": prefix, "note": note, "company_name": company,
            "reserve_pt": round(gap, 3), "fact_ref": bound_fact["fact_id"], "source_ref": scope_source.source_id,
            "source_locator": scope_source.locator, "source_sha256": scope_source.sha256,
            "table_source_ref": original.source_id, "table_id": spec.table_id, "grouped_issue_ids": grouped}


def render_issuer_quote_seal(document, proof, style):
    from .rendering import _font

    page = document.sections[-1]
    available = page.page_width.pt - page.left_margin.pt - page.right_margin.pt
    prefix = proof["prefix"] + proof["company_name"]
    indent = style.body_first_line_chars * style.body_pt
    tab = indent + _estimated_width(prefix, style.body_pt) + proof["reserve_pt"]
    if tab + _estimated_width(proof["note"], style.body_pt) > available:
        return False
    paragraph = document.add_paragraph()
    paragraph.paragraph_format.tab_stops.add_tab_stop(Pt(tab), WD_TAB_ALIGNMENT.LEFT)
    paragraph.paragraph_format.keep_together = True
    _font(paragraph.add_run(prefix), name=style.font_family, size=style.body_pt)
    paragraph.add_run("\t")
    _font(paragraph.add_run(proof["note"]), name=style.font_family, size=style.body_pt)
    return True


def issuer_quotation_projection(package, companion_forms=()):
    """Fill only proved purchaser terms and consolidate markers on an explicit sample grid."""
    from io import BytesIO

    import pdfplumber
    from docx.opc.exceptions import PackageNotFoundError
    from pdfplumber.utils.exceptions import PdfminerException
    from pypdfium2 import PdfiumError
    from zipfile import BadZipFile

    from .bidder_form_slots import bid_term_field, bid_term_review_requirements
    from .models import IssueBlock, ParagraphBlock, TableBlock
    from .response_outline import format_key
    from .slots import whole_cell_slot

    sources = {source.source_id: source for source in package.sources}
    primary = _tender_original(sources, package.project.source_refs)
    if primary is None or primary[0].suffix.lower() != ".pdf":
        return {}, {}, {}
    candidates = [(section, block.table) for section in package.sections if section.document_role == "response"
                  and section.render_body and section.native_format is None
                  and (_TERM_FORM.fullmatch(format_key(section.title)) or _EXAMPLE_FORM.fullmatch(format_key(section.title)))
                  for block in section.blocks if isinstance(block, TableBlock) and not block.table.header_from_columns
                  and block.table.column_widths and len(block.table.source_refs) == 1
                  and _tender_original(sources, block.table.source_refs) == primary]
    if not candidates:
        return {}, {}, {}
    issues = {issue.issue_id: issue for issue in package.issues}
    requirements = {item.requirement_id: item for item in package.requirements}
    labelled = bid_term_review_requirements(
        {**item.model_dump(), "text": re.sub(r"^[一二三四五六七八九十]+[、.．]\s*", "", item.text)}
        for item in package.requirements if item.mandatory)
    fills, sample_grids, seals, cache = {}, {}, {}, {}
    try:
        raw = primary[0].read_bytes()
        if sha256(raw).hexdigest() != primary[1] or not _same_terms_context(sources, primary, companion_forms, raw):
            return {}, {}, {}
        with pdfplumber.open(BytesIO(raw)) as pdf:
            for section, spec in candidates:
                original = sources[spec.source_refs[0]]
                matched = _matched_quote_form(pdf, section, spec, original, cache)
                if not matched:
                    continue
                table_page, rows, following = matched
                if _EXAMPLE_FORM.fullmatch(format_key(section.title)):
                    note = "".join(block.text for block in section.blocks if isinstance(block, ParagraphBlock)
                                   and _tender_original(sources, block.source_refs) == primary)
                    compact = re.sub(r"\s+", "", note)
                    native = re.sub(r"\s+", "", "".join(text for _, text, _ in following))
                    if _EXAMPLE_NOTE.fullmatch(compact) and native.startswith(compact):
                        markers = {ref for row in spec.rows for cell in row if whole_cell_slot(cell.text)
                                   for ref in cell.issue_refs}
                        if markers:
                            sample_grids[spec.table_id] = markers
                    continue
                labels = [format_key(row[0]) for row in rows]
                if len(spec.columns) != 2 or spec.merges or any(re.match(r"标段|包件|标包|采购包", label) for label in labels) or not (
                        "项目名称" in labels and any(label in {"报价", "总报价", "投标报价", "响应报价", "总价"}
                                                 for label in labels) and any(
                            re.fullmatch(r"(?:投标人|响应人|供应商|应答人)(?:名称|全称)", label) for label in labels)):
                    continue
                if section.section_id not in seals and (seal := _issuer_quote_seal(
                        package, section, spec, original, table_page, rows, following, sources, requirements, issues)):
                    seals[section.section_id] = seal
                for index, row in enumerate(rows):
                    field = bid_term_field(row[0])
                    cell = spec.rows[index][1]
                    if (field not in {"service_period", "standards"} or labels.count(labels[index]) != 1
                            or not whole_cell_slot(row[1]) or not whole_cell_slot(cell.text) or cell.fact_refs
                            or len(cell.issue_refs) != 1 or spec.repeat_header_rows > index):
                        continue
                    issue = issues[cell.issue_refs[0]]
                    if (issue.section_id != section.section_id or issue.severity != "missing"
                            or issue.reason != "该字段须由经办人确认本次拟承诺的内容。"):
                        continue
                    matches = []
                    for quoted in labelled.get(field, ()):
                        requirement = requirements[quoted["requirement_id"]]
                        if requirement.source_contexts or len(requirement.source_refs) != 1:
                            break
                        source, = (sources[ref] for ref in requirement.source_refs)
                        value = _term_quote_value(field, requirement.text)
                        if not value or _tender_original(sources, requirement.source_refs) != primary:
                            break
                        if not (position := _matched_term_quote(pdf, requirement, source, cache)) or position[0] >= table_page:
                            break
                        matches.append((requirement, source, value, position))
                    else:
                        declared = [(req, ref, value, pos) for req, ref, value, pos in matches
                                    if req.requirement_id in issue.requirement_refs and req.text == issue.source_requirement]
                        if len(declared) != 1 or len({item[2][0] for item in matches}) != 1:
                            continue
                        req, ref, (_, value), (number, line) = declared[0]
                        lead = [content for n in range(1, number + 1)
                                for index_on_page, content in _term_native_page(pdf, n, cache)[2].items()
                                if (n, index_on_page) < (number, line)]
                        compact = [re.sub(r"\s+", "", content) for content in lead]
                        headings = [i for i, content in enumerate(compact)
                                    if re.match(r"^第[一二三四五六七八九十\d]+[章节]", content)]
                        groups = [content for content in compact[headings[-1] + 1:] if
                                  re.match(r"^[一二三四五六七八九十]+[、.．]", content) or _TERM_PROJECT_GROUP.fullmatch(content)
                                  ] if headings else []
                        if (not headings or not _TERM_ANNOUNCEMENT.fullmatch(compact[headings[-1]])
                                or not groups or not _TERM_PROJECT_GROUP.fullmatch(groups[-1])
                                or any(_TERM_SCOPE.search(content) for content in lead)):
                            continue
                        fills[spec.table_id, index, 1] = {"field": field, "text": value, "issue_id": issue.issue_id,
                            "requirement_id": req.requirement_id, "source_ref": ref.source_id,
                            "source_locator": ref.locator, "source_sha256": ref.sha256,
                            "table_source_ref": original.source_id}
    except (OSError, ValueError, IndexError, BadZipFile, PackageNotFoundError, PdfiumError, PdfminerException):
        return {}, {}, {}
    return fills, sample_grids, seals


def platform_form_display_sections(package, forms):
    """Tie an editable display copy to one verified platform template and its headings."""
    from .models import IssueBlock, ParagraphBlock, TableBlock
    from .response_outline import format_key

    sources = {source.source_id: source for source in package.sources}
    primary = _tender_original(sources, package.project.source_refs)
    matches = {}
    for form in forms:
        if not form["title"] or not form["heading_locator"] or not form["fields"]:
            continue
        source = sources[form["source_id"]]
        original = source.path, source.sha256
        if primary is None or original == primary or source.path.suffix.lower() != ".docx":
            continue
        title = format_key(form["title"])
        for section in package.sections:
            if (section.document_role != "response" or not section.render_body or section.native_format is not None
                    or format_key(section.title) != title):
                continue
            content = [block for block in section.blocks if not isinstance(block, IssueBlock)]
            if content and all(
                    isinstance(block, TableBlock) and _tender_original(sources, block.table.source_refs) == original
                    or isinstance(block, ParagraphBlock) and block.content_role == "neutral"
                    and _tender_original(sources, block.source_refs) == original for block in content):
                matches.setdefault(section.section_id, []).append(form)
    return {section_id: forms[0] for section_id, forms in matches.items() if len(forms) == 1}


_RESPONSE_LETTER = re.compile(r"(?:投标|响应|应答)函(?:及(?:投标|响应|应答)函附录)?")
_RESPONSE_APPENDIX = re.compile(r"(?:投标|响应|应答)函附录")
_DEVIATION_FORM = re.compile(r"(?:(?:商务|合同)(?:条款|响应)?|技术(?:规格|条款|响应)?)(?:偏离|偏差)(?:对照)?表")
_DURATION_LABEL = r"(?:计划|总|建设|施工|工程)?工期"
_VALIDITY_LABEL = r"(?:投标|响应|应答)(?:文件)?有效期"
_DAYS = r"日历[日天]|[日天]"
_ORDINAL_TERM = r"(?:\d+(?:\.\d+)*[.、]?)?"
_DURATION_VALUE = re.compile(rf"(?P<days>[1-9]\d{{0,3}})(?:个)?(?:{_DAYS})[。.]?")
_DURATION_LINE = re.compile(rf"{_ORDINAL_TERM}{_DURATION_LABEL}(?:要求)?(?:应为|为|[:：])(?P<value>.*)")
_VALIDITY_LINE = re.compile(rf"{_ORDINAL_TERM}(?P<default>除[^,，。]{{2,35}}前附表另有规定外[,，])?"
                            rf"{_VALIDITY_LABEL}(?:应为|为|[:：])(?P<value>.*)")
_SUBMISSION_DEADLINE = (r"(?:(?:招标|采购)文件规定的)?(?:递交|提交)?(?:投标|响应|应答)(?:文件)?"
                        r"(?:的)?(?:递交|提交)?(?:的)?截止(?:日(?:期)?|时间|时点)?")
_VALIDITY_VALUE = re.compile(rf"(?:自|从){_SUBMISSION_DEADLINE}(?:之)?(?:起|开始计算)[,，]?"
                             rf"(?P<days>[1-9]\d{{0,3}})(?:个)?(?:{_DAYS})[。.]?")
_VALIDITY_VALUE_REVERSED = re.compile(rf"(?P<days>[1-9]\d{{0,3}})(?:个)?(?:{_DAYS})[,，]?"
                                      rf"(?:自|从){_SUBMISSION_DEADLINE}(?:之)?(?:日起|起算|起|开始计算)[。.]?")
_LETTER_DURATION_SLOT = re.compile(rf"(?:^|[，,；;])\s*{_DURATION_LABEL}(?:为|[：:])?"
                                   rf"(?P<blank>[ \t　_＿]+)(?P<unit>{_DAYS})(?=[，,。；;.\s]|$)")
_LETTER_VALIDITY_SLOT = re.compile(rf"(?:^|[，,；;])(?:\d+[.．、]\s*)?(?:我方)?(?:承诺)?(?:在)?"
                                   rf"{_VALIDITY_LABEL}(?:为|[：:])?\s*?"
                                   rf"(?P<blank>[ \t　_＿]+)(?P<unit>{_DAYS})(?=内|[，,。；;.\s]|$)")
_DOCX_FORM_LINE = re.compile(r"(word/document\.xml/body/(?:block\[\d+\]/sdt/)*block\[\d+\]); "
                             r"basis=native_block_text_v1; chars\[0:(\d+)\]; quote_sha256=([a-f0-9]{64})")
_DOCX_FORM_GRID = re.compile(r"(word/document\.xml/body/(?:block\[\d+\]/sdt/)*block\[\d+\]); "
                             r"basis=table_rows_tsv_v1; chars\[0:(\d+)\]; quote_sha256=([a-f0-9]{64}); "
                             r"cells=(r\d+c\d+(?:,r\d+c\d+)*)")
_DOCX_FORM_RANGE = re.compile(r"(word/document\.xml/body/block\[\d+\]); basis=consecutive_blocks_lf_v1; "
                              r"chars\[0:(\d+)\]; quote_sha256=([a-f0-9]{64}); "
                              r"through=(word/document\.xml/body/block\[\d+\]); blocks=[a-z0-9,-]+")
_COVER_PLACEHOLDER = re.compile(r"(?:[＊*]{2,}|[xXＸｘ×]{2,}|[＿_]{2,})\s*(?:工程项目|项目|工程)")
_DOCX_CHAPTER = re.compile(r"^第[一二三四五六七八九十百\d]+[章节](.+)$")
_FRONT_TABLE_TITLE = re.compile(r"(?:投标人|响应人|供应商|应答人)须知前附表")
_FRONT_TABLE_HEADINGS = {"条款号", "条目号", "条款编号", "条款名称", "条款内容", "编列内容", "编列内容及要求", "内容"}
_IDENTITY_SLOT = re.compile(r"(?:^|(?<=[ \t　，,；;]))(?P<label>(?:采购|招标)?项目名称|工程名称|"
                            r"(?:项目|采购|招标|询比|询价|文件|采购文件|招标文件)编号)\s*[：:]"
                            r"(?:\s*(?=[_＿]))?(?P<blank>[_＿]{2,}|)(?=\s|[，,；;]|$)")
_DECLARANT = re.compile(r"^\s*(?P<blank>(?:[_＿]{2,}\s*)?[（(](?:响应人|投标人|供应商|应答人)(?:名称|全称)?[）)])"
                        r"\s*(?:已|现)?(?:认真|仔细|充分)?(?:阅读|审阅|研读|研究|了解|确认)")
_TERM_AMENDMENT_SOURCE = re.compile(r"(?:澄清|补遗|更正|变更|答疑)(?:公告|通知|文件|说明|函|纪要)|第[一二三四五六七八九十\d]+号补遗")


def _form_key(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _quote_identity(text, length, digest):
    return len(text) == int(length) and sha256(text.encode()).hexdigest() == digest


def _original_document(source):
    from io import BytesIO

    raw = source[0].read_bytes()
    if sha256(raw).hexdigest() == source[1]:
        return BytesIO(raw)
    return None


def _docx_original_form_blocks(raw):
    from docx import Document
    from docx.text.paragraph import Paragraph

    from .reading import _docx_specs

    document = Document(raw)
    return {loc: (element, part, Paragraph(element, part).text.strip() if element.tag == qn("w:p") else "")
            for element, part, loc, _ in _docx_specs(document) if loc.startswith("word/document.xml/body/")}


def _docx_original_form_grid(blocks, locator, original):
    from .reading import SourceDocument, _docx_table

    element, part, _ = blocks[locator]
    if element.tag != qn("w:tbl"):
        return None
    source = SourceDocument(source_id="issuer-form", path=original[0], sha256=original[1], role="tender", title="Issuer form")
    entries, requests, unread = _docx_table(source, element, part, locator)
    return entries[0] if len(entries) == 1 and not requests and not unread else None


def _docx_issuer_terms(blocks, original, refs):
    """Use exact values in issuer notices and instructions, with front-table priority checked."""
    seen = {"work_duration": [], "response_validity": []}
    chapter, front = "", False
    front_unread = False
    form_started = False
    cover_lines = set()
    disqualified = False
    for locator, (node, _, text) in blocks.items():
        if not text and node.tag != qn("w:tbl"):
            continue
        line = _form_key(text)
        chapter_match = _DOCX_CHAPTER.fullmatch(line) if not re.search(r"\t\s*\d+$", text) else None
        if chapter_match:
            chapter, front = chapter_match[1], False
            if re.fullmatch(r"(?:投标|响应|应答)(?:文件)?格式", chapter):
                form_started = True
                break
            continue
        if not chapter and text:
            cover_lines.add(text)
        notice = bool(re.fullmatch(r"(?:公开)?(?:招标|采购|询比采购|询比|询价|磋商)公告|投标邀请书", chapter))
        instructions = bool(re.fullmatch(r"(?:投标人|响应人|供应商|应答人)须知", chapter))
        if (notice or instructions) and _TERM_REVISION_OR_LOT.search(line):
            disqualified = True
        if instructions and _FRONT_TABLE_TITLE.fullmatch(line):
            front = True
            continue
        if front and text and re.match(r"^\d+(?:\.\d+)*[.、]?[^\d]", line):
            front = False
        if front and node.tag == qn("w:tbl"):
            grid = _docx_original_form_grid(blocks, locator, original)
            if grid is None:
                front_unread = True
                continue
            for index, row in enumerate(grid.rows):
                labels = [_form_key(cell) for cell in row]
                if len(labels) < 2 or set(labels) & _FRONT_TABLE_HEADINGS:
                    continue
                for field, label in (("work_duration", _DURATION_LABEL), ("response_validity", _VALIDITY_LABEL)):
                    positions = [c for c, name in enumerate(labels[:-1]) if re.fullmatch(label, name.rstrip(":："))]
                    if len(positions) == 1:
                        column = positions[0] + 1
                        seen[field].append((labels[column], f"{locator}/row[{index}]/cell[{column}]", "front"))
                    elif positions:
                        seen[field].append(("", f"{locator}/row[{index}]", "front"))
            continue
        if notice or instructions:
            if match := _DURATION_LINE.fullmatch(line):
                seen["work_duration"].append((match["value"], locator, "rule"))
            if instructions and (match := _VALIDITY_LINE.fullmatch(line)):
                seen["response_validity"].append((match["value"], locator, "default" if match["default"] else "rule"))

    values, evidence = {}, {}
    if disqualified or front_unread or not form_started:
        return values, evidence, cover_lines
    for field, rows in seen.items():
        parse = _DURATION_VALUE.fullmatch if field == "work_duration" else (
            lambda value: _VALIDITY_VALUE.fullmatch(value) or _VALIDITY_VALUE_REVERSED.fullmatch(value))
        matches = [parse(value) for value, _, _ in rows]
        rules = {rule for _, _, rule in rows}
        if not rows or any(match is None for match in matches) or "default" in rules and "front" not in rules:
            continue
        days = {match["days"] for match in matches}
        if len(days) == 1:
            values[field] = next(iter(days))
            evidence[field] = {"status": "unique_authenticated_value", "source_refs": refs,
                               "source_locators": [loc for _, loc, _ in rows], "source_sha256": original[1],
                               "basis": "issuer_front_table_and_instructions" if any(rule == "front" for _, _, rule in rows)
                               else "issuer_announcement_or_instructions"}
    return values, evidence, cover_lines


def _docx_cover_title_slots(package, section, blocks, original, sources):
    if not _COVER_PLACEHOLDER.fullmatch(section.title):
        return []
    locators = list(blocks)
    for requirement in package.requirements:
        if (requirement.requirement_id not in section.requirement_refs or not requirement.requirement_id.startswith("R-FORM-")
                or len(requirement.source_refs) != 1 or _tender_original(sources, requirement.source_refs) != original):
            continue
        scope = _DOCX_FORM_RANGE.fullmatch(sources[requirement.source_refs[0]].locator)
        if not scope or scope[1] not in blocks or scope[4] not in blocks:
            continue
        start, end = locators.index(scope[1]), locators.index(scope[4])
        if not 0 < end - start <= 35:
            continue
        chapter = next((match[1] for loc in reversed(locators[:start])
                        if (match := _DOCX_CHAPTER.fullmatch(_form_key(blocks[loc][2])))), "")
        if not re.fullmatch(r"(?:投标|响应|应答)(?:文件)?格式", chapter):
            continue
        lines = [blocks[loc][2] for loc in locators[start:end + 1] if blocks[loc][2]]
        if (len(lines) >= 2 and lines[0] == section.title and re.fullmatch(r"(?:投标|响应|应答)文件", _form_key(lines[1]))
                and "\n".join(lines) == requirement.text and _quote_identity(requirement.text, scope[2], scope[3])):
            return [(0, len(section.title), "project_name", False)]
    return []


def _docx_letter_or_appendix(package, section, blocks, original, sources, *, cover):
    from .response_outline import format_key
    from .slots import whole_cell_slot

    values, evidence, cover_lines = _docx_issuer_terms(blocks, original, package.project.source_refs)
    if any(item.kind == "tender" and item.provenance == "original" and (item.path, item.sha256) != original
           and _TERM_AMENDMENT_SOURCE.search(item.title) for item in sources.values()):
        values.clear()
        evidence.clear()
    identity = [fact for fact in package.facts if fact.label in {"project_name", "项目名称"} and
                _tender_original(sources, fact.source_refs) == original]
    if {fact.value for fact in identity} == {package.project.name} and package.project.name in cover_lines:
        values["project_name"] = package.project.name
        evidence["project_name"] = {"status": "unique_authenticated_value", "basis": "frozen_project_and_issuer_cover",
            "source_refs": list(dict.fromkeys(ref for fact in identity for ref in fact.source_refs)),
            "authenticated_fact_ids": [fact.fact_id for fact in identity], "source_sha256": original[1],
            "source_locators": [loc for loc, (_, _, text) in blocks.items() if text == package.project.name][:1]}
    if cover:
        return values, evidence, {-1: _docx_cover_title_slots(package, section, blocks, original, sources)}, {}

    # Heading ownership follows the original document, including an appendix
    # grid which a prior plan placed under a generic response-table heading.
    chapter, owner = "", ""
    original_letters, appendix_grids = set(), set()
    for locator, (node, _, text) in blocks.items():
        if match := _DOCX_CHAPTER.fullmatch(_form_key(text)):
            chapter, owner = match[1], ""
        if not re.fullmatch(r"(?:投标|响应|应答)(?:文件)?格式", chapter):
            continue
        label = format_key(text)
        if _RESPONSE_APPENDIX.fullmatch(label) or _RESPONSE_LETTER.fullmatch(label):
            owner = label
        elif label == "" and node.tag == qn("w:tbl"):
            if _RESPONSE_APPENDIX.fullmatch(owner):
                appendix_grids.add(locator)
            owner = ""
        elif _RESPONSE_LETTER.fullmatch(owner) and text:
            if _letter_term_slots(text):
                original_letters.add(locator)
        elif text:
            owner = ""

    paragraphs, tables = {}, {}
    for index, block in enumerate(section.blocks):
        if block.kind == "paragraph" and _RESPONSE_LETTER.fullmatch(format_key(section.title)):
            if _tender_original(sources, block.source_refs) != original or len(block.source_refs) != 1:
                continue
            ref = sources[block.source_refs[0]]
            matched = _DOCX_FORM_LINE.fullmatch(ref.locator)
            if (matched and matched[1] in original_letters and blocks[matched[1]][2] == block.text and
                    _quote_identity(block.text, matched[2], matched[3])):
                paragraphs[index] = _letter_term_slots(block.text)
        if block.kind != "table" or len(block.table.source_refs) != 1:
            continue
        table = block.table
        ref = sources[table.source_refs[0]]
        matched = _DOCX_FORM_GRID.fullmatch(ref.locator)
        if (_tender_original(sources, table.source_refs) != original or not matched or matched[1] not in appendix_grids
                or table.header_from_columns or table.merges or len(table.columns) != 2):
            continue
        rows = [[cell.text for cell in row] for row in table.rows]
        grid = _docx_original_form_grid(blocks, matched[1], original)
        quote = "\n".join("\t".join(row) for row in rows)
        cells = [f"r{r}c{c}" for r, row in enumerate(rows) for c, text in enumerate(row) if text]
        if (grid is None or grid.rows != rows or grid.merges or grid.column_widths != table.column_widths or
                not _quote_identity(quote, matched[2], matched[3]) or cells != matched[4].split(",")):
            continue
        fields = [_appendix_field(row[0]) for row in rows]
        fields_in_form = set(fields)
        if not {"project_name", "project_number"} & fields_in_form or not any("报价" in row[0] for row in rows):
            continue
        tables[index] = {(r, 1): (0, len(cell.text), field, False)
                         for r, field in enumerate(fields) if field and fields.count(field) == 1
                         and r >= table.repeat_header_rows and not (cell := table.rows[r][1]).fact_refs
                         and not cell.issue_refs and whole_cell_slot(cell.text)}
    if not paragraphs and not tables:
        return {}, {}, paragraphs, tables
    return values, evidence, paragraphs, tables


def _appendix_field(label):
    label = _form_key(label).rstrip(":：")
    if re.fullmatch(_DURATION_LABEL, label):
        return "work_duration"
    if re.fullmatch(_VALIDITY_LABEL, label):
        return "response_validity"
    if re.fullmatch(r"(?:响应人|投标人|供应商|应答人)(?:名称|全称)", label):
        return "company_name"
    if label == "工程名称":
        return "project_name"
    if re.fullmatch(r"(?:询价|采购文件|招标文件)编号", label):
        return "project_number"
    from .bidder_form_slots import tender_form_field

    return tender_form_field(label)


def _letter_term_slots(text):
    from .source_format_contracts import negative_fill_instruction

    if "\n" in text or negative_fill_instruction(text):
        return []
    return sorted((*match.span("blank"), field, False)
                  for field, pattern in (("work_duration", _LETTER_DURATION_SLOT), ("response_validity", _LETTER_VALIDITY_SLOT))
                  if len(matches := list(pattern.finditer(text))) == 1 for match in matches)


def _deviation_line_slots(text, *, metadata):
    from .source_format_contracts import negative_fill_instruction

    if "\n" in text or negative_fill_instruction(text):
        return []
    if metadata:
        matches = list(_IDENTITY_SLOT.finditer(text))
        if not matches or re.sub(r"[\s，,；;]", "", _IDENTITY_SLOT.sub("", text)):
            return []
        slots = [(*m.span("blank"), "project_name" if m["label"].endswith("名称") else "project_number", False)
                 for m in matches]
        return slots if len({slot[2] for slot in slots}) == len(slots) else []
    if match := _DECLARANT.match(text):
        return [(*match.span("blank"), "company_name", False)]
    return []


def _pdf_deviation_slots(raw, section, original, sources):
    import pdfplumber

    from .pdf_text_lines import pdf_page_text_lines
    from .response_outline import format_key

    candidates = [(block.table, sources[block.table.source_refs[0]]) for block in section.blocks
                  if block.kind == "table" and len(block.table.source_refs) == 1 and not block.table.header_from_columns
                  and _tender_original(sources, block.table.source_refs) == original]
    if len(candidates) != 1:
        return {}
    spec, ref = candidates[0]
    if not (scope := _TABLE_QUOTE.fullmatch(ref.locator)):
        return {}
    number = int(scope[2])
    with pdfplumber.open(raw) as pdf:
        if not 1 <= number <= len(pdf.pages):
            return {}
        page, tables, _ = _term_native_page(pdf, number, {})
        checked = _verified_source_table(page, tables, ref, scope, spec)
        if not checked:
            return {}
        table, measured = checked
        header = [_form_key(cell) for cell in measured["rows"][0]]
        if not any(re.fullmatch(r"偏离|偏差|偏离情况|偏差情况", cell) for cell in header) or not (
                any(re.search(r"(?:投标|响应|应答)文件", cell) for cell in header) and
                any(re.search(r"(?:招标|采购|询比|询价)文件", cell) for cell in header)):
            return {}
        lines = list(pdf_page_text_lines(page, [item.bbox for item in tables]))
        headings = [box[3] for _, text, box, *_ in lines
                    if box[3] <= table.bbox[1] and format_key(text) == format_key(section.title)]
        lower_end = min((other.bbox[1] for other in tables if other.bbox[1] >= table.bbox[3]), default=page.height)
        if len(headings) != 1:
            return {}
        native = {index: (text, box) for index, text, box, *_ in lines}
        found = {}
        for index, block in enumerate(section.blocks):
            if (block.kind != "paragraph" or len(block.source_refs) != 1 or
                    _tender_original(sources, block.source_refs) != original):
                continue
            source = sources[block.source_refs[0]]
            scope = _LINE_QUOTE.fullmatch(source.locator)
            if not scope or int(scope[1]) != number or int(scope[2]) not in native:
                continue
            text, box = native[int(scope[2])]
            if text != block.text or not _quote_identity(text, scope[3], scope[4]):
                continue
            if headings[0] <= box[1] and box[3] <= table.bbox[1]:
                found[index] = _deviation_line_slots(text, metadata=True)
            elif table.bbox[3] <= box[1] and box[3] <= lower_end:
                found[index] = _deviation_line_slots(text, metadata=False)
    return found


def _source_response_overlay(package, section, *, cover):
    from zipfile import BadZipFile

    from docx.opc.exceptions import PackageNotFoundError
    from pdfplumber.utils.exceptions import PdfminerException
    from pypdfium2 import PdfiumError

    from .response_outline import format_key

    sources = {item.source_id: item for item in package.sources}
    primary = _tender_original(sources, package.project.source_refs)
    empty = {}, {}, {}, {}
    if not primary:
        return empty
    suffix = primary[0].suffix.lower()
    title = format_key(section.title)
    try:
        if suffix == ".pdf" and _DEVIATION_FORM.fullmatch(title):
            raw = _original_document(primary)
            return ({}, {}, _pdf_deviation_slots(raw, section, primary, sources), {}) if raw else empty
        if suffix == ".docx" and (cover or _RESPONSE_LETTER.fullmatch(title) or any(
                block.kind == "table" and not block.table.header_from_columns and len(block.table.columns) == 2 and
                block.table.source_refs and _tender_original(sources, block.table.source_refs) == primary and
                any(_DOCX_FORM_GRID.fullmatch(sources[ref].locator) for ref in block.table.source_refs)
                and {"project_name", "project_number"} & {
                    _appendix_field(row[0].text) for row in block.table.rows} for block in section.blocks)):
            raw = _original_document(primary)
            if raw:
                return _docx_letter_or_appendix(package, section, _docx_original_form_blocks(raw), primary,
                                                sources, cover=cover)
    except (OSError, ValueError, IndexError, BadZipFile, PackageNotFoundError, PdfiumError, PdfminerException):
        return empty
    return empty


def _prefer_source_slots(candidates, owned):
    return sorted([slot for slot in candidates if not any(
        candidate[:2] == slot[:2] or slot[0] < candidate[1] and candidate[0] < slot[1] for candidate in owned)] + owned)


def source_form_fills(package, section, *, cover=False, parent_title="", letter_terms=None):
    """Project bidder slots onto the editable document without changing source quotes."""
    company_form = bidder_form(section.title, cover=cover, parent_title=parent_title)
    sources = {item.source_id: item.model_dump() for item in package.sources}
    facts = [item.model_dump() for item in package.facts]
    facts_by_id = {fact["fact_id"]: fact for fact in facts}
    evidence = {} if decisions_active() else None
    values = (frozen_bidder_values(facts, sources, package.company.name, evidence=evidence)
              | frozen_tender_form_values(facts, sources, evidence=evidence))
    original_values, original_evidence, original_paragraph_slots, original_table_slots = _source_response_overlay(
        package, section, cover=cover)
    values.update(original_values)
    if evidence is not None:
        evidence.update(original_evidence)
    if historical_record_form(section.title):
        values = {field: value for field, value in values.items() if field not in TENDER_FORM_FIELDS}
    profile = bidder_profile_form(section.title)
    identity_only = not company_form or commitment_form(section.title)
    fills, address_owned = {}, True if cover or profile else None
    options = {"identity_form": "身份证明" in section.title, "authorization": bidder_authorization_form(section.title),
               "letter": bool(re.search(r"投标函|响应函", section.title)), "cover": cover,
               "profile": profile, "prescribed": True}
    requirements = {item.requirement_id: item for item in package.requirements} if cover and evidence is not None else {}

    def scan_row(subject, source_refs, requirement_ids, *, candidate_count=None, **position):
        if evidence is None:
            return
        locators = [sources[ref]["locator"] for ref in source_refs]
        locations = list(dict.fromkeys(locator.split(";", 1)[0] for locator in locators
                                      if locator.startswith(("word/", "pdf/"))))
        block_ids = list(dict.fromkeys(identity for locator in locators
                                      for group in re.findall(r"(?:^|;\s*)blocks=([A-Za-z0-9_,\-]+)(?=;|$)", locator)
                                      for identity in group.split(",")))
        skipped = position.pop("skip_reason", None)
        outcome = "not_scanned" if skipped else "candidates_found" if candidate_count else "no_candidates"
        reason = skipped or ("recognizer_returned_candidates" if candidate_count else "recognizer_returned_empty")
        record_decision("N6", "source_form_scan", subject, outcome, reason, scanner_version="bidder_source_form_scan.v2",
                        section_id=section.section_id, document_role=section.document_role,
                        source_refs=source_refs, source_locators=locations, source_block_ids=block_ids,
                        requirement_ids=requirement_ids, format_requirement_ids=[rid for rid in section.requirement_refs
                                                                                 if rid.startswith("R-FORM-")],
                        candidate_count=candidate_count, **position)

    def fields_for(slots):
        return list(dict.fromkeys(field or "unnamed" for _, _, field, _ in slots))

    def trace_slots(subject, candidates, eligible, replacements, refs, reqs, **position):
        if evidence is None:
            return
        replacement_ranges = {(start, end) for start, end, _ in replacements}
        for slot in candidates:
            start, end, field, signing = slot
            auth = evidence.get(field, {})
            if slot not in eligible:
                outcome = "retained"
                reason = "existing_adjacent_value" if position.get("adjacent_bound_value") else "form_scope_does_not_allow_fill"
                if slot in position.get("missing_fact_slots", ()):
                    reason = auth.get("status", "fact_absent")
            elif (start, end) in replacement_ranges:
                outcome = "filled" if field in values else "pending_marker"
                reason = "unique_authenticated_value" if field in values else "requires_manual_completion"
            else:
                outcome = "retained"
                reason = ("authorized_agent_kept_blank" if field == "authorization_agent_caption" else
                          auth.get("status", "requires_manual_completion"))
            record_decision("N6", "source_form_slot", f"{subject}:{start}-{end}", outcome, reason,
                            section_id=section.section_id, field=field, span=[start, end], signing=signing,
                            requirement_ids=reqs, source_refs=refs, fact_evidence=auth,
                            **{key: value for key, value in position.items() if key != "missing_fact_slots"})

    if cover:
        slots = _prefer_source_slots(bidder_form_slots(section.title, address_owned, **options),
                                     original_paragraph_slots.get(-1, []))
        if "project_name" in values:
            fills[-1] = form_replacements(section.title, slots, values)
        if evidence is not None:
            refs = list(dict.fromkeys(ref for rid in section.requirement_refs for ref in requirements[rid].source_refs))
            scan_row(f"{section.section_id}:title", refs, section.requirement_refs, candidate_count=len(slots),
                     block_index=-1, scan_path="cover_title", candidate_fields=fields_for(slots),
                     replacement_count=len(fills.get(-1, ())))
            if not any(slot[2] == "project_name" for slot in slots):
                record_decision("N6", "source_form_slot", f"{section.section_id}:title", "retained",
                                "no_recognized_project_name_title_slot", section_id=section.section_id,
                                field="project_name", block_index=-1, source_refs=refs,
                                requirement_ids=section.requirement_refs, fact_evidence=evidence["project_name"])
            trace_slots(f"{section.section_id}:title", slots, slots, fills.get(-1, ()), refs, section.requirement_refs,
                        block_index=-1)
    for index, block in enumerate(section.blocks):
        if block.kind == "table":
            table = block.table
            if not table.source_refs or not all(sources[ref]["kind"] == "tender" and
                    sources[ref]["provenance"] in {"original", "synthetic"} for ref in table.source_refs):
                if evidence is not None and any(sources[ref]["kind"] == "tender" for ref in table.source_refs):
                    scan_row(table.table_id, table.source_refs, table.requirement_refs, block_index=index,
                             table_id=table.table_id, scan_path="table", skip_reason="table_source_scope_ineligible")
                continue
            native_grid = not table.header_from_columns and any(
                "; basis=table_rows_tsv_v1;" in sources[ref]["locator"] for ref in table.source_refs)
            cell_fills = {}
            for r, row in enumerate(table.rows):
                cell_scans = []
                for c, cell in enumerate(row):
                    candidates = bidder_form_slots(cell.text, prescribed=True)
                    named_slots = [slot for slot in candidates if slot[2] in TENDER_FORM_FIELDS]
                    owned = original_table_slots.get(index, {}).get((r, c))
                    if owned is not None:
                        candidates = _prefer_source_slots(candidates, [owned])
                        named_slots = _prefer_source_slots(named_slots, [owned])
                    slots = [slot for slot in named_slots if slot[2] in values]
                    subject = f"{table.table_id}:r{r}c{c}"
                    position = {"block_index": index, "table_id": table.table_id, "row": r, "column": c}
                    if evidence is not None:
                        cell_scan = {"subject": subject, "column": c, "source_is_empty": not cell.text.strip(),
                                     "left_cell_has_text": c > 0 and bool(row[c - 1].text.strip()),
                                     "candidate_count": len(candidates), "candidate_fields": fields_for(candidates),
                                     "tender_field_count": len(named_slots), "eligible_count": len(slots),
                                     "replacement_count": 0}
                        cell_scans.append(cell_scan)
                    if not slots:
                        if evidence is not None and named_slots:
                            trace_slots(subject, named_slots, (), (), table.source_refs, table.requirement_refs,
                                        missing_fact_slots=named_slots, **position)
                        continue
                    if native_grid and len(slots) == 1 and c + 1 < len(row):
                        start, end, field, signing = slots[0]
                        if not signing and start == end == len(cell.text) and cell.text.endswith(("：", ":")):
                            right = row[c + 1]
                            if right.text == values[field] and frozen_tender_form_values(
                                    (facts_by_id[ref] for ref in right.fact_refs if ref in facts_by_id),
                                    sources).get(field) == right.text:
                                # The source row pairs a printed label with an independently bound value.
                                if evidence is not None:
                                    cell_scan["eligible_count"] = 0
                                    cell_scan["existing_adjacent_value"] = True
                                trace_slots(subject, named_slots, (), (), table.source_refs, table.requirement_refs,
                                            adjacent_bound_value=True, adjacent_fact_refs=right.fact_refs, **position)
                                continue
                    cell_values = values
                    if owned and owned[2] in {"work_duration", "response_validity"}:
                        unit = "日历天" if owned[2] == "work_duration" else "日历日"
                        cell_values = {**values, owned[2]: values[owned[2]] + unit}
                    cell_fills[r, c] = form_replacements(cell.text, slots, cell_values)
                    if evidence is not None:
                        cell_scan["replacement_count"] = len(cell_fills[r, c])
                    trace_slots(subject, named_slots, slots, cell_fills[r, c], table.source_refs, table.requirement_refs, **position)
                if evidence is not None:
                    scan_row(f"{table.table_id}:r{r}", table.source_refs, table.requirement_refs,
                             candidate_count=sum(scan["candidate_count"] for scan in cell_scans), block_index=index,
                             table_id=table.table_id, row=r, scan_path="table_cells", cells=cell_scans)
            if cell_fills:
                fills[index] = cell_fills
            continue
        if block.kind != "paragraph":
            continue
        valid_sources = block.source_refs and all(sources[ref]["kind"] == "tender" and
                        sources[ref]["provenance"] in {"original", "synthetic"} for ref in block.source_refs)
        subject = f"{section.section_id}:b{index}"
        reqs = block.requirement_refs or section.requirement_refs
        if block.content_role != "neutral" or not valid_sources:
            if evidence is not None and any(sources[ref]["kind"] == "tender" for ref in block.source_refs):
                scan_row(subject, block.source_refs, reqs, scan_path="paragraph", block_index=index,
                         skip_reason="paragraph_content_role_ineligible" if block.content_role != "neutral" else
                         "paragraph_source_scope_ineligible")
            continue
        address_owned = bidder_address_context(block.text, address_owned)
        candidates = bidder_form_slots(block.text, address_owned, **options)
        owned = original_paragraph_slots.get(index, [])
        candidates = _prefer_source_slots(candidates, owned)
        slots = candidates
        if identity_only:
            slots = [slot for slot in slots if (slot[2] in TENDER_FORM_FIELDS or slot in owned) and slot[2] in values]
        elif options["authorization"] and not bidder_authorization_form(section.title, canonical_only=True):
            # Legacy canonical authorization forms keep their existing fill
            # path. Newly recognized titles require measured seal geometry.
            slots = [slot for slot in slots if not slot[3]]
        slots = [slot for slot in slots if slot not in owned or slot[2] in values]
        replacements = form_replacements(block.text, slots, values)
        if evidence is not None:
            scan_row(subject, block.source_refs, reqs, candidate_count=len(candidates), candidate_fields=fields_for(candidates),
                     eligible_count=len(slots), replacement_count=len(replacements), scan_path="paragraph", block_index=index)
            trace_slots(subject, candidates, slots, replacements, block.source_refs,
                        reqs, block_index=index,
                        missing_fact_slots=[slot for slot in candidates if (slot[2] in TENDER_FORM_FIELDS or slot in owned)
                                            and slot[2] not in values])
        if replacements:
            fills[index] = replacements
        if letter_terms is not None and owned:
            # Keep the verified slot even when it remains blank. A filled
            # target also needs the issuer value in the actual replacement.
            confirmed = set(replacements)
            letter_terms[index] = [(field, original_values[field] if field in original_evidence
                and (start, end, original_values[field]) in confirmed else None, block.source_refs[0])
                for start, end, field, _ in owned if field in {"work_duration", "response_validity"}]
    return fills


def filled_form_text(text, fill):
    start, end, value = fill
    return text[:start] + value + text[end:]


def filled_form_line(text, fills):
    for fill in reversed(fills):
        text = filled_form_text(text, fill)
    return text


def _form_fill_spans(text, spans, fill):
    start, end, value = fill
    delta = len(value) - (end - start)
    adjusted = []
    for left, right, width in spans:
        if left <= start <= end <= right:
            adjusted.append((left, right + delta, width))
        elif left >= end:
            adjusted.append((left + delta, right + delta, width))
        elif right <= start:
            adjusted.append((left, right, width))
        else:
            # The printed rule partially intersects an isolated blank, so it
            # spans the replacement as well as any original underlined text.
            adjusted.append((min(left, start), max(right, end) + delta, width))
    return filled_form_text(text, fill), adjusted


def native_font(name):
    return {"SimSun": "宋体", "SimHei": "黑体", "TimesNewRomanPS": "Times New Roman",
            "FZSSK--GBK1-0": "宋体"}.get(name, name)


def _estimated_width(text, size):
    return sum(size if unicodedata.east_asian_width(c) in {"W", "F"} else size * .5 for c in text)


def _underlined_run(paragraph, text, width, family, size, bold):
    from .rendering import _font
    # Word does not paint underline on ordinary trailing spaces. A single
    # editable NBSP with positive character spacing preserves the source rule.
    shown = text if text.strip() else "\u00a0"
    run = paragraph.add_run(shown)
    _font(run, name=family, size=size, bold=bold)
    run.underline = True
    # Blank strokes are editable whitespace, not image overlays. Long known
    # fills wrap normally: never apply negative spacing/shrink-to-fit.
    padding = max(0., width - _estimated_width(shown, size))
    if not text.strip() or padding >= size * .5:
        pad = paragraph.add_run("\u00a0") if text.strip() else run
        _font(pad, name=family, size=size, bold=bold)
        pad.underline = True
        spacing = OxmlElement("w:spacing")
        spacing.set(qn("w:val"), str(round(max(0., padding - (size * .5 if text.strip() else 0.)) * 20)))
        pad._r.get_or_add_rPr().append(spacing)


def _fills_blank_rule_right_edge(binding, line, element, index):
    """An insertion at a proved blank's end belongs inside that source rule."""
    member = element.fixed_indices.index(index)
    member_ids = getattr(element, "source_block_ids", ())
    source_texts = getattr(element, "source_texts", ())
    return (member < len(member_ids) and member < len(source_texts) and
            binding.source_block_id == member_ids[member] and
            binding.before_text == source_texts[member] and
            getattr(line, "basis", "native_vector_rule") == "native_vector_rule" and
            (binding.source_rule is None or binding.source_rule == line) and
            binding.start == binding.end == line.end and line.start < line.end and
            not binding.before_text[line.start:line.end].strip(" \t"))


def _positioned_source_blanks(paragraph, element, text, spans, index):
    """Keep standalone signature and date blanks anchored to their original vectors."""
    lines = sorted([line for line in element.underlines if line.fixed_index == index], key=lambda line: line.start)
    if (len(lines) not in {1, 3} or len(lines) != len(spans) or len(element.fixed_indices) != 1 or
            any(getattr(line, "basis", None) != "native_vector_rule" or line.bbox is None for line in lines) or
            any((line.start, line.end, line.width_pt) != span for line, span in zip(lines, sorted(spans))) or
            any(text[line.start:line.end].strip() for line in lines)):
        return False
    if len(lines) == 3:
        if not (lines[0].start == 0 and text[lines[0].end:lines[1].start] == "年" and
                text[lines[1].end:lines[2].start] == "月" and text[lines[2].end:] == "日"):
            return False
        left = lines[0].bbox[0]
    else:
        rule = lines[0]
        if (element.alignment != "left" or not re.search(r"[：:]$", text[:rule.start]) or
                not re.fullmatch(r"[（(][^（）()]{0,16}(?:签字|盖(?:单位)?章)[^（）()]{0,16}[）)]",
                                 text[rule.end:]) or
                abs(element.bbox[0] + _estimated_width(text[:rule.start], element.font_size_pt) -
                    rule.bbox[0]) > 1):
            return False
        left = element.bbox[0]
    pf = paragraph.paragraph_format
    paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
    pf.left_indent = Pt(left)
    pf.first_line_indent = Pt(0)
    for line in lines:
        pf.tab_stops.add_tab_stop(Pt(line.bbox[2]), WD_TAB_ALIGNMENT.LEFT, WD_TAB_LEADER.LINES)
    return True


def _native_paragraph(document, section, element, gap, *, paragraph=None, package=None, form_fills=None):
    from .rendering import _font, _indent, _trace_word_position
    ink = getattr(element, "ink_color_rgb", None)
    if paragraph is None:
        paragraph = document.add_paragraph()
        _indent(paragraph._p, 0, element.font_size_pt)
        pf = paragraph.paragraph_format
        pf.space_before, pf.space_after = Pt(max(0., gap)), Pt(0)
        pf.left_indent, pf.right_indent = Pt(element.left_pt), Pt(element.right_pt)
        measured = getattr(section.native_format, "elements", ())
        if measured and element.alignment == "left":
            # A short signature's last glyph is evidence, not a text-box wall.
            # Use the form's measured common right edge for editable reflow.
            right_edge = max(e.bbox[2] for e in measured)
            if ink:
                # Word uses its own CJK punctuation metrics. A measured line
                # needs a small right margin allowance to keep every glyph.
                right_edge = min(section.native_format.page_width_pt, right_edge + element.font_size_pt)
            pf.right_indent = Pt(min(element.right_pt, section.native_format.page_width_pt - right_edge))
        pf.first_line_indent = Pt(element.first_line_indent_pt)
        leading = next((b.source_rule for b in section.native_format.bindings
                        if b.fixed_index == element.fixed_indices[0] and b.start == b.end == 0 and
                        b.source_rule is not None and b.source_rule.basis == "native_vector_rule" and
                        b.source_rule.start == 0 and b.source_rule.bbox is not None), None)
        if leading is not None and element.alignment == "left":
            pf.first_line_indent = Pt(leading.bbox[0] - element.left_pt)
        pf.line_spacing = Pt(element.line_spacing_pt)
        pf.keep_together = False
        pf.keep_with_next = False
        paragraph.alignment = {"left": WD_ALIGN_PARAGRAPH.LEFT, "center": WD_ALIGN_PARAGRAPH.CENTER,
                               "right": WD_ALIGN_PARAGRAPH.RIGHT}[element.alignment]
        # Center/right alignment uses the page interval, not the tiny glyph box.
        if element.alignment == "center":
            pf.left_indent = pf.right_indent = Pt(0)
        elif element.alignment == "right":
            pf.left_indent = Pt(0)
    else:
        paragraph.paragraph_format.line_spacing = Pt(max(paragraph.paragraph_format.line_spacing.pt, element.line_spacing_pt))
    family = native_font(element.font_family)
    bindings = section.native_format.bindings
    for member, index in enumerate(element.fixed_indices):
        text = section.blocks[index].text
        form_fill = (form_fills or {}).get(index)
        spans = []
        answer_span = None
        agent_span = None
        agent = None
        if package is not None and section.blocks[index].fact_refs:
            from .project_answers import authorization_blank, native_agent_value
            original = element.source_texts[member]
            agent = native_agent_value(package, section, index, original)
            if agent:
                answer_span = authorization_blank(original)
        rules = [rule for rule in element.underlines if rule.fixed_index == index]
        for line in rules:
            if getattr(line, "basis", "native_vector_rule") == "native_underscore_glyphs" and not any(
                    binding.fixed_index == index and binding.source_rule == line for binding in bindings):
                if not form_fill or any(getattr(rule, "basis", "native_vector_rule") == "native_vector_rule" and
                                        rule.start <= line.start and line.end <= rule.end for rule in rules):
                    continue
            start, end = line.start, line.end
            for binding in [b for b in bindings if b.fixed_index == index]:
                delta = len(binding.replacement) - (binding.end - binding.start)
                if binding.start == binding.end == start and binding.source_rule == line:
                    # A leading identity is inserted into its own measured
                    # rule, even when that rule also underlines the caption.
                    end += len(binding.replacement)
                elif _fills_blank_rule_right_edge(binding, line, element, index):
                    # PDF glyph extraction can place the insertion just after
                    # the measured blank. Consume that same editable rule;
                    # do not print an empty stroke before the known value.
                    end += len(binding.replacement)
                elif start == end == binding.start == binding.end:
                    end = start + len(binding.replacement)
                else:
                    # A native rule can also cover a printed caption after its
                    # blank. Map both boundaries through the complete fill;
                    # never insert padding into the middle of a known fact.
                    if start >= binding.end:
                        start += delta
                    elif start > binding.start:
                        start = binding.start
                    if end > binding.start:
                        end = end + delta if end >= binding.end else binding.start + len(binding.replacement)
            spans.append((start, end, line.width_pt))
            if agent and (line.start, line.end) == answer_span:
                agent_span = start, end, line.width_pt
        if agent:
            if agent_span is None:
                raise ValueError("NATIVE_PROJECT_AGENT_SLOT_MISSING")
            start, end, _ = agent_span
            if not text[start:end] or text[start:end].strip(" \t_＿"):
                raise ValueError("NATIVE_PROJECT_AGENT_SLOT_CHANGED")
            text = text[:start] + agent + text[end:]
            delta = len(agent) - (end - start)
            spans = [(left, start + len(agent), points) if (left, right, points) == agent_span else
                     (left + delta, right + delta, points) if left >= end else (left, right, points)
                     for left, right, points in spans]
        if form_fill and not agent:
            for fill in reversed(form_fill):
                text, spans = _form_fill_spans(text, spans, fill)
        cursor = 0
        positioned_blanks = _positioned_source_blanks(paragraph, element, text, spans, index)
        if ink and member:
            paragraph.add_run().add_break()
        for start, end, width in sorted(spans):
            if start < cursor or end > len(text):
                raise ValueError("NATIVE_RENDER_SLOT_RANGE_CHANGED")
            _font(paragraph.add_run(text[cursor:start]), name=family, size=element.font_size_pt, bold=element.bold,
                  color=ink)
            if positioned_blanks:
                _font(paragraph.add_run("\t"), name=family, size=element.font_size_pt, bold=element.bold)
            else:
                _underlined_run(paragraph, text[start:end], width, family, element.font_size_pt, element.bold)
            cursor = end
        _font(paragraph.add_run(text[cursor:]), name=family, size=element.font_size_pt, bold=element.bold, color=ink)
        if decisions_active():
            block = section.blocks[index]
            existing = [binding for binding in bindings if binding.fixed_index == index]
            if existing or form_fill or agent:
                expected = ([agent] if agent else [value.strip() for _, _, value in form_fill or ()])
                expected.extend(binding.replacement.strip() for binding in existing)
                for binding in existing:
                    record_decision("N6", "source_form_slot", f"{section.section_id}:b{index}:{binding.start}-{binding.end}",
                                    "prebound", "validated_native_slot_binding",
                                    section_id=section.section_id, block_index=index, field=binding.label,
                                    fact_id=binding.fact_id, source_block_id=binding.source_block_id,
                                    source_refs=binding.fact_source_refs, requirement_ids=block.requirement_refs or section.requirement_refs)
                _trace_word_position(document, paragraph._p, "source_form_saved_word", f"{section.section_id}:b{index}",
                                     text=expected, section_id=section.section_id, block_index=index, render_path="native_paragraph",
                                     source_refs=block.source_refs, prebound_fact_ids=block.fact_refs)
    return paragraph


def _same_baseline(previous, following):
    return (previous is not None and previous.kind == following.kind == "paragraph" and
            len(previous.fixed_indices) == len(following.fixed_indices) == 1 and
            abs(previous.bbox[3] - following.bbox[3]) <= 2 and
            previous.bbox[2] <= following.bbox[0] + .1 and
            min(previous.bbox[3], following.bbox[3]) > max(previous.bbox[1], following.bbox[1]))


def render_native_section(document, package, section, *, cover=False, append=False, previous_source_bottom=None,
                          index_tables=None, parent_title="", omit_table_id=None, performance_summary_groups=()):
    from .rendering import (_continuation_header, _font, _geometry, _indent, _issue_text, _page_furniture,
                            _plain, _prepend_continuation_header, _render_table, response_heading_style,
                            trailing_source_page_numbers, _performance_summary_overflow, _performance_summary_rendering)
    layout = section.native_format
    page = document.sections[-1]
    page.page_width, page.page_height = Pt(layout.page_width_pt), Pt(layout.page_height_pt)
    page.orientation = WD_ORIENT.LANDSCAPE if page.page_width > page.page_height else WD_ORIENT.PORTRAIT
    page.left_margin = page.right_margin = Pt(0)
    scopes = getattr(layout, "page_scopes", ())
    partial = bool(scopes and scopes[0].scope_kind == "partial_page")
    if not append:
        page.top_margin = Pt(70 if partial else max(0., layout.heading_bbox[1] - 2))
    page.bottom_margin = Pt(36)
    if not append:
        _page_furniture(page, package.style, numbered=not cover)
    form_fills = source_form_fills(package, section, cover=cover, parent_title=parent_title)
    from .response_outline import display_response_heading

    title = filled_form_line(layout.heading_text, form_fills.get(-1, ()))
    heading = document.add_paragraph(title if cover else display_response_heading(title),
                                     "Title" if cover else response_heading_style(section.title, section.level, parent_title))
    heading.alignment = {"left": WD_ALIGN_PARAGRAPH.LEFT, "center": WD_ALIGN_PARAGRAPH.CENTER,
                         "right": WD_ALIGN_PARAGRAPH.RIGHT}[layout.heading_alignment]
    pf = heading.paragraph_format
    _indent(heading._p, 0, layout.heading_font_size_pt)
    pf.space_before = Pt(max(0., layout.heading_bbox[1] - previous_source_bottom)) if append and previous_source_bottom is not None else Pt(0)
    pf.space_after = Pt(0)
    pf.keep_with_next = False
    pf.first_line_indent = pf.left_indent = pf.right_indent = Pt(0)
    if layout.heading_alignment == "left":
        pf.left_indent = Pt(layout.heading_bbox[0])
    pf.line_spacing = Pt(layout.heading_font_size_pt * 1.25)
    for run in heading.runs:
        _font(run, name=native_font(layout.heading_font_family), size=layout.heading_font_size_pt,
              bold=layout.heading_bold)
    if cover or form_fills.get(-1):
        from .rendering import _trace_word_position

        _trace_word_position(document, heading._p, "source_form_saved_word", f"{section.section_id}:title",
                             text=(value.strip() for _, _, value in form_fills.get(-1, ())),
                             section_id=section.section_id, block_index=-1, render_path="native_heading",
                             requirement_ids=section.requirement_refs)
    cursor = layout.heading_bbox[1] + layout.heading_font_size_pt * 1.25
    issues = {i.issue_id: i for i in package.issues}
    previous, paragraph = None, None
    sources = {item.source_id: item for item in package.sources}
    prior_table = None
    summary_overflows = []
    physical_page = layout.physical_page
    ignored = trailing_source_page_numbers(section, sources)
    for element in layout.elements:
        if element.kind == "paragraph":
            indices = [index for index in element.fixed_indices if index not in ignored]
            if not indices:
                continue
            if len(indices) != len(element.fixed_indices):
                element = element.model_copy(update={"fixed_indices": indices})
        elif section.blocks[element.fixed_index].table.table_id == omit_table_id:
            continue
        element_page = getattr(element, "physical_page", layout.physical_page)
        if element_page != physical_page:
            from docx.enum.section import WD_SECTION_START
            scope = next(s for s in scopes if s.physical_page == element_page)
            page = document.add_section(WD_SECTION_START.NEW_PAGE)
            page.page_width, page.page_height = Pt(scope.page_width_pt), Pt(scope.page_height_pt)
            page.orientation = WD_ORIENT.LANDSCAPE if page.page_width > page.page_height else WD_ORIENT.PORTRAIT
            page.left_margin = page.right_margin = Pt(0)
            page.top_margin = Pt(max(0., scope.scope_bbox[1] - 2))
            page.bottom_margin = Pt(36)
            _page_furniture(page, package.style, numbered=True)
            physical_page, cursor, previous, paragraph = element_page, scope.scope_bbox[1], None, None
        gap = max(0., element.bbox[1] - cursor)
        if element.kind == "paragraph":
            prior_table = None
            inline = _same_baseline(previous, element)
            paragraph = _native_paragraph(document, section, element, gap, paragraph=paragraph if inline else None,
                                          package=package, form_fills=form_fills)
            cursor = max(cursor if inline else 0., element.bbox[1] + element.line_spacing_pt * len(element.fixed_indices))
        else:
            if gap > .5:
                spacer = document.add_paragraph()
                spacer.paragraph_format.space_before = spacer.paragraph_format.space_after = Pt(0)
                spacer.paragraph_format.line_spacing = Pt(gap)
                _font(spacer.add_run(""), size=1)
            table = section.blocks[element.fixed_index].table
            _, summary_fills, overflow = _performance_summary_rendering(table, performance_summary_groups, package)
            if overflow:
                summary_overflows.append(overflow)
            editable = _render_table(document, table, issues, package.style, show_title=False,
                                     source_grid=True, native_layout=element,
                                     display_fills={**form_fills.get(element.fixed_index, {}), **summary_fills},
                                     preserve_source_widths=bool(summary_fills))
            if index_tables is not None:
                index_tables.append((section.section_id, editable, table))
            inherited = _continuation_header(prior_table, table, sources)
            prior_table = _prepend_continuation_header(editable, table, inherited)
            cursor = element.bbox[3]
            paragraph = None
        previous = element
    for count in summary_overflows:
        _performance_summary_overflow(document, package.style, count)
    # Preserve every unknown authorization/signature marker, without allowing
    # the generic long issue/action paragraphs to overwrite the printed form.
    cell_issues = {ref for b in section.blocks if b.kind == "table" for row in b.table.rows for cell in row for ref in cell.issue_refs}
    pending = list(dict.fromkeys(b.issue_id for b in section.blocks if b.kind == "issue" and b.issue_id not in cell_issues))
    if cell_issues or pending:
        paragraph = _plain(document, "", package.style)
        paragraph.paragraph_format.left_indent = Pt(56.7)
        paragraph.paragraph_format.right_indent = Pt(28)
        paragraph.paragraph_format.line_spacing = Pt(11)
        paragraph.paragraph_format.space_before = paragraph.paragraph_format.space_after = Pt(0)
        paragraph.paragraph_format.keep_with_next = paragraph.paragraph_format.keep_together = False
        for index, identity in enumerate(pending):
            if index:
                _font(paragraph.add_run(" "), size=9)
            _font(paragraph.add_run(identity), name=package.style.font_family, size=9, color="A80000")
        _font(paragraph.add_run((" " if pending else "") + "红色 M 编号表示待补，详见待补清单。"),
              name=package.style.font_family, size=9)
    return heading

# This appendix recovery is deliberately independent of response form filling.
REVIEW_SOURCE_TABLE_VERSION = "review-source-tables-v6"
_REVIEW_NATIVE_GRID_VERSION = "review-native-pdf-grid-v2"
_REVIEW_AGGREGATE_HASH_BYTE_BUDGET = 8 * 1024 * 1024


_REVIEW_NATIVE_GEOMETRY_ERRORS = frozenset({
    "REVIEW_NATIVE_GRID_INVALID_CELL", "REVIEW_NATIVE_GRID_EMPTY",
    "REVIEW_NATIVE_GRID_INVALID_SPAN", "REVIEW_NATIVE_GRID_OVERLAP",
    "REVIEW_NATIVE_GRID_UNASSIGNED_TEXT",
})


class _ReviewNativeGridUnsupported(ValueError):
    """The source is available but its native table geometry is not supported."""


def _review_geometry_fallback(text, reason):
    return {"version": REVIEW_SOURCE_TABLE_VERSION, "status": "unsupported", "reason": reason,
            "fragments": [{"kind": "paragraph", "text": text, "layout_status": "unsupported", "layout_reason": reason}],
            "proofs": []}


def _review_glyph_rules(configured_rules, source_sha, pages):
    """Select the frozen N1 interpretation by file, physical page, font and codepoint."""
    import re

    by_page = {}
    for rule in configured_rules or ():
        if rule["source_sha256"] != source_sha:
            continue
        font, token = rule["font"], rule["codepoint"]
        replacement, reason, rule_pages = rule["replacement"], rule["reason"], rule["pages"]
        if (any(not isinstance(value, str) for value in (font, token, replacement, reason)) or
                not isinstance(rule_pages, (list, tuple)) or not font.strip() or
                not re.fullmatch(r"U\+[0-9A-Fa-f]{4,6}", token) or
                not reason.strip() or len(replacement) != 1 or not replacement.strip() or
                not rule_pages or any(type(p) is not int or p < 1 for p in rule_pages) or
                len(rule_pages) != len(set(rule_pages))):
            raise ValueError("REVIEW_NATIVE_GLYPH_RULE_INVALID")
        symbol = chr(int(token[2:], 16))
        if unicodedata.category(symbol) != "Co" or unicodedata.category(replacement) == "Co":
            raise ValueError("REVIEW_NATIVE_GLYPH_RULE_INVALID")
        for number in sorted(set(rule_pages) & set(pages)):
            glyphs = by_page.setdefault(number, {})
            if (font, symbol) in glyphs:
                raise ValueError("REVIEW_NATIVE_GLYPH_RULE_AMBIGUOUS")
            glyphs[font, symbol] = {"replacement": replacement, "reason": reason}
    return by_page


def _measure_paste_label(page, box, text, chars, row, col, row_span):
    from .pdf_text_lines import horizontal_matrix

    left, top, right, bottom = box
    visible = [char for char in chars if char["text"].strip()]
    if not visible or not _is_paste_label(text) or any(horizontal_matrix(char) is None for char in visible):
        return None
    # A standalone caption with a genuinely usable blank beneath it; short
    # labels in normal-height inventory and evaluation grids are not slots.
    family, size, bold = _font_measurement(visible)
    ink_top, ink_bottom = min(char["top"] for char in visible), max(char["bottom"] for char in visible)
    ink_left = min(char["x0"] for char in visible)
    if (ink_top < top or ink_left < left or ink_bottom - top > (bottom - top) / 3 or
            bottom - ink_bottom < max(3 * size, 2 * (ink_bottom - ink_top))):
        return None
    for mark in [*page.images, *page.curves, *page.rects, *page.lines]:
        # Ignore only the vector rules delimiting the grid and marks above
        # the caption. A pre-existing photo, stamp or drawn content is not blank.
        mark_left, mark_right = mark["x0"], mark["x1"]
        mark_top, mark_bottom = mark["top"], mark["bottom"]
        if (mark_left < right - .5 and mark_right > left + .5 and
                mark_top < bottom - .5 and mark_bottom > ink_bottom + .5):
            return None
    return PasteLabel(row, col, row_span, ink_left - left, ink_top - top, family, size, bold)


def _review_native_table(page, table, source_id, locator, *, glyphs=None, measure_rows=False, measure_leading=False,
                         measure_paste=False):
    """Read only native rectangles and glyph centres into an editable grid.

    Independent local implementation of this appendix's geometry contract.
    Equivalence baseline: this project's reading._pdf_table, native-reading-3;
    there is deliberately no runtime import of that N1 implementation. Native
    column boundaries, blank merged continuations and unassigned text checks
    must agree. Only glyph interpretations frozen with the source are accepted.
    """
    import hashlib
    import math
    import pdfplumber

    boxes = [tuple(float(value) for value in box) for box in table.cells if box is not None]
    if not boxes or any(len(box) != 4 or not all(math.isfinite(v) for v in box) for box in boxes):
        raise _ReviewNativeGridUnsupported("REVIEW_NATIVE_GRID_INVALID_CELL")
    xs = sorted({round(value, 3) for box in boxes for value in (box[0], box[2])})
    ys = sorted({round(value, 3) for box in boxes for value in (box[1], box[3])})
    if len(xs) < 2 or len(ys) < 2:
        raise _ReviewNativeGridUnsupported("REVIEW_NATIVE_GRID_EMPTY")
    rows = [["" for _ in xs[:-1]] for _ in ys[:-1]]
    merges, occupied, transformations, top_aligned, cell_glyphs, paste_labels = [], set(), [], [], [], []
    def inside(box, x, y):
        return box[0] <= x < box[2] and box[1] <= y < box[3]
    for box in boxes:
        left, top, right, bottom = (round(value, 3) for value in box)
        col, row = xs.index(left), ys.index(top)
        col_span, row_span = xs.index(right) - col, ys.index(bottom) - row
        if col_span < 1 or row_span < 1:
            raise _ReviewNativeGridUnsupported("REVIEW_NATIVE_GRID_INVALID_SPAN")
        cells = {(r, c) for r in range(row, row + row_span) for c in range(col, col + col_span)}
        if cells & occupied:
            raise _ReviewNativeGridUnsupported("REVIEW_NATIVE_GRID_OVERLAP")
        occupied.update(cells)
        chars = [char for char in page.chars if inside(box, (char["x0"] + char["x1"]) / 2,
                                                     (char["top"] + char["bottom"]) / 2)]
        if glyphs:
            for index, char in enumerate(chars):
                font = char.get("fontname")
                original = char.get("text", "")
                shown = []
                for symbol in original:
                    rule = glyphs.get((font, symbol))
                    if rule is None:
                        shown.append(symbol)
                        continue
                    shown.append(rule["replacement"])
                    transformations.append({"row": row, "column": col, "font": font,
                        "codepoint": f"U+{ord(symbol):04X}", "original_symbol": symbol,
                        "bbox": [float(char[key]) for key in ("x0", "top", "x1", "bottom")], **rule})
                if "".join(shown) != original:
                    chars[index] = {**char, "text": "".join(shown)}
        rows[row][col] = (pdfplumber.utils.extract_text(chars) or "").strip() if chars else ""
        if measure_leading:
            cell_glyphs.append(chars)
        if measure_paste and (label := _measure_paste_label(
                page, (left, top, right, bottom), rows[row][col], chars, row, col, row_span)):
            paste_labels.append(label)
        if measure_rows and rows[row][col]:
            visible = [char for char in chars if char["text"].strip()]
            gap_above = min(char["top"] for char in visible) - top
            gap_below = bottom - max(char["bottom"] for char in visible)
            if gap_below - gap_above > 6:
                top_aligned.append([row, col])
        if row_span > 1 or col_span > 1:
            merges.append({"row": row, "column": col, "row_span": row_span, "col_span": col_span})
    for char in page.chars:
        x, y = (char["x0"] + char["x1"]) / 2, (char["top"] + char["bottom"]) / 2
        if (str(char.get("text", "")).strip() and inside(table.bbox, x, y) and
                not any(inside(box, x, y) for box in boxes)):
            raise _ReviewNativeGridUnsupported("REVIEW_NATIVE_GRID_UNASSIGNED_TEXT")
    result = {"block_id": "b-" + hashlib.sha256((source_id + "::" + locator).encode()).hexdigest()[:24],
              "source_id": source_id, "locator": locator, "rows": rows, "merges": merges,
              "column_widths": [xs[i + 1] - xs[i] for i in range(len(xs) - 1)]}
    if transformations:
        result["glyph_transformations"] = transformations
    if measure_rows:
        result["row_heights_pt"] = [ys[i + 1] - ys[i] for i in range(len(ys) - 1)]
        result["top_aligned_cells"] = top_aligned
    if measure_leading:
        result["line_spacing_pt"] = _source_table_leading(cell_glyphs)
    if measure_paste:
        result["paste_labels"] = paste_labels
    return result


def _recover_review_source_aggregate(text, source_refs, sources, cache, glyph_maps):
    """Compose only uniquely located, source-bound scopes covering the quote.

    LF separators are preserved as explicit fragments. An unresolved child grid
    remains a marked paragraph; a bad source fails the whole aggregate. Repeated
    quote matches, overlap, uncovered prose or missing scopes never get guessed.
    """
    import copy
    import hashlib
    import re
    from pathlib import Path
    from .models import file_sha256

    def value(source, key):
        return source[key] if isinstance(source, dict) else getattr(source, key)
    def fallback(reason, status="unsupported"):
        return {"version": REVIEW_SOURCE_TABLE_VERSION, "status": status, "reason": reason,
                "fragments": [{"kind": "paragraph", "text": text}], "proofs": []}
    refs = list(dict.fromkeys(source_refs))
    if not 2 <= len(refs) <= 32 or len(text) > 100000:
        return fallback("aggregate_scope_limit")
    parts = []
    authenticated = set()
    line_starts = [0] + [index + 1 for index, char in enumerate(text) if char == "\n"]
    hash_bytes = 0
    # File authentication precedes fragment selection, including plain-text
    # children which the ordinary no-TSV branch intentionally does not parse.
    for ref in refs:
        if ref not in sources:
            return fallback("aggregate_source_ref_missing", "failed")
        source = sources[ref]
        path, expected = Path(value(source, "path")), value(source, "sha256")
        if value(source, "kind") != "tender":
            return fallback("aggregate_non_tender_scope", "failed")
        try:
            identity = (str(path.resolve()), expected)
            if identity not in authenticated:
                if file_sha256(path) != expected:
                    return fallback("aggregate_source_hash_mismatch", "failed")
                authenticated.add(identity)
        except OSError:
            return fallback("aggregate_source_unreadable", "failed")
        locator = value(source, "locator")
        hashes = re.findall(r"(?:^|;\s*)quote_sha256=([0-9a-f]{64})(?=;|$)", locator)
        spans = re.findall(r"(?:^|;\s*)(?:selected_row_view_)?chars\[(\d+):(\d+)\](?=;|$)", locator)
        if len(hashes) != 1 or len(spans) != 1:
            return fallback("aggregate_precise_quote_scope_required")
        length = int(spans[0][1]) - int(spans[0][0])
        if not 0 < length <= len(text):
            return fallback("aggregate_quote_length_invalid")
        positions = []
        # Complete composition permits only LF separators. Test native scope
        # boundaries, never every character of a potentially large source cell.
        # Bound cumulative actual UTF-8 hash work across all candidate scopes.
        for start in line_starts:
            end = start + length
            if end > len(text) or (end < len(text) and text[end] != "\n"):
                continue
            candidate = text[start:end].encode("utf-8")
            hash_bytes += len(candidate)
            if hash_bytes > _REVIEW_AGGREGATE_HASH_BYTE_BUDGET:
                return fallback("aggregate_hash_work_limit")
            if hashlib.sha256(candidate).hexdigest() == hashes[0]:
                positions.append(start)
        if len(positions) != 1:
            return fallback("aggregate_child_quote_ambiguous" if positions else "aggregate_child_quote_absent")
        start = positions[0]
        child_quote = text[start:start + length]
        # Retain the earlier conservative ambiguity boundary even if another
        # occurrence lies inside a larger cell rather than at an LF boundary.
        # Exact string search adds no unbounded sliding-window hash work.
        if text.find(child_quote) != text.rfind(child_quote):
            return fallback("aggregate_child_quote_ambiguous")
        parts.append({"source_ref": ref, "source_sha256": expected, "locator": locator,
                      "quote_sha256": hashes[0], "start": start, "end": start + length})
    parts.sort(key=lambda part: (part["start"], part["end"]))
    cursor = 0
    for part in parts:
        if part["start"] < cursor or text[cursor:part["start"]] not in ("", "\n"):
            return fallback("aggregate_scopes_do_not_cover_quote")
        cursor = part["end"]
    if cursor != len(text) or parts[0]["start"] != 0:
        return fallback("aggregate_scopes_do_not_cover_quote")
    aggregate_hash = hashlib.sha256(text.encode()).hexdigest()
    fragments, proofs, scope_parts = [], [], []
    cursor = 0
    unsupported = False
    for part in parts:
        start, end = part["start"], part["end"]
        if start > cursor:
            fragments.append({"kind": "paragraph", "text": text[cursor:start],
                              "quote_start": cursor, "quote_end": start})
        child_text = text[start:end]
        child = recover_review_source_tables(child_text, [part["source_ref"]], sources, cache, glyph_maps=glyph_maps)
        if child["status"] == "failed":
            return fallback("aggregate_child_source_validation_failed", "failed")
        scope_parts.append({**part, "layout_status": child["status"], "layout_reason": child["reason"]})
        unsupported = unsupported or child["status"] == "unsupported"
        offset = start
        rebuilt = []
        for original in child["fragments"]:
            fragment = copy.deepcopy(original)
            rendered = fragment["text"] if fragment["kind"] == "paragraph" else "\n".join(
                "\t".join(row) for row in fragment["rows"])
            fragment.update(quote_start=offset, quote_end=offset + len(rendered))
            if child["status"] == "unsupported":
                fragment.update(layout_status="unsupported", layout_reason=child["reason"])
            if fragment["kind"] == "table":
                proof = fragment["proof"]
                proof.update(child_start=proof["start"], child_end=proof["end"],
                             aggregate_quote_sha256=aggregate_hash,
                             source_scope_start=start, source_scope_end=end)
                proof["start"] += start
                proof["end"] += start
                proofs.append(proof)
            fragments.append(fragment)
            rebuilt.append(rendered)
            offset += len(rendered)
        if "".join(rebuilt) != child_text or offset != end:
            return fallback("aggregate_child_roundtrip_failed", "failed")
        cursor = end
    if not proofs:
        geometry = next((part["layout_reason"] for part in scope_parts
                         if part["layout_reason"] in _REVIEW_NATIVE_GEOMETRY_ERRORS), None)
        if geometry:
            return {**_review_geometry_fallback(text, geometry), "scope_parts": scope_parts}
        return fallback("aggregate_has_no_restored_tables")
    return {"version": REVIEW_SOURCE_TABLE_VERSION,
            "status": "partially_restored" if unsupported else "restored",
            "reason": "aggregate_child_layout_unresolved" if unsupported else None,
            "fragments": fragments, "proofs": proofs, "scope_parts": scope_parts,
            "composition_rule": "unique_sha256_scopes_lf_cover_v1",
            "aggregate_quote_sha256": aggregate_hash,
            "hash_work_bytes": hash_bytes,
            "hash_work_byte_budget": _REVIEW_AGGREGATE_HASH_BYTE_BUDGET}

def _recover_review_issue_composition(text, components, source_refs, sources, cache, glyph_maps):
    """Lift each ordered N5 issue requirement to its exact occurrence in the appendix."""
    import copy
    import hashlib
    import re
    from pathlib import Path
    from .models import file_sha256

    def fallback(reason, status="unsupported"):
        return {"version": REVIEW_SOURCE_TABLE_VERSION, "status": status, "reason": reason,
                "fragments": [{"kind": "paragraph", "text": text}], "proofs": []}

    separator = "；"
    if not 2 <= len(components) <= 32 or len(text) > 100000 or separator.join(part for part, _ in components) != text:
        return fallback("issue_composition_mismatch")
    refs = set(source_refs)
    result, proofs, scope_parts = [], [], []
    cursor = 0
    aggregate_hash = hashlib.sha256(text.encode()).hexdigest()
    verified_files, recovered = set(), {}
    geometry = None
    for component, component_refs in components:
        if not component or len(component_refs) != 1 or component_refs[0] not in refs:
            return fallback("issue_component_precise_source_required")
        ref = component_refs[0]
        source = sources.get(ref)
        if source is None:
            return fallback("issue_component_source_missing", "failed")
        value = source.get if isinstance(source, dict) else lambda field: getattr(source, field)
        sha, path, locator = value("sha256"), Path(value("path")), value("locator")
        try:
            key = (path.resolve(), sha)
            if value("kind") != "tender" or (key not in verified_files and file_sha256(path) != sha):
                return fallback("issue_component_source_authentication_failed", "failed")
            verified_files.add(key)
        except OSError:
            return fallback("issue_component_source_unreadable", "failed")
        quote_hash = hashlib.sha256(component.encode()).hexdigest()
        hashes = re.findall(r"(?:^|;\s*)quote_sha256=([0-9a-f]{64})(?=;|$)", locator)
        spans = re.findall(r"(?:^|;\s*)(?:selected_row_view_)?chars\[(\d+):(\d+)\](?=;|$)", locator)
        if (hashes != [quote_hash] or len(spans) != 1 or int(spans[0][1]) - int(spans[0][0]) != len(component)):
            return fallback("issue_component_exact_quote_scope_required")
        child_key = (ref, quote_hash)
        if child_key not in recovered:
            recovered[child_key] = recover_review_source_tables(component, [ref], sources, cache,
                                                                  glyph_maps=glyph_maps, _measure_form=True)
        child = recovered[child_key]
        if child["status"] == "unsupported" and child["reason"] in _REVIEW_NATIVE_GEOMETRY_ERRORS:
            geometry = geometry or child["reason"]
        elif child["status"] not in {"restored", "not_applicable"}:
            return fallback("issue_component_layout_unresolved", child["status"])
        end = cursor + len(component)
        scope_parts.append({"source_ref": ref, "source_sha256": sha, "locator": locator, "quote_sha256": quote_hash,
                            "start": cursor, "end": end, "layout_status": child["status"], "layout_reason": child["reason"]})
        if cursor:
            result.append({"kind": "paragraph", "text": separator, "quote_start": cursor - 1, "quote_end": cursor})
        offset, rebuilt = cursor, []
        for fragment in copy.deepcopy(child["fragments"]):
            rendered = fragment["text"] if fragment["kind"] == "paragraph" else _review_grid_text(fragment["rows"])
            fragment.update(quote_start=offset, quote_end=offset + len(rendered))
            if fragment["kind"] == "table":
                proof = fragment["proof"]
                proof.update(child_start=proof["start"], child_end=proof["end"], aggregate_quote_sha256=aggregate_hash,
                             source_scope_start=cursor, source_scope_end=end)
                proof["start"], proof["end"] = fragment["quote_start"], fragment["quote_end"]
                proofs.append(proof)
            result.append(fragment)
            offset += len(rendered)
            rebuilt.append(rendered)
        if "".join(rebuilt) != component or offset != end:
            return fallback("issue_component_roundtrip_failed", "failed")
        cursor = end + 1
    if not proofs:
        if geometry:
            return {**_review_geometry_fallback(text, geometry), "scope_parts": scope_parts}
        return fallback("issue_composition_no_table")
    fragments = []
    for fragment in result:
        if (fragments and fragments[-1]["kind"] == fragment["kind"] == "paragraph"
                and fragments[-1].get("layout_reason") == fragment.get("layout_reason")):
            fragments[-1]["text"] += fragment["text"]
            fragments[-1]["quote_end"] = fragment["quote_end"]
        else:
            fragments.append(fragment)
    return {"version": REVIEW_SOURCE_TABLE_VERSION, "status": "partially_restored" if geometry else "restored",
            "reason": geometry, "fragments": fragments, "proofs": proofs, "scope_parts": scope_parts,
            "composition_rule": "exact_ordered_n5_issue_components_v1", "aggregate_quote_sha256": aggregate_hash,
            "catalog_only_source_refs": [ref for ref in source_refs if ref not in {part["source_ref"] for part in scope_parts}]}


def _review_grid_text(rows):
    return "\n".join("\t".join(row) for row in rows)


def _review_grid_interval(text, tsv):
    if not tsv or text.find(tsv) != text.rfind(tsv) or (start := text.find(tsv)) < 0:
        return None
    end = start + len(tsv)
    return (start, end) if (not start or text[start - 1] == "\n") and (end == len(text) or text[end] == "\n") else None


def recover_review_source_tables(text, source_refs, sources, cache=None, *, glyph_maps=None,
                                 issue_components=None, _measure_form=False):
    """Recover exact native PDF row views, or retain the complete quoted text.

    ``sources`` is the package SourceRef mapping (or sequence). A caller-owned
    cache may be shared across appendix entries. Optional frozen reading glyph
    rules select only source-bound PDF symbols. No OCR, number correction or
    source mutation occurs. Returned fragments are ordered and
    replace only byte-identical TSV intervals. Proofs belong in the controlled
    review index; they establish layout provenance, never business acceptance.
    """
    import hashlib
    import re
    from pathlib import Path
    import pdfplumber
    from pdfplumber.utils.exceptions import PdfminerException
    from .models import context_digest, file_sha256

    source_map = sources if isinstance(sources, dict) else {s.source_id: s for s in sources}
    def value(source, key):
        return source[key] if isinstance(source, dict) else getattr(source, key)
    def fallback(reason, status="unsupported"):
        return {"version": REVIEW_SOURCE_TABLE_VERSION, "status": status, "reason": reason,
                "fragments": [{"kind": "paragraph", "text": text}], "proofs": []}
    if "\t" not in text:
        return fallback("no_tsv_quote", "not_applicable")
    quote_hash = hashlib.sha256(text.encode()).hexdigest()
    candidates = []
    for ref in dict.fromkeys(source_refs):
        if ref not in source_map:
            return fallback("aggregate_source_ref_missing", "failed") if len(set(source_refs)) > 1 else fallback("source_ref_missing")
        source = source_map[ref]
        locator = value(source, "locator")
        hashes = re.findall(r"(?:^|;\s*)quote_sha256=([0-9a-f]{64})(?=;|$)", locator)
        if hashes == [quote_hash]:
            candidates.append((ref, source))
    if not candidates:
        if len(set(source_refs)) > 1:
            layout = _recover_review_source_aggregate(text, source_refs, source_map, cache, glyph_maps)
        else:
            layout = fallback("exact_quote_scope_unavailable")
        if issue_components is not None and layout["status"] == "unsupported":
            return _recover_review_issue_composition(text, issue_components, source_refs, source_map, cache, glyph_maps)
        return layout
    # Multiple identical quote locations are not interchangeable provenance.
    if len(candidates) != 1:
        return fallback("ambiguous_quote_scope")
    ref, source = candidates[0]
    locator = value(source, "locator")
    pages = [int(x) for x in re.findall(r"pdf/page\[(\d+)\]", locator)]
    if (value(source, "kind") != "tender" or not pages or
            max(pages) - min(pages) > 8 or min(pages) < 1):
        return fallback("unsupported_native_scope")
    fields = {}
    for item in locator.split(";")[1:]:
        key, sep, val = item.strip().partition("=")
        if sep:
            if key in fields:
                return fallback("duplicate_scope_field")
            fields[key] = val
    basis = fields.get("basis")
    whole_native_table = basis == "table_rows_tsv_v1"
    if basis not in {"consecutive_mixed_blocks_lf_v1", "frozen_table_rows_tsv_v1", "table_rows_tsv_v1",
                     "native_table_tsv_v1", "consecutive_table_blocks_lf_v1"}:
        return fallback("unsupported_quote_basis")
    blocks = fields.get("blocks", "").split(",")
    cells = fields.get("cells", "").split(",")
    if whole_native_table:
        anchor = locator.split(";", 1)[0]
        chars = re.findall(r"(?:^|;\s*)chars\[(\d+):(\d+)\](?=;|$)", locator)
        if (not re.fullmatch(r"pdf/page\[\d+\]/table\[\d+\]", anchor) or fields.get("through") != anchor or
                len(blocks) != 1 or not re.fullmatch(r"b-[0-9a-f]{24}", blocks[0]) or
                chars != [("0", str(len(text)))] or any(not re.fullmatch(r"r\d+c\d+", cell) for cell in cells)):
            return fallback("exact_whole_native_table_scope_required")
        cells = [f"{blocks[0]}:{cell}" for cell in cells]
    selected = {}
    for cell in cells:
        match = re.fullmatch(r"(b-[0-9a-f]{24}):r(\d+)c(\d+)", cell)
        if not match:
            return fallback("explicit_native_cell_scope_required")
        coordinate = (int(match[2]), int(match[3]))
        if coordinate in selected.setdefault(match[1], set()):
            return fallback("duplicate_cell_scope")
        selected[match[1]].add(coordinate)
    if not set(selected) <= set(blocks):
        return fallback("cell_block_outside_scope")
    path, sha = Path(value(source, "path")), value(source, "sha256")
    try:
        if file_sha256(path) != sha:
            return fallback("source_hash_mismatch", "failed")
        # IDs are reproduced from a source identity already present in the
        # package, never reverse engineered from guessed document titles.
        originals = [s for s in source_map.values() if value(s, "sha256") == sha and
                     Path(value(s, "path")).resolve() == path.resolve()]
        page_numbers = range(min(pages), max(pages) + 1)
        glyph_rules = _review_glyph_rules(glyph_maps, sha, page_numbers)
        glyph_key = tuple((n, font, symbol, rule["replacement"], rule["reason"])
                          for n, glyphs in sorted(glyph_rules.items())
                          for (font, symbol), rule in sorted(glyphs.items()))
        key = (REVIEW_SOURCE_TABLE_VERSION, _REVIEW_NATIVE_GRID_VERSION, pdfplumber.__version__,
               str(path.resolve()), sha, tuple(pages), tuple(sorted(selected)),
               tuple(sorted(value(s, "source_id") for s in originals)), glyph_key, _measure_form)
        saved = cache.get(key) if cache is not None else None
        if saved is not None and saved[0] == context_digest(saved[1]):
            import copy
            native = copy.deepcopy(saved[1])
        else:
            native = []
            with pdfplumber.open(path) as pdf:
                if max(pages) > len(pdf.pages):
                    return fallback("source_page_out_of_range", "failed")
                for number in page_numbers:
                    page = pdf.pages[number - 1]
                    for index, table in enumerate(page.find_tables()):
                        table_locator = f"pdf/page[{number}]/table[{index}]"
                        if whole_native_table and table_locator != anchor:
                            continue
                        identities = [(s, "b-" + hashlib.sha256((value(s, "source_id") + "::" +
                                      table_locator).encode()).hexdigest()[:24]) for s in originals]
                        matches = [(s, bid) for s, bid in identities if bid in selected]
                        if len(matches) > 1:
                            return fallback("ambiguous_native_table_identity")
                        if not matches:
                            continue
                        original, bid = matches[0]
                        block = _review_native_table(page, table, value(original, "source_id"), table_locator,
                                                     glyphs=glyph_rules.get(number), measure_rows=_measure_form)
                        native.append(block)
            if cache is not None:
                if len(cache) >= 128:
                    cache.clear()
                import copy
                payload = copy.deepcopy(native)
                cache[key] = (context_digest(payload), payload)
        if {b["block_id"] for b in native} != set(selected):
            return fallback("native_table_identity_unresolved")
        replacements = []
        for block in native:
            coordinates = selected[block["block_id"]]
            rows = sorted({r for r, _ in coordinates})
            columns = len(block["rows"][0])
            if (rows != list(range(rows[0], rows[-1] + 1)) or rows[-1] >= len(block["rows"]) or
                    any(c >= columns for _, c in coordinates)):
                return fallback("nonrectangular_row_scope")
            # Empty/covered cells may be omitted by a frozen citation selector;
            # all nonempty anchors must still be explicitly cited.
            if any(block["rows"][r][c] and (r, c) not in coordinates for r in rows for c in range(columns)):
                return fallback("partial_row_scope")
            original_rows = rows
            full_grid = block["rows"]
            # Some exact form quotes carry trailing empty native rows in TSV,
            # but list only non-empty cells in their frozen source selections.
            if (_measure_form and rows == list(range(len(rows))) and len(rows) < len(full_grid)
                    and not any(any(row) for row in full_grid[len(rows):])
                    and _review_grid_interval(text, _review_grid_text(full_grid)) is not None):
                rows = list(range(len(full_grid)))
            merges = []
            for merge in block["merges"]:
                end = merge["row"] + merge["row_span"] - 1
                if merge["row"] <= rows[-1] and end >= rows[0]:
                    if merge["row"] < rows[0] or end > rows[-1]:
                        return fallback("merge_crosses_quote_boundary")
                    merges.append({**merge, "row": merge["row"] - rows[0]})
            grid = [list(block["rows"][r]) for r in rows]
            tsv = _review_grid_text(grid)
            if whole_native_table and (rows != list(range(len(block["rows"]))) or tsv != text):
                return fallback("native_whole_table_quote_mismatch")
            if not tsv or text.find(tsv) == -1 or text.find(tsv) != text.rfind(tsv):
                return fallback("native_grid_quote_mismatch")
            # Never replace a matching interior string of a larger source cell.
            interval = _review_grid_interval(text, tsv)
            if interval is None:
                return fallback("native_grid_quote_boundary_mismatch")
            start, end = interval
            proof = {"rule": REVIEW_SOURCE_TABLE_VERSION, "source_ref": ref, "source_sha256": sha,
                     "quote_sha256": quote_hash, "native_source_id": block["source_id"],
                     "block_id": block["block_id"], "locator": block["locator"], "source_rows": rows,
                     "selected_cells": [list(pair) for pair in sorted(coordinates)],
                     "grid_sha256": context_digest({"rows": grid, "merges": merges,
                                                    "column_widths": block["column_widths"]}),
                     "parser": "pdfplumber", "parser_version": pdfplumber.__version__,
                     "reader_contract": "source_format_rendering._review_native_table", "reader_version": _REVIEW_NATIVE_GRID_VERSION, "start": start, "end": end}
            transformations = [item for item in block.get("glyph_transformations", ()) if item["row"] in rows]
            if transformations:
                proof["glyph_transformations"] = transformations
            fragment = {"kind": "table", "rows": grid,
                "column_widths": block["column_widths"], "merges": merges,
                "header_rows": [], "proof": proof}
            if _measure_form:
                geometry = {"row_heights_pt": [block["row_heights_pt"][r] for r in rows],
                            "top_aligned_cells": [[r - rows[0], c] for r, c in block["top_aligned_cells"] if r in rows]}
                fragment.update(geometry)
                proof["row_geometry_sha256"] = context_digest(geometry)
                if rows != original_rows:
                    proof["exact_blank_source_rows"] = rows[len(original_rows):]
            replacements.append((start, end, fragment))
        replacements.sort(key=lambda r: r[0])
        fragments, proofs, cursor = [], [], 0
        for start, end, fragment in replacements:
            if start < cursor:
                return fallback("overlapping_table_intervals")
            if start > cursor:
                fragments.append({"kind": "paragraph", "text": text[cursor:start]})
            fragments.append(fragment)
            proofs.append(fragment["proof"])
            cursor = end
        if cursor < len(text):
            fragments.append({"kind": "paragraph", "text": text[cursor:]})
        return {"version": REVIEW_SOURCE_TABLE_VERSION, "status": "restored", "reason": None,
                "fragments": fragments, "proofs": proofs}
    except _ReviewNativeGridUnsupported as error:
        return _review_geometry_fallback(text, str(error))
    except (OSError, ValueError, IndexError, KeyError, TypeError, PdfminerException):
        return fallback("native_source_parse_failed", "failed")


def render_review_source_table(document, fragment, style):
    """Render the proved complete source rows without inventing a header."""
    from .models import TableSpec
    from .rendering import _render_table
    proof = fragment["proof"]
    table = TableSpec(table_id="REVIEW-" + proof["grid_sha256"][:24], section_id="review-source-appendix",
        title="原文表格", columns=[f"列{i + 1}" for i in range(len(fragment["rows"][0]))],
        rows=[[{"text": text} for text in row] for row in fragment["rows"]],
        source_refs=[proof["source_ref"]], requirement_refs=["review-source-quote"],
        column_widths=fragment["column_widths"], merges=fragment["merges"],
        header_from_columns=False, repeat_header_rows=0)
    from .review_document import _empty_source_table_summary, _render_blank_source_grid

    rows = fragment["rows"]
    from .slots import whole_cell_slot

    first_data = next((i for i, row in enumerate(rows) if all(whole_cell_slot(text) for text in row)), len(rows))
    if first_data <= 3 and (summary := _empty_source_table_summary(rows, first_data)):
        _render_blank_source_grid(document, table.model_copy(update={"repeat_header_rows": first_data}),
                                  style, summary, show_title=False)
        return
    editable = _render_table(document, table, {}, style, show_title=False)
    if "row_heights_pt" in fragment:
        from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_ROW_HEIGHT_RULE
        for row, height in zip(editable.rows, fragment["row_heights_pt"], strict=True):
            row.height, row.height_rule = Pt(height), WD_ROW_HEIGHT_RULE.AT_LEAST
        for row, column in fragment["top_aligned_cells"]:
            editable.cell(row, column).vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP

