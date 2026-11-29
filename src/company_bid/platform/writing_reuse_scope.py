"""Exact evidence for replaying writing across deterministic plan revisions."""
from __future__ import annotations

import json
import re
from typing import get_args

from ..models import HeadingBlock, PreparedBid, TableBlock, TableSpec
from ..project_constraints import (Operator, TaskProjectConstraints, _citation_matches, _native_view,
                                   validate_project_constraint_task_sources)
from ..provider import ChatConfig, build_json_request, validate_writing_context
from ..storage import digest
from ..table_continuations import build_table_row_catalog
from ..writing_generation import (reconcile_scoring_proof, scoring_proof_exemptions, tender_context_pool,
                                  tender_technical_context, validate_writing_candidate, writing_payload)
from ..writing_prompt import WRITING_COVERAGE_PROMPT


class WritingScopeError(ValueError):
    def __init__(self, evidence):
        self.evidence = evidence
        super().__init__(evidence)


class WritingScopeChanged(WritingScopeError):
    """The frozen writing inputs prove a substantive change."""


def _require(condition, evidence):
    if not condition:
        raise WritingScopeError(evidence)


def _without(value, *keys):
    return {key: item for key, item in value.items() if key not in keys}


def _format_only(binding):
    operators = [item["operator"] for item in binding["unresolved"]]
    return (not binding["constraints"] and sorted(operators) == sorted(get_args(Operator))
            and all(item["detection_status"] == "unsupported" and item["reason"] == "source_format_unsupported"
                    and not item["block_ids"] for item in binding["unresolved"]))


def _background(items):
    # The source, locator, quote, and order continue to govern applicability.
    return [_without(item, "requirement_id") for item in items]


def _requirement_key(item):
    return digest(_without(item, "requirement_id", "evaluation_category"))


def _task_seed(unit):
    task = unit["context"]["writing_task"]
    return digest([_without(task, "unit_id", "title", "must_cover", "requirement_refs"), sorted(task["must_cover"]),
                   sorted(_requirement_key(item) for item in unit["requirements"])])


def _source_heading(current, old, requirement):
    from ..writing_plan import _clean_writing_title

    source = requirement["text"]
    first = re.split(r"[：:\r\n\t]", source.strip(), maxsplit=1)[0]
    return ("\n" in source and bool(first) and old == re.sub(r"\s+", " ", first).rstrip("。；！？")
            and current == _clean_writing_title(source, "技术响应"))


def writing_scope_equivalence(current, old):
    """Return the only legal index rewrite, or explain the changed dependency."""
    now, prior = (unit["context"] for unit in (current, old))
    task, old_task = now["writing_task"], prior["writing_task"]
    _require(_task_seed(current) == _task_seed(old), "writing_task_changed")
    _require(list(map(_requirement_key, current["requirements"])) == list(map(_requirement_key, old["requirements"]))
             and len({_requirement_key(item) for item in current["requirements"]}) == len(current["requirements"]),
             "writing_requirement_mapping")
    requirement_ids = {previous["requirement_id"]: new["requirement_id"]
                       for new, previous in zip(current["requirements"], old["requirements"], strict=True)}
    _require(len(requirement_ids) == len(current["requirements"])
             and set(task["requirement_refs"]) == {requirement_ids.get(ref) for ref in old_task["requirement_refs"]},
             "writing_requirement_mapping")
    for new, previous in zip(current["requirements"], old["requirements"], strict=True):
        a, b = new.get("evaluation_category"), previous.get("evaluation_category")
        _require(a == b or (a == new["category"] == previous["category"] == "technical" and b is None),
                 "writing_scoring_category_changed")
    if now["title"] != prior["title"]:
        _require(len(current["requirements"]) == 1
                 and _source_heading(now["title"], prior["title"], current["requirements"][0]), "writing_heading_changed")
    _require(_background(now.get("tender_technical_context", [])) == _background(prior.get("tender_technical_context", [])),
             "writing_background_changed")
    section_fields = ("section_id", "title", "writing_task", "project_constraints", "tender_technical_context")
    _require(_without(now, *section_fields) == _without(prior, *section_fields), "writing_reference_changed")
    _require(scoring_proof_exemptions(current["requirements"]) == scoring_proof_exemptions(old["requirements"]),
             "writing_scoring_proof_changed")

    ignored = []
    constraints = []
    for unit in (current, old):
        bindings = unit["context"]["project_constraints"]
        ignored.append({item["source_id"] for item in bindings if _format_only(item)})
        constraints.append([_without(item, "binding_id", "binding_sha256", "task_id", "target_requirements")
                            for item in bindings if not _format_only(item)])
    _require(constraints[0] == constraints[1], "writing_project_constraint_changed")
    dependency_fields = ("context", "requirements", "sources", "project_constraint_artifact_refs", "project_constraint_plan_sha256")
    _require(_without(current, *dependency_fields) == _without(old, *dependency_fields), "writing_unit_dependency_changed")
    # Do not drop even an unsupported source when read elsewhere by the task.
    used = set()
    for unit in (current, old):
        context = unit["context"]
        used.update(item["source_id"] for key in ("reference_excerpts", "tender_technical_context")
                    for item in context.get(key, []))
        used.update(ref for item in [*unit["requirements"], *unit["tables"], *context["source_contexts"]]
                    for ref in item["source_refs"])
    scopes = [{item["source_id"]: item["sha256"] for item in unit["sources"]
               if item["source_id"] not in excluded - used} for unit, excluded in zip((current, old), ignored, strict=True)]
    _require(scopes[0] == scopes[1], "writing_unit_sources_changed")

    offsets = list(range(len(task["must_cover"])))
    if task["must_cover"] != old_task["must_cover"]:
        _require(len(set(task["must_cover"])) == len(offsets), "writing_coverage_order_ambiguous")
        offsets = [task["must_cover"].index(text) for text in old_task["must_cover"]]
    return offsets, scopes[0], ignored


