"""One source-bound resolution attempt per formatting or extraction question."""
from __future__ import annotations

from collections import defaultdict
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    finding_id: str
    action: Literal["bind_format_sections", "attach_to_neighbor_section", "mark_covered_by_existing_requirement",
                    "mark_contract_template_blank", "mark_instruction_or_illustration", "unresolved_needs_human"]
    target_ids: list[str] = Field(max_length=3)
    evidence_block_ids: list[str] = Field(max_length=16)
    confidence: Literal["high", "medium", "low"]
    rationale: str = Field(max_length=120)


class ResolutionBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    decisions: list[Decision] = Field(max_length=10)


_BATCH_SIZE = 10
_SECTION_ACTIONS = {"bind_format_sections", "attach_to_neighbor_section", "mark_instruction_or_illustration"}


def _range_by_section(document_map, blocks):
    sections = document_map.get("format_sections", [])
    indexed = defaultdict(list)
    for block in blocks.values():
        indexed[block["source_id"]].append(block)
    result = {}
    membership = {section["section_key"]: set() for section in sections}
    for section in sections:
        start = blocks[section["start_block_id"]]
        end = blocks[section["end_block_id"]]
        keys = membership[section["section_key"]]
        keys.update(block["block_id"] for block in indexed[start["source_id"]]
                    if start["ordinal"] <= block["ordinal"] <= end["ordinal"])
        result[section["section_key"]] = {**section, "title": blocks[section["title_block_id"]]["text"],
                                           "has_table": any(blocks[key]["kind"] == "table" for key in keys)}
    return result, membership


def _verify(decision, finding, source_ids, sections, membership, requirements, blocks):
    evidence = set(decision.evidence_block_ids)
    origins = set(finding["source_block_ids"])
    targets = decision.target_ids
    if (decision.confidence != "high" or decision.action == "unresolved_needs_human" or not evidence or
            not evidence <= source_ids or not evidence.intersection(origins) or len(set(targets)) != len(targets)):
        return False
    if decision.action in _SECTION_ACTIONS:
        if len(targets) != 1 or targets[0] not in sections or not evidence.intersection(membership[targets[0]]):
            return False
        section = sections[targets[0]]
        if section.get("reading_incomplete"):
            return False
        if decision.action == "mark_instruction_or_illustration":
            return section["format_role"] in {"instruction_or_composition", "illustration_example"} and origins <= membership[targets[0]]
        if decision.action == "attach_to_neighbor_section":
            if origins <= membership[targets[0]]:
                return True
            end = blocks[section["end_block_id"]]
            candidates = sorted((blocks[key] for key in origins), key=lambda block: block["ordinal"])
            return (section["format_role"] == "prescribed_letter" and len(candidates) <= 3 and
                    all(block["kind"] == "paragraph" and block["source_id"] == end["source_id"] and
                        block["unit_id"] == end["unit_id"] and block["ordinal"] == end["ordinal"] + offset
                        and block["text"] and not block["text"].lstrip().startswith(("第", "一、", "二、", "三、"))
                        for offset, block in enumerate(candidates, 1)))
        selected = [requirements[ref] for ref in finding["requirement_refs"] if ref in requirements]
        # A similar heading alone is insufficient to bind a requested form.
        if len(selected) != 1:
            return False
        item = selected[0]
        compatible = [key for key, value in sections.items() if
                      value["format_role"] not in {"instruction_or_composition", "illustration_example"}
                      and (item["response_mode"] != "table" or value["has_table"])
                      and not value.get("reading_incomplete")
                      and (value["title"] in item["text"] or item.get("format_title") == value["title"])]
        return compatible == targets
    if decision.action == "mark_covered_by_existing_requirement" and len(targets) == 1:
        requirement = requirements.get(targets[0])
        return bool(requirement and requirement["response_mode"] != "procedure" and finding["quote"].strip()
                    and finding["quote"] in requirement["text"] and origins <= {
                        key for citation in requirement["citations"]
                        for key in citation.get("block_ids") or [citation["block_id"]]})
    # A suggested blank remains for manual review pending a program proof of
    # the clause's scope and which party is expected to provide the value.
    return False


