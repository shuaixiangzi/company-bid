"""Resolver output stays advisory until checked against exact frozen sources."""
import pytest

from company_bid.bounded_resolver import resolve_format_findings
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
