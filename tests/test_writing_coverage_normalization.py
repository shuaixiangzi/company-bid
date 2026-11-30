"""Regression coverage for the normal paid writing entry point, with offline transports."""

import json

import pytest

from company_bid.provider import ChatConfig
from company_bid.runtime import Executor, NodeSpec
from company_bid.writing_generation import WritingProposalProvider


BODY = {
    "paragraphs": ["核对作业许可。", "记录测点和检查条件。", "发现异常时安排复测。"],
    "steps": ["提交复核记录。"],
}


def claim(item_index, paragraphs=None, steps=None):
    return {"item_index": item_index, "paragraph_indices": paragraphs or [], "step_indices": steps or []}


def run_writer(tmp_path, monkeypatch, must_cover, candidate, *, finish_reason="stop", raw_content=None,
               business_first=False):
    monkeypatch.setenv("WRITING_COVERAGE_TEST_KEY", "writing-coverage-test-token")
    request = []
    content = json.dumps(candidate, ensure_ascii=False) if raw_content is None else raw_content

    def transport(endpoint, payload, secret, timeout):
        request.append(payload)
        return {"choices": [{"finish_reason": finish_reason, "message": {"content": content}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 30, "total_tokens": 42}}

    options = ChatConfig(endpoint="https://offline.invalid/chat/completions", model="offline",
                         auth_env="WRITING_COVERAGE_TEST_KEY", max_attempts=1, max_run_usd=1)
    provider = WritingProposalProvider(options, transport=transport)
    section = {
        "section_id": "WRITE-CHECK",
        "writing_task": {
            "unit_id": "WRITE-CHECK",
            "title": "拟实施检查",
            "objective": "生成可复核的操作记录",
            "must_cover": must_cover,
            "requirement_refs": ["R-CHECK"],
            "forbidden_fields": ["公司身份"],
            "completion_criteria": ["涵盖检查和复核"],
            "operation": "bounded_new_draft",
            "no_reference_reason": "无适用参考",
        },
    }

    def write(ctx, _):
        if business_first:
            return ctx.run_unit(section["section_id"], section,
                                lambda: provider.generate(ctx, section, []).model_dump(mode="json"))
        return provider.generate(ctx, section, []).model_dump(mode="json")

    config = {"debug_capture": True}
    if business_first:
        config["writing"] = {"response_scope": "business_first"}
    executor = Executor(tmp_path, [NodeSpec("N4", "writing-coverage-regression", write)], config)
    run_id = executor.create_run({})
    result = executor.execute(run_id)
    assert len(request) == 1
    return executor, run_id, result, request[0]


@pytest.mark.parametrize("changed,expected", [("extra_closer", "succeeded"), ("truncated", "failed"),
                                              ("invalid_field", "failed")])
def test_business_writer_keeps_the_original_call_and_authenticates_syntax_recovery(tmp_path, monkeypatch, changed, expected):
    entry = {"heading": "检查记录", "paragraphs": ["记录检查范围。"], "steps": ["复核原件。"]}
    candidate = {**BODY, "subsections": [entry], "coverage": [claim(0, [0])]}
    raw = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))
    if changed == "extra_closer":
        raw = raw.replace('"复核原件。"]', '"复核原件。"}]')
    elif changed == "truncated":
        raw = raw[:-4]
    else:
        raw = json.dumps({**candidate, "extra_field": "invalid"})
    executor, run_id, result, _ = run_writer(tmp_path, monkeypatch, ["检查"], candidate,
                                              raw_content=raw, business_first=True)
    assert result["status"] == expected
    events = [json.loads(line) for line in (executor.store.run_dir(run_id) / "events.jsonl").read_bytes().splitlines()]
    assert sum(event["event"] == "call.failed" for event in events) == 1
    assert sum(event["event"] == "candidate.revalidated" for event in events) == (expected == "succeeded")
    if expected == "succeeded":
        output = executor.output(run_id, "N4")
        assert output["subsections"] == [entry]
        assert output["coverage"] == candidate["coverage"]


def assert_body_and_evidence(output, raw_coverage, status):
    assert {key: output[key] for key in BODY} == BODY
    assert output["coverage_status"] == status
    assert output["raw_coverage"] == raw_coverage


def test_compound_must_cover_keeps_all_body_and_folds_subnumber_indices(tmp_path, monkeypatch):
    raw = [claim(0, [0]), claim(1, [1]), claim(2, [2], [0])]
    compound = "1. 核对作业许可。\n2. 记录测点。\n3. 安排异常复测。"
    executor, run_id, result, wire = run_writer(tmp_path, monkeypatch, [compound], {**BODY, "coverage": raw})

    assert result["status"] == "succeeded"
    output = executor.output(run_id)
    assert_body_and_evidence(output, raw, "normalized_for_review")
    assert output["coverage"] == [claim(0, [0, 1, 2], [0])]
    sent = json.loads(wire["messages"][-1]["content"])
    assert sent["section"]["writing_task"]["must_cover"] == [compound]
    assert sent["coverage_contract"] == {"must_cover_count": 1, "valid_item_index_range": [0, 0]}


