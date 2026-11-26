"""Source-proven repeated native PDF headers and pagination."""
from __future__ import annotations

from collections import defaultdict
import hashlib
import math
import re
import unicodedata


LEGACY_FOOTER_RULE = "pdf-page-footer-v1"
LEGACY_FOOTER_REASON = "bottommost_numeric_line_in_consistent_page_sequence"
FOOTER_RULE = "pdf-running-page-footer-v2"
FOOTER_REASON = "bottommost_page_number_in_consistent_relative_geometry_and_sequence"
HEADER_RULE = "pdf-running-page-header-v1"
HEADER_REASON = "topmost_identical_line_in_consistent_relative_geometry"
FOOTER_STATUS = "skipped_page_footer"
HEADER_STATUS = "skipped_page_header"

_LEGACY_PAGE_NUMBER = re.compile(r"[-－—]?\s*(\d{1,4})\s*[-－—]?")
_LEGACY_ASCII_PAGE_NUMBER = re.compile(r"[-－—]?\s*([0-9]{1,4})\s*[-－—]?")
_LEGACY_SCORING_PAGE_NUMBER = re.compile(r"[-–—]?([0-9]{1,4})[-–—]?")
_LEGACY_LAYOUT_PAGE_NUMBER = re.compile(r"\s*[-–—]?\s*\d+\s*[-–—]?\s*")
_LEGACY_NATIVE_LINE = re.compile(r"pdf/page\[([0-9]+)\]/line\[([0-9]+)\]")
LEGACY_PAGE_BOTTOM_PT = 650
_PAGE_NUMBERS = (
    ("number", re.compile(r"[-–—‒−]?\s*(\d{1,4})\s*[-–—‒−]?")),
    ("chinese", re.compile(r"第\s*(\d{1,4})\s*页")),
    ("chinese_total", re.compile(r"第\s*(\d{1,4})\s*页\s*(?:/\s*)?[共总]\s*(\d{1,4})\s*页")),
    ("chinese_total", re.compile(r"第\s*(\d{1,4})\s*页\s*\(\s*[共总]\s*(\d{1,4})\s*页\s*\)")),
    ("slash_total", re.compile(r"(\d{1,4})\s*/\s*(\d{1,4})")),
    ("english_total", re.compile(r"page\s+(\d{1,4})\s*(?:/|\bof\b)\s*(\d{1,4})", re.IGNORECASE)),
    ("english_short", re.compile(r"p\.\s*(\d{1,4})", re.IGNORECASE)),
)
_IDENTITY_FIELDS = ("source_id", "block_id", "locator", "kind", "page")
_PROOF_FIELDS = (*_IDENTITY_FIELDS, "status", "rule", "reason", "evidence_pages")


def legacy_page_number(text: str) -> int | None:
    match = _LEGACY_PAGE_NUMBER.fullmatch(text.strip())
    return int(match[1]) if match else None


def legacy_ascii_page_number(text: str) -> int | None:
    match = _LEGACY_ASCII_PAGE_NUMBER.fullmatch(text)
    return int(match[1]) if match else None


def legacy_staff_footer_marks(blocks, compact, bbox):
    """Retain the archived scoring-table adjacency proof."""
    candidates = {}
    for index, block in enumerate(blocks):
        if index + 1 < len(blocks) and blocks[index + 1].page == block.page:
            continue
        if block.readable and block.kind == "paragraph" and type(block.page) is int:
            token = _LEGACY_SCORING_PAGE_NUMBER.fullmatch(compact(block.text))
            if token and bbox(block):
                candidates[block.page] = (int(token[1]), block)
    return {page: block for page, (number, block) in candidates.items() if any(
        candidates.get(page + step, (None,))[0] == number + step for step in (-1, 1))}


def legacy_native_layout_footer_hint(text: str, bbox: list, width: float, height: float) -> bool:
    """Retain the original layout hint for the historical workflow."""
    return (bbox[1] >= height * .9 and abs((bbox[0] + bbox[2]) / 2 - width / 2) <= width * .1
            and bool(_LEGACY_LAYOUT_PAGE_NUMBER.fullmatch(text)))


def _legacy_bottom_line(box, *, inclusive=False, short_width=False):
    return (bool(box) and (box[1] >= LEGACY_PAGE_BOTTOM_PT if inclusive else box[1] > LEGACY_PAGE_BOTTOM_PT)
            and box[3] - box[1] <= 18 and (not short_width or box[2] - box[0] <= 60))


