"""Resolver output stays advisory until checked against exact frozen sources."""
import pytest

from company_bid.bounded_resolver import canonical_format_title, resolve_format_findings
from company_bid.provider import ProviderFailure
from test_source_selected_citations import Context


def fixture():
    blocks = {key: {"block_id": key, "kind": kind, "text": text, "page": page, "source_id": "T",
                    "ordinal": ordinal, "locator": f"pdf/page[{page}]/line[0]"}
              for ordinal, (key, kind, text, page) in enumerate([
                  ("R", "paragraph", "应提交设备统计表。", 4), ("H", "paragraph", "设备统计表", 5),
                  ("G", "table", "名称\t数量", 5), ("O", "paragraph", "无关合同说明", 10)])}
    mapping = {"format_sections": [{"section_key": "FS-1", "title_block_id": "H", "start_block_id": "H",
        "end_block_id": "G", "format_role": "prescribed_form_table", "reading_incomplete": False}]}
    requirement = {"requirement_id": "REQ", "response_mode": "table", "text": blocks["R"]["text"],
                   "citations": [{"block_id": "R"}]}
    finding = {"finding_id": "F-001", "reason": "required_response_format_unresolved", "source_block_ids": ["R"],
               "quote": blocks["R"]["text"], "requirement_refs": ["REQ"]}
    return blocks, mapping, requirement, finding


@pytest.mark.parametrize("target,evidence,confidence,expected", [
    ("FS-1", ["R", "H"], "high", True), ("OUTSIDE", ["R", "H"], "high", False),
    ("FS-1", ["R", "O"], "high", False), ("FS-1", ["R", "H"], "low", False)])
def test_evidence_must_enter_both_origin_and_target(target, evidence, confidence, expected):
    blocks, mapping, requirement, finding = fixture()
    context = Context()

    def candidate(ctx, task, unit, payload, validate):
        assert task == "resolve_format_ambiguity"
        assert "O" not in {row["block_id"] for row in payload["questions"][0]["context"]}
        return validate({"decisions": [{"finding_id": "F-001", "action": "bind_format_sections",
            "target_ids": [target], "evidence_block_ids": evidence, "confidence": confidence, "rationale": "原题对应"}]})

    result = resolve_format_findings(context, [finding], mapping, blocks, [requirement], call_json=candidate)
    assert result[0]["verified"] is expected
    assert list(context.units) == ["n3-bounded-resolver-01"]


def test_at_most_sixty_questions_and_no_second_call_for_refusal():
    blocks, mapping, requirement, finding = fixture()
    calls = []

    def candidate(ctx, task, unit, payload, validate):
        calls.extend(row["finding_id"] for row in payload["questions"])
        return validate({"decisions": []})

    context = Context()
    items = [{**finding, "finding_id": f"F-{i:03d}"} for i in range(75)]
    result = resolve_format_findings(context, items, mapping, blocks, [requirement], call_json=candidate)
    assert len(context.units) == 6 and len(calls) == len(set(calls)) == len(result) == 60
    assert not any(row["verified"] for row in result)
    assert resolve_format_findings(context, [], mapping, blocks, [], call_json=candidate) == []


def test_transport_failure_stops_without_resolver_retry():
    blocks, mapping, requirement, finding = fixture()
    calls = []

    def candidate(*args):
        calls.append(True)
        raise ProviderFailure("MODEL_TIMEOUT")

    with pytest.raises(ProviderFailure, match="MODEL_TIMEOUT"):
        resolve_format_findings(Context(), [finding], mapping, blocks, [requirement], call_json=candidate)
    assert len(calls) == 1


