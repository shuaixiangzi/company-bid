from company_bid.models import ProposalContent
from company_bid.writing_generation import reconcile_scoring_proof, scoring_proof_exemptions, writing_payload


def test_scoring_exemption_preserves_other_qualification_and_coverage_locations():
    requirements = [{"text": "一般行政处罚、一般违法失信记录为诚信情况评分。投标人无需提供任何证明材料，评标时由工作人员提供查询结果。"},
                    {"text": "资格审查另行核对重大违法失信及约定材料。"}]
    draft = ProposalContent(paragraphs=[
        "拟按原文准备讲标。业绩、获奖荣誉、诚信情况等综合实力内容按招标规定另行提供证明材料。",
        "针对重大违法失信资格条款须提交相关证明材料。"
    ], steps=["按原件逐项准备"], coverage=[{"item_index": 0, "paragraph_indices": [0], "step_indices": [0]}])
    exemptions = scoring_proof_exemptions(requirements)
    normalized, edits = reconcile_scoring_proof(draft, exemptions)
    assert set(exemptions) == {"一般诚信评分"}
    assert normalized.paragraphs[0].startswith("拟按原文准备讲标。")
    assert "无需另附该项证明" in normalized.paragraphs[0]
    assert normalized.paragraphs[1] == draft.paragraphs[1]
    assert normalized.steps == draft.steps and normalized.coverage == draft.coverage
    assert edits == [{"field": "paragraphs", "index": 0, "topics": ["一般诚信评分"]}]
    assert writing_payload({}, requirements)["scoring_proof_exemptions"] == exemptions


def test_no_rewrite_without_source_exemption_and_negation_already_present():
    draft = ProposalContent(paragraphs=["诚信情况无需另行提供证明材料。", "另行提交荣誉证书。"])
    for requirements in (
        [{"text": "诚信情况须提交证明材料，采购人可查询。"}],
        [{"text": "诚信情况由工作人员直接查询并提供结果。"}],
    ):
        assert reconcile_scoring_proof(draft, scoring_proof_exemptions(requirements)) == (draft, [])


def test_sole_official_query_is_distinct_from_a_parallel_applicant_proof_requirement():
    assert scoring_proof_exemptions([{"text": "诚信情况评分由工作人员查询。"}]) == {
        "一般诚信评分": "由工作人员查询",
    }
    assert not scoring_proof_exemptions([{"text": "诚信情况由工作人员查询，投标人仍须提交相关证明。"}])
