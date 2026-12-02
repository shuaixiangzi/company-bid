"""Independent tender-requirement recall and conservative plan coverage checks."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .document_map import DocumentMapV1
from .grounding import _compact as _compact_with_offsets, match_grounded_span_normalized
from .high_risk_source_scan import (_scoring_rows, completion_business_tables, covers_completion_deadline,
                                    covers_submission, native_evaluation_scope, scan_high_risk_sources)
from .source_item_review import _citation_ranges
from .storage import digest


AUDIT_VERSION = "high-risk-audit-v8"
_COVERAGE_POLICY = "concrete-issue-evidence-v1"
AUDIT_UNIT = "n3-high-risk-audit"
EXTRACT_TASK = "extract_high_risk_checklist"
VERIFY_TASK = "verify_high_risk_equivalence"
MAX_EXTRACT_CALLS = 5
_FALLBACK_PAGE_LIMIT = 25
_DEFAULT_INPUT_LIMIT = 24000
_VERIFY_LIMIT = 12
_RISK_ZONE_ROLES = {"qualification", "evaluation_scoring", "notice_or_bidder_info"}
_EXCLUDED_ZONE_ROLES = {"cover", "toc", "contract_terms", "contract_annex"}
_BID_BUSINESS_TITLE = re.compile(r"商务要求|报价要求|商务条款|投标报价")
_CONTRACT_TEMPLATE_TITLE = re.compile(r"合同文本|合同协议书|合同草案|合同格式|通用合同条款|专用合同条款|合同范本")
_BID_BUSINESS_RISK = re.compile(r"预算(?:金额|限额|价)|最高(?:投标)?限价|控制(?:价|金额)|总价包干|"
                                r"低于[^。；\n]{0,12}成本|(?:无效投标|投标无效|响应无效)|服务期(?:限)?")

RiskType = Literal[
    "disqualification_gate", "qualification_requirement", "scoring_criterion",
    "quotation_or_price_cap", "personnel_or_social_security", "signing_or_authorization",
    "mandatory_certificate_or_screenshot",
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class AuditSourceSelection(_Strict):
    block_id: str = Field(min_length=1)
    row: int | None = Field(default=None, ge=0)
    column: int | None = Field(default=None, ge=0)
    quote: str = Field(min_length=1)


class HighRiskChecklistItem(_Strict):
    risk_type: RiskType
    summary: str = Field(min_length=1, max_length=60)
    source_block_ids: list[str] = Field(min_length=1, max_length=24)
    source_spans: list[AuditSourceSelection] = Field(min_length=1, max_length=48)
    key_constraints: list[str] = Field(max_length=48)


class _SourceChecklistItem(HighRiskChecklistItem):
    risk_type: RiskType | Literal["business_completion_deadline"]


class _Checklist(_Strict):
    items: list[HighRiskChecklistItem]


class _EquivalenceClaim(_Strict):
    audit_item_id: str
    requirement_id: str | None
    confidence: Literal["high", "medium", "low"]
    rationale: str = Field(max_length=120)


class _EquivalenceResponse(_Strict):
    claims: list[_EquivalenceClaim]


class HighRiskAuditError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _require(condition, code):
    if not condition:
        raise HighRiskAuditError(code)


def _strict(model, value):
    try:
        return model.model_validate(value)
    except ValidationError:
        raise HighRiskAuditError("HIGH_RISK_AUDIT_SCHEMA_INVALID") from None


_RISK_TERMS = (
    ("disqualification_gate", re.compile(r"废标|无效(?:投标|响应)|否决|不予(?:受理|评审)|不得参加|拒收")),
    ("quotation_or_price_cap", re.compile(r"最高(?:投标)?限价|(?:报价|投标)上限|控制价|报价(?:金额|不得|超过)|总价不得")),
    ("personnel_or_social_security", re.compile(r"社保|社会保险|养老保险|劳动合同|退休返聘|项目经理|项目负责人|技术负责人|拟派人员")),
    ("signing_or_authorization", re.compile(r"签字|签名|签章|盖章|授权委托|密封|封装|法定代表人")),
    ("mandatory_certificate_or_screenshot", re.compile(r"许可证|证书|营业执照|截图|证件|资质|信用记录")),
    ("qualification_requirement", re.compile(r"资格(?:审查|条件|要求)|业绩|联合体|独立法人|失信|财务报告")),
    ("scoring_criterion", re.compile(r"评分|得分|扣分|加分|[满上限最高]{1,3}\s*\d+\s*分")),
)
_OPERATIVE = re.compile(r"必须|应当|应(?:具备|提供|提交|满足|有)|须|不得|不予|无效|拒收|至少|不低于|不高于|"
                        r"不少于|不超过|加\s*\d|扣\s*\d|得\s*\d|近\s*[一二两三四五六七八九十\d]")
_LITERAL = re.compile(r"(?:[不未无](?:得|予|可|能|满(?:足)?|少于|低于|超过|高于|具有|提供|符合|允许)|"
                      r"至少|至多|仅限|同时|或|且|除外|除非|否则|废标|否决|无效|"
                      r"(?:[0-9０-９]+(?:[.．,，][0-9０-９]+)*(?:\s*(?:个(?:月|工作日)|工作日|小时|分钟|亿元|万元|"
                      r"年|月|日|时|人|次|份|项|元|分|[%％‰]|级|等))?|"
                      r"[一二两三四五六七八九十百千万]+\s*(?:个月|工作日|小时|万元|年|月|日|人|次|份|项|元|分|级))|"
                      r"项目经理|项目负责人|技术负责人|现场人员|退休返聘|社会保险|社保|劳动合同|法定代表人|"
                      r"营业执照|授权委托书|信用记录|签字|签章|盖章|截图)")
_CLAUSE_BOUNDARY = re.compile(r"[。；;]")
_NUMBERED_RULE = re.compile(r"^\s*(?:[（(][一二三四五六七八九十\d]+[）)]|[一二三四五六七八九十\d]+[.．、])\s*\S")
_MEASURE_UNIT = (r"(?:个工作日|工作日|个月|人民币元|亿元|万元|千元|美元|元|小时|分钟|平方米|立方米|"
                 r"千克|公斤|米|吨|年|月|日|天|周|时|人|次|份|项|分|级|页|条|[%％‰])")
_MEASURE = (rf"(?:[+＋−－-]?\d+(?:[.．,，]\d+)*(?:{_MEASURE_UNIT})?|"
            rf"[零〇一二两三四五六七八九十百千万亿]+{_MEASURE_UNIT})")
_SOURCE_NUMBER = re.compile(rf"{_MEASURE}(?:(?:至|到|[~～〜—–－-]){_MEASURE})?")
SOURCE_REVIEW_PENDING = "source_review_pending"
_INCOMPLETE_SOURCE_REASON = "declared_source_blocks_without_model_quotes"


def _compact(value: str) -> str:
    return _compact_with_offsets(value)[0]


def _index_source(parsed: dict) -> dict[str, dict]:
    _require(parsed.get("coverage", {}).get("required_complete") is not False, "TENDER_READING_INCOMPLETE")
    blocks = {}
    for document in parsed.get("documents", []):
        if document["role"] != "tender":
            continue
        for logical_page, unit in enumerate(document["units"], 1):
            coverage = unit.get("coverage", {})
            _require(coverage.get("status", "read") in {"read", "empty"} and not coverage.get("unread_objects"),
                     "TENDER_READING_INCOMPLETE")
            for raw in unit["blocks"]:
                block_id = raw["block_id"]
                _require(block_id not in blocks and raw["source_id"] == document["source_id"],
                         "HIGH_RISK_AUDIT_SOURCE_INVALID")
                block = {**raw, "page": unit.get("page"), "logical_page": logical_page,
                         "source_sha256": document["sha256"], "ordinal": len(blocks)}
                if block["kind"] == "table":
                    block["text"] = "\n".join("\t".join(row) for row in block["rows"])
                blocks[block_id] = block
    return blocks


def _bid_business_zone(zone, zone_blocks, blocks):
    if zone.zone_role != "contract_terms" or not zone.is_high_risk_audit_scope:
        return False
    title = _compact(zone.title or blocks[zone.start_block_id].get("text", "").split("\n", 1)[0])
    if _CONTRACT_TEMPLATE_TITLE.search(title):
        return False
    return bool(_BID_BUSINESS_TITLE.search(title) or len(zone_blocks) <= 60 and any(
        _BID_BUSINESS_RISK.search(_compact(blocks[key].get("text", ""))) for key in zone_blocks))


def _scope(blocks, document_map, *, safe_skips=None, hard_business_scope=None, completion_table_scope=None):
    selected, coverage_roles, excluded = {}, defaultdict(set), set(safe_skips or ())
    if document_map is not None:
        outline = _strict(DocumentMapV1, document_map)
        _require(outline.required_reading_complete, "TENDER_READING_INCOMPLETE")
        ordered = list(blocks)
        illustrated = {image.block_id for image in outline.illustration_blocks}
        excluded.update(illustrated)
        excluded.update(entry.toc_block_id for entry in outline.toc_entries)
        illustration_sections = {section.section_key for section in outline.format_sections
                                 if section.format_role == "illustration_example"}
        excluded.update(assignment.block_id for assignment in outline.format_block_assignments
                        if assignment.section_key in illustration_sections)
        for zone in outline.document_zones:
            _require(not zone.reading_incomplete, "TENDER_READING_INCOMPLETE")
            first, last = blocks.get(zone.start_block_id), blocks.get(zone.end_block_id)
            _require(first is not None and last is not None and first["source_id"] == last["source_id"]
                     and first["ordinal"] <= last["ordinal"], "HIGH_RISK_AUDIT_MAP_SOURCE_INVALID")
            zone_blocks = ordered[first["ordinal"]:last["ordinal"] + 1]
            if zone.zone_role in _EXCLUDED_ZONE_ROLES and not _bid_business_zone(zone, zone_blocks, blocks):
                excluded.update(zone_blocks)
                continue
            if hard_business_scope is not None and zone.zone_role == "technical_spec":
                hard_business_scope.update(block_id for block_id in zone_blocks if block_id not in illustrated)
            if completion_table_scope is not None and zone.zone_role in {"technical_spec", "notice_or_bidder_info", "contract_terms"}:
                completion_table_scope.update(completion_business_tables(blocks, zone_blocks, zone.title))
            if not zone.is_high_risk_audit_scope and zone.zone_role not in _RISK_ZONE_ROLES:
                continue
            for block_id in zone_blocks:
                if block_id not in illustrated and blocks[block_id]["kind"] in {"paragraph", "table"}:
                    selected[block_id] = zone.zone_role
    # Template performance terms stay excluded even on a nearby fallback page.
    for block_id in excluded:
        selected.pop(block_id, None)
    for block_id, role in native_evaluation_scope(blocks, excluded, safe_skips=safe_skips or ()).items():
        if role == "evaluation_scoring" or selected.get(block_id) not in _RISK_ZONE_ROLES:
            selected[block_id] = role
    for block_id, role in selected.items():
        coverage_roles[blocks[block_id]["source_id"]].add(role)
    fallback_sources = {block["source_id"] for block in blocks.values() if not _RISK_ZONE_ROLES <= coverage_roles[block["source_id"]]}
    if fallback_sources:
        hit_pages = {(item["source_id"], item["page"] or item["logical_page"])
                     for block_id, item in blocks.items()
                     if block_id not in excluded and item["source_id"] in fallback_sources
                     and (item["page"] or item["logical_page"]) <= _FALLBACK_PAGE_LIMIT
                     and item["kind"] in {"paragraph", "table"}
                     and any(pattern.search(item.get("text", "")) for _, pattern in _RISK_TERMS)}
        for block_id, item in blocks.items():
            if (block_id not in excluded and item["kind"] in {"paragraph", "table"} and
                    (item["source_id"], item["page"] or item["logical_page"]) in hit_pages):
                selected.setdefault(block_id, "audit_scope_fallback")
    if hard_business_scope is not None:
        hard_business_scope.update(selected)
        hard_business_scope.difference_update(excluded)
    if completion_table_scope is not None:
        completion_table_scope.difference_update(excluded)
        if hard_business_scope is not None:
            completion_table_scope.intersection_update(hard_business_scope)
    return {block_id: selected[block_id] for block_id in blocks if block_id in selected}, bool(fallback_sources), excluded


def _cell_text(block, row, column):
    if block["kind"] == "table":
        _require(row is not None and column is not None and row < len(block["rows"])
                 and column < len(block["rows"][row]), "HIGH_RISK_AUDIT_CELL_INVALID")
        return block["rows"][row][column]
    _require(block["kind"] == "paragraph" and row is None and column is None, "HIGH_RISK_AUDIT_CELL_INVALID")
    return block.get("text", "")


def _interval(text: str, quote: str) -> tuple[int, int]:
    matches = match_grounded_span_normalized(text, quote.strip())
    _require(len(matches) == 1, "HIGH_RISK_AUDIT_QUOTE_NOT_UNIQUE")
    return matches[0].raw_start, matches[0].raw_end


def _clause_span(text, start, stop):
    preceding = max((match.end() for match in _CLAUSE_BOUNDARY.finditer(text, 0, start)), default=0)
    boundary = _CLAUSE_BOUNDARY.search(text, max(start, stop - 1))
    following = boundary.end() if boundary else len(text)
    while preceding < start and text[preceding].isspace():
        preceding += 1
    while following > stop and text[following - 1].isspace():
        following -= 1
    return preceding, following


def _source_parts(item, blocks, allowed, allowed_parts):
    # Authenticate all claimed coordinates before inspecting quote content.
    # A bad quote must not hide a different, out-of-scope selection.
    parts = []
    for selection in item.source_spans:
        _require(selection.block_id in allowed and selection.block_id in blocks, "HIGH_RISK_AUDIT_BLOCK_OUTSIDE_SCOPE")
        block = blocks[selection.block_id]
        text = _cell_text(block, selection.row, selection.column)
        coord = selection.block_id, selection.row, selection.column
        _require(allowed_parts is None or coord in allowed_parts, "HIGH_RISK_AUDIT_PART_OUTSIDE_SCOPE")
        order = (block["ordinal"], -1 if selection.row is None else selection.row,
                 -1 if selection.column is None else selection.column)
        parts.append((selection, block, text, order))
    parts.sort(key=lambda part: part[3])
    return parts


def _locations(parts, *, exact_selection):
    locations_by_position = {}
    for selection, block, text, coordinate_order in parts:
        start, stop = _interval(text, selection.quote)
        clause_start, clause_stop = (start, stop) if exact_selection else _clause_span(text, start, stop)
        position = (*coordinate_order, start, stop)
        locations_by_position[position] = {"block_id": block["block_id"], "source_id": block["source_id"],
                                           "source_sha256": block["source_sha256"], "locator": block["locator"],
                                           "page": block["page"], "row": selection.row, "column": selection.column,
                                           "start_char": start, "end_char": stop, "quote": text[start:stop],
                                           "clause_start_char": clause_start, "clause_end_char": clause_stop,
                                           "clause_quote": text[clause_start:clause_stop]}
    return [locations_by_position[position] for position in sorted(locations_by_position)]


def _ground_item(item: HighRiskChecklistItem, blocks, allowed, allowed_parts=None, *, exact_selection=False):
    parts = _source_parts(item, blocks, allowed, allowed_parts)
    reference_ids = list(dict.fromkeys(selection.block_id for selection, _, _, _ in parts))
    _require(set(reference_ids) == set(item.source_block_ids)
             and len({block["source_id"] for _, block, _, _ in parts}) == 1,
             "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID")

    locations = _locations(parts, exact_selection=exact_selection)
    excerpts = [location["clause_quote"] for location in locations]

    constraints, warnings = [], []
    for index, constraint in enumerate(item.key_constraints):
        # Each excerpt comes from one original paragraph or native cell.
        for text in excerpts:
            matches = match_grounded_span_normalized(text, constraint.strip())
            if matches:
                match = matches[0]
                constraints.append(text[match.raw_start:match.raw_end])
                break
        else:
            warnings.append({"code": "HIGH_RISK_AUDIT_CONSTRAINT_UNGROUNDED",
                             "constraint_index": index, "candidate_constraint": constraint})

    for text in excerpts:
        compact, offsets = _compact_with_offsets(text)
        constraints.extend(text[offsets[m.start()]:offsets[m.end() - 1] + 1] for m in _LITERAL.finditer(compact))

    proof = [[row["block_id"], row["row"], row["column"], row["clause_start_char"], row["clause_end_char"]]
             for row in locations]
    identity = "AUD-" + digest([item.risk_type, proof])[:24]
    return {"audit_item_id": identity, "risk_type": item.risk_type,
            "summary": " ".join(excerpts[0].split())[:60], "proposed_summary": item.summary,
            "source_block_ids": reference_ids, "locations": locations,
            "key_constraints": list(dict.fromkeys(constraints))}, warnings


def _numeric_spans(text):
    compact, offsets = _compact_with_offsets(text)
    return [(offsets[match.start()], offsets[match.end() - 1] + 1, match[0]) for match in _SOURCE_NUMBER.finditer(compact)]


def _includes_whole_numbers(spans, start, stop):
    return all(right <= start or left >= stop or (start <= left and right <= stop) for left, right, _ in spans)


def _incomplete_source_review(item, blocks, allowed, allowed_parts):
    """Retain quoted evidence and the unquoted packet context for human review."""
    parts = _source_parts(item, blocks, allowed, allowed_parts)
    quoted = {selection.block_id for selection, _, _, _ in parts}
    declared = set(item.source_block_ids)
    if not quoted < declared:
        return None

    missing = declared - quoted
    packet_blocks = {block_id for block_id, _, _ in allowed_parts}
    _require(missing <= blocks.keys() and missing <= set(allowed), "HIGH_RISK_AUDIT_BLOCK_OUTSIDE_SCOPE")
    _require(missing <= packet_blocks, "HIGH_RISK_AUDIT_PART_OUTSIDE_SCOPE")
    invalid = "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"
    _require(len(declared) == len(item.source_block_ids)
             and len({blocks[block_id]["source_id"] for block_id in declared}) == 1, invalid)
    locations = _locations(parts, exact_selection=True)
    _require(len(locations) == len(parts), invalid)
    for location in locations:
        raw = _cell_text(blocks[location["block_id"]], location["row"], location["column"])
        _require(_includes_whole_numbers(_numeric_spans(raw), location["start_char"], location["end_char"]), invalid)
        location["source_basis"] = "validated_model_quote"

    # The original coordinates are already in the exact batch. Provide their
    # text as independently located context, without changing the proposal's spans.
    for block_id, row, column in allowed_parts:
        if block_id not in missing:
            continue
        block = blocks[block_id]
        raw = _cell_text(block, row, column)
        _require(bool(raw.strip()), invalid)
        locations.append({"block_id": block_id, "source_id": block["source_id"],
                          "source_sha256": block["source_sha256"], "locator": block["locator"],
                          "page": block["page"], "row": row, "column": column,
                          "start_char": 0, "end_char": len(raw), "quote": raw,
                          "clause_start_char": 0, "clause_end_char": len(raw), "clause_quote": raw,
                          "source_basis": "unquoted_batch_source"})
    locations.sort(key=lambda row: (blocks[row["block_id"]]["ordinal"], row["row"], row["column"], row["start_char"]))
    source_ids = list(dict.fromkeys(location["block_id"] for location in locations))
    proof = [[row[key] for key in ("block_id", "row", "column", "start_char", "end_char", "source_basis")]
             for row in locations]
    review = {"audit_item_id": "AUD-" + digest([item.risk_type, proof])[:24], "risk_type": item.risk_type,
              "summary": " ".join(locations[0]["quote"].split())[:60], "source_id": locations[0]["source_id"],
              "source_block_ids": source_ids, "locations": locations, "key_constraints": [],
              "status": SOURCE_REVIEW_PENDING, "reason": _INCOMPLETE_SOURCE_REASON,
              "requirement_refs": [], "placements": []}
    return {"missing_quote_block_ids": [block_id for block_id in source_ids if block_id in missing], "items": [review]}


def _cross_source_review(item, blocks, allowed, allowed_parts):
    """Prove every part of a mixed-source proposal before creating manual review rows."""
    parts = _source_parts(item, blocks, allowed, allowed_parts)
    invalid = "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"
    _require(allowed_parts is not None, invalid)
    blocks_claimed = set(item.source_block_ids)
    _require(len(blocks_claimed) == len(item.source_block_ids)
             and blocks_claimed == {selection.block_id for selection, _, _, _ in parts}, invalid)
    by_source = defaultdict(list)
    for selection, block, _, _ in parts:
        by_source[block["source_id"]].append(selection)
    if len(by_source) < 2:
        return []

    candidates = []
    grounded_constraints = set()
    source_numbers = set()
    for source_id, selections in by_source.items():
        # Use the legacy single-document check with exact offsets for each original.
        group = item.model_copy(update={"source_block_ids": list(dict.fromkeys(part.block_id for part in selections)),
                                        "source_spans": selections, "key_constraints": []})
        row, _ = _ground_item(group, blocks, allowed, allowed_parts, exact_selection=True)
        _require(len(row["locations"]) == len(selections), invalid)
        quotes = []
        for loc in row["locations"]:
            raw = _cell_text(blocks[loc["block_id"]], loc["row"], loc["column"])
            start, stop = loc["start_char"], loc["end_char"]
            _require(_includes_whole_numbers(_numeric_spans(raw), start, stop), invalid)
            spans = _numeric_spans(loc["quote"])
            source_numbers.update(number for _, _, number in spans)
            quotes.append((loc["quote"], spans))
        for index, supplied in enumerate(item.key_constraints):
            for quote, spans in quotes:
                matches = [match for match in match_grounded_span_normalized(quote, supplied)
                           if _includes_whole_numbers(spans, match.raw_start, match.raw_end)]
                if matches:
                    match = matches[0]
                    row["key_constraints"].append(quote[match.raw_start:match.raw_end])
                    grounded_constraints.add(index)
                    break
        row["key_constraints"] = list(dict.fromkeys(row["key_constraints"]))
        row.pop("proposed_summary")
        row.update(source_id=source_id, status=SOURCE_REVIEW_PENDING, reason="mixed_source_proposal_needs_independent_review",
                   requirement_refs=[], placements=[])
        candidates.append(row)
    _require(len(grounded_constraints) == len(item.key_constraints)
             and {number for _, _, number in _numeric_spans(item.summary)} <= source_numbers, invalid)
    return candidates


def _risk_type(text: str, zone_role: str) -> RiskType | None:
    for kind, pattern in _RISK_TERMS:
        if pattern.search(text):
            return kind
    if zone_role == "qualification" and (_OPERATIVE.search(text) or _NUMBERED_RULE.match(text)):
        return "qualification_requirement"
    if zone_role == "evaluation_scoring" and _OPERATIVE.search(text):
        return "scoring_criterion"
    return None


def _wire_item(kind, block_id, selections):
    return HighRiskChecklistItem(risk_type=kind, summary=" ".join(selections[0].quote.split())[:60],
                                 source_block_ids=[block_id], source_spans=selections, key_constraints=[])


def _fallback_items(blocks, scope):
    for block_id, role in scope.items():
        block = blocks[block_id]
        if block["kind"] == "paragraph":
            text = block.get("text", "").strip()
            kind = _risk_type(text, role)
            if kind is not None and (_OPERATIVE.search(text) or _RISK_TERMS[0][1].search(text)
                                     or role == "qualification" and _NUMBERED_RULE.match(text)):
                yield _wire_item(kind, block_id, [AuditSourceSelection(block_id=block_id, quote=text)])
        elif block["kind"] == "table":
            for row_number, row in enumerate(block["rows"]):
                joined = " ".join(row)
                kind = _risk_type(joined, role)
                if kind is None or not (_OPERATIVE.search(joined) or _RISK_TERMS[0][1].search(joined)):
                    continue
                selections = [AuditSourceSelection(block_id=block_id, row=row_number, column=column, quote=cell)
                              for column, cell in enumerate(row) if cell.strip()]
                if 0 < len(selections) <= 48:
                    yield _wire_item(kind, block_id, selections)


_EXTRACT_INSTRUCTIONS = (
    "独立核对招标文件中会导致废标、关键扣分、资格不符、报价超限或签章/密封错误的条款。"
    "sources 每项为 [原文块ID, 原件ID, 物理页码, 行号或null, 列号或null, 原文]，表格坐标从0开始。"
    "source_spans 选择完全可见的原文单元，分别填写块ID、原文逐字引文和原生表格坐标。"
    "跨块的共同条件、岗位、否定、数字、单位、年限、例外和证书名都需保留并各自引用。"
    "source_block_ids 是引用块按原序去重的列表。key_constraints 仅填写所引单元内逐字出现的约束。"
    "对‘存在下列情形之一’导致无效、废标、否决、视为串通的同级编号清单，逐个子项提取。"
    "评分表每个有独立分值或计分规则的数据行逐行提取，保留本行名称、分值、条件和坐标。"
    "不得将不同编号判据或计分行概括为一条。"
    "示意案例、表头自身、空栏和非当前招标事实不能列为操作要求。"
)
_VERIFY_INSTRUCTIONS = (
    "仅复核给定的疑点与候选原要求是否同一要求，逐项对齐适用主体、条件、数字和单位、否定及例外。"
    "仅在等价明确时返回对应 requirement_id；否则返回 null。不允许补写公司事实或生成替代要求。"
)


def _json_chars(value) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def _coord(location):
    return location["block_id"], location["row"], location["column"]


def _source_rows(blocks, scope):
    for block_id in scope:
        block = blocks[block_id]
        base = [block_id, block["source_id"], block["page"]]
        if block["kind"] == "paragraph" and block.get("text", "").strip():
            yield [*base, None, None, block["text"]]
        elif block["kind"] == "table":
            for row, cells in enumerate(block["rows"]):
                for column, text in enumerate(cells):
                    if text.strip():
                        yield [*base, row, column, text]


def _extraction_payloads(blocks, scope, limit):
    rows = list(_source_rows(blocks, scope))
    base = {"producer_version": AUDIT_VERSION, "task_instructions": _EXTRACT_INSTRUCTIONS,
            "output_contract": _Checklist.model_json_schema()}
    room = limit - _json_chars({**base, "task_type": EXTRACT_TASK, "sources": [], "batch": MAX_EXTRACT_CALLS})
    _require(not rows or room > 0, "HIGH_RISK_AUDIT_INPUT_BUDGET_EXCEEDED")
    packets = []
    packet, spent = [], 0
    # Pack one paragraph or native table row together whenever possible.
    # Explicitly report parts omitted by the global request ceiling.
    groups = []
    for row in rows:
        key = row[0], row[3]
        if groups and groups[-1][0] == key:
            groups[-1][1].append(row)
        else:
            groups.append((key, [row]))
    for _, group in groups:
        size = sum(_json_chars(row) + 2 for row in group)
        if size > room:
            continue
        if spent + size > room:
            packets.append(packet)
            if len(packets) >= MAX_EXTRACT_CALLS:
                packet, spent = [], 0
                break
            packet, spent = [], 0
        packet.extend(group)
        spent += size
    if packet and len(packets) < MAX_EXTRACT_CALLS:
        packets.append(packet)
    included_coords = {(row[0], row[3], row[4]) for packet in packets for row in packet}
    omitted = [{"block_id": row[0], "page": row[2], "row": row[3], "column": row[4]}
               for row in rows if (row[0], row[3], row[4]) not in included_coords]
    return [{**base, "batch": index, "sources": packet} for index, packet in enumerate(packets, 1)], omitted


def _located_items(values, blocks, scope, allowed_parts=None, *, batch=None, rejected=None, warnings=None,
                   cross_source_reviews=None, incomplete_source_reviews=None):
    items = []
    for index, value in enumerate(values):
        reference = {"batch": batch, "candidate_index": index, "risk_type": value.risk_type}
        try:
            item, issues = _ground_item(value, blocks, scope, allowed_parts)
        except HighRiskAuditError as exc:
            if incomplete_source_reviews is not None and exc.code == "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID":
                review = _incomplete_source_review(value, blocks, scope, allowed_parts)
                if review:
                    original = value.model_dump(mode="json")
                    origin = {**reference, "proposal_sha256": digest(original)}
                    [row] = review["items"]
                    row["audit_item_id"] = "AUD-" + digest([SOURCE_REVIEW_PENDING, origin, row["audit_item_id"]])[:24]
                    row["proposal_sha256"] = origin["proposal_sha256"]
                    incomplete_source_reviews.append({**origin, **review, "proposal": original})
                    if warnings is not None:
                        warnings.append({**origin, "code": "HIGH_RISK_AUDIT_DECLARED_SOURCE_UNQUOTED",
                                         "audit_item_ids": [row["audit_item_id"]],
                                         "missing_quote_block_ids": review["missing_quote_block_ids"]})
                    continue
            if cross_source_reviews is not None and exc.code == "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID":
                review_items = _cross_source_review(value, blocks, scope, allowed_parts)
                if review_items:
                    original = value.model_dump(mode="json")
                    origin = {**reference, "proposal_sha256": digest(original)}
                    for row in review_items:
                        row["audit_item_id"] = "AUD-" + digest([SOURCE_REVIEW_PENDING, origin, row["audit_item_id"]])[:24]
                        row["proposal_sha256"] = origin["proposal_sha256"]
                    cross_source_reviews.append({**origin, "proposal": original, "items": review_items})
                    if warnings is not None:
                        warnings.append({**origin, "code": "HIGH_RISK_AUDIT_MIXED_SOURCE_REVIEW_PENDING",
                                         "audit_item_ids": [row["audit_item_id"] for row in review_items]})
                    continue
            if rejected is None or exc.code != "HIGH_RISK_AUDIT_QUOTE_NOT_UNIQUE":
                raise
            rejected.append({**reference, "code": exc.code, "source_coordinates": [
                {"block_id": part.block_id, "row": part.row, "column": part.column} for part in value.source_spans]})
            continue
        items.append(item)
        if warnings is not None:
            warnings.extend({**reference, "audit_item_id": item["audit_item_id"], **issue} for issue in issues)
    return items


def _run_extraction(ctx, call_json, requests, blocks, scope, rejected, warnings, *, cross_source_reviews=None,
                    incomplete_source_reviews=None, concurrency: int = 1):
    def prepare_batch(payload):
        batch = payload["batch"]
        unit_id = f"{AUDIT_UNIT}-extract-{batch:02d}"
        selected = {(row[0], row[3], row[4]) for row in payload["sources"]}

        def validate(value):
            candidate = _strict(_Checklist, value)
            _located_items(candidate.items, blocks, scope, selected, rejected=[],
                           cross_source_reviews=[] if cross_source_reviews is not None else None,
                           incomplete_source_reviews=[] if incomplete_source_reviews is not None else None)
            return candidate.model_dump(mode="json")

        def run(node_ctx):
            return node_ctx.run_unit(
                unit_id,
                {"producer_version": AUDIT_VERSION, "request_sha256": digest(payload)},
                lambda: validate(call_json(node_ctx, EXTRACT_TASK, unit_id, payload, validate)),
            )

        return batch, unit_id, selected, run

    prepared = [prepare_batch(payload) for payload in requests]
    if concurrency >= 2 and len(prepared) >= 2 and callable(getattr(ctx, "run_parallel_units", None)):
        checkpoints = ctx.run_parallel_units([(unit_id, run) for _, unit_id, _, run in prepared], concurrency)
    else:
        checkpoints = [run(ctx) for _, _, _, run in prepared]
    items = []
    for (batch, _, selected, _), checkpoint in zip(prepared, checkpoints, strict=True):
        items.extend(_located_items(_strict(_Checklist, checkpoint).items, blocks, scope, selected,
                                    batch=batch, rejected=rejected, warnings=warnings,
                                    cross_source_reviews=cross_source_reviews,
                                    incomplete_source_reviews=incomplete_source_reviews))
    return items


def _placement_index(plan) -> tuple[dict, dict]:
    prepared = plan.get("prepared", plan)
    by_id = {item["requirement_id"]: item for item in prepared.get("requirements", [])}
    landed = defaultdict(list)

    def record(item, kind, identity, evidence=()):
        for rid in item.get("requirement_refs", item.get("requirement_ids", [])):
            if rid in by_id:
                landed[rid].append({"kind": kind, "placement_id": item[identity],
                                    "section_id": item.get("section_id"),
                                    "evidence": tuple(value for value in evidence if isinstance(value, str) and value.strip())})

    visible = {item["section_id"] for item in prepared.get("sections", [])
               if item.get("render_body", True) and item.get("document_role", "response") == "response"}
    for section in prepared.get("sections", []):
        if section["section_id"] not in visible:
            continue
        refs = section.get("requirement_refs", [])
        if len(refs) == 1 and (section.get("fixed_content") or section.get("fact_refs")):
            record(section, "section", "section_id", (section.get("title"),))
        for task in section.get("writing_tasks", []):
            record({**task, "section_id": section["section_id"]}, "writing_task", "unit_id",
                   (task.get("title"), task.get("objective"), *task.get("must_cover", [])))
    for key, kind, id_key in (("tables", "table", "table_id"), ("attachments", "attachment", "attachment_id"),
                              ("issues", "issue", "issue_id")):
        for item in prepared.get(key, []):
            if item.get("section_id") in visible:
                record(item, kind, id_key, (item.get("title"), item.get("action"), *item.get("columns", [])))
    for item in prepared.get("review_actions", []):
        refs = item.get("requirement_refs", [])
        if len(refs) == 1 and refs[0] in by_id and item.get("instruction") and (
            _compact(item.get("source_requirement", "")) == _compact(by_id[refs[0]]["text"])
        ):
            record(item, "review_action", "action_id")
    for item in plan.get("project_questions", prepared.get("project_questions", [])):
        if item.get("key"):
            record(item, "project_question", "key", tuple(item.get(key) for key in (
                "title", "prompt", "question", "label", "description", "instruction")))
    return by_id, landed


def _citations_index(requirements, blocks):
    required = {}
    by_block = defaultdict(set)
    for requirement in requirements:
        rid = requirement["requirement_id"]
        _require(rid not in required, "HIGH_RISK_AUDIT_REQUIREMENT_ID_DUPLICATE")
        required[rid] = requirement, defaultdict(list)
        if requirement.get("ignored"):
            continue
        for citation in requirement.get("citations", []):
            valid = True
            try:
                block = blocks.get(citation["block_id"])
                ids = citation.get("block_ids") or [citation["block_id"]]
                valid = (block is not None and all(item in blocks and blocks[item]["source_id"] == citation["source_id"]
                                                  for item in ids)
                         and block["locator"] == citation["locator"] and citation["quote"] == requirement["text"])
                ranges = _citation_ranges(citation, blocks) if valid else {}
            except (KeyError, TypeError, IndexError):
                valid, ranges = False, {}
            _require(valid and bool(ranges), "HIGH_RISK_AUDIT_REQUIREMENT_CITATION_INVALID")
            for coord, span in ranges.items():
                by_block[coord[0]].add(rid)
                required[rid][1][coord].append(span)
    return required, by_block


def _located_in(location, ranges):
    start, stop = location["clause_start_char"], location["clause_end_char"]
    for left, right in sorted(ranges.get(_coord(location), [])):
        if left > start:
            break
        start = max(start, right)
        if start >= stop:
            return True
    return False


def _overlaps(location, ranges):
    start, stop = location["clause_start_char"], location["clause_end_char"]
    return any(start < right and left < stop for left, right in ranges.get(_coord(location), []))


def _constraints_in(item, text):
    return all(match_grounded_span_normalized(text, value) for value in item["key_constraints"])


_ROW_RISKS = {"scoring_criterion", "qualification_requirement", "disqualification_gate"}
_GENERIC_ROW_TOPIC = re.compile(r"(?:项目|评审|评分|得分|计分|条件|要求|资料|材料|说明|见原文|"
                                r"商务(?:部分|评分)?|技术(?:部分|评分)?|综合(?:实力|评分)?|"
                                r"评分(?:标准|细则|内容)|评审(?:标准|内容)|表式(?:待核)?|[\d.％%分]+)")
_ISSUE_THRESHOLD = re.compile(
    r"(?:[0-9０-９]+(?:[.．,，][0-9０-９]+)*|[〇零一二两三四五六七八九十百千万]+)"
    r"(?:个工作日|工作日|日历日|个月|小时|分钟|亿元|万元|年|月|日|天|人|次|份|项|元|级|等|分|[%％‰])"
)


def _topic_text(value):
    return re.sub(r"[\W_]+", "", _compact(value))


def _cites_multiple_rows(requirement, ranges, table_ids):
    for citation in requirement.get("citations", []):
        if citation.get("table_row_id"):
            continue
        ids = table_ids.intersection(citation.get("block_ids") or [citation["block_id"]])
        if any(len({row for source, row, _ in ranges if source == block_id and row is not None}) >= 3 for block_id in ids):
            return True
    return False


def _row_placement_terms(item):
    structured = item.get("structured_source", {})
    if structured.get("criterion_terms"):
        values = structured["criterion_terms"]
    else:
        values = [location["clause_quote"] for location in item["locations"] if location["row"] is not None]
    return tuple(dict.fromkeys(topic for value in values if 3 <= len(topic := _topic_text(value)) <= 64
                               and not _GENERIC_ROW_TOPIC.fullmatch(topic)))


def _issue_addresses_item(item, evidence, terms):
    # The issue's source_requirement and diagnostic reason can repeat every
    # clause in a section. Only its title and instructions are actions.
    excerpts = [location["clause_quote"] for location in item["locations"]]
    required = {threshold for quote in excerpts for threshold in _ISSUE_THRESHOLD.findall(_compact(quote))}
    present = {threshold for value in evidence for threshold in _ISSUE_THRESHOLD.findall(_compact(value))}
    if not required <= present:
        return False
    if not terms:
        terms = {topic for value in [*excerpts, *item["key_constraints"]] if len(topic := _topic_text(value)) >= 4
                 and not (_ISSUE_THRESHOLD.fullmatch(_compact(value)) or _GENERIC_ROW_TOPIC.fullmatch(topic))}
    return any(term in _topic_text(value) for value in evidence for term in terms)


def _compatible_placement(item, requirement, placements, *, ranges=None):
    actionable = {"table", "attachment", "issue", "section", "writing_task", "project_question"}
    if requirement.get("category") == "procedure" or requirement.get("response_mode") == "procedure":
        actionable &= {"project_question", "issue"}
    table_ids = {location["block_id"] for location in item["locations"] if location["row"] is not None}
    structured = item.get("structured_source", {})
    independent_scoring_row = structured.get("basis") == "scoring_row"
    gate_term = _topic_text(structured["criterion"]) if structured.get("basis") == "enumerated_gate" else ""
    wide_citation = bool(table_ids and ranges is not None and _cites_multiple_rows(requirement, ranges, table_ids))
    row_topic = bool(table_ids and item["risk_type"] in _ROW_RISKS and (independent_scoring_row or wide_citation))
    terms = (gate_term,) if gate_term else _row_placement_terms(item) if row_topic else ()
    completion_deadline = structured.get("completion_deadline")
    whole_requirement = _topic_text(requirement["text"]) if wide_citation or gate_term else ""
    if gate_term and len(whole_requirement) <= len(gate_term) + 8:
        whole_requirement = ""
    verified = []
    for placement in placements:
        if placement["kind"] not in actionable:
            continue
        evidence = placement.get("evidence", ())
        if item["risk_type"] == "disqualification_gate" and not covers_submission(
            " ".join(location["clause_quote"] for location in item["locations"]), evidence,
        ):
            continue
        if completion_deadline and not covers_completion_deadline(completion_deadline, evidence):
            continue
        if placement["kind"] == "issue" and not _issue_addresses_item(
            item, evidence, terms or (_row_placement_terms(item) if wide_citation else ()),
        ):
            continue
        if row_topic or gate_term:
            normalized_evidence = (_topic_text(value) for value in evidence)
            if not any(value and (not whole_requirement or whole_requirement not in value) and
                       any(term in value for term in terms) for value in normalized_evidence):
                continue
        verified.append({key: value for key, value in placement.items() if key != "evidence"})
    return verified


def _compare(items, indexed, by_block, planned, landed):
    results = []
    for item in items:
        nearby = set().union(*(by_block[block_id] for block_id in item["source_block_ids"]))
        refs = sorted(rid for rid in nearby if any(_overlaps(location, indexed[rid][1]) for location in item["locations"]))
        exact = []
        for rid in refs:
            requirement, ranges = indexed[rid]
            if all(_located_in(location, ranges) for location in item["locations"]) and _constraints_in(item, requirement["text"]):
                exact.append(rid)
        placements = [dict(place, requirement_id=rid) for rid in exact if rid in planned
                      and _compact(indexed[rid][0]["text"]) == _compact(planned[rid]["text"])
                      for place in _compatible_placement(item, indexed[rid][0], landed[rid], ranges=indexed[rid][1])]
        if placements:
            status, reason = "covered", "source_scope_constraints_and_plan_placement"
        elif exact:
            status, reason = "weakly_covered", "source_scope_without_concrete_plan_placement"
        else:
            status, reason = "critical_gap", "source_clause_or_constraint_missing_from_n2"
        results.append({**item, "status": status, "reason": reason, "requirement_refs": exact or refs, "placements": placements})
    return results


def _equivalence_clause(item):
    return _compact("\n".join(location["clause_quote"] for location in item["locations"]))


def _equivalence_candidates(item, indexed, planned, landed):
    full_clause = _equivalence_clause(item)
    required = {_compact(value) for value in item["key_constraints"] if len(_compact(value)) >= 2}
    candidates = []
    for rid, (requirement, ranges) in indexed.items():
        if not ranges or rid not in planned or rid in item["requirement_refs"]:
            continue
        text = _compact(requirement["text"])
        if _compact(planned[rid]["text"]) != text:
            continue
        overlap = sorted(value for value in required if match_grounded_span_normalized(requirement["text"], value))
        risk = _risk_type(text, "")
        if text != full_clause and (risk != item["risk_type"] or not overlap):
            continue
        placements = _compatible_placement(item, requirement, landed[rid], ranges=ranges)
        if placements and not set(item["source_block_ids"]).intersection(key[0] for key in ranges):
            candidates.append({"requirement_id": rid, "requirement": requirement["text"],
                               "matching_constraints": overlap, "placements": placements,
                               "source_block_ids": sorted({key[0] for key in ranges})})
    return sorted(candidates, key=lambda value: (_compact(value["requirement"]) != full_clause,
        -len(value["matching_constraints"]), value["requirement_id"]))[:3]


def _verify(ctx, call_json, results, indexed, planned, landed, limit):
    base = {"producer_version": AUDIT_VERSION, "task_instructions": _VERIFY_INSTRUCTIONS,
            "output_contract": _EquivalenceResponse.model_json_schema(), "items": []}
    allowed = {}
    for item in results:
        if item["status"] == "covered":
            continue
        candidates = _equivalence_candidates(item, indexed, planned, landed)
        if not candidates:
            continue
        row = {"audit_item_id": item["audit_item_id"], "risk_type": item["risk_type"], "key_constraints": item["key_constraints"],
               "source_excerpts": item["locations"], "candidates": candidates}
        if len(allowed) < _VERIFY_LIMIT and _json_chars({**base, "task_type": VERIFY_TASK, "items": [*base["items"], row]}) <= limit:
            base["items"].append(row)
            allowed[item["audit_item_id"]] = {candidate["requirement_id"]: candidate for candidate in candidates}
    if not allowed:
        return False

    def validate(value):
        return _strict(_EquivalenceResponse, value).model_dump(mode="json")

    unit = f"{AUDIT_UNIT}-verify"
    response = ctx.run_unit(unit, {"producer_version": AUDIT_VERSION, "request_sha256": digest(base)},
                            lambda: validate(call_json(ctx, VERIFY_TASK, unit, base, validate)))
    seen = defaultdict(list)
    for claim in _strict(_EquivalenceResponse, response).claims:
        seen[claim.audit_item_id].append(claim)
    for item in results:
        claims = seen[item["audit_item_id"]]
        if len(claims) != 1 or claims[0].confidence != "high":
            continue
        lookup = allowed.get(item["audit_item_id"], {})
        proof = lookup.get(claims[0].requirement_id)
        if proof and _compact(proof["requirement"]) == _equivalence_clause(item) and _constraints_in(item, proof["requirement"]):
            item.update(status="covered_elsewhere", reason="equivalent_frozen_clause_with_concrete_plan_placement",
                        equivalence_proof=proof)
    return True


_ACTION = {
    "disqualification_gate": "逐项比对原文否决条件与标书及递交资料，确认每个前提均有明确处理。",
    "business_completion_deadline": "按原件核对工期响应和进度安排的起算事件、持续期限及完工或验收条件。",
    "qualification_requirement": "核对原件资格条件、对应证明和实际适用范围，确认标书中有明确落点。",
    "scoring_criterion": "按原表逐项核对评分条件、分值和响应位置，处理尚未覆盖的条件。",
    "quotation_or_price_cap": "核对原文限价、计价范围与单位，并核对最终报价表。",
    "personnel_or_social_security": "按岗位、用工方式和时间范围核对拟派人员及相应证明。",
    "signing_or_authorization": "核对签署人、授权、盖章和递交范围，按原件要求办理。",
    "mandatory_certificate_or_screenshot": "核对证件或截图原件、适用范围、有效期及标书中的证明落点。",
}


def _findings(items):
    findings = []
    for item in items:
        if item["status"] not in {"critical_gap", "weakly_covered", SOURCE_REVIEW_PENDING}:
            continue
        structured = item.get("structured_source", {})
        manual = item["status"] == SOURCE_REVIEW_PENDING
        if item["reason"] == _INCOMPLETE_SOURCE_REASON:
            action = "核对原件未被完整引用的条件、例外和处理后果。" + _ACTION[item["risk_type"]]
        elif manual:
            action = "按本原件核对下列引文的适用范围及对应响应。"
        else:
            action = structured.get("action") or _ACTION[item["risk_type"]]
        findings.append({"finding_id": f"G-{len(findings) + 1:03d}", "audit_item_id": item["audit_item_id"],
                         "status": item["status"], "risk_type": item["risk_type"], "reason": item["reason"],
                         "title": structured.get("criterion") or item["summary"],
                         "action": action,
                         "quote": "\n".join(location["clause_quote"] for location in item["locations"]),
                         "locations": item["locations"], "source_block_ids": item["source_block_ids"],
                         "source_refs": [item["source_id"]] if manual else [],
                         "requirement_refs": item["requirement_refs"], "section_ids": [],
                         "key_constraints": item["key_constraints"],
                         **({"proposal_sha256": item["proposal_sha256"]} if manual else {}),
                         **({"structured_source": structured} if structured else {})})
    return findings


def _grounded_source_scan(blocks, scope, indexed, landed, hard_business_scope, completion_table_scope, safe_skips, excluded,
                          rejected, warnings):
    candidates = scan_high_risk_sources(blocks, scope, indexed, landed, hard_business_scope=hard_business_scope,
                                        completion_table_scope=completion_table_scope, safe_skips=safe_skips or (),
                                        source_excluded=excluded)
    for candidate in candidates:
        value = _strict(_SourceChecklistItem, candidate.item)
        basis = candidate.metadata["basis"]
        allowed = hard_business_scope if basis == "hard_business" else scope
        try:
            item, issues = _ground_item(value, blocks, allowed, exact_selection=True)
        except HighRiskAuditError as exc:
            if exc.code != "HIGH_RISK_AUDIT_QUOTE_NOT_UNIQUE":
                raise
            rejected.append({"basis": basis, "code": exc.code, "source_coordinates": [
                {"block_id": part.block_id, "row": part.row, "column": part.column} for part in value.source_spans]})
            continue
        warnings.extend({"basis": basis, "audit_item_id": item["audit_item_id"], **issue} for issue in issues)
        yield {**item, "structured_source": candidate.metadata}


def grounded_native_score_rows(parsed, document_map, *, safe_skips=None):
    """Expose the audit's exact native score selections to technical planning."""
    blocks = _index_source(parsed)
    scope, _, excluded = _scope(blocks, document_map, safe_skips=safe_skips)
    for candidate in _scoring_rows(blocks, scope, set(safe_skips or ()), excluded):
        try:
            item, _ = _ground_item(_strict(_SourceChecklistItem, candidate.item), blocks, scope, exact_selection=True)
        except HighRiskAuditError as exc:
            if exc.code != "HIGH_RISK_AUDIT_QUOTE_NOT_UNIQUE":
                raise
            continue
        yield {**item, "structured_source": candidate.metadata}