def writing_config(unit):
    options = _without(unit["provider"], "mode")
    options.setdefault("max_json_syntax_retries", 1)
    return ChatConfig(**options)


def writing_wire(unit, payload):
    """Bind the complete decoded payload, without reordering historical JSON."""
    content = writing_payload(unit["context"], unit["requirements"])
    actual = json.loads(payload["messages"][1]["content"])
    expected = build_json_request(writing_config(unit), content, WRITING_COVERAGE_PROMPT)
    expected["messages"][1]["content"] = payload["messages"][1]["content"]
    _require(payload == expected and actual == content, "writing_wire_binding")


class FrozenWritingPlan:
    def __init__(self, n1, n2, n3, assembly, config, references):
        _require(n3["prepared"] == assembly["prepared"] and not config.get("project_answer_snapshot"),
                 "writing_plan_checkpoint")
        self.prepared = PreparedBid.model_validate(n3["prepared"])
        self.proposals = n3["proposals"]
        self.details = {item["requirement_id"]: item for item in n2["extracted"]["requirements"]}
        self.constraints = assembly["report"]["project_constraints"]
        self.references = references
        self.provider = config["provider"]
        self.sources = {item.source_id: item for item in self.prepared.sources}
        self.parsed = n1["parsed"]
        self.documents = {item["source_id"]: item for item in n1["parsed"]["documents"]}
        self.requirements = [item.model_dump(mode="json") for item in self.prepared.requirements]
        self.pool = tender_context_pool(n1, self.sources, self.requirements)
        self.sections = {task.unit_id: (plan, task) for plan in self.prepared.sections for task in plan.writing_tasks}

    def bind_unit(self, uid, unit):
        from ..project_constraint_runtime import validate_project_constraint_context
        from ..writing_replay import build_writing_unit_input

        plan, task = self.sections[uid]
        context = unit["context"]
        expected = build_writing_unit_input(self.prepared, plan, task, unit["provider"], None, self.proposals)
        expected["provider"] = self.provider
        expected["project_constraint_artifact_refs"] = self.references
        expected["project_constraint_plan_sha256"] = digest(self.constraints)
        expected["context"]["project_constraints"] = self.constraints["tasks"][uid]
        if background := tender_technical_context(self.pool, task):
            expected["context"]["tender_technical_context"] = background
        source_ids = {item["source_id"] for item in expected["sources"]}
        source_ids.update(item["source_id"] for item in context.get("tender_technical_context", []))
        source_ids.update(item["source_id"] for item in context["project_constraints"])
        expected["sources"] = [{"source_id": item.source_id, "sha256": item.sha256}
                               for item in self.prepared.sources if item.source_id in source_ids]
        _require(expected == unit, "writing_unit_checkpoint")
        validate_writing_context(context, unit["requirements"])
        checks = validate_project_constraint_context(context["writing_task"], context, {"plan": self.constraints})
        for item in context["project_constraints"]:
            binding = TaskProjectConstraints.model_validate(item)
            sets = [value for value in self.constraints["sources"] if value["source_id"] == binding.source_id]
            _require(len(sets) == 1, "writing_project_constraint_source_set")
            validate_project_constraint_task_sources(binding, sets[0], list(self.details.values()))
            if _format_only(item):
                doc = self.documents[binding.source_id]
                _require(doc["role"] == "tender" and doc["format"] != "pdf" and doc["sha256"] == binding.source_sha256,
                         "writing_unsupported_source_unproved")
        return plan, checks

    def prove_score_row(self, citation):
        source = self.sources[citation["source_id"]]
        document, blocks, units = _native_view(self.parsed, source.source_id, source.sha256)
        rows = [row for row in build_table_row_catalog(document, blocks, [])
                if row["table_row_id"] == citation["table_row_id"]]
        unit = units[citation["unit_id"]]
        _require(unit["coverage"]["status"] == "read" and len(rows) == 1
                 and _citation_matches(citation, rows[0], unit["unit_id"]), "writing_scoring_original_row")

    def prove_no_writing_context(self, ignored_sources):
        if (any(item["source_id"] in ignored_sources for item in self.pool) or
                any(requirement["response_mode"] == "writing"
                    and any(citation["source_id"] in ignored_sources for citation in requirement["citations"])
                    for requirement in self.details.values())):
            raise WritingScopeChanged("writing_appendix_has_authoring_context")