def test_real_executor_persists_the_batch_as_an_object(tmp_path):
    from company_bid.runtime import Executor, NodeSpec

    blocks, mapping, requirement, finding = fixture()

    def candidate(ctx, task, unit, payload, validate):
        return validate({"decisions": []})

    def run(ctx, value):
        return {"findings": resolve_format_findings(ctx, [finding], mapping, blocks, [requirement], call_json=candidate)}

    executor = Executor(tmp_path, [NodeSpec("N3", "resolver-v1", run)], {})
    rid = executor.create_run({"fixture": True})
    state = executor.execute(rid)
    assert state["status"] == "succeeded"
    assert state["nodes"][0]["units"]["n3-bounded-resolver-01"]["status"] == "succeeded"
    assert executor.output(rid)["findings"] == [{"finding_id": "F-001", "candidate": None, "verified": False}]


@pytest.mark.parametrize("original,canonical", [
    ("第 七 章 设备统计表：", "设备统计表"),
    ("第三部分 《设备统计表（格式自拟）》", "设备统计表"),
    ("（二）授权委托书（自拟格式）", "授权委托书"),
    ("7．5、人员需求资料（2026年版）", "人员需求资料(2026年版)"),
    ("4.3商务偏差表", "商务偏差表"),
    ("附件 2：钢制管道统计表", "钢制管道统计表"),
    ("1.5米设备统计表", "1.5米设备统计表"),
    ("2026 年设备统计表", "2026年设备统计表"),
])
def test_title_canonicalization_changes_only_presentation(original, canonical):
    assert canonical_format_title(original) == canonical


def joint_fixture(text="应提交《设备统计表》和《报价说明函》。"):
    blocks, mapping, requirement, finding = fixture()
    blocks["R"]["text"] = text
    requirement["text"] = text
    requirement["format_title"] = "4.1 设备统计表"
    finding["quote"] = text
    blocks["H"]["text"] = "4.1、设备统计表"
    blocks["L"] = {**blocks["H"], "block_id": "L", "text": "（二）报价说明函", "ordinal": 4}
    blocks["P"] = {**blocks["H"], "block_id": "P", "text": "报价单位：________", "ordinal": 5}
    mapping["format_sections"].append({"section_key": "FS-LETTER", "title_block_id": "L", "start_block_id": "L",
                                   "end_block_id": "P", "format_role": "prescribed_letter", "reading_incomplete": False})
    return blocks, mapping, requirement, finding


def result_with_model(parts, *, targets, evidence, confidence="high", action="bind_format_sections"):
    blocks, mapping, requirement, finding = parts

    def candidate(ctx, task, unit, payload, validate):
        return validate({"decisions": [{"finding_id": finding["finding_id"], "action": action,
                                        "target_ids": targets, "evidence_block_ids": evidence,
                                        "confidence": confidence, "rationale": "原件复核"}]})

    result, = resolve_format_findings(Context(), [finding], mapping, blocks, [requirement], call_json=candidate)
    return result


def test_joint_original_letter_and_table_are_bound_in_source_requirement_order():
    blocks, mapping, requirement, finding = joint_fixture()
    ctx = Context()

    def no_call(*args):
        pytest.fail("A proven joint disposition should not call the provider")

    result, = resolve_format_findings(ctx, [finding], mapping, blocks, [requirement], call_json=no_call,
                                      deterministic=True)
    assert result["verified"] and result["disposition"] == "bind" and ctx.units == {}
    binding = result["binding"]
    assert binding["target_section_keys"] == ["FS-1", "FS-LETTER"]
    assert binding["origin_block_ids"] == ["R"]
    assert [target["evidence_block_ids"] for target in binding["targets"]] == [["H", "G"], ["L", "P"]]
    model = result_with_model((blocks, mapping, requirement, finding), targets=["FS-LETTER", "FS-1"],
                              evidence=["R", "L", "G", "H", "P"])
    assert model["disposition"] == "bind" and model["binding"] == binding


