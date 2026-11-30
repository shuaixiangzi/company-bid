"""Recover a dedicated native PDF cover from the frozen N5 source scopes."""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO

import pdfplumber
from docx.enum.section import WD_ORIENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt
from pdfplumber.utils.exceptions import PdfminerException

from .bidder_form_slots import bidder_form_slots
from .models import DocumentPackage, IssueBlock, ParagraphBlock, Section, SourceRef
from .pdf_running_chrome import FOOTER_STATUS, build_running_chrome_skips
from .pdf_text_lines import horizontal_matrix, pdf_page_text_lines
from .source_format_rendering import _estimated_width, _underlined_run, native_font


_LINE_LOCATOR = r"pdf/page\[([1-9]\d*)\]/line\[(\d+)\]"
_QUOTE = r"; chars\[0:(\d+)\]; quote_sha256=([a-f0-9]{64})"
_AGGREGATE = re.compile(_LINE_LOCATOR + r"; basis=consecutive_blocks_lf_v1" + _QUOTE +
                        r"; through=" + _LINE_LOCATOR + r"; blocks=(b-[a-f0-9]{24}(?:,b-[a-f0-9]{24})*)")
_SINGLE = re.compile(_LINE_LOCATOR + r"; basis=native_block_text_v1" + _QUOTE)
_FILL_FIELDS = {"project_name", "project_number", "company_name"}


@dataclass(frozen=True)
class CoverLine:
    bbox: tuple[float, float, float, float]
    text: str
    family: str
    size: float
    bold: bool
    italic: bool
    spaces: tuple[tuple[int, float], ...]


@dataclass(frozen=True)
class CoverPage:
    width: float
    height: float
    lines: tuple[CoverLine, ...]


def _digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


def _line_locator(page, index):
    return f"pdf/page[{page}]/line[{index}]"


def _source_identity(source: SourceRef):
    if source.kind == "tender" and source.provenance == "original" and source.path.suffix.lower() == ".pdf":
        return source.path, source.sha256
    return None


def _cover_source(package, section, paragraphs):
    text = "\n".join([section.title, *(block.text for block in paragraphs)])
    sources = {source.source_id: source for source in package.sources}
    refs = {ref for requirement in package.requirements if requirement.requirement_id in section.requirement_refs
            and requirement.response_mode == "fixed_text" and requirement.text == text for ref in requirement.source_refs}
    if not refs:
        return None
    originals = {_source_identity(sources[ref]) for ref in refs}
    aggregate = {sources[ref].locator for ref in refs}
    if len(originals) != 1 or None in originals or len(aggregate) != 1 or not (
            match := _AGGREGATE.fullmatch(aggregate.pop())):
        return None
    page, start, length, digest, end_page, end, block_ids = match.groups()
    page, start, end = int(page), int(start), int(end)
    if page != int(end_page) or end - start != len(paragraphs) or int(length) != len(text) or digest != _digest(text):
        return None
    original = originals.pop()
    # An alias for the whole quote may occur in more than one requirement.
    # They must point to the same physical lines of the same registered file.
    ids = block_ids.split(",")
    owners = [source.source_id for source in package.sources if _source_identity(source) == original and
              ["b-" + _digest(f"{source.source_id}::{_line_locator(page, index)}")[:24]
               for index in range(start, end + 1)] == ids]
    if len(owners) != 1:
        return None
    for index, block in enumerate(paragraphs, start + 1):
        for ref in block.source_refs:
            scoped = sources[ref]
            match = _SINGLE.fullmatch(scoped.locator)
            if (_source_identity(scoped) != original or not match or
                    tuple(map(int, match.groups()[:3])) != (page, index, len(block.text)) or
                    match[4] != _digest(block.text)):
                return None
    return original, owners[0], page, start, end


def _extra_lines_are_footer(pdf, owner, page_number, extras, page_lines):
    if len(extras) != 1 or extras[0] is not page_lines[-1]:
        return False
    blocks = {}
    first, last = max(1, page_number - 2), min(len(pdf.pages), page_number + 2)
    for number in range(first, last + 1):
        lines = page_lines if number == page_number else pdf_page_text_lines(pdf.pages[number - 1], ())
        for index, text, bbox, *_ in lines:
            locator = _line_locator(number, index)
            blocks[locator] = {"source_id": owner, "block_id": locator, "locator": locator, "kind": "paragraph",
                               "page": number, "bbox": bbox, "text": text, "origin": "native"}
    geometry = [{"source_id": owner, "format": "pdf", "page_geometry": [list(page.bbox) for page in pdf.pages]}]
    proof = build_running_chrome_skips(blocks, geometry).get(_line_locator(page_number, extras[0][0]))
    return proof is not None and proof["status"] == FOOTER_STATUS


