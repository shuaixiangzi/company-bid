"""Freeze current materials while reusing an independently verified reading and extraction."""
from pathlib import Path

import pytest

from company_bid.extraction import extract_requirements
from company_bid.frozen_source_reuse import CONFIG_KEY, issue_reuse_certificate, validate_reuse_config
from company_bid.models import file_sha256
from company_bid.pipeline import build_executor
from company_bid.planning import verify_extraction_inputs
from company_bid.provider import ProviderFailure
from company_bid.runtime import Executor, NodeSpec
from test_clean_default_chain_isolation import forbid_history
from test_source_selected_citations import block, fixture


@pytest.fixture
def certified_origin(tmp_path):
    manifest, parsed = fixture(tmp_path)
    original = Path(manifest["sources"][0]["path"])
    original.write_text("响应文件须在截止前提交。", encoding="utf-8")
    manifest["sources"][0]["sha256"] = parsed["documents"][0]["sha256"] = file_sha256(original)
    parsed["documents"][0]["format"] = "pdf"
    block(parsed, "B1", "响应文件须在截止前提交。", origin="native")

    def candidate(ctx, task_type, unit_id, request, validate):
        assert task_type == "extract_requirements"
        return validate({
            "window_id": unit_id, "processing_declaration": "processed_not_semantically_accepted",
            "unresolved_block_ids": [], "format_chapters": [], "format_status": "none_verified",
            "requirements": [{"citation": {"block_ids": ["B1"]}, "category": "procedure",
                              "response_mode": "procedure", "format_status": "not_prescribed"}],
        })

    def extract(ctx, value):
        return {**value, "extracted": extract_requirements(ctx, value["parsed"], value["manifest"], candidate, {})}

    workspace = tmp_path / "runtime"
    executor = Executor(workspace, [
        NodeSpec("N1", "frozen-reading-fixture", lambda ctx, value: value),
        NodeSpec("N2", "frozen-extraction-fixture", extract),
    ], {"debug_capture": True})
    run_id = executor.create_run({"manifest": manifest, "parsed": parsed})
    assert executor.execute(run_id)["status"] == "succeeded"
    path = executor.store.run_dir(run_id) / "state.json"
    state_sha256 = file_sha256(path)
    extracted = executor.output(run_id)["extracted"]
    verified = verify_extraction_inputs(extracted, parsed, manifest)
    source_evidence = [{"window_id": row["window_id"]} for row in extracted["window_results"]]
    reference = issue_reuse_certificate(executor.store, run_id, state_sha256, verified, source_evidence)

    company_file = tmp_path / "company.txt"
    company_file.write_text("真实运行由受控库提供公司资料；这是合成样本。", encoding="utf-8")
    manifest["sources"].append({"source_id": "C1", "title": "合成公司资料", "path": str(company_file),
        "sha256": file_sha256(company_file), "locator": "document", "kind": "manual_input",
        "provenance": "synthetic", "synthetic": True})
    manifest["source_roles"]["C1"] = "provenance_only"
    manifest["company"]["source_refs"] = ["C1"]
    return workspace, manifest, reference, path, state_sha256, extracted


def test_current_executor_reuses_frozen_sources_with_refreshed_materials(certified_origin, monkeypatch):
    workspace, manifest, reference, old_state, old_sha, extracted = certified_origin
    forbid_history(monkeypatch)
    executor = build_executor(workspace, {"pipeline": "automatic", "provider": {"mode": "prepared"},
                                          CONFIG_KEY: reference})
    run = executor.create_run({"manifest": manifest})
    state = executor.execute(run, stop_after="N2")
    assert state["status"] == "paused_debug", state.get("error_code")
    assert [n["status"] for n in state["nodes"][:3]] == ["succeeded"] * 3
    assert list(state["nodes"][2]["units"]) == ["document-map"]
    n1, n2 = (executor._checkpoint_data(record) for record in state["nodes"][1:3])
    assert len(n1["manifest"]["sources"]) == 2 and n1["manifest"]["company"]["source_refs"] == ["C1"]
    assert n2["extracted"] == extracted
    assert n2["certified_document_map"]["schema_version"] == "document-map-v1"
    assert n2[CONFIG_KEY]["verified_window_count"] == 1
    assert executor.resume(run)["status"] == "succeeded"
    assert executor.artifact_scope(run) == "standard"
    assert executor.output(run)["files"]["bid_docx"]
    assert file_sha256(old_state) == old_sha
    assert not executor.inspect(run).get("call_budget", {}).get("reservations")


@pytest.mark.parametrize("changed,code", [
    ("tender", "FROZEN_SOURCE_REUSE_SCOPE_MISMATCH"),
    ("new_reading_source", "FROZEN_SOURCE_REUSE_SCOPE_MISMATCH"),
    ("origin_state", "FROZEN_SOURCE_REUSE_ORIGIN_CHANGED"),
])
def test_reuse_stops_before_a_map_when_its_sources_change(certified_origin, changed, code):
    workspace, manifest, reference, old_state, _, _ = certified_origin
    if changed == "tender":
        path = Path(manifest["sources"][0]["path"])
        path.write_text("未经认证的替换招标。", encoding="utf-8")
        manifest["sources"][0]["sha256"] = file_sha256(path)
    elif changed == "new_reading_source":
        manifest["source_roles"]["C1"] = "reference_bid"
    else:
        old_state.write_bytes(old_state.read_bytes() + b"\n")
    executor = build_executor(workspace, {"pipeline": "automatic", "provider": {"mode": "prepared"},
                                          CONFIG_KEY: reference})
    state = executor.execute(executor.create_run({"manifest": manifest}))
    assert state["status"] == "failed" and state["error_code"] == code
    assert state["nodes"][1]["status"] == "failed" and state["nodes"][2]["status"] == "pending"
    assert not state.get("call_budget", {}).get("reservations")


def test_invalid_certificate_path_and_diagnostic_purpose_are_rejected(certified_origin):
    _, _, reference, _, _, _ = certified_origin
    config = {"pipeline": "automatic", "run_purpose": "default_automatic_chain", CONFIG_KEY: reference}
    with pytest.raises(ProviderFailure, match="FROZEN_SOURCE_REUSE_PURPOSE_INVALID"):
        validate_reuse_config({**config, "run_purpose": "legacy_diagnostic_replay"})
    with pytest.raises(ProviderFailure, match="FROZEN_SOURCE_REUSE_INVALID"):
        validate_reuse_config({**config, CONFIG_KEY: {**reference, "path": "../" + reference["path"]}})
