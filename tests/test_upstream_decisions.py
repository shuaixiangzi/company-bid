"""Source membership and actual planning decisions remain inspectable by ID."""

from company_bid import extraction, planning, project_identity
from test_automatic_pipeline import _exercise_automatic_chain
from test_extraction_window_execution import Context, raw_for, sources
from test_project_identity import fixture as identity_fixture


def _observe(monkeypatch, module):
    rows = []

    def collect(stage, rule, subject, outcome, reason, **details):
        rows.append({"stage": stage, "rule": rule, "subject": subject, "outcome": outcome, "reason": reason, **details})

    monkeypatch.setattr(module, "record_decision", collect)
    if hasattr(module, "decisions_active"):
        monkeypatch.setattr(module, "decisions_active", lambda: True)
    return rows


def test_source_block_with_no_extracted_requirement_is_traceable_by_window_and_location(tmp_path, monkeypatch):
    manifest, parsed, _, _, (_, _, unlinked) = sources(tmp_path)
    rows = _observe(monkeypatch, extraction)

    def call(ctx, task_type, unit_id, request, validate):
        return validate(raw_for(request["window"], ["B1", "B2"]))

    result = extraction.extract_requirements(Context(), parsed, manifest, call, {})
    window_id = result["window_results"][0]["window_id"]
    partition = next(row for row in rows if row["rule"] == "window_source_scope")
    usage = next(row for row in rows if row["rule"] == "window_source_usage")
    merged = next(row for row in rows if row["rule"] == "merged_requirement")
    assert partition["subject"] == usage["subject"] == window_id
    assert next(row["locator"] for row in partition["blocks"] if row["block_id"] == "B3") == unlinked["locator"]
    assert usage["cited_requirement_block_ids"] == ["B1", "B2"]
    assert usage["unlinked_supplied_block_ids"] == ["B3"]
    assert merged["subject"] == result["requirements"][0]["requirement_id"]
    assert merged["sources"][0]["block_ids"] == ["B1", "B2"]
    assert usage["semantic_review"] == "requires_source_review"
    assert unlinked["text"] not in repr(rows)


def test_project_number_candidate_and_input_conflict_keep_source_provenance(monkeypatch):
    parsed, manifest = identity_fixture(("项目编号：无明确编号", "项目编号：TENDER-2026-89"))
    rows = _observe(monkeypatch, project_identity)
    facts, report = project_identity.derive_project_number(
        parsed, manifest, [{"fact_id": "MANUAL", "label": "项目编号", "value": "MANUAL-90", "source_refs": ["M"]}],
        lambda citation: "SCOPE-" + citation["block_id"], degrade=True)
    rejected = next(row for row in rows if row["rule"] == "tender_identity_candidate" and row["outcome"] == "rejected")
    chosen = next(row for row in rows if row["rule"] == "tender_identity_field")
    conflict = next(row for row in rows if row["rule"] == "project_number_existing_fact")
    assert rejected["block_ids"] == ["B0"]
    assert conflict["subject"] == "MANUAL" and conflict["source_refs"] == ["M"]
    assert chosen["reason"] == "unique_native_tender_value_over_conflicting_input"
    assert chosen["source_refs"] == ["SCOPE-B1"] and chosen["fact_id"] == facts[0]["fact_id"]
    assert report["status"] == "fact_conflict"


def test_automatic_plan_links_proof_pending_action_and_source_fact(tmp_path, monkeypatch):
    rows = _observe(monkeypatch, planning)
    _exercise_automatic_chain(tmp_path, monkeypatch, "https://example.invalid/chat", "test", 2500)
    proof = next(row for row in rows if row["rule"] == "planned_proof" and row["subject"] == "LICENSE")
    issue_ids = {row["subject"] for row in rows if row["rule"] == "pending_item"}
    attachment_route = next(row for row in rows if row["rule"] == "requirement_disposition" and
                            row["subject"] in proof["requirement_refs"])
    procedure = next(row for row in rows if row["rule"] == "requirement_disposition" and row.get("action_ids"))
    filled = next(row for row in rows if row["rule"] == "table_cell_disposition" and row.get("fact_id") == "ADDRESS")
    assert "LICENSE" in attachment_route["proof_ids"]
    assert set(attachment_route["issue_ids"]) <= issue_ids and attachment_route["issue_ids"]
    assert proof["source_refs"] == ["A"]
    assert procedure["response_mode"] == "procedure"
    assert filled["source_refs"] == ["F"]