def _link_native_score_writing(results, plan, routes):
    prepared = plan.get("prepared", plan)
    sections = {section["section_id"]: section for section in prepared["sections"]}
    requirements = {requirement["requirement_id"]: requirement for requirement in prepared["requirements"]}
    sources = {source["source_id"]: source for source in prepared["sources"]}
    audit_items = {item["audit_item_id"]: item for item in results}
    for route in routes:
        item = audit_items.get(route["audit_item_id"])
        section = sections[route["section_id"]]
        requirement = requirements[route["requirement_id"]]
        rule_quotes = route["rule_quotes"]
        source_ref = route["source_ref"]
        source = sources[source_ref]
        citation = route["citation"]
        _require(item and item.get("structured_source", {}).get("basis") == "scoring_row"
                 and route["locations"] == item["locations"]
                 and rule_quotes and all(quote in [loc["quote"] for loc in item["locations"]] for quote in rule_quotes)
                 and all(loc["block_id"] == citation["block_id"] and loc["source_id"] == citation["source_id"]
                         and loc["source_sha256"] == source["sha256"] and loc["locator"] == citation["locator"]
                         for loc in item["locations"])
                 and source["kind"] == "tender" and source["locator"].startswith(citation["locator"] + ";")
                 and "quote_sha256=" + hashlib.sha256(citation["quote"].encode()).hexdigest() in source["locator"]
                 and source_ref in requirement["source_refs"] and source_ref in section["source_refs"]
                 and section["render_body"] and section["document_role"] == "response",
                 "HIGH_RISK_AUDIT_SCORE_PLAN_SOURCE_INVALID")
        task = next((task for task in section["writing_tasks"] if task["unit_id"] == route["unit_id"]), None)
        _require(task and requirement["requirement_id"] in task["requirement_refs"]
                 and all(quote in task["must_cover"] for quote in rule_quotes),
                 "HIGH_RISK_AUDIT_SCORE_PLAN_TASK_INVALID")
        placement = {"kind": "writing_task", "placement_id": task["unit_id"], "section_id": section["section_id"],
                     "requirement_id": requirement["requirement_id"]}
        if placement not in item["placements"]:
            item["placements"].append(placement)
        if requirement["requirement_id"] not in item["requirement_refs"]:
            item["requirement_refs"].append(requirement["requirement_id"])
        item.update(status="covered", reason="native_score_row_in_technical_writing_plan")