def _legacy_footer_family(candidates, page, printed, box):
    return [(index, other) for index, other, number, other_box in candidates
            if other - number == page - printed and abs(other_box[1] - box[1]) <= 3
            and abs(other_box[0] + other_box[2] - box[0] - box[2]) <= 16]


def legacy_qualification_page_numbers(lines):
    """Reproduce the archived qualification grammar's independent footer proof."""
    pages = defaultdict(list)
    for index, line in enumerate(lines):
        if line.page is not None:
            pages[line.page].append(index)
    candidates, possible = [], set()
    for page, indexes in pages.items():
        index = indexes[-1]
        line = lines[index]
        if not line.native or line.kind != "paragraph":
            continue
        printed = legacy_page_number(line.value)
        box = line.block.get("bbox")
        if (printed is None or len(indexes) <= 1 or
                not re.fullmatch(r"pdf/page\[\d+\]/line\[\d+\]", line.block.get("locator", "")) or
                line.start != 0 or line.end != len(line.block["text"]) or
                not _legacy_bottom_line(box, short_width=True)):
            continue
        possible.add(index)
        text = line.value.strip()
        dashed = text[0] in "-－—" and text[-1] in "-－—"
        previous_boxes = [lines[earlier].block.get("bbox") for earlier in indexes[:-1]]
        if all(previous and previous[3] < box[1] - (4 if dashed else 10) for previous in previous_boxes):
            candidates.append((index, page, printed, box))
    proven = set()
    for index, page, printed, box in candidates:
        family = _legacy_footer_family(candidates, page, printed, box)
        if len(family) >= 3 and any(abs(page - other) == 1 for _, other in family):
            proven.add(index)
    return ([line for index, line in enumerate(lines) if index not in proven],
            {lines[index].block["block_id"] for index in possible - proven})


def legacy_contract_page_furniture(lines, bbox):
    """Reproduce the archived numbered-contract index proof."""
    by_page = defaultdict(list)
    for index, line in enumerate(lines):
        if type(line.block["page"]) is int:
            by_page[line.block["page"]].append((index, line))
    candidates, possible = [], set()
    for page, page_lines in by_page.items():
        index, line = page_lines[-1]
        printed = legacy_ascii_page_number(line.heading_text)
        box = bbox(line)
        locator = _LEGACY_NATIVE_LINE.fullmatch(line.block["locator"])
        if (printed is None or not locator or int(locator[1]) != page or
                line.start != 0 or line.end != len(line.block["text"]) or
                not _legacy_bottom_line(box, inclusive=True, short_width=True)):
            continue
        possible.add(index)
        others = [bbox(other) for _, other in page_lines[:-1]]
        if others and all(other is not None and other[3] <= box[1] - 10 for other in others):
            candidates.append((index, page, printed, box))
    proven = {}
    for index, page, printed, box in candidates:
        family = _legacy_footer_family(candidates, page, printed, box)
        if len(family) >= 3 and any(abs(other - page) == 1 for _, other in family):
            proven[index] = {**lines[index].position(include_text=True), "printed_page": printed, "bbox": box,
                             "rule": "native_pdf_bottom_number_with_matching_page_sequence",
                             "evidence_pages": [other for _, other in family],
                             "evidence_block_ids": [lines[other].block["block_id"] for other, _ in family]}
    return proven, possible - proven.keys()


def legacy_pdf_footer_skips(blocks: dict) -> dict:
    """Legacy extraction proof for frozen N1 inputs without page dimensions."""
    candidates = []
    for block in blocks.values():
        box, text, page = block.get("bbox"), block.get("text", "").strip(), block.get("page")
        printed = legacy_page_number(text)
        if (block["kind"] != "paragraph" or type(page) is not int or printed is None or
                not block["locator"].startswith(f"pdf/page[{page}]/") or not isinstance(box, list) or len(box) != 4 or
                any(type(v) not in (int, float) or not math.isfinite(v) for v in box) or
                not _legacy_bottom_line(box, inclusive=True) or not box[1] < box[3]):
            continue
        others = [other for other in blocks.values() if other["source_id"] == block["source_id"] and
                  other.get("page") == page and other["block_id"] != block["block_id"] and other.get("bbox") and
                  other["kind"] in {"paragraph", "table"}]
        if any(other["bbox"][3] > box[1] + 1 for other in others):
            continue
        candidates.append((block, printed, (box[0] + box[2]) / 2))
    skips = {}
    for block, printed, center in candidates:
        family = [(other, value) for other, value, x in candidates if other["source_id"] == block["source_id"] and
                  abs(other["bbox"][1] - block["bbox"][1]) <= 3 and abs(x - center) <= 8 and
                  other["page"] - value == block["page"] - printed]
        if len({other["page"] for other, _ in family}) >= 3:
            skips[block["block_id"]] = {"source_id": block["source_id"], "block_id": block["block_id"],
                "locator": block["locator"], "kind": block["kind"], "page": block["page"], "bbox": block["bbox"],
                "status": FOOTER_STATUS, "format_id": None, "printed_page": printed,
                "reason": LEGACY_FOOTER_REASON, "rule": LEGACY_FOOTER_RULE,
                "evidence_pages": sorted({other["page"] for other, _ in family})}
    return skips


