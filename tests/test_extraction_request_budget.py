"""Exercise the N2 provider character budget with frozen synthetic source blocks."""

import copy
import json

import pytest

from company_bid.extraction import (
    PlanningError, _index, _request_input_chars, _validate_normalized_window_result, _windows,
    extraction_window_config, extraction_window_payload, extract_requirements, run_extraction_window,
)
from company_bid.format_review import format_review_findings, unowned_format_groups
from company_bid.planning import verify_extraction_inputs
from company_bid.provider import ChatConfig, ProviderFailure, build_json_request
from test_source_selected_citations import Context, block, fixture, live_candidate, no_call


def _budget(cap, **options):
    return extraction_window_config({"request_max_input_chars": cap, "readable_source_review": True, **options})


def _partition(parsed, manifest, config):
    sources, _, documents = _index(parsed, manifest)
    return _windows(documents, sources, config, manifest=manifest)


def _wire(window, config):
    return {**extraction_window_payload(window, config), "task_type": "extract_requirements"}


def _ids(window):
    return [value["block_id"] for value in window["blocks"]]


def test_optional_complete_chapter_is_removed_before_partitioning_targets(tmp_path):
    manifest, parsed = fixture(tmp_path)
    parsed["documents"][0]["format"] = "pdf"
    block(parsed, "H1", "第一章 投标人须知", origin="native")
    block(parsed, "B", "投标时提交项目履约证明，详见第二章。另请参见第三章。", origin="native")
    for index in range(8):
        block(parsed, f"P{index}", "本段保留独立合同条件。", origin="native")
    block(parsed, "H2", "第二章 证明材料", origin="native", page=2)
    block(parsed, "B2", "须说明取证日期和适用例外。" * 700, origin="native", page=2)
    block(parsed, "H3", "第三章 提交要求", origin="native", page=3)
    block(parsed, "B3", "须在投标截止前提交。", origin="native", page=3)
    initial = extraction_window_config({"window_max_blocks": 1, "readable_source_review": True})
    original = next(window for window in _partition(parsed, manifest, initial)[0] if _ids(window) == ["B"])
    original_packet, small_packet = original["reference_context"]["packets"]
    assert original_packet["chapter_start"]["block_id"] == "H2"
    config = _budget(17_500, window_max_blocks=1)
    windows, ledger = _partition(parsed, manifest, config)
    bounded = next(window for window in windows if _ids(window) == ["B"])
    assert bounded["window_id"] == original["window_id"]
    assert bounded["blocks"] == original["blocks"] and bounded["reference_context"]["packets"] == [small_packet]
    dropped, = bounded["reference_context"]["unavailable"]
    assert dropped["reason"] == "request_input_budget_limit"
    assert dropped["trigger_block_ids"] == ["B"] and dropped["member_count"] == 2
    assert dropped["proof_sha256"] == original_packet["proof_sha256"]
    assert dropped["chapter_start"]["block_id"] == "H2" and "source_text" not in dropped
    assert bounded["context_identity"] != original["context_identity"]
    assert ledger[1]["block_ids"] == ["H2", "B2"]
    assert any(_ids(window) == ["B2"] for window in windows)
    assert _request_input_chars(extraction_window_payload(bounded, config)) <= config["request_max_input_chars"]