def test_duplicate_claims_merge_and_out_of_bounds_indices_are_removed(tmp_path, monkeypatch):
    raw = [claim(1, [2, -1], [99]), claim(0, [0, 4], [0, 0]), claim(7, [2]), claim(0, [0, 1])]
    executor, run_id, result, _ = run_writer(tmp_path, monkeypatch, ["检查", "复核"], {**BODY, "coverage": raw})

    assert result["status"] == "succeeded"
    output = executor.output(run_id)
    assert_body_and_evidence(output, raw, "normalized_for_review")
    assert output["coverage"] == [claim(0, [0, 1], [0]), claim(1, [2])]


@pytest.mark.parametrize("coverage_present,raw", [
    (False, None),
    (True, []),
    (True, {"unexpected": "COVERAGE-CANARY-NOT-PUBLIC"}),
])
def test_missing_or_malformed_coverage_keeps_all_body_without_fabricating_links(
        tmp_path, monkeypatch, coverage_present, raw):
    candidate = {**BODY, **({"coverage": raw} if coverage_present else {})}
    executor, run_id, result, _ = run_writer(tmp_path, monkeypatch, ["检查", "复核"], candidate)

    assert result["status"] == "succeeded"
    output = executor.output(run_id)
    assert_body_and_evidence(output, raw, "degraded_for_review")
    assert output["coverage"] == []
    ordinary = (tmp_path / "runs" / run_id / "events.jsonl").read_text(encoding="utf-8")
    assert "COVERAGE-CANARY-NOT-PUBLIC" not in ordinary


def test_unlocatable_claims_do_not_fill_missing_must_cover_item(tmp_path, monkeypatch):
    raw = [claim(0, [0]), claim(1, [50], [30]), {"item_index": "junk"}, "not-an-object"]
    executor, run_id, result, _ = run_writer(tmp_path, monkeypatch, ["检查", "复核"], {**BODY, "coverage": raw})

    assert result["status"] == "succeeded"
    output = executor.output(run_id)
    assert_body_and_evidence(output, raw, "degraded_for_review")
    assert output["coverage"] == [claim(0, [0])]


def test_blank_content_is_removed_and_coverage_uses_original_indices(tmp_path, monkeypatch):
    candidate = {"paragraphs": ["", BODY["paragraphs"][0], "\u3000\t", *BODY["paragraphs"][1:]],
                 "steps": ["\n", BODY["steps"][0], " "]}
    raw = [claim(0, [1, 2, 3]), claim(1, [0, 4], [0, 1, 2])]
    executor, run_id, result, _ = run_writer(tmp_path, monkeypatch, ["检查", "复核"], {**candidate, "coverage": raw})

    assert result["status"] == "succeeded"
    output = executor.output(run_id)
    assert_body_and_evidence(output, raw, "normalized_for_review")
    assert output["coverage"] == [claim(0, [0, 1]), claim(1, [2], [0])]
    assert output["removed_blank_indices"] == {"paragraphs": [0, 2], "steps": [0, 2]}
    attempt = result["nodes"][0]["attempts"][0]
    validated, = [item for item in attempt["captures"] if item["name"].startswith("validation-")]
    assert executor.store.read_json(validated["ref"])["validated_output"] == output


def test_blank_only_claim_degrades_even_when_its_old_index_exists_after_filtering(tmp_path, monkeypatch):
    candidate = {**BODY, "paragraphs": ["", *BODY["paragraphs"], "\t"]}
    raw = [claim(0, [1]), claim(1, [0, 4])]
    executor, run_id, result, _ = run_writer(tmp_path, monkeypatch, ["检查", "复核"], {**candidate, "coverage": raw})

    assert result["status"] == "succeeded"
    output = executor.output(run_id)
    assert_body_and_evidence(output, raw, "degraded_for_review")
    assert output["coverage"] == [claim(0, [0])]
    assert output["removed_blank_indices"] == {"paragraphs": [0, 4]}


@pytest.mark.parametrize("steps", [{}, {"steps": []}])
def test_optional_steps_and_unchanged_validation_capture_keep_the_contract(tmp_path, monkeypatch, steps):
    raw = [claim(0, [0])]
    candidate = {"paragraphs": BODY["paragraphs"], "coverage": raw, **steps}
    executor, run_id, result, _ = run_writer(tmp_path, monkeypatch, ["检查"], candidate)

    assert result["status"] == "succeeded"
    assert executor.output(run_id) == {"paragraphs": BODY["paragraphs"], "steps": [], "coverage": raw,
                                        "coverage_status": "as_provided_for_review", "raw_coverage": raw}