def source_safe_skips(blocks: dict, documents=(), *, readable_source_review: bool = False) -> dict:
    """Return the one applicable chrome proof for frozen source blocks."""
    if not readable_source_review:
        return legacy_pdf_footer_skips(blocks)
    geometric_sources = {document["source_id"] for document in documents if "page_geometry" in document}
    legacy_blocks = {key: block for key, block in blocks.items() if block["source_id"] not in geometric_sources}
    return {**legacy_pdf_footer_skips(legacy_blocks), **build_running_chrome_skips(blocks, documents)}


def page_number(text: str) -> tuple[str, int, int | None] | None:
    """Parse one entire number line, with no prose or table cell suffix."""
    text = unicodedata.normalize("NFKC", text.strip())
    if "\n" in text or "\r" in text:
        return None
    for family, pattern in _PAGE_NUMBERS:
        match = pattern.fullmatch(text)
        if match:
            printed = int(match[1])
            total = int(match[2]) if match.lastindex == 2 else None
            if printed >= 1 and (total is None or total >= printed):
                return family, printed, total
    return None


def _relative_box(box, page_box):
    if any(not isinstance(value, list) or len(value) != 4 or
           any(type(coord) not in (int, float) or not math.isfinite(coord) for coord in value)
           for value in (box, page_box)):
        return None
    x0, y0, x1, y1 = page_box
    if x1 <= x0 or y1 <= y0 or box[2] <= box[0] or box[3] <= box[1]:
        return None
    return ((box[0] - x0) / (x1 - x0), (box[1] - y0) / (y1 - y0),
            (box[2] - x0) / (x1 - x0), (box[3] - y0) / (y1 - y0))


def _placement(relative, status):
    if relative is None:
        return False
    x0, y0, x1, y1 = relative
    return (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1 and y1 - y0 <= .06 and
            (y0 >= .90 if status == FOOTER_STATUS else y1 <= .10))


def _similar(first, second):
    ax0, ay0, ax1, ay1 = first
    bx0, by0, bx1, by1 = second
    # Left, right and centred pagination can all move slightly as digits change.
    return (abs(ay0 - by0) <= .005 and abs(ay1 - by1) <= .005 and
            min(abs(ax0 - bx0), abs(ax1 - bx1),
                abs((ax0 + ax1) - (bx0 + bx1)) / 2) <= .015)


def _text_hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _page_candidates(members, page_box):
    entries = [(block, relative) for block in members if block["kind"] in {"paragraph", "table"}
               and (relative := _relative_box(block.get("bbox"), page_box)) is not None
               and not block.get("read_disposition")]
    for block, relative in entries:
        text = block.get("text", "").strip()
        if (block["kind"] != "paragraph" or block.get("origin") != "native" or not text or
                not re.fullmatch(rf"pdf/page\[{block['page']}\]/line\[\d+\]", block["locator"])):
            continue
        others = [box for other, box in entries if other is not block]
        if (number := page_number(text)) is not None:
            if _placement(relative, FOOTER_STATUS) and all(box[3] <= relative[1] + .001 for box in others):
                family, printed, total = number
                yield (FOOTER_STATUS, family, block["page"] - printed), block, relative, total
        elif (len(text) <= 80 and "\n" not in text and "\r" not in text and others and
                _placement(relative, HEADER_STATUS) and all(box[1] >= relative[3] + .012 for box in others)):
            yield (HEADER_STATUS, text), block, relative, None