def test_split_rebuilds_window_identity_context_and_source_order(tmp_path):
    manifest, parsed = fixture(tmp_path)
    original_ids = [f"B{index}" for index in range(8)]
    for index, identity in enumerate(original_ids):
        block(parsed, identity, ('条件 \\ " 原字\n' * 230) + f"条件{index}。", page=index // 3 + 1)
    initial = extraction_window_config({"window_max_chars": 60_000, "readable_source_review": True})
    legacy_windows, ledger = _partition(parsed, manifest, initial)
    assert len(legacy_windows) == 1
    config = _budget(18_000, window_max_chars=60_000)
    windows, rebuilt_ledger = _partition(parsed, manifest, config)
    assert len(windows) > 1 and ledger == rebuilt_ledger
    assert [identity for window in windows for identity in _ids(window)] == original_ids
    assert [block for window in windows for block in window["blocks"]] == legacy_windows[0]["blocks"]
    assert _partition(parsed, manifest, config) == (windows, rebuilt_ledger)
    assert all(window["window_id"] != legacy_windows[0]["window_id"] for window in windows)
    assert len({window["window_id"] for window in windows}) == len(windows)
    for window in windows:
        sent = _wire(window, config)
        expected_chars = len(json.dumps(sent, ensure_ascii=False))
        assert _request_input_chars(extraction_window_payload(window, config)) == expected_chars
        provider = ChatConfig(endpoint="https://example.invalid", model="synthetic", auth_env="TEST_CAP_KEY",
                              max_input_chars=expected_chars)
        assert json.loads(build_json_request(provider, sent, "")["messages"][-1]["content"]) == sent
        with pytest.raises(ProviderFailure, match="PROVIDER_INPUT_BUDGET_EXCEEDED"):
            build_json_request(ChatConfig(endpoint="https://example.invalid", model="synthetic", auth_env="TEST_CAP_KEY",
                                          max_input_chars=expected_chars - 1), sent, "")
        assert expected_chars <= config["request_max_input_chars"]
        assert not window.get("request_budget_review")
        assert window["unit_ids"] == list(dict.fromkeys(block["unit_id"] for block in window["blocks"]))
        assert not set(_ids(window)) & {item["block_id"] for item in window["adjacent_context"]}
        result = run_extraction_window(None, window, config,
                                       lambda ctx, task, identity, payload, validate:
                                       validate(live_candidate(payload, {"block_ids": [_ids(window)[0]]})))
        _validate_normalized_window_result(result, window)


def test_oversized_original_block_remains_fully_read_and_explicitly_pending(tmp_path):
    manifest, parsed = fixture(tmp_path)
    source_text = "必须逐条核对全部交付标准及例外。\n" * 1300
    block(parsed, "B", source_text)
    ctx = Context()
    ctx.execution_config = {"run_purpose": "default_automatic_chain"}
    extracted = extract_requirements(ctx, parsed, manifest, no_call, {}, request_max_input_chars=12_000)
    assert extracted["coverage"]["units"][0]["block_ids"] == ["B"]
    result, = extracted["window_results"]
    assert result["processing"]["counts"]["supplied"] == 0
    assert result["processing"]["processing_declaration"] == "no_model_call_request_input_budget"
    assert result["raw_model_candidate"] is None and result["validated"]["requirements"] == []
    review, = extracted["unresolved_source_review"]
    assert review["block_id"] == "B" and review["input_budget_reason"] == "request_input_budget_limit"
    assert extracted["status"] == "ok_with_issues"
    proof = verify_extraction_inputs(extracted, parsed, manifest, degrade=True)
    assert proof.blocks["B"]["text"] == source_text
    findings = format_review_findings(extracted["unresolved_source_review"], proof.blocks, [], [], proof.windows)
    assert len(findings) == 1 and findings[0]["quote"] == source_text
    assert findings[0]["input_budget_reason"] == "request_input_budget_limit"
    assert unowned_format_groups(findings, {}, proof.blocks) == []
    altered = copy.deepcopy(extracted)
    altered["window_results"][0]["processing"]["counts"]["request_budget_review"] = 0
    with pytest.raises(PlanningError, match="EXTRACTION_PROCESSING_LEDGER_MISMATCH"):
        verify_extraction_inputs(altered, parsed, manifest, degrade=True)


def test_indivisible_table_uses_one_exact_grid_representation(tmp_path):
    manifest, parsed = fixture(tmp_path)
    rows = [["验收事项", "说明"], ["必须逐项提交", "适用标准及例外。\n" * 1050]]
    block(parsed, "TBL", "", kind="table", rows=rows)
    config = _budget(25_000)
    windows, _ = _partition(parsed, manifest, config)
    window, = windows
    assert window["blocks"][0]["text"] == "\n".join("\t".join(row) for row in rows)
    payload = extraction_window_payload(window, config)
    assert payload["window"]["blocks"][0]["rows"] == rows
    assert "text" not in payload["window"]["blocks"][0]
    assert _request_input_chars(payload) <= 25_000
    result = run_extraction_window(None, window, config, lambda ctx, task, identity, payload, validate:
                                   validate(live_candidate(payload, {"block_ids": ["TBL"]})))
    assert result["validated"]["requirements"][0]["citation"]["quote"] == window["blocks"][0]["text"]


@pytest.mark.parametrize("purpose, mode, expected", [
    ("default_automatic_chain", "chat_completions", 72_000),
    ("default_automatic_chain", "recorded", None),
    ("legacy_diagnostic_replay", "chat_completions", None),
])
def test_default_budget_only_applies_to_live_default_extraction(tmp_path, purpose, mode, expected):
    manifest, parsed = fixture(tmp_path)
    block(parsed, "B", "必须按原件提交巡检记录。")
    ctx = Context()
    ctx.execution_config = {"run_purpose": purpose}
    requests = []

    class Gateway:
        options = {"mode": mode}

        def __call__(self, ctx, task, identity, payload, validate):
            requests.append((self.options.get("max_input_chars"), payload))
            return validate(live_candidate(payload, {"block_ids": ["B"]}))

    gateway = Gateway()
    extracted = extract_requirements(ctx, parsed, manifest, gateway, {})
    assert extracted["window_config"].get("request_max_input_chars") == expected
    assert requests[0][0] == expected
    assert gateway.options == {"mode": mode}