def _same_section(current_plan, current_section, old_plan, old_section):
    fields = ("section_id", "title", "kind", "document_role", "level", "render_body", "start_on_new_page", "native_format")
    return (all(getattr(current_section, key) == getattr(old_section, key) for key in fields)
            and current_section.native_format is None and old_section.native_format is None
            and not any((current_section.fact_refs, old_section.fact_refs, current_section.fixed_content,
                         old_section.fixed_content, current_section.table_refs, old_section.table_refs,
                         current_section.attachment_refs, old_section.attachment_refs))
            and current_plan.prepared.style == old_plan.prepared.style)


def _requirement_citations(current, current_plan, old, old_plan, section_title):
    for new, previous in zip(current["requirements"], old["requirements"], strict=True):
        left = current_plan.details[new["requirement_id"]]
        right = old_plan.details[previous["requirement_id"]]
        if left == right and new.get("evaluation_category") == previous.get("evaluation_category"):
            continue
        fields = ("requirement_id", "format_title", "reference_keywords", "citations")
        _require(_without(left, *fields) == _without(right, *fields)
                 and left["format_status"] == right["format_status"] == "not_prescribed"
                 and {left.get("format_title"), right.get("format_title")} <= {None, section_title},
                 "writing_requirement_source_changed")
        old_citations, new_citations = right["citations"], left["citations"]
        _require(len(new_citations) == len(old_citations) == 1
                 and new_citations[0]["basis"] == "frozen_table_rows_tsv_v1"
                 and len(new_citations[0]["table_row_parts"]) == 1
                 and _without(new_citations[0], "label_grounding") == _without(old_citations[0], "label_grounding"),
                 "writing_scoring_source_changed")
        current_plan.prove_score_row(new_citations[0])
        old_plan.prove_score_row(old_citations[0])


def _assembled_blocks(proposal, unit, plan):
    from ..pipeline import _proposal_blocks

    context = unit["context"]
    task = context["writing_task"]
    sources = list(dict.fromkeys([*(item["source_id"] for item in context["reference_excerpts"]),
        *(ref for item in unit["requirements"] for ref in item["source_refs"]),
        *(ref for item in context["source_contexts"] for ref in item["source_refs"]),
        *(item["source_id"] for item in context["project_constraints"]),
        *(item["source_id"] for item in context.get("tender_technical_context", []))]))
    refs = task["requirement_refs"]
    blocks = [HeadingBlock(text=task["title"], level=plan.level + 1, requirement_refs=refs, source_refs=sources)]
    blocks.extend(_proposal_blocks(proposal, plan, task["unit_id"], refs, sources))
    blocks.extend(TableBlock(table=TableSpec.model_validate(item), requirement_refs=refs) for item in unit["tables"])
    return [item.model_dump(mode="json") for item in blocks]