def _cover_line(text, box, chars, width, height):
    left, top, right, bottom = box
    if not (0 <= left < right <= width and 0 <= top < bottom <= height):
        return None
    # Each scoped row must be one horizontal baseline in one native font.
    chars = [char for char in chars if char["text"].strip()]
    if not chars or any(horizontal_matrix(char) is None for char in chars):
        return None
    baselines = [char["matrix"][5] for char in chars]
    fonts = {(char["fontname"], round(char["size"], 2)) for char in chars}
    if len(fonts) != 1 or max(baselines) - min(baselines) > .15 or any(
            char["non_stroking_color"] not in (None, 0, (0,), (0, 0, 0)) for char in chars):
        return None
    name, size = fonts.pop()
    name = re.sub(r"^[A-Z]{6}\+", "", name)
    style = re.search(r"[,-](BoldItalic|Bold|Italic|Oblique)(?:MT)?$", name, re.IGNORECASE)
    bold = style is not None and "bold" in style[1].lower()
    italic = style is not None and bool(re.search(r"italic|oblique", style[1], re.IGNORECASE))
    family = native_font(name[:style.start()] if style else name)
    if not family or not 1 <= size <= 1584:
        return None

    if any(len(char["text"]) != 1 for char in chars) or "".join(c for c in text if not c.isspace()) != "".join(
            char["text"] for char in chars):
        return None
    # The quote has canonical single spaces, while a PDF can leave a whole em
    # between the date glyphs. Preserve the measured width as text spacing.
    spaces, previous, position = [], None, 0
    for offset, char in enumerate(text):
        if char.isspace():
            gap = chars[position]["x0"] - previous["x1"]
            spaces.append((offset, max(0., gap)))
        else:
            previous = chars[position]
            position += 1
    return CoverLine(tuple(box), text, family, size, bold, italic, tuple(spaces))


def recover_cover(package: DocumentPackage, section: Section) -> CoverPage | None:
    """Return geometry only when every editable line belongs to one authenticated page."""
    paragraphs = [block for block in section.blocks if isinstance(block, ParagraphBlock)]
    if (package.synthetic or section.section_id != package.prescribed_cover_section_id or
            section.native_format is not None or not paragraphs or
            any(not isinstance(block, (ParagraphBlock, IssueBlock)) for block in section.blocks) or
            any(block.content_role != "neutral" or not block.source_refs for block in paragraphs)):
        return None
    source = _cover_source(package, section, paragraphs)
    if source is None:
        return None
    (path, digest), owner, page_number, start, end = source
    expected = [section.title, *(block.text for block in paragraphs)]
    if len(set(expected)) != len(expected):
        return None
    try:
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != digest or not raw.lstrip().startswith(b"%PDF-"):
            return None
        with pdfplumber.open(BytesIO(raw)) as pdf:
            if page_number > len(pdf.pages):
                return None
            page = pdf.pages[page_number - 1]
            width, height = page.width, page.height
            if (page.rotation or page.bbox != page.cropbox or page.bbox[:2] != (0, 0) or
                    not 72 <= width <= 1584 or not 72 <= height <= 1584 or
                    page.lines or page.rects or page.curves or page.images or page.annots):
                return None
            page_lines = list(pdf_page_text_lines(page, ()))
            included = [line for line in page_lines if start <= line[0] <= end]
            extras = [line for line in page_lines if not start <= line[0] <= end]
            if ([line[0] for line in included] != list(range(start, end + 1)) or
                    [line[1] for line in included] != expected or
                    extras and not _extra_lines_are_footer(pdf, owner, page_number, extras, page_lines)):
                return None
            lines = tuple(_cover_line(text, box, chars, width, height) for _, text, box, chars, _ in included)
    except (OSError, ValueError, PdfminerException):
        return None
    if (any(line is None for line in lines) or lines[-1].bbox[3] + 24 > height or
            any(earlier.bbox[3] > later.bbox[1] for earlier, later in zip(lines, lines[1:]))):
        return None
    return CoverPage(width, height, lines)


def _line_fills(text, provided):
    allowed = {(start, end) for start, end, field, _ in bidder_form_slots(text, True, cover=True, prescribed=True)
               if field in _FILL_FIELDS}
    return [(start, end, value) for start, end, value in provided if (start, end) in allowed and
            value.strip() and not any(token in value for token in ("待补", "待核", "\r", "\n", "\t"))]


