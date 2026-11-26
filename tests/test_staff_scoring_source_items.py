from copy import deepcopy

from company_bid.staff_scoring_source_items import staff_scoring_items


def table(block_id, rows, *, box=None, widths=None, merges=None):
    return {"block_id": block_id, "kind": "table", "origin": "native", "text": "", "rows": rows,
            "bbox": box, "column_widths": widths or [], "merges": merges or []}


def paragraph(block_id, text, box=None):
    return {"block_id": block_id, "kind": "paragraph", "origin": "native", "text": text, "bbox": box}


def parsed(*pages, role="tender"):
    return {"documents": [{"source_id": "tender-example", "role": role,
                           "units": [{"page": page, "blocks": list(blocks), "coverage": {"status": "read"}}
                                     for page, blocks in pages]}]}


def span(fixture, ref):
    block, = [b for d in fixture["documents"] for u in d["units"] if u["page"] == ref["page"]
              for b in u["blocks"] if b["block_id"] == ref["block_id"]]
    source = block["rows"][ref["row"]][ref["col"]] if "row" in ref else block["text"]
    return source[ref["start_char"]:ref["end_char"]]


def assert_exact(fixture, items):
    assert items
    assert len({item["item_id"] for item in items}) == len(items)
    assert items == staff_scoring_items(deepcopy(fixture))
    for item in items:
        assert item["source_id"] == "tender-example"
        assert item["text"] == "\n".join(span(fixture, ref) for ref in item["refs"])
        if item.get("subject_refs_by_role"):
            evidence = item["subject_refs_by_role"]
            assert list(evidence) == item["subjects"]
            assert item["subject_refs"] == [ref for refs in evidence.values() for ref in refs]
            for role, refs in evidence.items():
                assert role == "".join(span(fixture, ref) for ref in refs).replace("\n", "")
        elif item.get("subject_refs"):
            assert item["subject"] in "".join(span(fixture, ref) for ref in item["subject_refs"]).replace("\n", "")


def test_reordered_scoring_grid_splits_tiers_and_inherits_only_the_same_role():
    fixture = parsed((33, [table("scores", [
        ["序号", "最高分（分）", "评审因素", "评分细则", "备注"],
        ["1", "4", "安全管理方案", "设置安全员得4分。", "方案不完整不得分。"],
        ["2", "8", "项目管理\n机构（8分）",
         "（一）项目经理持有甲证得2.5分；具备乙证得4分，满分4分；\n"
         "（二）拟投入1名有驻场经验的安\n全员得2分。每另配1名加1分，满分4分。",
         "上述人员需提交本单位劳动合同。"],
        ["3", "3", "项目经理业绩", "项目经理单独获奖得3分。", ""],
        ["", "15", "合计", "", ""],
    ])]))
    items = staff_scoring_items(fixture)
    assert_exact(fixture, items)
    assert [item["subject"] for item in items] == ["项目经理", "项目经理", "安全员", "共同"]
    assert "得2.5分" in items[0]["text"] and "满分4分" in items[1]["text"]
    assert items[1]["subject_refs"] == items[0]["subject_refs"]
    assert "每另配1名加1分" in items[2]["text"]
    assert items[3]["subjects"] == ["项目经理", "安全员"]
    assert all(set(ref["row"] for ref in item["refs"]) == {2} for item in items)
    assert all("unresolved" not in item for item in items)


def test_role_rows_keep_score_column_and_shared_note_respects_preceding_roles():
    fixture = parsed((6, [table("by-role", [
        ["岗位名称", "评审标准", "分值"],
        ["质量负责人", "持有注册证书。", "３"],
        ["现场负责人", "具有驻场经历。\n注：以上人员均需提供身份证明。", "2"],
        ["施工员", "具备上岗证书。", "1"],
        ["备注", "质量负责人和施工员需加盖单位公章。", ""],
        ["备注", "除质量负责人外，其他人员均须提交承诺。", ""],
        ["合计", "", "6"],
    ])]))
    items = staff_scoring_items(fixture)
    assert_exact(fixture, items)
    scores, notes = items[:3], items[3:]
    assert [item["subject"] for item in scores] == ["质量负责人", "现场负责人", "施工员"]
    assert scores[1]["text"] == "现场负责人\n具有驻场经历。\n2"
    assert notes[0]["subjects"] == ["质量负责人", "现场负责人"]
    assert notes[1]["subjects"] == ["质量负责人", "施工员"]
    assert notes[2]["subjects"] == [] and "unresolved" in notes[2] and "subject_refs" not in notes[2]
    assert [ref["row"] for ref in notes[0]["subject_refs"]] == [1, 2]
    assert [ref["row"] for ref in notes[1]["subject_refs"]] == [1, 3]


def test_forward_note_points_to_following_roles_and_direction_conflict_stays_unresolved():
    fixture = parsed((10, [table("forward", [
        ["岗位名称", "评审标准", "分值"],
        ["备注", "下列人员须提供在职证明。", ""],
        ["安全员", "持有上岗证书。", "1"],
        ["备注", "以上现场负责人均须提供身份证明。", ""],
        ["现场负责人", "具有驻场经历。", "2"],
    ])]))
    items = staff_scoring_items(fixture)
    assert_exact(fixture, items)
    forward, conflicting = [item for item in items if item["kind"] == "staff_score_note"]
    assert forward["subjects"] == ["安全员", "现场负责人"]
    assert [ref["row"] for ref in forward["subject_refs"]] == [2, 4]
    assert conflicting["subjects"] == [] and "unresolved" in conflicting
    assert "subject_refs_by_role" not in conflicting