@pytest.mark.parametrize("text", [
    "应提交设备统计表或者报价说明函。",
    "应提交设备统计表，报价说明函如需另附。",
    "须提交设备统计表。报价说明函应单独报送。",
    "不得提交设备统计表及报价说明函。",
])
def test_joint_binding_needs_one_explicit_source_conjunction(text):
    parts = joint_fixture(text)
    assert not result_with_model(parts, targets=["FS-1", "FS-LETTER"], evidence=["R", "H", "G", "L", "P"])["verified"]
    blocks, mapping, requirement, finding = parts
    assert resolve_format_findings(Context(), [finding], mapping, blocks, [requirement], deterministic=True) == []


@pytest.mark.parametrize("missing", ["R", "H", "L", "G", "P"])
def test_joint_binding_requires_origin_and_separate_authentic_evidence_for_every_target(missing):
    parts = joint_fixture()
    assert not result_with_model(parts, targets=["FS-1", "FS-LETTER"],
                                 evidence=[key for key in ["R", "H", "G", "L", "P"] if key != missing])["verified"]


def test_medium_joint_is_verified_for_manual_review_only():
    parts = joint_fixture()
    result = result_with_model(parts, targets=["FS-1", "FS-LETTER"], evidence=["R", "H", "G", "L", "P"],
                               confidence="medium")
    assert result["verified"] and result["disposition"] == "needs_human_confirm"
    assert result["binding"]["target_section_keys"] == ["FS-1", "FS-LETTER"]


@pytest.mark.parametrize("failure", ["duplicate_title", "same_source_extent", "letter_without_body", "reading_incomplete",
                                    "illustration", "unlisted_third_section", "uncited_requirement", "copied_evidence"])
def test_joint_binding_keeps_unsupported_and_ambiguous_cases_pending(failure):
    blocks, mapping, requirement, finding = joint_fixture()
    evidence = ["R", "H", "G", "L", "P"]
    targets = ["FS-1", "FS-LETTER"]
    if failure == "duplicate_title":
        blocks["H2"] = {**blocks["H"], "block_id": "H2", "text": "第二节 设备统计表", "ordinal": 6}
        mapping["format_sections"].append({**mapping["format_sections"][0], "section_key": "FS-2",
                                            "title_block_id": "H2", "start_block_id": "H2", "end_block_id": "H2"})
    elif failure == "same_source_extent":
        mapping["format_sections"][0]["end_block_id"] = "P"
    elif failure == "letter_without_body":
        mapping["format_sections"][1]["end_block_id"] = "L"
    elif failure == "reading_incomplete":
        mapping["format_sections"][1]["reading_incomplete"] = True
    elif failure == "illustration":
        mapping["format_sections"][1]["format_role"] = "illustration_example"
    elif failure == "unlisted_third_section":
        targets.append("OTHER")
    elif failure == "uncited_requirement":
        requirement["citations"] = [{"block_id": "O"}]
    elif failure == "copied_evidence":
        evidence.append("P")
    result = result_with_model((blocks, mapping, requirement, finding), targets=targets, evidence=evidence)
    assert not result["verified"] and "binding" not in result


def test_original_clause_connects_title_only_inside_one_native_cell():
    blocks, mapping, requirement, finding = fixture()
    blocks["R"].update(kind="table", rows=[["应提交设备", "统计表。"]], text="应提交设备\t统计表。")
    assert resolve_format_findings(Context(), [finding], mapping, blocks, [requirement], deterministic=True) == []
    blocks["R"].update(rows=[["应提交设备\n统计表。"]], text="应提交设备\n统计表。")
    proof, = resolve_format_findings(Context(), [finding], mapping, blocks, [requirement], deterministic=True)
    assert proof["disposition"] == "bind"


