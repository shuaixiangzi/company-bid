"""Live N4 writing contract over the shared provider transport."""
from __future__ import annotations

import re
from typing import Literal

from pydantic import Field, JsonValue, ValidationError

from .models import ProposalContent, WritingTask
from .provider import ChatProposalProvider, ProviderFailure, validate_writing_context
from .writing_prompt import WRITING_COVERAGE_PROMPT, WRITING_COVERAGE_PROMPT_VERSION


_PROOF_TOPICS = {
    "一般诚信评分": re.compile(r"一般(?:行政处罚|违法失信)|(?:诚信|信用)(?:情况|记录|信息|评分)"),
    "业绩评分": re.compile(r"(?:同类|类似|历史|有效)?业绩(?:评分|情况|证明)?"),
    "荣誉评分": re.compile(r"获奖荣誉|荣誉证书|获奖(?:情况|证明)|奖项"),
    "社保证明": re.compile(r"(?:社保|社会保险)(?:证明|记录|信息|缴费)"),
    "资格证照": re.compile(r"营业执照|资质证书|资格证书"),
}
_DELEGATED_QUERY = (r"由(?:采购人|招标人|代理机构|工作人员|评审人员|评标委员会)"
                    r"(?:直接|统一|自行|负责|在[^。；，]{1,18}){0,2}查询")
_PROOF_WAIVER = re.compile(r"(?:无需|无须|不必|不需要)(?:另行|单独)?(?:提供|提交|附上)(?:任何|相关|本项)?(?:证明|材料|凭证)|"
                           r"免(?:于)?(?:交|提交|提供)(?:相关|本项)?(?:证明|材料)|"
                           rf"(?P<delegated_query>{_DELEGATED_QUERY})")
_SUBMIT_PROOF = re.compile(r"(?:另行|单独|应当|需|须|必须|同步|按.{0,18}规定)(?:再|另行)?(?:提供|提交|附上|附带)(?:相关|相应|本项)?(?:证明|材料|凭证)|"
                           r"另(?:行)?附(?:相关|相应|本项)?(?:证明|材料|凭证)")
_SEVERE_LIST = re.compile(r"(?:重大|严重)违法失信|失信被执行人")


def scoring_proof_exemptions(requirements):
    """Derive topic-specific exemptions only from the source requirements of this unit."""
    result = {}
    for requirement in requirements:
        source = requirement.get("text", "")
        for match in _PROOF_WAIVER.finditer(source):
            before = source[max(0, match.start() - 180):match.start()]
            after = source[match.end():match.end() + 35]
            if match.group("delegated_query") and _SUBMIT_PROOF.search(after) and not _PROOF_WAIVER.search(after):
                continue
            topics = [(hit.start(), topic) for topic, pattern in _PROOF_TOPICS.items()
                      for hit in pattern.finditer(before)]
            if not topics:
                topics = [(35 - hit.start(), topic) for topic, pattern in _PROOF_TOPICS.items()
                          for hit in pattern.finditer(after)]
            if topics:
                _, topic = max(topics)
                if topic != "一般诚信评分" or not _SEVERE_LIST.search(before[-50:]):
                    result.setdefault(topic, match[0])
    return result


def reconcile_scoring_proof(proposal, exemptions):
    """Repair conflicting proof instructions without changing requirement or coverage positions."""
    if not exemptions:
        return proposal, []
    revisions = []
    changes = {}
    for field in ("paragraphs", "steps"):
        items = []
        for index, value in enumerate(getattr(proposal, field)):
            parts = re.split(r"([。；;，,])", value)
            for part_index in range(0, len(parts), 2):
                clause = parts[part_index]
                if _PROOF_WAIVER.search(clause) or not _SUBMIT_PROOF.search(clause):
                    continue
                conflicts = [topic for topic in exemptions if _PROOF_TOPICS[topic].search(clause)
                             and (topic != "一般诚信评分" or not _SEVERE_LIST.search(clause))]
                if not conflicts:
                    continue
                revisions.append({"field": field, "index": index, "topics": conflicts})
                parts[part_index] = (
                    f"{'、'.join(conflicts)}的免交事项按招标原文办理，投标人无需另附该项证明"
                    "。其他事项按各自的原文要求办理"
                )
            items.append("".join(parts))
        changes[field] = items
    return (proposal.model_copy(update=changes), revisions) if revisions else (proposal, revisions)


