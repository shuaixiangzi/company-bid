from copy import deepcopy

import pytest

from company_bid.platform.writing_reuse_scope import (FrozenWritingPlan, WritingScopeChanged, WritingScopeError,
                                                    writing_scope_equivalence)


def _unit():
    return {
        "context": {
            "section_id": "write-old", "title": "分别完成复核并交接",
            "writing_task": {"unit_id": "write-old", "title": "分别完成复核并交接", "objective": "写明工序",
                             "must_cover": ["进场复核", "离场交接"], "requirement_refs": ["R-1", "R-2"],
                             "forbidden_fields": ["不得代填实际人名"], "format_status": "not_prescribed"},
            "reference_excerpts": [], "source_contexts": [], "project_constraints": [],
            "tender_technical_context": [{"source_id": "tender", "locator": "line[2]", "quote": "按原件验收"}],
        },
        "requirements": [{"requirement_id": "R-1", "category": "technical", "text": "进场复核", "source_refs": ["tender"]},
                         {"requirement_id": "R-2", "category": "technical", "text": "离场交接", "source_refs": ["tender"]}],
        "sources": [{"source_id": "tender", "sha256": "a" * 64}], "tables": [], "source_context_proof_hashes": [],
        "provider": {"model": "example"}, "proposal": None,
        "project_constraint_artifact_refs": {}, "project_constraint_plan_sha256": "b" * 64,
    }


def _unsupported():
    return {"source_id": "appendix", "constraints": [], "unresolved": [
        {"operator": operator, "detection_status": "unsupported", "reason": "source_format_unsupported", "block_ids": []}
        for operator in ("prohibit_subcontracting", "prohibit_noncritical_deviation")],
    }


def _with_appendix(unit):
    current = deepcopy(unit)
    current["context"]["project_constraints"].append(_unsupported())
    current["sources"].append({"source_id": "appendix", "sha256": "c" * 64})
    current["project_constraint_plan_sha256"] = "d" * 64
    return current


def test_only_unconsumed_unsupported_binding_and_unique_indices_can_change():
    prior = _unit()
    current = _with_appendix(prior)
    current["context"]["section_id"] = "write-current"
    task = current["context"]["writing_task"]
    task["unit_id"] = "write-current"
    task["must_cover"].reverse()
    task["requirement_refs"] = ["R-NEW2", "R-NEW1"]
    for requirement, new_id in zip(current["requirements"], ("R-NEW1", "R-NEW2"), strict=True):
        requirement["requirement_id"] = new_id
    assert writing_scope_equivalence(current, prior) == ([1, 0], {"tender": "a" * 64}, [{"appendix"}, set()])
    assert current["context"]["project_constraints"] == [_unsupported()]


@pytest.mark.parametrize("defect, reason", [
    ("new_background", "writing_background_changed"),
    ("background_source", "writing_background_changed"),
    ("unknown_native_issue", "writing_project_constraint_changed"),
    ("duplicate_detector", "writing_project_constraint_changed"),
    ("genuine_prohibition", "writing_project_constraint_changed"),
    ("reference", "writing_reference_changed"),
    ("requirement_source", "writing_task_changed"),
    ("requirement_category", "writing_task_changed"),
    ("technical_to_commercial_scoring", "writing_scoring_category_changed"),
    ("commercial_to_preliminary_scoring", "writing_scoring_category_changed"),
    ("format", "writing_task_changed"),
    ("forbidden", "writing_task_changed"),
    ("provider", "writing_unit_dependency_changed"),
    ("table", "writing_unit_dependency_changed"),
    ("source_bytes", "writing_unit_sources_changed"),
    ("heading", "writing_heading_changed"),
])
def test_semantic_changes_do_not_reuse_old_writing(defect, reason):
    prior = _unit()
    current = _with_appendix(prior)
    context = current["context"]
    if defect == "new_background":
        context["tender_technical_context"][0]["quote"] = "按另一个技术标准验收"
    if defect == "background_source":
        context["tender_technical_context"][0]["source_id"] = "appendix"
    if defect == "unknown_native_issue":
        context["project_constraints"][0]["unresolved"][0]["block_ids"] = ["row"]
    if defect == "duplicate_detector":
        unresolved = context["project_constraints"][0]["unresolved"]
        unresolved[1] = deepcopy(unresolved[0])
    if defect == "genuine_prohibition":
        context["project_constraints"][0]["constraints"] = [{"instruction": "不得分包"}]
    if defect == "reference":
        context["reference_excerpts"].append({"source_id": "appendix", "quote": "另一方法"})
    if defect == "requirement_source":
        current["requirements"][0]["source_refs"] = ["appendix"]
    if defect == "requirement_category":
        current["requirements"][0]["category"] = "qualification"
    if defect == "technical_to_commercial_scoring":
        prior["requirements"][0]["evaluation_category"] = "technical"
        current["requirements"][0]["evaluation_category"] = "commercial"
    if defect == "commercial_to_preliminary_scoring":
        prior["requirements"][0]["evaluation_category"] = "commercial"
        current["requirements"][0]["evaluation_category"] = "preliminary"
    if defect == "format":
        context["writing_task"]["format_status"] = "prescribed"
    if defect == "forbidden":
        context["writing_task"]["forbidden_fields"].append("不得停工")
    if defect == "provider":
        current["provider"]["model"] = "changed"
    if defect == "table":
        current["tables"] = [{"source_refs": ["appendix"], "rows": [["另一个字段"]]}]
    if defect == "source_bytes":
        current["sources"][0]["sha256"] = "z" * 64
    if defect == "heading":
        context["writing_task"]["title"] = context["title"] = "新增应急调度"
    with pytest.raises(WritingScopeError, match=reason):
        writing_scope_equivalence(current, prior)


def test_duplicate_cover_lines_cannot_be_remapped():
    prior = _unit()
    prior["context"]["writing_task"]["must_cover"] = ["进场复核", "离场交接", "进场复核"]
    current = _with_appendix(prior)
    current["context"]["writing_task"]["must_cover"] = ["离场交接", "进场复核", "进场复核"]
    with pytest.raises(WritingScopeError, match="writing_coverage_order_ambiguous"):
        writing_scope_equivalence(current, prior)


@pytest.mark.parametrize("kind", ["background", "requirement", "fixed_table"])
def test_appendix_with_authoring_material_is_not_diagnostic_only(kind):
    plan = FrozenWritingPlan.__new__(FrozenWritingPlan)
    plan.pool = [{"source_id": "appendix"}] if kind == "background" else []
    plan.details = {"R": {"response_mode": "table" if kind == "fixed_table" else "writing",
                          "citations": [{"source_id": "tender" if kind == "background" else "appendix"}]}}
    if kind == "fixed_table":
        plan.prove_no_writing_context({"appendix"})
    else:
        with pytest.raises(WritingScopeChanged, match="writing_appendix_has_authoring_context"):
            plan.prove_no_writing_context({"appendix"})
