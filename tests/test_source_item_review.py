from copy import deepcopy
import hashlib

import pytest

from company_bid import extraction
from company_bid import source_item_review as review
from company_bid.planning import plan_bid
from test_source_selected_citations import Context, block, fixture, live_candidate, no_call, selected


def scored_tender(tmp_path, report, *, scoped=True):
    manifest, parsed = fixture(tmp_path)
    parsed["documents"][0]["format"] = "pdf"
    scores = block(parsed, "scores", "", page=2, kind="table", origin="native", rows=[
        ["岗位名称", "评审标准", "分值"],
        ["质量负责人", "附中级职称证书。", "2"], ["施工员", "附从业证明。", "3"],
        ["备注", "以上人员须提交本单位劳动合同。", ""]])
    config = {review.CLAIMS_POLICY: review.POLICY_VERSION} if scoped else {}
    def caller(ctx, task, unit, payload, validate):
        answer = live_candidate(payload, selected(scores))
        answer["requirements"][0].update(mandatory=False, response_mode="attachment", attachment_keywords=["劳动合同"])
        if scoped:
            catalog = payload["window"][review.CATALOG]
            assert review.CLAIMS in payload["output_contract"]["properties"]
            assert all("subjects" not in entry and "subject" not in entry for entry in catalog)
            answer[review.CLAIMS] = report(catalog)
        return validate(answer)
    return extraction.extract_requirements(None, parsed, manifest, caller, config), parsed, manifest


def make_claims(catalog, note):
    subjects = [["质量负责人"], ["施工员"], note]
    assert len(subjects) == len(catalog)
    return [{"item_id": item["item_id"], "subjects": roles, "requirement_indices": [0]}
            for item, roles in zip(catalog, subjects, strict=True)]


def test_new_contract_uses_actual_reported_roles_and_full_citation_cannot_mask_a_wrong_scope(tmp_path):
    good, parsed, manifest = scored_tender(tmp_path, lambda c: make_claims(c, ["施工员", "质量负责人"]))
    bad, _, _ = scored_tender(tmp_path, lambda c: make_claims(c, ["施工员"]))
    assert good["requirements"] == bad["requirements"]
    correct, incorrect = [out[review.REVIEW_KEY]["items"][-1] for out in (good, bad)]
    assert correct["kind"] == "staff_score_note"
    assert correct["source_status"] == incorrect["source_status"] == "covered"
    assert correct["role_scope_status"] == "matched"
    assert incorrect["role_scope_status"] == "role_mismatch"
    assert incorrect["adjacent_check"]["pages"] == [2]
    with pytest.raises(extraction.PlanningError, match="EXTRACTION_SOURCE_ITEM_ROLE_CONFLICT"):
        plan_bid(Context(), bad, parsed, manifest, no_call, {})
    bad[review.REVIEW_KEY] = good[review.REVIEW_KEY]
    with pytest.raises(extraction.PlanningError, match="EXTRACTION_SOURCE_ITEM_REVIEW_MISMATCH"):
        plan_bid(Context(), bad, parsed, manifest, no_call, {})


def test_legacy_absence_and_an_omitted_requested_note_are_distinct(tmp_path):
    old, _, _ = scored_tender(tmp_path, None, scoped=False)
    new, _, _ = scored_tender(tmp_path, lambda c: make_claims(c, [])[:-1])
    old_note, new_note = [out[review.REVIEW_KEY]["items"][-1] for out in (old, new)]
    assert old_note["source_status"] == new_note["source_status"] == "covered"
    assert old_note["role_scope_status"] == new_note["role_scope_status"] == "not_reported"
    assert "requested_source_item_not_addressed" in new_note["findings"]
    assert "requested_source_item_not_addressed" not in old_note["findings"]


def test_unbound_or_duplicate_item_id_is_rejected_before_credited(tmp_path):
    with pytest.raises(extraction.PlanningError, match="SOURCE_ITEM_MODEL_CLAIMS_INVALID"):
        scored_tender(tmp_path, lambda c: make_claims(c, ["施工员"]) + make_claims(c, [])[:1])


def test_cross_window_claims_must_cover_each_native_fragment_and_its_parent():
    item = {"item_id": "duty", "kind": "qualification", "source_id": "T", "subject": "现场负责人", "text": "需提交\n证明",
            "refs": [{"block_id": key, "page": page, "start_char": 0, "end_char": length}
                     for key, page, length in [("left", 6, 3), ("right", 7, 2)]]}
    windows = [{"window_id": key, "blocks": [{"block_id": key}]} for key in ("left", "right")]
    review.bind_review_items(windows, [item])
    assert all(w[review.CATALOG][0]["item_id"] == "duty" for w in windows)
    spans = {(w["window_id"], 0): {(w["window_id"], None, None): (0, ref["end_char"])}
             for w, ref in zip(windows, item["refs"], strict=True)}
    claims = [(w["window_id"], {"subjects": ["现场负责人"], "requirement_indices": [0]}) for w in windows]
    def verify(claims, context="covered"):
        return review._role_check(item, ["现场负责人"], claims, spans, spans, item["refs"], context)
    assert verify(claims) == "matched"
    assert verify(claims[:1]) == "incomplete_claim_source"
    assert verify(claims, "partially_or_not_cited") == "source_scope_unresolved"


def test_literal_aliases_exclude_other_roles_and_neighbor_lookup_cannot_close_a_gap():
    item = {"subject": "项目经理", "source_id": "T", "text": "须提交任命资料；副项目经理（安全负责人）负责核对。",
            "refs": [{"block_id": "primary", "page": 10}]}
    assert review._compare_roles(item, ["安全负责人"], ["项目经理"]) != "matched"
    assert review._compare_roles({**item, "title": "6. 项目负责人（项目经理）基本情况表"}, ["项目负责人"], ["项目经理"]) == "matched"
    duplicate = {"block_id": "repeat", "kind": "paragraph", "text": item["text"]}
    pages = {("T", 9): [duplicate], ("T", 10): [], ("T", 11): [], ("T", 12): [deepcopy(duplicate)],
             ("other", 10): [duplicate]}
    found = review._page_lookup(item, ["primary_source_missing"], pages, [])
    assert found["pages"] == [9, 10, 11]
    assert found["other_literal_locations"] == [{"block_id": "repeat", "page": 9}]
    assert found["outcome"] == "other_occurrence_requires_scope_check"


def test_missing_local_remark_cannot_borrow_an_identical_remark_on_another_page():
    text = "以上人员须提交劳动合同。"
    blocks = {key: {"source_id": "T", "block_id": key, "kind": "paragraph", "origin": "native",
                    "text": text, "page": page} for key, page in (("score", 8), ("elsewhere", 9))}
    ref = {"block_id": "score", "page": 8, "start_char": 0, "end_char": len(text)}
    item = {"item_id": "score-note", "source_id": "T", "subject": "共同", "subjects": ["施工员"],
            "kind": "staff_score_note", "text": text, "refs": [ref]}
    cite = {"source_id": "T", "block_id": "elsewhere", "block_ids": [], "quote": text,
            "quote_sha256": hashlib.sha256(text.encode()).hexdigest()}
    other = {"requirement_id": "other", "category": "technical", "response_mode": "attachment", "mandatory": False,
             "window_ids": [], "citations": [cite]}
    result = review.review_source_items([item], [other], [], blocks)["items"][0]
    assert result["source_status"] == "missing" and not result["requirement_ids"]
    assert result["adjacent_check"]["other_literal_locations"] == [{"page": 9, "block_id": "elsewhere"}]