class WritingProposal(ProposalContent):
    coverage_status: Literal["as_provided_for_review", "normalized_for_review", "degraded_for_review", "not_applicable"]
    raw_coverage: JsonValue = None
    removed_blank_indices: dict[Literal["paragraphs", "steps"], list[int]] = Field(
        default_factory=dict, exclude_if=lambda value: not value,
    )


_TECHNICAL_CONTEXT_LABELS = re.compile(
    r"项目概况|工程概况|标段划分|(?:采购|招标|项目|施工|服务|工作|承包|供货|安装)范围|"
    r"工作量|工程量|(?:施工|供货|服务)?工期|(?:交付|服务|实施|施工|供货|合同)期限|"
    r"质量(?:标准|目标|要求)|技术(?:规格|参数|要求|标准|规范)|验收(?:依据|标准|要求)|"
    r"(?:GB(?:/T|/Z)?|JGJ|DL/T|NB/T|JTG|HG/T|SH/T|SY/T|ISO|IEC|ASTM)\s*[-/]?\s*\d{2,}", re.I,
)
_TECHNICAL_PARAMETERS = re.compile(r"\d+(?:\.\d+)?\s*(?:台|套|吨|天|日历天|米|平方米|立方米|mm|MPa|kV|kW|℃|%|m[²³])", re.I)
_COMPANY_DECLARATION = re.compile(r"我公司|本公司|我方已|既有业绩|人员姓名|身份证|证件号码|合同金额|银行账号|开户银行|统一社会信用代码|投标报价")


def tender_context_pool(reading: dict, prepared_sources: dict, requirements=()) -> list[dict]:
    """Index only read, hash-bound technical passages from project inputs."""
    pool = []
    roles = reading.get("manifest", {}).get("source_roles", {})
    parsed_tender_hashes = set()
    for doc in reading.get("parsed", {}).get("documents", []):
        source = prepared_sources.get(doc["source_id"])
        role = roles.get(doc["source_id"])
        if (role not in {"tender", "project_supplement"} or doc.get("role") != role or
                source is None or source.sha256 != doc.get("sha256")):
            continue
        if role == "tender":
            parsed_tender_hashes.add(source.sha256)
        for unit in doc["units"]:
            if unit.get("coverage", {}).get("status") != "read":
                continue
            for block in unit["blocks"]:
                if block.get("read_disposition") or block.get("source_id") != source.source_id:
                    continue
                text = block.get("text", "")
                # Preserve whole source lines or native table rows where possible.
                snippets = [text] if len(text) <= 720 else text.splitlines()
                for quote in snippets:
                    if (not quote.strip() or len(quote) > 720 or _COMPANY_DECLARATION.search(quote)
                            or not (_TECHNICAL_CONTEXT_LABELS.search(quote) or _TECHNICAL_PARAMETERS.search(quote))):
                        continue
                    pool.append({"source_id": source.source_id, "locator": block["locator"],
                                 "block_id": block["block_id"], "role": role, "quote": quote})
    for requirement in requirements:
        quote = requirement["text"]
        refs = requirement["source_refs"]
        if (requirement["category"] not in {"technical", "commercial"} or len(refs) != 1 or len(quote) > 720
                or not _TECHNICAL_CONTEXT_LABELS.search(quote) or _COMPANY_DECLARATION.search(quote)):
            continue
        source = prepared_sources[refs[0]]
        if source.kind == "tender" and source.sha256 in parsed_tender_hashes:
            pool.append({"source_id": source.source_id, "locator": source.locator, "role": "tender",
                         "requirement_id": requirement["requirement_id"], "quote": quote})
    return pool