@pytest.mark.parametrize(("candidate", "finish_reason", "raw_content", "error_code"), [
    ({**BODY, "coverage_status": "as_provided_for_review"}, "stop", None, "PROVIDER_SCHEMA_INVALID"),
    ({**BODY, "raw_coverage": []}, "stop", None, "PROVIDER_SCHEMA_INVALID"),
    ({**BODY, "removed_blank_indices": {}}, "stop", None, "PROVIDER_SCHEMA_INVALID"),
    ({**BODY, "facts": ["无来源事实"]}, "stop", None, "PROVIDER_SCHEMA_INVALID"),
    ({**BODY, "paragraphs": []}, "stop", None, "PROVIDER_SCHEMA_INVALID"),
    ({**BODY, "paragraphs": ["   "]}, "stop", None, "PROVIDER_SCHEMA_INVALID"),
    ({**BODY, "paragraphs": "非列表正文"}, "stop", None, "PROVIDER_SCHEMA_INVALID"),
    ({**BODY, "paragraphs": ["", None, "有效正文"]}, "stop", None, "PROVIDER_SCHEMA_INVALID"),
    ({**BODY, "steps": ["\t", "\u3000"]}, "stop", None, "PROVIDER_SCHEMA_INVALID"),
    ({**BODY, "steps": ["", 0, "有效步骤"]}, "stop", None, "PROVIDER_SCHEMA_INVALID"),
    ([BODY], "stop", None, "PROVIDER_SCHEMA_INVALID"),
    (BODY, "stop", '{"paragraphs":', "PROVIDER_SCHEMA_INVALID"),
    (BODY, "length", None, "PROVIDER_TRUNCATED_OR_INCOMPLETE"),
])
def test_true_publication_failures_remain_hard(tmp_path, monkeypatch, candidate, finish_reason, raw_content, error_code):
    _, _, result, _ = run_writer(tmp_path, monkeypatch, ["检查"], candidate,
                                 finish_reason=finish_reason, raw_content=raw_content)
    assert result["status"] == "failed"
    assert result["error_code"] == error_code
    assert result["nodes"][0].get("output_ref") is None


def test_nested_subsection_proposed_tables_are_hoisted_and_strictly_validated(tmp_path, monkeypatch):
    nested_candidate = {
        **BODY,
        "coverage": [claim(0, [0])],
        "subsections": [
            {
                "heading": "工序控制",
                "paragraphs": ["按技术规范逐项落实工序检查。"],
                "steps": ["进场核对"],
                "proposed_tables": [
                    {
                        "title": "质量控制点表",
                        "columns": ["工序", "检查点"],
                        "rows": [["到货检验", "核对铭牌与规格"]],
                        "note": None,
                    }
                ],
            }
        ],
    }
    executor, run_id, result, _ = run_writer(tmp_path, monkeypatch, ["检查"], nested_candidate)
    assert result["status"] == "succeeded"
    out = executor.output(run_id)
    assert len(out["proposed_tables"]) == 1
    assert out["proposed_tables"][0]["title"] == "质量控制点表"
    assert out["proposed_tables"][0]["note"] == ""
    assert "proposed_tables" not in out["subsections"][0]

    # Hoisted tables still enforce anti-fabrication rules; unknown subsection keys still fail closed.
    bad_fact_candidate = {
        **BODY,
        "coverage": [claim(0, [0])],
        "subsections": [
            {
                "heading": "人员表",
                "paragraphs": ["拟设岗位分工。"],
                "proposed_tables": [
                    {
                        "title": "项目成员表",
                        "columns": ["岗位", "姓名"],
                        "rows": [["项目经理", "张三"]],
                    }
                ],
            }
        ],
    }
    _, _, bad_res, _ = run_writer(tmp_path / "bad_fact", monkeypatch, ["检查"], bad_fact_candidate)
    assert bad_res["status"] == "failed" and bad_res["error_code"] == "PROVIDER_SCHEMA_INVALID"

    bad_extra_candidate = {
        **BODY,
        "coverage": [claim(0, [0])],
        "subsections": [{"heading": "子节", "paragraphs": ["正文"], "unexpected": 1}],
    }
    _, _, extra_res, _ = run_writer(tmp_path / "bad_extra", monkeypatch, ["检查"], bad_extra_candidate)
    assert extra_res["status"] == "failed" and extra_res["error_code"] == "PROVIDER_SCHEMA_INVALID"