def resolve_format_findings(ctx, findings, document_map, blocks, requirements, *, call_json=None, max_calls=6):
    if type(max_calls) is not int or not 0 <= max_calls <= 6:
        raise ValueError("BOUNDED_RESOLVER_CONFIGURATION_INVALID")
    if not findings or call_json is None or not max_calls:
        return []
    max_chars = getattr(call_json, "options", {}).get("max_input_chars", 24000)
    if type(max_chars) is not int or not 0 < max_chars <= 100000:
        raise ValueError("BOUNDED_RESOLVER_INPUT_LIMIT_INVALID")
    sections, membership = _range_by_section(document_map, blocks)
    requirements = {item["requirement_id"]: item for item in requirements}
    context_by_page = defaultdict(list)
    for block in blocks.values():
        page = block.get("page")
        context_by_page[block["source_id"], page if isinstance(page, int) else block["ordinal"]].append(block)
    results = []
    for offset in range(0, min(len(findings), _BATCH_SIZE * max_calls), _BATCH_SIZE):
        batch = findings[offset:offset + _BATCH_SIZE]
        questions = []
        for item in batch:
            scope = {}
            for key in item["source_block_ids"]:
                block = blocks[key]
                page = block.get("page")
                position = page if isinstance(page, int) else block["ordinal"]
                for nearby in range(max(0, position - 2), position + 3):
                    scope.update((value["block_id"], value) for value in context_by_page[block["source_id"], nearby])
            scope = sorted(scope.values(), key=lambda block: (
                block["block_id"] not in item["source_block_ids"],
                not any(block["block_id"] == section["title_block_id"] for section in sections.values()), block["ordinal"]))
            questions.append({"finding_id": item["finding_id"], "reason": item["reason"], "quote": item["quote"][:800],
                "source_block_ids": item["source_block_ids"],
                "context": [{"block_id": value["block_id"], "locator": value["locator"], "kind": value["kind"],
                             "text": value["text"][:80]} for value in scope[:16]],
                "related_requirements": [{"requirement_id": key, "text": requirements[key]["text"][:300]}
                                         for key in item["requirement_refs"] if key in requirements]})
        name = f"n3-bounded-resolver-{offset // _BATCH_SIZE + 1:02d}"
        payload = {"schema_version": "bounded-resolver-v1", "questions": questions,
            "format_sections": [{key: section[key] for key in ("section_key", "title", "format_role", "title_block_id")}
                                for section in sections.values()],
            "task_instructions": "逐项依据所列原文定位处置，只返回可核对的原始ID。无法证明时标 unresolved_needs_human。",
            "output_contract": ResolutionBatch.model_json_schema()}
        def chars():
            return len(json.dumps({**payload, "task_type": "resolve_format_ambiguity"}, ensure_ascii=False))

        # The allowed evidence is exactly what survives the projection. If a
        # frozen provider limit cannot fit even the projected schema, keep all
        # questions pending without making a doomed external request.
        while chars() > max_chars and any(question["context"] for question in questions):
            max(questions, key=lambda question: len(question["context"]))["context"].pop()
        if chars() > max_chars:
            results.extend({"finding_id": item["finding_id"], "candidate": None, "verified": False,
                            "reason": "bounded_input_does_not_fit"} for item in batch)
            continue
        scopes = {question["finding_id"]: {row["block_id"] for row in question["context"]} for question in questions}

        def execute():
            def validate(value):
                return ResolutionBatch.model_validate(value).model_dump(mode="json")

            value = call_json(ctx, "resolve_format_ambiguity", name, payload, validate)
            decisions = ResolutionBatch.model_validate(value).decisions
            indexed = defaultdict(list)
            for decision in decisions:
                indexed[decision.finding_id].append(decision)
            return {"decisions": [{"finding_id": item["finding_id"], "candidate": candidates[0].model_dump(mode="json") if len(candidates) == 1 else None,
                     "verified": len(candidates) == 1 and _verify(candidates[0], item, scopes[item["finding_id"]],
                                                                   sections, membership, requirements, blocks)}
                    for item in batch for candidates in [indexed[item["finding_id"]]]]}

        results.extend(ctx.run_unit(name, payload, execute)["decisions"])
    return results