def test_generic_shared_note_stays_unresolved_when_a_numbered_role_is_unknown():
    fixture = parsed((17, [table("unknown-role", [
        ["评分项", "评分内容", "分值"],
        ["人员配置", "1.项目经理持有执业证得3分。\n2.交付复核岗持有上岗证得2分。\n"
         "注：以上人员均须提交劳动合同。\n说明：项目经理需加盖单位公章。", "5"],
    ])]))
    items = staff_scoring_items(fixture)
    assert_exact(fixture, items)
    unknown, shared, named = [item for item in items if item["kind"] == "staff_score_note"]
    assert all(item["subjects"] == [] and "unresolved" in item for item in (unknown, shared))
    assert named["subjects"] == ["项目经理"] and "unresolved" not in named


def continuation_fixture(*, shifted=False):
    return parsed(
        (48, [table("left", [
            ["评分项目", "评分内容", "分值"],
            ["技术方案", "项目负责人编制 QHSE 预案得2分。", "2"],
            ["人员投入（5分）", "1.项目负责人具有执业资格得3分。\n2.拟派安全员需提供本单位缴纳社", "5"],
        ], box=[70, 340, 500, 765], widths=[65, 335, 30]), paragraph("footer-left", "43", [280, 800, 300, 810])]),
        (49, [table("right", [
            ["", "保证明，满足条件得2分。\n注：以上人员须提交扫描件。", ""],
            ["应急预案", "安全员负责预案培训，方案完整得2分。", "2"],
            ["合计", "", "9"],
        ], box=[70, 75, 500, 370], widths=[90, 310, 30] if shifted else [65.4, 334.6, 30]),
              paragraph("footer-right", "44", [280, 800, 300, 810])]),
    )


def test_cross_page_role_and_shared_note_keep_each_original_span():
    fixture = continuation_fixture()
    items = staff_scoring_items(fixture)
    assert_exact(fixture, items)
    assert [item["subject"] for item in items] == ["项目负责人", "安全员", "共同"]
    assert "缴纳社\n保证明" in items[1]["text"]
    assert [ref["page"] for ref in items[1]["refs"]] == [48, 49]
    assert items[2]["subjects"] == ["项目负责人", "安全员"]
    assert [ref["page"] for ref in items[2]["refs"]] == [49]
    assert [ref["page"] for ref in items[2]["subject_refs"]] == [48, 48]
    assert all(item["navigation"][0]["pages"] == [48, 49] for item in items)
    assert all("QHSE" not in item["text"] and "应急预案" not in item["text"] for item in items)


def test_same_columns_and_table_position_are_required_before_inheriting_header():
    fixture = continuation_fixture(shifted=True)
    second = fixture["documents"][0]["units"][1]["blocks"][0]
    second["rows"].insert(1, ["项目团队", "项目负责人具有高级职称得5分。", "5"])
    items = staff_scoring_items(fixture)
    assert_exact(fixture, items)
    assert not any(item["kind"] == "staff_score" and any(ref["page"] == 49 for ref in item["refs"]) for item in items)
    question, = [item for item in items if item["kind"] == "staff_score_note"]
    assert "unresolved" in question and question["navigation"][0]["pages"] == [48, 49]
    original_incomplete, = [item for item in items if item["subject"] == "安全员"]
    assert "unresolved" in original_incomplete


def test_merged_staff_label_uses_its_own_rows_and_does_not_inherit_qualification():
    fixture = parsed((7, [table("merged", [
        ["评价项目", "评价内容", "分值"],
        ["人员配置", "1.项目经理取得注册证书得3分。", "5"],
        ["", "2.技术负责人持有高级职称得2分。", ""],
        ["", "注：各岗位均须附证书扫描件。", ""],
        ["项目经理业绩", "附合同并提供近12个月的社保。", "4"],
    ], merges=[{"row": 1, "column": 0, "row_span": 3, "col_span": 1}])]))
    items = staff_scoring_items(fixture)
    assert_exact(fixture, items)
    assert [item["subject"] for item in items] == ["项目经理", "技术负责人", "共同"]
    assert all("近12个月" not in item["text"] for item in items)
    assert {item["refs"][0]["row"] for item in items} == {1, 2, 3}


def test_unread_or_unscored_forms_cannot_register_personnel_score():
    fake = table("form", [["字段", "填写值"], ["项目负责人", "得3分"]])
    ocr = table("ocr", [["评分项", "评分内容", "分值"], ["安全员", "具有证书", "3"]])
    ocr["origin"] = "ocr"
    scored = table("excluded", [["评分项", "评分内容", "分值"], ["安全员", "具有证书", "3"]])
    assert staff_scoring_items(parsed((4, [fake, ocr]))) == []
    assert staff_scoring_items(parsed((4, [scored]), role="company_material")) == []
    assert staff_scoring_items(parsed((4, [{**scored, "illustration_source_use": "example"}]))) == []