def _alignment(line, layout):
    left, _, right, _ = line.bbox
    delta = (left + right - layout.width) / 2
    if abs(delta) <= 3:
        return WD_ALIGN_PARAGRAPH.CENTER, max(0., delta * 2), max(0., -delta * 2)
    if any(abs(right - other.bbox[2]) <= 1 and abs(left - other.bbox[0]) > 3 for other in layout.lines):
        return WD_ALIGN_PARAGRAPH.RIGHT, 0., layout.width - right
    return WD_ALIGN_PARAGRAPH.LEFT, left, 0.


def _literal_run(paragraph, line, start, end):
    from .rendering import _font

    def write(text):
        run = _font(paragraph.add_run(text), name=line.family, size=line.size, bold=line.bold)
        run.italic = line.italic
        return run

    cursor = start
    for offset, width in line.spaces:
        if start <= offset < end:
            if cursor < offset:
                write(line.text[cursor:offset])
            run = write(line.text[offset])
            spacing = OxmlElement("w:spacing")
            spacing.set(qn("w:val"), str(round((width - _estimated_width(" ", line.size)) * 20)))
            run._r.get_or_add_rPr().append(spacing)
            cursor = offset + 1
    if cursor < end:
        write(line.text[cursor:end])


def render_pdf_cover(document, package, section, source_fills) -> bool:
    """Lay out normal, editable paragraphs using the independently scoped rows."""
    from .decision_trace import record_decision
    from .rendering import _font, _indent, _page_furniture, _trace_word_position

    layout = recover_cover(package, section)
    if layout is None:
        record_decision("N6", "cover_rendering", section.section_id, "fallback", "native_pdf_cover_geometry_unconfirmed",
                        requirement_ids=section.requirement_refs)
        return False
    indices = [-1, *(i for i, block in enumerate(section.blocks) if isinstance(block, ParagraphBlock))]
    rows = []
    for index, line in zip(indices, layout.lines):
        fills = _line_fills(line.text, source_fills.get(index, ()))
        align, left, right = _alignment(line, layout)
        grows = sum(_estimated_width(value, line.size) - _estimated_width(line.text[start:end], line.size)
                    for start, end, value in fills)
        if fills and line.bbox[2] - line.bbox[0] + grows + 4 > layout.width - left - right:
            record_decision("N6", "cover_rendering", section.section_id, "fallback", "filled_line_exceeds_measured_width",
                            requirement_ids=section.requirement_refs, block_index=index)
            return False
        rows.append((index, line, align, left, right, fills))

    page = document.sections[0]
    page.orientation = WD_ORIENT.PORTRAIT if layout.width <= layout.height else WD_ORIENT.LANDSCAPE
    page.page_width, page.page_height = Pt(layout.width), Pt(layout.height)
    page.left_margin = page.right_margin = Pt(0)
    previous_bottom = layout.lines[0].bbox[1]
    page.top_margin = Pt(previous_bottom)
    page.bottom_margin = Pt(min(page.bottom_margin.pt, layout.height - layout.lines[-1].bbox[3] - 24))
    _page_furniture(page, package.style, numbered=False)
    for index, line, align, left, right, fills in rows:
        paragraph = document.add_paragraph()
        _indent(paragraph._p, 0, line.size)
        pf = paragraph.paragraph_format
        pf.alignment = align
        pf.left_indent, pf.right_indent = Pt(left), Pt(right)
        pf.space_before, pf.space_after = Pt(line.bbox[1] - previous_bottom), Pt(0)
        pf.line_spacing = Pt(line.bbox[3] - line.bbox[1])
        pf.keep_with_next = pf.keep_together = pf.widow_control = False
        previous_bottom = line.bbox[3]
        cursor = 0
        for start, end, value in fills:
            _literal_run(paragraph, line, cursor, start)
            _underlined_run(paragraph, value.rstrip(), 0, line.family, line.size, line.bold)
            if value.endswith(" "):
                _font(paragraph.add_run(" "), name=line.family, size=line.size, bold=line.bold)
            cursor = end
        _literal_run(paragraph, line, cursor, len(line.text))
        if index == -1 or fills:
            subject = f"{section.section_id}:title" if index == -1 else f"{section.section_id}:b{index}"
            _trace_word_position(document, paragraph._p, "source_form_saved_word", subject,
                                 text=(value.strip() for _, _, value in fills), section_id=section.section_id,
                                 block_index=index, render_path="measured_pdf_cover", requirement_ids=section.requirement_refs)
    document.part._companion_cover_issue_ids = frozenset(
        issue.issue_id for issue in package.issues if issue.section_id == section.section_id)
    return True
