"""Source-grounded outline shared by extraction, planning and independent recall."""

from __future__ import annotations

import json
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from itertools import groupby
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .storage import digest


DOCUMENT_MAP_VERSION = "document-map-v1"
SKELETON_VERSION = "skeleton-digest-v1"
UNIT_ID = "document-map"
TASK_TYPE = "build_document_map"
_MAX_SEGMENTS = 3
_DEFAULT_INPUT_CHARS = 24000
_HIGH_RISK_ROLES = {"notice_or_bidder_info", "qualification", "evaluation_scoring"}
_READ_STATUSES = {"read", "empty"}

ZoneRole = Literal[
    "cover", "toc", "notice_or_bidder_info", "qualification", "evaluation_scoring",
    "response_format_section", "contract_terms", "contract_annex", "technical_spec", "other",
]
FormatRole = Literal[
    "prescribed_form_table", "prescribed_letter", "self_authored_commitment",
    "evidence_paste_area", "self_drafted_technical", "instruction_or_composition",
    "illustration_example",
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class SkeletonLine(_Strict):
    block_id: str = Field(min_length=1)
    kind: Literal["paragraph", "table", "image"]
    locator: str
    text: str = Field(default="", max_length=120)
    character_count: int = Field(default=0, ge=0)
    row_count: int | None = Field(default=None, gt=0)
    column_count: int | None = Field(default=None, gt=0)
    width_px: int | None = Field(default=None, gt=0)
    height_px: int | None = Field(default=None, gt=0)
    preceding_line: str | None = Field(default=None, max_length=80)
    following_line: str | None = Field(default=None, max_length=80)


class SkeletonUnit(_Strict):
    unit_id: str
    locator: str
    page: int | None = Field(ge=1)
    reading_incomplete: bool
    lines: list[SkeletonLine]


class SkeletonDocument(_Strict):
    source_id: str
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    units: list[SkeletonUnit] = Field(min_length=1)


class SkeletonDigest(_Strict):
    schema_version: Literal["skeleton-digest-v1"] = SKELETON_VERSION
    parsed_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    required_reading_complete: bool
    documents: list[SkeletonDocument] = Field(min_length=1)
    footer_block_ids: list[str]


class DocumentZone(_Strict):
    zone_id: str = Field(min_length=1, max_length=80)
    zone_role: ZoneRole
    title: str | None = Field(default=None, min_length=1, max_length=80)
    start_block_id: str = Field(min_length=1)
    end_block_id: str = Field(min_length=1)
    is_high_risk_audit_scope: bool


class FormatSection(_Strict):
    section_key: str = Field(min_length=1, max_length=80)
    title_block_id: str = Field(min_length=1)
    start_block_id: str = Field(min_length=1)
    end_block_id: str = Field(min_length=1)
    format_role: FormatRole
    parent_section_key: str | None = Field(default=None, min_length=1, max_length=80)
    allows_free_technical_writing: bool
    requires_manual_signing_or_seal: bool
    notes: str | None = Field(default=None, max_length=120)


class TocEntry(_Strict):
    toc_block_id: str = Field(min_length=1)
    target_block_id: str | None = Field(min_length=1)


class TableNoteBinding(_Strict):
    table_block_id: str = Field(min_length=1)
    note_block_ids: list[str] = Field(min_length=1)
    binding_type: Literal["trailing_note", "caption", "shared_role_note"]


class IllustrationBlock(_Strict):
    block_id: str = Field(min_length=1)
    role: Literal["query_example_screenshot", "diagram", "decorative"]
    related_requirement_block_ids: list[str]


class DocumentMapCandidate(_Strict):
    schema_version: Literal["document-map-v1"]
    document_zones: list[DocumentZone]
    toc_entries: list[TocEntry]
    format_sections: list[FormatSection]
    table_note_bindings: list[TableNoteBinding]
    illustration_blocks: list[IllustrationBlock]


class MappedZone(DocumentZone):
    reading_incomplete: bool


class MappedFormat(FormatSection):
    reading_incomplete: bool


class FormatBlockAssignment(_Strict):
    block_id: str
    section_key: str
    status: Literal["in_section", "inferred_adjacent"]


class UnmappedFormatBlock(_Strict):
    block_id: str
    zone_id: str
    status: Literal["needs_human_confirm"] = "needs_human_confirm"


class DocumentMapV1(DocumentMapCandidate):
    document_zones: list[MappedZone]
    format_sections: list[MappedFormat]
    skeleton_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    required_reading_complete: bool
    format_block_assignments: list[FormatBlockAssignment]
    unmapped_format_blocks: list[UnmappedFormatBlock]
    basis: Literal["deterministic_fallback", "bounded_model"]
    model_segment_count: int = Field(ge=0, le=_MAX_SEGMENTS)
    projected_segment_count: int = Field(ge=0, le=_MAX_SEGMENTS)
    rejected_model_segment_count: int = Field(ge=0, le=1)


class DocumentMapError(ValueError):
    def __init__(self, code: str, **diagnostic_context):
        self.code = code
        self.diagnostic_context = diagnostic_context
        super().__init__(code)


def _require(condition, code: str, **details):
    if not condition:
        raise DocumentMapError(code, **details)


def _compact(text: str) -> str:
    return "".join(text.split())


def _dimension(image_ref: dict, key: str) -> int | None:
    value = image_ref.get(key)
    return int(value) if type(value) in (int, float) and 0 < value < 2**31 and value == int(value) else None


def _skeleton_lines(blocks: list[dict]) -> list[SkeletonLine]:
    result = []
    for block in blocks:
        kind = block["kind"]
        line = {"block_id": block["block_id"], "locator": block["locator"], "kind": kind}
        if kind == "table":
            rows = block["rows"]
            header = " | ".join(rows[0])
            line.update(text=header[:120], character_count=len(header), row_count=len(rows), column_count=len(rows[0]))
        elif kind == "image":
            ref = block.get("image_ref") or {}
            line.update(width_px=_dimension(ref, "width_px"), height_px=_dimension(ref, "height_px"))
        else:
            text = block.get("text", "")
            line.update(text=text if len(text) <= 80 else text[:50], character_count=len(text))
        result.append(SkeletonLine.model_validate(line))
    return result


def build_skeleton_digest(parsed: dict, *, footer_block_ids=()) -> SkeletonDigest:
    """Project every tender reading unit in N1 order, including empty/unread units."""
    footers = set(footer_block_ids)
    documents, used_footers, source_ids, unit_ids, block_ids = [], [], set(), set(), set()
    all_read = parsed.get("coverage", {}).get("required_complete") is not False
    try:
        for document in parsed["documents"]:
            if document["role"] != "tender":
                continue
            source_id, units = document["source_id"], []
            _require(source_id not in source_ids, "DOCUMENT_MAP_SOURCE_DUPLICATE")
            source_ids.add(source_id)
            raw_units = document["units"]
            _require(document.get("expected_units", len(raw_units)) == len(raw_units),
                     "DOCUMENT_MAP_READING_DENOMINATOR_MISMATCH")
            for unit in raw_units:
                unit_id = unit["unit_id"]
                _require(unit_id not in unit_ids and unit["source_id"] == source_id, "DOCUMENT_MAP_UNIT_INVALID")
                unit_ids.add(unit_id)
                coverage = unit.get("coverage", {})
                incomplete = coverage.get("status", "read") not in _READ_STATUSES or bool(coverage.get("unread_objects"))
                all_read = all_read and not incomplete
                blocks = []
                for block in unit["blocks"]:
                    block_id = block["block_id"]
                    _require(block["source_id"] == source_id and block_id not in block_ids, "DOCUMENT_MAP_BLOCK_INVALID")
                    block_ids.add(block_id)
                    if block_id in footers:
                        _require(block["kind"] == "paragraph", "DOCUMENT_MAP_FOOTER_INVALID")
                        used_footers.append(block_id)
                    else:
                        blocks.append(block)
                units.append(SkeletonUnit(unit_id=unit_id, locator=unit["locator"], page=unit.get("page"),
                                          reading_incomplete=incomplete, lines=_skeleton_lines(blocks)))
            # DOCX paragraphs are N1 units. An image may be in a different unit
            # from its caption, so use the document's immediate text neighbors.
            lines = [line for unit in units for line in unit.lines]
            positions = [i for i, line in enumerate(lines) if line.kind == "paragraph" and line.text.strip()]
            for index, line in enumerate(lines):
                if line.kind == "image":
                    before, after = bisect_left(positions, index), bisect_right(positions, index)
                    line.preceding_line = lines[positions[before - 1]].text if before else None
                    line.following_line = lines[positions[after]].text if after < len(positions) else None
            documents.append(SkeletonDocument(source_id=source_id, source_sha256=document["sha256"], units=units))
        return SkeletonDigest(parsed_sha256=digest(parsed), required_reading_complete=all_read,
                              documents=documents, footer_block_ids=used_footers)
    except DocumentMapError:
        raise
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise DocumentMapError("DOCUMENT_MAP_PARSED_INPUT_INVALID") from None


class _SourceIndex:
    def __init__(self, skeleton: SkeletonDigest):
        self.blocks: dict[str, SkeletonLine] = {}
        self.order: dict[str, int] = {}
        self.sequence: list[str] = []
        self.source: dict[str, str] = {}
        self.unit: dict[str, tuple[int, SkeletonUnit]] = {}
        self.unread: dict[str, list[int]] = {}
        for document in skeleton.documents:
            self.unread[document.source_id] = [i for i, unit in enumerate(document.units) if unit.reading_incomplete]
            for unit_number, unit in enumerate(document.units):
                for line in unit.lines:
                    block_id = line.block_id
                    _require(block_id not in self.blocks, "DOCUMENT_MAP_BLOCK_INVALID")
                    self.order[block_id] = len(self.sequence)
                    self.sequence.append(block_id)
                    self.blocks[block_id] = line
                    self.source[block_id] = document.source_id
                    self.unit[block_id] = (unit_number, unit)

    def position(self, block_id: str, *, kind=None, allowed=None) -> int:
        _require(block_id in self.blocks and (allowed is None or block_id in allowed), "DOCUMENT_MAP_BLOCK_UNKNOWN")
        _require(kind is None or self.blocks[block_id].kind == kind, "DOCUMENT_MAP_BLOCK_KIND_INVALID")
        return self.order[block_id]

    def span(self, start: str, end: str, allowed=None) -> tuple[int, int]:
        first, last = self.position(start, allowed=allowed), self.position(end, allowed=allowed)
        _require(first <= last and self.source[start] == self.source[end], "DOCUMENT_MAP_SPAN_INVALID")
        return first, last

    def incomplete(self, start: str, end: str) -> bool:
        gaps = self.unread[self.source[start]]
        index = bisect_left(gaps, self.unit[start][0])
        return index < len(gaps) and gaps[index] <= self.unit[end][0]


def _unique(values, code) -> None:
    values = list(values)
    _require(len(values) == len(set(values)), code)


def _candidate(value) -> DocumentMapCandidate:
    try:
        return DocumentMapCandidate.model_validate(value)
    except ValidationError:
        raise DocumentMapError("DOCUMENT_MAP_SCHEMA_INVALID") from None


_CHAPTER = re.compile(r"^第[一二三四五六七八九十百\d]+(?:章|篇|部分)[、.．\s]*")
_NUMBER = re.compile(r"^(?:([0-9]+(?:[.．][0-9]+)*)(?:[.．、)）]|\s+)|[一二三四五六七八九十]+[、.．]|[（(][一二三四五六七八九十\d]+[）)])\s*")
_TOC_LEADER = re.compile(r"\s*(?:(?:[.．·…]{2,}|\t+)\s*|\s{2,})[0-9]{1,5}\s*$")
_MODAL = re.compile(r"^(?:应|须|需|不得|必须|如|若|请|可|由|投标人应|响应人应|供应商应)")
_SIGNING = re.compile(r"签[字章名署]|盖章|[公印]章|法定代表人.*[：:]")
_ZONE_HEADINGS = {
    "toc": re.compile(r"目录|目次"),
    "notice_or_bidder_info": re.compile(r"(?:招标|采购|比选|磋商|询比|征询)(?:公告|邀请(?:函)?)|(?:投标人|供应商|响应人|谈判人)须知(?:前附表)?"),
    "qualification": re.compile(r"(?:合格(?:投标人|供应商|响应人)(?:条件|要求)?|(?:投标人|供应商|响应人)?资格(?:审查(?:条件|标准)?|要求|条件))"),
    "evaluation_scoring": re.compile(r"(?:评标|评审|评分)(?:办法|标准|细则)(?:前附表)?|(?:初步|详细|响应性|资格性|符合性|形式)评审(?:标准|表)?|否决(?:投标|响应)(?:情形|条款)"),
    "response_format_section": re.compile(r"(?:投标|响应|报价|应答|申请)文件(?:组成及)?(?:的)?(?:格式(?:及编制要求)?|编制格式)"),
    "contract_terms": re.compile(r"(?:拟签订的|采购|服务|施工|技术服务)?合同(?:条款(?:及格式)?|模板|范本|文本|协议书)?"),
    "contract_annex": re.compile(r"合同附件(?:[一二三四五六七八九十\d]+)?(?:[：:].+)?"),
    "technical_spec": re.compile(r"(?:采购|项目|技术|服务)需求(?:书)?|技术(?:规范(?:书)?|标准和要求|要求)|工程量清单"),
}


def _heading_text(line: SkeletonLine) -> str:
    if line.kind != "paragraph" or not 0 < line.character_count <= 80:
        return ""
    return line.text.strip()


def _bare_title(text: str) -> str:
    return _compact(_NUMBER.sub("", _CHAPTER.sub("", text, count=1), count=1))


def _zone_role(line: SkeletonLine) -> ZoneRole | None:
    text = _heading_text(line)
    if not text or _TOC_LEADER.search(text):
        return None
    bare = _bare_title(text)
    return next((role for role, pattern in _ZONE_HEADINGS.items() if pattern.fullmatch(bare)), None)


def _looks_like_heading(line: SkeletonLine) -> bool:
    text = _heading_text(line)
    bare = _bare_title(text)
    return bool(text and len(bare) <= 50 and not _MODAL.match(bare) and not re.search(r"[。；；\n]", bare)
                and (_CHAPTER.match(text) or _NUMBER.match(text) or _zone_role(line)))


def _validate_candidate(candidate: DocumentMapCandidate, index: _SourceIndex, *, allowed=None) -> None:
    _unique((item.zone_id for item in candidate.document_zones), "DOCUMENT_MAP_ZONE_DUPLICATE")
    zones = []
    for zone in candidate.document_zones:
        start, end = index.span(zone.start_block_id, zone.end_block_id, allowed)
        if zone.title:
            source_text = index.blocks[zone.start_block_id].text
            _require(index.blocks[zone.start_block_id].kind == "paragraph" and bool(_compact(zone.title))
                     and _compact(zone.title) in _compact(source_text), "DOCUMENT_MAP_ZONE_TITLE_UNGROUNDED")
        zones.append((start, end, zone))
    zones.sort(key=lambda item: item[0])
    _require(all(left[1] < right[0] for left, right in zip(zones, zones[1:])), "DOCUMENT_MAP_ZONE_OVERLAP")
    format_zones = [(start, end) for start, end, zone in zones if zone.zone_role == "response_format_section"]
    sections = {}
    for section in candidate.format_sections:
        start, end = index.span(section.start_block_id, section.end_block_id, allowed)
        title = index.position(section.title_block_id, kind="paragraph", allowed=allowed)
        _require(start <= title <= end and any(a <= start <= end <= b for a, b in format_zones),
                 "DOCUMENT_MAP_FORMAT_SPAN_INVALID")
        _require(section.section_key not in sections, "DOCUMENT_MAP_FORMAT_KEY_DUPLICATE")
        _require(not section.allows_free_technical_writing or section.format_role == "self_drafted_technical",
                 "DOCUMENT_MAP_FORMAT_WRITING_ROLE_INVALID")
        if section.format_role == "prescribed_form_table":
            _require(any(index.blocks[block_id].kind == "table" for block_id in index.sequence[start:end + 1]),
                     "DOCUMENT_MAP_FORMAT_TABLE_MISSING")
        sections[section.section_key] = (start, end, section)
    active = []
    for start, end, section in sorted(sections.values(), key=lambda item: (item[0], -item[1], item[2].section_key)):
        while active and active[-1][1] < start:
            active.pop()
        parent = active[-1] if active else None
        _require(section.parent_section_key == (parent[2].section_key if parent else None)
                 and (parent is None or parent[0] < start <= end <= parent[1]), "DOCUMENT_MAP_FORMAT_OVERLAP_OR_PARENT_INVALID")
        active.append((start, end, section))
    _unique((entry.toc_block_id for entry in candidate.toc_entries), "DOCUMENT_MAP_TOC_DUPLICATE")
    for entry in candidate.toc_entries:
        toc = index.position(entry.toc_block_id, kind="paragraph", allowed=allowed)
        _require(any(start <= toc <= end and zone.zone_role == "toc" for start, end, zone in zones),
                 "DOCUMENT_MAP_TOC_SOURCE_INVALID")
        if entry.target_block_id is not None:
            target = index.position(entry.target_block_id, kind="paragraph", allowed=allowed)
            _require(index.source[entry.toc_block_id] == index.source[entry.target_block_id]
                     and not any(start <= target <= end and zone.zone_role == "toc" for start, end, zone in zones),
                     "DOCUMENT_MAP_TOC_TARGET_INVALID")
    _unique(((item.table_block_id, item.binding_type) for item in candidate.table_note_bindings), "DOCUMENT_MAP_TABLE_NOTE_DUPLICATE")
    for note in candidate.table_note_bindings:
        table = index.position(note.table_block_id, kind="table", allowed=allowed)
        _unique(note.note_block_ids, "DOCUMENT_MAP_TABLE_NOTE_DUPLICATE")
        for block_id in note.note_block_ids:
            position = index.position(block_id, kind="paragraph", allowed=allowed)
            _require(index.source[block_id] == index.source[note.table_block_id]
                     and (note.binding_type != "caption" or position < table)
                     and (note.binding_type != "trailing_note" or table < position), "DOCUMENT_MAP_TABLE_NOTE_INVALID")
    _unique((image.block_id for image in candidate.illustration_blocks), "DOCUMENT_MAP_ILLUSTRATION_DUPLICATE")
    for image in candidate.illustration_blocks:
        index.position(image.block_id, kind="image", allowed=allowed)
        _unique(image.related_requirement_block_ids, "DOCUMENT_MAP_ILLUSTRATION_REFERENCE_DUPLICATE")
        for block_id in image.related_requirement_block_ids:
            index.position(block_id, allowed=allowed)
            _require(index.source[block_id] == index.source[image.block_id] and index.blocks[block_id].kind != "image",
                     "DOCUMENT_MAP_ILLUSTRATION_REFERENCE_INVALID")


def _finalize(candidate: DocumentMapCandidate, skeleton: SkeletonDigest, index: _SourceIndex,
              *, model_segments=0, projected_segments=0, rejected_segments=0) -> DocumentMapV1:
    zones, sections = [], []
    by_block = {}
    for zone in sorted(candidate.document_zones, key=lambda item: index.order[item.start_block_id]):
        row = zone.model_dump()
        row["is_high_risk_audit_scope"] |= zone.zone_role in _HIGH_RISK_ROLES
        zones.append(MappedZone(**row, reading_incomplete=index.incomplete(zone.start_block_id, zone.end_block_id)))
    for section in sorted(candidate.format_sections, key=lambda item: index.order[item.start_block_id]):
        sections.append(MappedFormat(**section.model_dump(),
                                     reading_incomplete=index.incomplete(section.start_block_id, section.end_block_id)))
        start, end = index.span(section.start_block_id, section.end_block_id)
        for block_id in index.sequence[start:end + 1]:
            by_block[block_id] = section.section_key
    assignments, unmapped = [], []
    for zone in zones:
        if zone.zone_role != "response_format_section":
            continue
        start, end = index.span(zone.start_block_id, zone.end_block_id)
        for position in range(start, end + 1):
            block_id = index.sequence[position]
            owner = by_block.get(block_id)
            if owner is not None:
                assignments.append(FormatBlockAssignment(block_id=block_id, section_key=owner, status="in_section"))
                continue
            # Only a single, explicit same-page continuation may extend an
            # interval. A new heading, a table or a complete clause stays open.
            if position > start and _heading_text(index.blocks[block_id]).startswith(("（续", "(续", "续上")):
                preceding = index.sequence[position - 1]
                owner = by_block.get(preceding)
                page = index.unit[block_id][1].page
                if owner is not None and page is not None and page == index.unit[preceding][1].page:
                    assignments.append(FormatBlockAssignment(block_id=block_id, section_key=owner, status="inferred_adjacent"))
                    continue
            unmapped.append(UnmappedFormatBlock(block_id=block_id, zone_id=zone.zone_id))
    return DocumentMapV1(
        **candidate.model_dump(exclude={"document_zones", "format_sections"}),
        document_zones=zones, format_sections=sections, skeleton_sha256=digest(skeleton.model_dump(mode="json")),
        required_reading_complete=skeleton.required_reading_complete, format_block_assignments=assignments,
        unmapped_format_blocks=unmapped, basis="bounded_model" if model_segments and not rejected_segments else "deterministic_fallback",
        model_segment_count=model_segments, projected_segment_count=projected_segments,
        rejected_model_segment_count=rejected_segments,
    )


def validate_document_map(candidate: dict, skeleton: SkeletonDigest) -> DocumentMapV1:
    """Validate wire shape, frozen references, interval nesting and format ownership."""
    model, index = _candidate(candidate), _SourceIndex(skeleton)
    _validate_candidate(model, index)
    return _finalize(model, skeleton, index)


_COVER = re.compile(r"(?:招标|采购|询价|询比|比选|竞争性谈判|竞争性磋商|遴选)文件")
_ANNEX = re.compile(r"^附件[一二三四五六七八九十\d]+(?:[、：:].*|\s+.+|$)")
_TECHNICAL = re.compile(r"技术(?:部分|方案|标|服务方案|响应(?:方案|文件)?)|实施方案|服务方案|施工组织设计")
_EVIDENCE = re.compile(r"证明|资格|资质|业绩|审计|信誉|截图|营业执照|证书|缴费|社保|证件|附件")
_LETTERS = re.compile(r"函(?:及附录)?$|声明(?:书)?$|承诺(?:书)?$|授权委托书$|身份证明(?:书)?$")
_INSTRUCTIONS = re.compile(r"(?:编制|编写|填写|制作|组成|装订)(?:要求|说明|指引)|目录|目次")
_QUERY_EXAMPLE = re.compile(r"(?:查询.*(?:示例|示意)|(?:示例|示意).*查询)")
_DIAGRAM = re.compile(r"示意图|流程图|示例图|结构图")
_NOTE = re.compile(r"^(?:注(?:意事项|释)?|说明|备注|共同(?:要求|说明|备注))[：:]")
_CAPTION = re.compile(r"^表\s*[一二三四五六七八九十\d]+(?:[-.．\d一二三四五六七八九十]*)?(?=[\s：:、]|$)")


def _source_zones(lines: list[SkeletonLine], start_index: int) -> list[DocumentZone]:
    markers = []
    current = "other"
    for index, line in enumerate(lines):
        text = _heading_text(line)
        role = _zone_role(line)
        if index == 0 and not role and _COVER.fullmatch(_bare_title(text)):
            role = "cover"
        if not role and text and current in {"contract_terms", "contract_annex"} and _ANNEX.match(text):
            role = "contract_annex"
        if current == "response_format_section" and role in {
            "toc", "qualification", "notice_or_bidder_info", "evaluation_scoring", "technical_spec"
        } and not _CHAPTER.match(text):
            role = None
        if role:
            markers.append((index, role, text))
            current = role
    if not markers or markers[0][0] != 0:
        markers.insert(0, (0, "other", None))
    ends = [marker[0] - 1 for marker in markers[1:]] + [len(lines) - 1]
    return [DocumentZone(zone_id=f"Z-{start_index + number:03d}", zone_role=role, title=title,
                         start_block_id=lines[start].block_id, end_block_id=lines[end].block_id,
                         is_high_risk_audit_scope=role in _HIGH_RISK_ROLES)
            for number, ((start, role, title), end) in enumerate(zip(markers, ends, strict=True))]


def _number_path(line: SkeletonLine) -> tuple[str, ...]:
    match = _NUMBER.match(_heading_text(line))
    return tuple(re.split(r"[.．]", match[1])) if match and match[1] else ()


def _format_role(line: SkeletonLine, direct_content: list[SkeletonLine]) -> FormatRole | None:
    title = _bare_title(_heading_text(line))
    if not title or len(title) > 50 or _MODAL.match(title) or _TOC_LEADER.search(line.text):
        return None
    text = " ".join(item.text for item in direct_content if item.kind == "paragraph")
    has_table = any(item.kind == "table" for item in direct_content)
    if _zone_role(line) == "response_format_section" or _INSTRUCTIONS.fullmatch(title):
        return "instruction_or_composition"
    if _TECHNICAL.fullmatch(title) or (_NUMBER.match(line.text) and "格式自拟" in text and "技术" in title):
        return "self_drafted_technical" if not has_table else None
    if has_table and ("表" in title or _looks_like_heading(line) and not _EVIDENCE.search(title)):
        return "prescribed_form_table"
    if _LETTERS.search(title):
        if "承诺" in title and re.search(r"自拟|自行(?:编制|承诺)|格式不限", line.text + text):
            return "self_authored_commitment"
        # A title with no form/body is an unresolved pointer.
        if direct_content and _SIGNING.search(text):
            return "prescribed_letter"
        return None
    if _DIAGRAM.search(title) and any(item.kind == "image" for item in direct_content):
        return "illustration_example"
    if _EVIDENCE.search(title) and (direct_content or _looks_like_heading(line)):
        return "evidence_paste_area"
    return None


def _format_sections(lines: list[SkeletonLine], start_index: int) -> list[FormatSection]:
    markers = []
    for index, line in enumerate(lines):
        title = _bare_title(_heading_text(line))
        terminal_title = re.search(r"(?:表|函|声明书|承诺书|委托书|方案|证明|截图|材料|资料)$", title)
        if _looks_like_heading(line) or _TECHNICAL.fullmatch(title) or terminal_title or _INSTRUCTIONS.fullmatch(title):
            markers.append(index)
    sections = []
    for number, start in enumerate(markers):
        following_markers = markers[number + 1:]
        end = following_markers[0] - 1 if following_markers else len(lines) - 1
        line = lines[start]
        role = _format_role(line, lines[start + 1:end + 1])
        if role is None:
            continue
        path = _number_path(line)
        # A technical parent owns only a positively numbered child section.
        # Unknown children remain unmapped even when nested in the original.
        parent = None
        if role == "self_drafted_technical" and path:
            for next_start in following_markers:
                child_path = _number_path(lines[next_start])
                child_role = _format_role(lines[next_start], [])
                if child_path[:len(path)] != path or len(child_path) <= len(path) or child_role != "self_drafted_technical":
                    break
                next_index = bisect_right(markers, next_start)
                end = (markers[next_index] - 1) if next_index < len(markers) else len(lines) - 1
        for section, stop, parent_path in reversed(sections):
            if stop >= start:
                parent = section.section_key
                break
        sign = _SIGNING.search(" ".join(item.text for item in lines[start:end + 1]))
        section = FormatSection(section_key=f"FS-{start_index + len(sections):03d}",
                                title_block_id=line.block_id, start_block_id=line.block_id, end_block_id=lines[end].block_id,
                                format_role=role, parent_section_key=parent, allows_free_technical_writing=role == "self_drafted_technical",
                                requires_manual_signing_or_seal=bool(sign))
        sections.append((section, end, path))
    return [section for section, _, _ in sections]


def _toc_entries(zones, index: _SourceIndex) -> list[TocEntry]:
    toc_ids = set()
    for zone in zones:
        if zone.zone_role == "toc":
            first, last = index.span(zone.start_block_id, zone.end_block_id)
            toc_ids.update(index.sequence[first:last + 1])
    possible_targets = defaultdict(list)
    for block_id in index.sequence:
        title = _heading_text(index.blocks[block_id])
        if title and block_id not in toc_ids and not _TOC_LEADER.search(title):
            possible_targets[index.source[block_id], _bare_title(title)].append(block_id)
    result = []
    for block_id in index.sequence:
        if block_id not in toc_ids:
            continue
        title = _heading_text(index.blocks[block_id])
        if not _TOC_LEADER.search(title):
            continue
        targets = possible_targets[index.source[block_id], _bare_title(_TOC_LEADER.sub("", title))]
        result.append(TocEntry(toc_block_id=block_id, target_block_id=targets[0] if len(targets) == 1 else None))
    return result


def _notes_and_images(index: _SourceIndex):
    notes, images = [], []
    for position, block_id in enumerate(index.sequence):
        line = index.blocks[block_id]
        previous = index.sequence[position - 1] if position else None
        following = index.sequence[position + 1] if position + 1 < len(index.sequence) else None
        adjacent = []
        for neighbor in (previous, following):
            if (neighbor is not None and index.source[neighbor] == index.source[block_id]
                    and index.unit[neighbor][1].page == index.unit[block_id][1].page
                    and index.blocks[neighbor].kind == "paragraph"):
                adjacent.append(neighbor)
        if line.kind == "image":
            evidence = [item for item in adjacent if _QUERY_EXAMPLE.search(index.blocks[item].text)]
            if evidence:
                images.append(IllustrationBlock(block_id=block_id, role="query_example_screenshot",
                                               related_requirement_block_ids=evidence))
            elif any(_DIAGRAM.search(index.blocks[item].text) for item in adjacent):
                images.append(IllustrationBlock(block_id=block_id, role="diagram", related_requirement_block_ids=[]))
        if line.kind == "table":
            if previous in adjacent and _CAPTION.match(index.blocks[previous].text):
                notes.append(TableNoteBinding(table_block_id=block_id, note_block_ids=[previous], binding_type="caption"))
            if following in adjacent and _NOTE.match(index.blocks[following].text):
                binding = "shared_role_note" if index.blocks[following].text.startswith("共同") else "trailing_note"
                notes.append(TableNoteBinding(table_block_id=block_id, note_block_ids=[following], binding_type=binding))
    return notes, images


def _fallback_candidate(skeleton: SkeletonDigest, index: _SourceIndex) -> DocumentMapCandidate:
    zones, sections = [], []
    for document in skeleton.documents:
        lines = [line for unit in document.units for line in unit.lines]
        if lines:
            zones.extend(_source_zones(lines, len(zones) + 1))
    for zone in zones:
        if zone.zone_role == "response_format_section":
            first, last = index.span(zone.start_block_id, zone.end_block_id)
            sections.extend(_format_sections([index.blocks[block_id] for block_id in index.sequence[first:last + 1]],
                                             len(sections) + 1))
    notes, images = _notes_and_images(index)
    return DocumentMapCandidate(schema_version=DOCUMENT_MAP_VERSION, document_zones=zones,
                                toc_entries=_toc_entries(zones, index), format_sections=sections,
                                table_note_bindings=notes, illustration_blocks=images)


def deterministic_document_map(skeleton: SkeletonDigest) -> DocumentMapV1:
    """Produce a conservative outline without external calls."""
    index = _SourceIndex(skeleton)
    candidate = _fallback_candidate(skeleton, index)
    _validate_candidate(candidate, index)
    return _finalize(candidate, skeleton, index)


_MAP_INSTRUCTIONS = (
    "完成招标全本结构地图。rows 中每行依次为 [原件序号, 物理页或null, 原文块ID, 类型, 摘要, 元数据]。"
    "P=段落，元数据为原字符数；T=表格，元数据为行列数；I=图片，元数据为像素尺寸和相邻文字。"
    "bounds 按原件给出本段首尾块。heading_context 是前段标题提示，仅可作为背景。"
    "只选择 rows 中的原文块ID，不得引用其他段、其他原件或推测未见内容。"
    "区域以原件内连续块区间表示，保持原文顺序；同级不重叠。清楚覆盖响应格式区域。"
    "格式小节必须位于响应格式区域内，真实父子关系才填 parent_section_key。"
    "区分原表、函件、自拟承诺、证明粘贴、技术自拟、编制说明和示意图。"
    "原表必须包含实际表格块。未知标题或未归属项不要强行挂入其他节。"
    "目录目标不确定时填 null。标题只能逐字取自起点正文；没有标题时填 null。"
    "识别前附表、资格、否决、评分、限价、签章密封与提交规则的高危审计范围。"
    "禁止编写响应正文、猜填合同空栏或把示例信息作为公司事实。"
)


def _row_wire(block_id: str, index: _SourceIndex, source_numbers: dict[str, int]) -> list:
    line = index.blocks[block_id]
    page = index.unit[block_id][1].page
    prefix = [source_numbers[index.source[block_id]], page, block_id]
    if line.kind == "table":
        return [*prefix, "T", line.text, [line.row_count, line.column_count]]
    if line.kind == "image":
        return [*prefix, "I", "", [line.width_px, line.height_px, line.preceding_line, line.following_line]]
    return [*prefix, "P", line.text, line.character_count]


def _wire_chars(value) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def _segment_ranges(skeleton: SkeletonDigest, index: _SourceIndex, rows: list[list], row_limit: int) -> list[tuple[int, int]]:
    if not rows:
        return []
    row_sizes = [_wire_chars(row) + 2 for row in rows]
    total_chars = sum(row_sizes)
    count = min(_MAX_SEGMENTS, max(1, (total_chars + row_limit - 1) // row_limit,
                                  (sum(unit.page is not None for doc in skeleton.documents for unit in doc.units) + 79) // 80
                                  if any(len(doc.units) > 300 and doc.units[0].page is not None for doc in skeleton.documents) else 1))
    if count == 1:
        return [(0, len(rows))]
    stops, running = [0], 0
    for position, size in enumerate(row_sizes, 1):
        running += size
        if len(stops) == count:
            break
        at_unit_end = position < len(rows) and index.unit[index.sequence[position - 1]][1] is not index.unit[index.sequence[position]][1]
        if at_unit_end and running >= len(stops) * total_chars / count:
            stops.append(position)
    return list(zip(stops, [*stops[1:], len(rows)], strict=True))


def _segment_payloads(skeleton: SkeletonDigest, index: _SourceIndex, limit: int) -> list[tuple[dict, bool]]:
    source_numbers = {doc.source_id: ordinal for ordinal, doc in enumerate(skeleton.documents, 1)}
    wire = [_row_wire(block_id, index, source_numbers) for block_id in index.sequence]
    schema = DocumentMapCandidate.model_json_schema()
    base = {"producer_version": DOCUMENT_MAP_VERSION, "skeleton_version": SKELETON_VERSION,
            "task_instructions": _MAP_INSTRUCTIONS, "output_contract": schema}
    row_limit = limit - _wire_chars({**base, "task_type": TASK_TYPE}) - 500
    _require(not wire or row_limit > 0, "DOCUMENT_MAP_INPUT_BUDGET_EXCEEDED")
    ranges = _segment_ranges(skeleton, index, wire, row_limit) if wire else []
    result = []
    prior_headings: dict[int, list[str]] = defaultdict(list)
    for segment, (start, end) in enumerate(ranges, 1):
        rows = wire[start:end]
        bounds = []
        for source, group in groupby(rows, key=lambda row: row[0]):
            scoped = list(group)
            bounds.append([source, scoped[0][2], scoped[-1][2]])
        context = [[source, prior_headings[source][-3:]] for source, _, _ in bounds if prior_headings[source]]
        payload = {**base, "segment": segment, "segment_count": len(ranges), "bounds": bounds,
                   "heading_context": context, "rows": rows, "omitted_line_count": 0}
        spent = _wire_chars({**payload, "task_type": TASK_TYPE, "rows": [], "omitted_line_count": len(rows)})
        if _wire_chars({**payload, "task_type": TASK_TYPE}) > limit:
            boundary_ids = {block_id for _, first, last in bounds for block_id in (first, last)}
            priority = {}
            for rank, row in enumerate(rows):
                line = index.blocks[row[2]]
                priority[rank] = (0 if row[2] in boundary_ids else
                                  1 if _zone_role(line) or line.kind in {"table", "image"} or _TOC_LEADER.search(line.text) else
                                  2 if _looks_like_heading(line) or _LETTERS.search(_bare_title(_heading_text(line))) else 3)
            selected = []
            for rank in sorted(priority, key=priority.__getitem__):
                size = _wire_chars(rows[rank]) + 2
                if spent + size <= limit:
                    selected.append(rank)
                    spent += size
                else:
                    _require(priority[rank] != 0, "DOCUMENT_MAP_INPUT_BUDGET_EXCEEDED")
            payload["rows"] = [rows[rank] for rank in sorted(selected)]
            payload["omitted_line_count"] = len(rows) - len(selected)
        for row in rows:
            line = index.blocks[row[2]]
            if _zone_role(line) or _CHAPTER.match(_heading_text(line)):
                prior_headings[row[0]].append(line.text)
        result.append((payload, bool(payload["omitted_line_count"])))
    return result


def _complete_zone_coverage(candidate: DocumentMapCandidate, fallback: DocumentMapCandidate, index: _SourceIndex) -> None:
    by_position = {}
    fallback_by_position = {}
    for zones, lookup in ((candidate.document_zones, by_position), (fallback.document_zones, fallback_by_position)):
        for zone in zones:
            start, end = index.span(zone.start_block_id, zone.end_block_id)
            for position in range(start, end + 1):
                lookup[position] = zone
    complete = []
    for (explicit, _), group in groupby(range(len(index.sequence)),
                                      key=lambda pos: (pos in by_position, (by_position.get(pos) or fallback_by_position[pos]).zone_id)):
        positions = list(group)
        first = positions[0]
        zone = by_position[first] if explicit else fallback_by_position[first]
        start = index.sequence[first]
        complete.append(zone.model_copy(update={
            "zone_id": f"Z-{len(complete) + 1:03d}", "start_block_id": start, "end_block_id": index.sequence[positions[-1]],
            "title": zone.title if start == zone.start_block_id else None,
        }))
    candidate.document_zones = complete
    # Complete ambiguous cross-segment TOC references only with a unique
    # exact title match in the combined frozen source.
    inferred = {entry.toc_block_id: entry for entry in _toc_entries(complete, index)}
    for entry in candidate.toc_entries:
        if entry.target_block_id or entry.toc_block_id not in inferred:
            inferred[entry.toc_block_id] = entry
    candidate.toc_entries = sorted(inferred.values(), key=lambda item: index.order[item.toc_block_id])


def _combine_segments(segments: list[DocumentMapCandidate], fallback: DocumentMapCandidate, index: _SourceIndex) -> DocumentMapCandidate:
    combined = DocumentMapCandidate(schema_version=DOCUMENT_MAP_VERSION, document_zones=[], format_sections=[],
                                    toc_entries=[], table_note_bindings=[], illustration_blocks=[])
    for segment in segments:
        zone_offset, section_offset = len(combined.document_zones), len(combined.format_sections)
        zone_ids = {zone.zone_id: f"seg-zone-{zone_offset + i + 1}" for i, zone in enumerate(segment.document_zones)}
        section_ids = {section.section_key: f"FS-{section_offset + i + 1:03d}" for i, section in enumerate(segment.format_sections)}
        combined.document_zones.extend(zone.model_copy(update={"zone_id": zone_ids[zone.zone_id]}) for zone in segment.document_zones)
        combined.format_sections.extend(section.model_copy(update={"section_key": section_ids[section.section_key],
                                                                 "parent_section_key": section_ids.get(section.parent_section_key)})
                                        for section in segment.format_sections)
        combined.toc_entries.extend(segment.toc_entries)
        combined.table_note_bindings.extend(segment.table_note_bindings)
        combined.illustration_blocks.extend(segment.illustration_blocks)
    _complete_zone_coverage(combined, fallback, index)
    return combined


def _revalidate_output(value: dict, skeleton: SkeletonDigest, index: _SourceIndex) -> DocumentMapV1:
    try:
        result = DocumentMapV1.model_validate(value)
    except ValidationError:
        raise DocumentMapError("DOCUMENT_MAP_CHECKPOINT_SCHEMA_INVALID") from None
    raw = result.model_dump(include=set(DocumentMapCandidate.model_fields), mode="json")
    for item in [*raw["document_zones"], *raw["format_sections"]]:
        item.pop("reading_incomplete")
    checked = _candidate(raw)
    _validate_candidate(checked, index)
    _require(result.projected_segment_count <= result.model_segment_count and
             result.rejected_model_segment_count <= result.model_segment_count, "DOCUMENT_MAP_CHECKPOINT_IDENTITY_INVALID")
    if result.basis == "deterministic_fallback":
        checked = _fallback_candidate(skeleton, index)
    rebuilt = _finalize(checked, skeleton, index, model_segments=result.model_segment_count,
                        projected_segments=result.projected_segment_count,
                        rejected_segments=result.rejected_model_segment_count)
    _require(result == rebuilt, "DOCUMENT_MAP_CHECKPOINT_IDENTITY_INVALID")
    return rebuilt


def verify_document_map(value: dict, parsed: dict, *, footer_block_ids=()) -> DocumentMapV1:
    """Rebuild structure ownership and verify its binding to the frozen N1 document."""
    skeleton = build_skeleton_digest(parsed, footer_block_ids=footer_block_ids)
    return _revalidate_output(value, skeleton, _SourceIndex(skeleton))


def build_document_map(ctx, parsed: dict, *, footer_block_ids=(), call_json=None) -> dict:
    """Run N2.0 as a durable unit, with independently reusable model segments."""
    skeleton = build_skeleton_digest(parsed, footer_block_ids=footer_block_ids)
    index = _SourceIndex(skeleton)
    options = getattr(call_json, "options", {})
    limit = options.get("max_input_chars", _DEFAULT_INPUT_CHARS)
    _require(type(limit) is int and 0 < limit <= 100000, "DOCUMENT_MAP_INPUT_LIMIT_INVALID")
    payloads = _segment_payloads(skeleton, index, limit) if call_json is not None and skeleton.required_reading_complete else []
    skeleton_dump = skeleton.model_dump(mode="json")
    input_identity = {"schema_version": DOCUMENT_MAP_VERSION, "skeleton_sha256": digest(skeleton_dump),
                      "mode": "bounded_model" if call_json is not None else "deterministic_fallback",
                      "segment_request_sha256": [digest(payload) for payload, _ in payloads]}

    def execute():
        ctx.capture("n2-document-skeleton", skeleton_dump)
        _require(not getattr(ctx, "_capture_failed", False), "DIAGNOSTICS_CAPTURE_FAILED")
        fallback = _fallback_candidate(skeleton, index)
        _validate_candidate(fallback, index)
        if not skeleton.required_reading_complete:
            ctx.capture("n2-document-map-incomplete", _finalize(fallback, skeleton, index).model_dump(mode="json"))
            raise DocumentMapError("TENDER_READING_INCOMPLETE")
        segments, projected_count, rejected_count = [], 0, 0
        for payload, projected in payloads:
            unit_id = f"{UNIT_ID}-segment-{payload['segment']:02d}"
            allowed = {row[2] for row in payload["rows"]}

            def validate(value):
                proposal = _candidate(value)
                error_code = None
                try:
                    _validate_candidate(proposal, index, allowed=allowed)
                except DocumentMapError as error:
                    error_code = error.code
                return {"candidate": proposal.model_dump(mode="json"), "rejected_structure_code": error_code}

            def run_segment():
                value = call_json(ctx, TASK_TYPE, unit_id, payload, validate)
                _require(isinstance(value, dict), "DOCUMENT_MAP_SCHEMA_INVALID")
                return validate(value) if "schema_version" in value else value

            segment = ctx.run_unit(unit_id, {"schema_version": DOCUMENT_MAP_VERSION,
                "skeleton_sha256": input_identity["skeleton_sha256"], "request_sha256": digest(payload)}, run_segment)
            _require(isinstance(segment, dict) and "candidate" in segment and segment == validate(segment["candidate"]),
                     "DOCUMENT_MAP_SEGMENT_CHECKPOINT_INVALID")
            segments.append(_candidate(segment["candidate"]))
            projected_count += int(projected)
            if segment["rejected_structure_code"]:
                rejected_count = 1
                ctx.capture("n2-document-map-structure-rejected", {"unit_id": unit_id, "code": segment["rejected_structure_code"]})
                break
        candidate = _combine_segments(segments, fallback, index) if segments and not rejected_count else fallback
        _validate_candidate(candidate, index)
        result = _finalize(candidate, skeleton, index, model_segments=len(segments), projected_segments=projected_count,
                           rejected_segments=rejected_count)
        value = result.model_dump(mode="json")
        ctx.capture("n2-document-map", value)
        return value

    value = ctx.run_unit(UNIT_ID, input_identity, execute)
    result = _revalidate_output(value, skeleton, index)
    _require((result.model_segment_count <= len(payloads) if result.rejected_model_segment_count else
              result.model_segment_count == len(payloads)) and result.projected_segment_count ==
             sum(projected for _, projected in payloads[:result.model_segment_count]), "DOCUMENT_MAP_CHECKPOINT_IDENTITY_INVALID")
    return result.model_dump(mode="json")