def tender_technical_context(pool: list[dict], task: WritingTask) -> list[dict]:
    from .models import context_digest
    import json

    words = set(re.findall(r"(?=([\u4e00-\u9fff]{3}))", task.title + " ".join(task.must_cover)))

    def relevance(item):
        quote = item["quote"]
        return (min(10, sum(word in quote for word in words)), bool(_TECHNICAL_CONTEXT_LABELS.search(quote)))

    # Project-wide scope and period remain visible even for very narrow units.
    anchors = [item for item in pool if item["role"] == "tender" and re.search(
        r"项目概况|工程概况|招标范围|采购范围|工程量|工作量|工期|服务期限|质量目标", item["quote"])]
    ordered = [*anchors[:3], *sorted(pool, key=relevance, reverse=True)]
    selected, seen = [], set()
    for item in ordered:
        identity = context_digest(item["quote"])
        if identity not in seen and len(json.dumps([*selected, item], ensure_ascii=False)) <= 4000:
            selected.append(item)
            seen.add(identity)
    return selected


def writing_payload(section: dict, requirements: list[dict]) -> dict:
    payload = {"section": {key: value for key, value in section.items() if key != "tender_technical_context"},
               "requirements": requirements}
    if context := section.get("tender_technical_context"):
        payload["tender_technical_context"] = context
    if exemptions := scoring_proof_exemptions(requirements):
        payload["scoring_proof_exemptions"] = exemptions
    if task := section.get("writing_task"):
        count = len(task["must_cover"])
        payload["coverage_contract"] = {
            "must_cover_count": count,
            "valid_item_index_range": [0, count - 1] if count else [],
        }
    return payload


def _coverage_indices(values, index_map: dict[int, int]) -> set[int]:
    if not isinstance(values, list):
        return set()
    return {index_map[index] for index in values if type(index) is int and index in index_map}