def _merge_source_passes(items, structured):
    unique, by_coordinate = {}, defaultdict(list)
    for item in structured:
        unique.setdefault(item["audit_item_id"], item)
        for location in item["locations"]:
            by_coordinate[_coord(location)].append((item["audit_item_id"], location))

    for item in items:
        identity = item["audit_item_id"]
        matching = None
        for loc in item["locations"]:
            enclosing = {key for key, proof in by_coordinate.get(_coord(loc), ())
                         if loc["start_char"] >= proof["clause_start_char"] and
                         loc["end_char"] <= proof["clause_end_char"]}
            matching = enclosing if matching is None else matching & enclosing
            if not matching:
                break
        if matching:
            # A structured item owns the original row or clause. Only merge a
            # model item when every cited part belongs to that same item.
            for key in sorted(matching):
                candidate = unique[key]
                quotes = [location["clause_quote"] for location in candidate["locations"]]
                if all(any(match_grounded_span_normalized(quote, constraint) for quote in quotes)
                       for constraint in item["key_constraints"]):
                    identity = key
                    break
        if identity in unique:
            unique[identity]["key_constraints"] = list(dict.fromkeys([
                *unique[identity]["key_constraints"], *item["key_constraints"]]))
        else:
            unique[identity] = item
    return unique.values()


