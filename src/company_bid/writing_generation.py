"""Live N4 writing contract over the shared provider transport."""
from __future__ import annotations

from typing import Literal

from pydantic import JsonValue

from .models import ProposalContent, WritingTask
from .provider import ChatProposalProvider, validate_writing_context
from .writing_prompt import WRITING_COVERAGE_PROMPT, WRITING_COVERAGE_PROMPT_VERSION


class WritingProposal(ProposalContent):
    coverage_status: Literal["as_provided_for_review", "normalized_for_review", "degraded_for_review", "not_applicable"]
    raw_coverage: JsonValue = None


def writing_payload(section: dict, requirements: list[dict]) -> dict:
    payload = {"section": section, "requirements": requirements}
    if task := section.get("writing_task"):
        count = len(task["must_cover"])
        payload["coverage_contract"] = {
            "must_cover_count": count,
            "valid_item_index_range": [0, count - 1] if count else [],
        }
    return payload


def _coverage_indices(values, length: int) -> set[int]:
    if not isinstance(values, list):
        return set()
    return {index for index in values if type(index) is int and 0 <= index < length}


def validate_writing_candidate(value: dict, task: WritingTask | None) -> WritingProposal:
    # Ignore the model's auxiliary coverage only while validating the content
    # contract. Unknown top-level keys, including review metadata, remain invalid.
    body = ProposalContent.model_validate({key: item for key, item in value.items() if key != "coverage"})
    original = value.get("coverage")
    if task is None:
        return WritingProposal(**body.model_dump(), coverage_status="not_applicable", raw_coverage=original)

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
        paragraphs.update(_coverage_indices(row.get("paragraph_indices"), len(body.paragraphs)))
        steps.update(_coverage_indices(row.get("step_indices"), len(body.steps)))
    coverage = [{"item_index": item, "paragraph_indices": sorted(paragraphs), "step_indices": sorted(steps)}
                for item, (paragraphs, steps) in sorted(locations.items()) if paragraphs or steps]
    if len(coverage) != count:
        status = "degraded_for_review"
    elif coverage != original:
        status = "normalized_for_review"
    else:
        status = "as_provided_for_review"
    return WritingProposal.model_validate({
        **body.model_dump(), "coverage": coverage, "coverage_status": status, "raw_coverage": original,
    })


class WritingProposalProvider(ChatProposalProvider):
    def generate(self, ctx, section: dict, requirements: list[dict]) -> WritingProposal:
        task = validate_writing_context(section, requirements)

        def validate(value):
            return validate_writing_candidate(value, task).model_dump(mode="json")

        result = self.generate_json(ctx, writing_payload(section, requirements),
                                    unit_id=section.get("section_id"), prompt_version=WRITING_COVERAGE_PROMPT_VERSION,
                                    system_prompt=WRITING_COVERAGE_PROMPT, validate=validate, task_type="writing")
        return WritingProposal.model_validate(result)