def validate_writing_candidate(value: dict, task: WritingTask | None) -> WritingProposal:
    # Ignore the model's auxiliary coverage only while validating the content
    # contract. Unknown top-level keys, including review metadata, remain invalid.
    content = {key: item for key, item in value.items() if key != "coverage"}
    index_maps: dict[str, dict[int, int]] = {}
    removed_blank_indices: dict[str, list[int]] = {}
    for field in ("paragraphs", "steps"):
        parts = content.get(field, [])
        if not isinstance(parts, list) or not all(isinstance(part, str) for part in parts):
            continue
        kept = [(index, part) for index, part in enumerate(parts) if part.strip()]
        index_map = {old_index: new_index for new_index, (old_index, _) in enumerate(kept)}
        index_maps[field] = index_map
        if len(kept) == len(parts):
            continue
        # The optional steps list may arrive empty. A supplied list of only
        # blanks is invalid content and cannot be reduced to that default.
        if not kept:
            raise ValidationError.from_exception_data("ProposalContent", [
                {"type": "too_short", "loc": (field,), "input": [],
                 "ctx": {"field_type": "List", "min_length": 1, "actual_length": 0}},
            ])
        content[field] = [part for _, part in kept]
        removed_blank_indices[field] = [index for index in range(len(parts)) if index not in index_map]
    hoisted_tables: list = []
    if isinstance(content.get("subsections"), list):
        cleaned_subs = []
        for sub in content["subsections"]:
            if not isinstance(sub, dict):
                cleaned_subs.append(sub)
                continue
            item = dict(sub)
            for subfield in ("paragraphs", "steps"):
                vals = item.get(subfield)
                if isinstance(vals, list) and all(isinstance(v, str) for v in vals):
                    item[subfield] = [v for v in vals if v.strip()]
            nested_tables = item.get("proposed_tables")
            if isinstance(nested_tables, list) and all(isinstance(t, dict) for t in nested_tables):
                hoisted_tables.extend(item.pop("proposed_tables"))
            cleaned_subs.append(item)
        content["subsections"] = cleaned_subs
    if hoisted_tables:
        existing_tables = content.get("proposed_tables")
        if existing_tables is None:
            content["proposed_tables"] = hoisted_tables[:6]
        elif isinstance(existing_tables, list):
            content["proposed_tables"] = [*existing_tables, *hoisted_tables][:6]
    if isinstance(content.get("proposed_tables"), list):
        cleaned_tables = []
        for tbl in content["proposed_tables"]:
            if not isinstance(tbl, dict):
                cleaned_tables.append(tbl)
                continue
            item = dict(tbl)
            if item.get("note") is None and "note" in item:
                item["note"] = ""
            if isinstance(item.get("rows"), list):
                item["rows"] = [
                    [str(cell) if isinstance(cell, (int, float)) and not isinstance(cell, bool) else cell for cell in row]
                    if isinstance(row, list) else row
                    for row in item["rows"]
                ]
            cleaned_tables.append(item)
        content["proposed_tables"] = cleaned_tables
    body = ProposalContent.model_validate(content, strict=True)
    original = value.get("coverage")
    if task is None:
        status = "normalized_for_review" if removed_blank_indices else "not_applicable"
        return WritingProposal(**body.model_dump(), coverage_status=status, raw_coverage=original,
                               removed_blank_indices=removed_blank_indices)

    count = len(task.must_cover)
    rows = [row for row in (original if isinstance(original, list) else [])
            if isinstance(row, dict) and type(row.get("item_index")) is int and row["item_index"] >= 0]
    proposed = {row["item_index"] for row in rows}
    # A single source requirement can itself contain a numbered list. The
    # zero-based contiguous expansion cannot name other top-level requirements.
    compound = count == 1 and proposed and min(proposed) == 0 and max(proposed) == len(proposed) - 1
    locations: dict[int, tuple[set[int], set[int]]] = {}
    for row in rows:
        item = 0 if compound else row["item_index"]
        if item >= count:
            continue
        paragraphs, steps = locations.setdefault(item, (set(), set()))
        paragraphs.update(_coverage_indices(row.get("paragraph_indices"), index_maps["paragraphs"]))
        steps.update(_coverage_indices(row.get("step_indices"), index_maps["steps"]))
    coverage = [{"item_index": item, "paragraph_indices": sorted(paragraphs), "step_indices": sorted(steps)}
                for item, (paragraphs, steps) in sorted(locations.items()) if paragraphs or steps]
    if len(coverage) != count:
        status = "degraded_for_review"
    elif removed_blank_indices or coverage != original:
        status = "normalized_for_review"
    else:
        status = "as_provided_for_review"
    return WritingProposal.model_validate({
        **body.model_dump(), "coverage": coverage, "coverage_status": status, "raw_coverage": original,
        "removed_blank_indices": removed_blank_indices,
    })


class WritingProposalProvider(ChatProposalProvider):
    def generate(self, ctx, section: dict, requirements: list[dict]) -> WritingProposal:
        task = validate_writing_context(section, requirements)

        def validate(value):
            return validate_writing_candidate(value, task).model_dump(mode="json")

        unit_id = section.get("section_id")
        try:
            result = self.generate_json(ctx, writing_payload(section, requirements),
                                        unit_id=unit_id, prompt_version=WRITING_COVERAGE_PROMPT_VERSION,
                                        system_prompt=WRITING_COVERAGE_PROMPT, validate=validate, task_type="writing")
        except ProviderFailure as error:
            if (error.error_code != "PROVIDER_SCHEMA_INVALID" or self.config.max_json_syntax_retries != 0
                    or self.config.max_attempts != 1 or ctx.node_key != "N4"
                    or ctx.execution_config.get("writing", {}).get("response_scope") != "business_first"):
                raise
            from .writing_response_capture import revalidate_current_writing_response
            result = revalidate_current_writing_response(ctx, unit_id, validate)
        proposal, revisions = reconcile_scoring_proof(WritingProposal.model_validate(result),
                                                       scoring_proof_exemptions(requirements))
        if revisions:
            ctx.capture("writing-scoring-proof-exemptions", {"revisions": revisions})
        return proposal