def run_high_risk_audit(ctx, parsed, document_map, requirements, plan, *, call_json=None, annotated_items=None, verify=False,
                        safe_skips=None, concurrency: int = 1, native_score_routes=()) -> dict:
    """Audit frozen tender requirements after deriving an independent source checklist."""
    _require(type(concurrency) is int and 1 <= concurrency <= MAX_EXTRACT_CALLS, "HIGH_RISK_AUDIT_CONCURRENCY_INVALID")
    blocks = _index_source(parsed)
    hard_business_scope, completion_table_scope = set(), set()
    scope, scope_fallback, excluded = _scope(blocks, document_map, safe_skips=safe_skips,
                                             hard_business_scope=hard_business_scope, completion_table_scope=completion_table_scope)
    options = getattr(call_json, "options", {})
    raw_limit = options.get("max_input_chars", _DEFAULT_INPUT_LIMIT)
    _require(type(raw_limit) is int and 0 < raw_limit <= 100000, "HIGH_RISK_AUDIT_INPUT_LIMIT_INVALID")
    limit = min(raw_limit, _DEFAULT_INPUT_LIMIT)
    mode = "offline_annotations" if annotated_items is not None else "independent_provider" if call_json else "rule_preview"
    requests, omitted = _extraction_payloads(blocks, scope, limit) if mode == "independent_provider" else ([], [])
    annotations = _strict(_Checklist, {"items": annotated_items}) if annotated_items is not None else None
    input_data = {"producer_version": AUDIT_VERSION, "coverage_policy": _COVERAGE_POLICY, "source_sha256": digest(parsed),
                  "map_sha256": digest(document_map), "requirements_sha256": digest(requirements),
                  "plan_sha256": digest(plan), "mode": mode, "verify": bool(verify and call_json),
                  "scope_sha256": digest([scope, sorted(hard_business_scope), sorted(completion_table_scope),
                                          sorted(excluded), sorted(safe_skips or ())]),
                  "annotation_sha256": digest(annotations.model_dump(mode="json")) if annotations else None,
                  "request_sha256s": [digest(payload) for payload in requests]}
    if native_score_routes:
        input_data["native_score_routes_sha256"] = digest(native_score_routes)

    def execute():
        indexed, by_block = _citations_index(requirements, blocks)
        planned, landed = _placement_index(plan)
        rejected, warnings, cross_source_reviews, incomplete_source_reviews = [], [], [], []
        if annotations is not None:
            items = _located_items(annotations.items, blocks, scope, rejected=rejected, warnings=warnings)
        elif call_json is not None:
            items = _run_extraction(ctx, call_json, requests, blocks, scope, rejected, warnings,
                                    cross_source_reviews=cross_source_reviews,
                                    incomplete_source_reviews=incomplete_source_reviews, concurrency=concurrency)
        else:
            items = _located_items(_fallback_items(blocks, scope), blocks, scope)
        structured = list(_grounded_source_scan(blocks, scope, indexed, landed, hard_business_scope, completion_table_scope,
                                              safe_skips, excluded, rejected, warnings))
        combined = _merge_source_passes(items, structured)
        ordered = sorted(combined, key=lambda item: (blocks[item["source_block_ids"][0]]["ordinal"],
                         item["locations"][0]["row"] or 0, item["locations"][0]["start_char"], item["risk_type"]))
        results = _compare(ordered, indexed, by_block, planned, landed)
        if native_score_routes:
            _link_native_score_writing(results, plan, native_score_routes)
        verified = bool(verify and call_json and _verify(ctx, call_json, results, indexed, planned, landed, limit))
        source_reviews = [*cross_source_reviews, *incomplete_source_reviews]
        results.extend(row for review in source_reviews for row in review["items"])
        findings = _findings(results)
        partial = (mode != "independent_provider" or scope_fallback or bool(omitted or rejected or source_reviews)
                   or not scope or not results)
        report = {"schema_version": AUDIT_VERSION, "status": "ok_with_issues" if findings or warnings or partial else "ok",
                  "scope_status": "partial_scope" if partial else "selected_scope_audited",
                  "semantic_review": "requires_source_review", "basis": mode, "audit_scope_fallback": scope_fallback,
                  "scope_block_ids": list(scope), "omitted_source_parts": omitted,
                  "independent_candidate_count": len(items) + len(source_reviews), "structured_candidate_count": len(structured),
                  "extraction_call_count": len(requests), "equivalence_called": verified,
                  "items": results, "findings": findings, "warnings": warnings, "rejected_candidates": rejected}
        for name, reviews in (("cross_source_reviews", cross_source_reviews),
                              ("incomplete_source_reviews", incomplete_source_reviews)):
            if reviews:
                report[name] = [{key: value for key, value in review.items() if key != "items"} for review in reviews]
        ctx.capture("n3-high-risk-audit-report", report)
        return report

    return ctx.run_unit(AUDIT_UNIT, input_data, execute)