def test_joint_binding_handles_composite_hint_and_three_distinct_source_forms():
    blocks, mapping, requirement, finding = joint_fixture("应提交设备统计表、报价说明函，并填写人员配置表。")
    blocks["B"] = {**blocks["H"], "block_id": "B", "text": "第三节 人员配置表", "ordinal": 6}
    blocks["B-GRID"] = {**blocks["G"], "block_id": "B-GRID", "text": "岗位\t人数", "ordinal": 7}
    mapping["format_sections"].append({**mapping["format_sections"][0], "section_key": "FS-3",
                                       "title_block_id": "B", "start_block_id": "B", "end_block_id": "B-GRID"})
    requirement["format_title"] = "《设备统计表》与《报价说明函》"
    result, = resolve_format_findings(Context(), [finding], mapping, blocks, [requirement], deterministic=True)
    assert result["binding"]["target_section_keys"] == ["FS-1", "FS-LETTER", "FS-3"]
    assert result["binding"]["targets"][2]["evidence_block_ids"] == ["B", "B-GRID"]


@pytest.mark.parametrize("text,heading,selected_text", [
    ("应提交设备统计表及人员配置表。", "设备统计表", "应提交设备统计表"),
    ("应提交明细报价及设备统计表。", "设备统计表", "应提交明细报价及设备统计表。"),
    ("应提交企业设备统计表。", "设备统计表", "应提交企业设备统计表。"),
    ("不需要提供设备统计表。", "设备统计表", "需要提供设备统计表。"),
])
def test_partial_excerpts_and_names_inside_another_form_do_not_create_a_binding(text, heading, selected_text):
    blocks, mapping, requirement, finding = fixture()
    blocks["R"]["text"] = text
    blocks["H"]["text"] = heading
    requirement["text"] = selected_text
    finding["quote"] = text
    assert resolve_format_findings(Context(), [finding], mapping, blocks, [requirement], deterministic=True) == []


def test_source_named_self_authored_commitment_stays_pending():
    blocks, mapping, requirement, finding = fixture()
    blocks["R"]["text"] = "应提交服务承诺书（内容格式自拟）。"
    blocks["H"]["text"] = "第六节 服务承诺书（格式自拟）"
    requirement.update(text=blocks["R"]["text"], response_mode="fixed_text", format_title="服务承诺书")
    finding["quote"] = blocks["R"]["text"]
    mapping["format_sections"][0].update(format_role="self_authored_commitment", end_block_id="H")
    proof, = resolve_format_findings(Context(), [finding], mapping, blocks, [requirement], deterministic=True)
    assert proof["verified"] and proof["disposition"] == "needs_human_confirm"
    assert proof["binding"]["target_section_keys"] == ["FS-1"]


@pytest.mark.parametrize("heading,text,incomplete,verified", [
    ("第五章 采购合同条款", "甲方联系人：＿＿＿。", False, True),
    ("第五章 采购合同条款", "技术成果交付数量（ ）套。", False, True),
    ("第五章 采购合同条款", "技术成果交付数量2套。", False, False),
    ("第五章 采购合同条款", "合同价款：/。", False, False),
    ("第五章 技术标准", "甲方联系人：＿＿＿。", False, False),
    ("第五章 采购合同条款", "甲方联系人：＿＿＿。", True, False),
])
def test_contract_blank_needs_explicit_original_slot_inside_verified_contract_scope(heading, text, incomplete, verified):
    blocks, mapping, requirement, finding = fixture()
    blocks["H"]["text"] = heading
    blocks["O"]["text"] = text
    mapping["document_zones"] = [{"zone_id": "Z-CONTRACT", "zone_role": "contract_terms", "start_block_id": "H",
                                 "end_block_id": "O", "reading_incomplete": incomplete}]
    finding.update(reason="unresolved_source_review", quote=text, source_block_ids=["O"], requirement_refs=[])
    results = resolve_format_findings(Context(), [finding], mapping, blocks, [requirement], deterministic=True, max_calls=0)
    if not verified:
        assert results == []
        return
    result, = results
    assert result["verified"] and result["disposition"] == "contract_blank_pending_value"
    blanks = result["contract_blank"]
    assert blanks["zone_id"] == "Z-CONTRACT" and blanks["heading_block_id"] == "H"
    marker, = blanks["markers"]
    assert text[marker["start"]:marker["end"]] in {"＿＿＿", "（ ）"}
    assert blocks["O"]["text"] == text
