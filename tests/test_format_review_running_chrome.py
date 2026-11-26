from company_bid.format_review import format_review_findings, unowned_format_groups
from company_bid.planning import _original_review_block_ref


def test_format_review_keeps_business_blocks_but_not_proved_running_chrome():
    blocks = {
        key: {"block_id": key, "source_id": "T", "locator": f"pdf/page[{page}]/line[{index}]",
              "page": page, "ordinal": index, "kind": "paragraph", "text": text}
        for index, (key, page, text) in enumerate([
            ("A", 2, "具备原件规定资质"), ("FOOT", 2, "第 2 页 / 共 4 页"),
            ("HEAD", 3, "投标须知"), ("B", 3, "提交有效证明")])
    }
    skips = {"HEAD": {"status": "skipped_page_header"}, "FOOT": {"status": "skipped_page_footer"}}
    windows = [{"window_id": "W", "blocks": list(blocks.values())}]
    errors = [
        {"reason": "qualification_source_review", "block_ids": ["A", "FOOT", "HEAD", "B"]},
        {"reason": "unassigned_format_block", "block_id": "FOOT", "window_id": "W"},
        {"reason": "unassigned_format_block", "window_id": "W"},
    ]
    qualification, fallback = format_review_findings(errors, blocks, [], [], windows, safe_skips=skips)
    assert qualification["source_block_ids"] == fallback["source_block_ids"] == ["A", "B"]
    assert qualification["quote"] == "具备原件规定资质\n提交有效证明"
    assert [row["block_id"] for row in qualification["locations"]] == ["A", "B"]
    assert unowned_format_groups([fallback, {"reason": "unassigned_format_block", "source_block_ids": ["HEAD"]}],
                                 set(), blocks, safe_skips=skips) == [["A"], ["B"]]


def test_original_review_reference_uses_locator_for_proved_chrome():
    block = {"block_id": "F", "source_id": "T", "text": "Page 3 of 10", "locator": "pdf/page[3]/line[18]"}
    sources = [{"source_id": "T", "locator": "document", "title": "招标原件"}]
    source_map = {"T": sources[0]}
    scope = []

    def scoped_source(selection):
        scope.append(selection)
        return "business"

    proof = {"F": {"status": "skipped_page_footer"}}
    identity = _original_review_block_ref(block, proof, scoped_source, source_map, sources)
    assert _original_review_block_ref(block, proof, scoped_source, source_map, sources) == identity
    assert not scope
    assert len(sources) == 2 and source_map[identity]["locator"] == block["locator"]
    assert _original_review_block_ref(block, {}, scoped_source, source_map, sources) == "business"
    assert scope == [{"source_id": "T", "block_id": "F", "locator": "pdf/page[3]/line[18]"}]