def _original_review(proposal, unit, plan, task, constraint_checks):
    context = unit["context"]
    review = {"unit_id": task.unit_id, "section_id": plan.section_id, "document_role": plan.document_role,
              "title": task.title, "operation": task.operation, "requirement_refs": task.requirement_refs,
              "reference_refs": task.reference_refs, "must_cover": task.must_cover,
              "completion_criteria": task.completion_criteria,
              "coverage": [item.model_dump(mode="json") for item in proposal.coverage],
              "source_context_refs": task.source_context_refs,
              "source_context_proof_hashes": unit["source_context_proof_hashes"],
              "project_constraint_bindings": constraint_checks,
              "project_constraint_source_refs": list(dict.fromkeys(item["source_id"] for item in context["project_constraints"])),
              "context_review_status": "not_checked" if context["source_contexts"] else "not_applicable",
              "semantic_status": "requires_source_review", "coverage_status": proposal.coverage_status,
              "raw_coverage": proposal.raw_coverage}
    if proposal.removed_blank_indices:
        review["removed_blank_indices"] = proposal.removed_blank_indices
    if background := context.get("tender_technical_context"):
        review["tender_technical_context_sha256"] = digest(background)
        review["tender_technical_source_refs"] = list(dict.fromkeys(item["source_id"] for item in background))
    return review


def prove_writing_equivalence(current, current_plan, old, old_plan, old_checkpoint, validation, candidate, offsets, ignored):
    section, _ = current_plan.bind_unit(current["context"]["section_id"], current)
    prior, prior_checks = old_plan.bind_unit(old["context"]["section_id"], old)
    current_plan.prove_no_writing_context(ignored[0] - ignored[1])
    old_plan.prove_no_writing_context(ignored[1] - ignored[0])
    if not _same_section(current_plan, section, old_plan, prior):
        raise WritingScopeChanged("writing_layout_changed")
    _requirement_citations(current, current_plan, old, old_plan, section.title)
    task, old_task = (validate_writing_context(unit["context"], unit["requirements"]) for unit in (current, old))
    original = validate_writing_candidate(candidate, old_task)
    _require(original.model_dump(mode="json") == validation, "writing_origin_candidate_validation")
    original, _ = reconcile_scoring_proof(original, scoring_proof_exemptions(old["requirements"]))
    _require(old_checkpoint == {"blocks": _assembled_blocks(original, old, prior),
                                "review": _original_review(original, old, prior, old_task, prior_checks)},
             "writing_origin_success_output")

    remapped = candidate
    if offsets != list(range(len(offsets))):
        coverage = candidate.get("coverage")
        _require(isinstance(coverage, list) and all(isinstance(item, dict) and type(item.get("item_index")) is int
                 and 0 <= item["item_index"] < len(offsets) for item in coverage), "writing_coverage_remap_invalid")
        remapped = {**candidate, "coverage": [{**item, "item_index": offsets[item["item_index"]]} for item in coverage]}
    rebuilt = validate_writing_candidate(remapped, task)
    rebuilt, _ = reconcile_scoring_proof(rebuilt, scoring_proof_exemptions(current["requirements"]))
    fields = ("coverage", "coverage_status", "raw_coverage")
    _require(_without(original.model_dump(mode="json"), *fields) == _without(rebuilt.model_dump(mode="json"), *fields)
             and {offsets[row.item_index]: (row.paragraph_indices, row.step_indices) for row in original.coverage}
             == {row.item_index: (row.paragraph_indices, row.step_indices) for row in rebuilt.coverage},
             "writing_effective_content_changed")
    return remapped, {"contract": "writing-effective-scope-v1", "coverage_index_map": offsets,
                      "origin_blocks_sha256": digest(old_checkpoint["blocks"]),
                      "current_blocks_sha256": digest(_assembled_blocks(rebuilt, current, section))}