def build_running_chrome_skips(blocks: dict, documents: list[dict]) -> dict:
    """Prove running chrome from frozen native lines and the original PDF page boxes."""
    geometries = {document["source_id"]: document["page_geometry"] for document in documents
                  if document.get("format") == "pdf" and isinstance(document.get("page_geometry"), list)}
    by_page = defaultdict(list)
    for block in blocks.values():
        page, source_id = block.get("page"), block["source_id"]
        if source_id in geometries and type(page) is int and 1 <= page <= len(geometries[source_id]):
            by_page[source_id, page].append(block)
    groups = defaultdict(list)
    for (source_id, page), members in by_page.items():
        page_box = geometries[source_id][page - 1]
        for group, block, relative, total in _page_candidates(members, page_box):
            groups[source_id, group].append((block, relative, total, page_box))
    skips = {}
    for (source_id, group), candidates in groups.items():
        status = group[0]
        footer = status == FOOTER_STATUS
        for block, relative, total, page_box in candidates:
            family = [(other["page"], count) for other, box, count, _ in candidates if _similar(relative, box)]
            pages = sorted({page for page, _ in family})
            if len(pages) < 3 or len({count for _, count in family}) != 1:
                continue
            if footer and total is not None and not max(pages) <= group[2] + total <= len(geometries[source_id]):
                continue
            proof = {key: block[key] for key in _IDENTITY_FIELDS}
            proof.update(bbox=block["bbox"], page_bbox=page_box, physical_page_count=len(geometries[source_id]),
                         status=status, format_id=None,
                         rule=FOOTER_RULE if footer else HEADER_RULE, reason=FOOTER_REASON if footer else HEADER_REASON,
                         evidence_pages=pages, text_sha256=_text_hash(block["text"]))
            if footer:
                proof.update(page_number_family=group[1], printed_page=block["page"] - group[2], printed_total=total)
            skips[block["block_id"]] = proof
    return skips


def checked_running_chrome_proof(block: dict, evidence, source_id: str, page: int, status: str) -> dict | None:
    """Check a frozen proof's local member, including when window context omits its bbox."""
    if (not isinstance(evidence, dict) or block.get("source_id") != source_id or block.get("kind") != "paragraph" or
            block.get("origin") != "native" or block.get("read_disposition") or block.get("page") != page or
            any(key not in evidence or evidence[key] != block.get(key) for key in _IDENTITY_FIELDS)
            or evidence.get("status") != status):
        return None
    pages, text = evidence.get("evidence_pages"), block.get("text")
    if (not isinstance(text, str) or not isinstance(pages, list) or len(pages) < 3 or
            any(type(value) is not int or value < 1 for value in pages) or pages != sorted(set(pages)) or page not in pages):
        return None
    if (status, evidence.get("rule"), evidence.get("reason")) == (FOOTER_STATUS, LEGACY_FOOTER_RULE, LEGACY_FOOTER_REASON):
        printed = evidence.get("printed_page")
        if type(printed) is int and legacy_page_number(text) == printed:
            fields = (*_IDENTITY_FIELDS, "status", "printed_page", "rule", "reason", "evidence_pages")
            return {key: evidence[key] for key in fields}
        return None
    fields = (*_PROOF_FIELDS, "bbox", "page_bbox", "physical_page_count", "text_sha256")
    physical_count = evidence.get("physical_page_count")
    if (evidence.get("text_sha256") != _text_hash(text) or
            type(physical_count) is not int or pages[-1] > physical_count or
            ("bbox" in block and block["bbox"] != evidence.get("bbox")) or
            not _placement(_relative_box(evidence.get("bbox"), evidence.get("page_bbox")), status)):
        return None
    if (status, evidence.get("rule"), evidence.get("reason")) == (FOOTER_STATUS, FOOTER_RULE, FOOTER_REASON):
        number_fields = ("page_number_family", "printed_page", "printed_total")
        if (not all(key in evidence for key in number_fields) or type(evidence["printed_page"]) is not int or
                (evidence["printed_total"] is not None and type(evidence["printed_total"]) is not int) or
                page_number(text) != tuple(evidence[key] for key in number_fields)):
            return None
        offset = page - evidence["printed_page"]
        total = evidence["printed_total"]
        if pages[0] - offset < 1 or total is not None and not pages[-1] <= offset + total <= physical_count:
            return None
        return {key: evidence[key] for key in (*fields, *number_fields)}
    if (status, evidence.get("rule"), evidence.get("reason")) == (HEADER_STATUS, HEADER_RULE, HEADER_REASON):
        return {key: evidence[key] for key in fields}
    return None
