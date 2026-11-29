import pytest

from company_bid.high_risk_audit import HighRiskChecklistItem, _ground_item, _SourceChecklistItem
from company_bid.high_risk_source_scan import completion_business_tables, scan_high_risk_sources


def _blocks(*parts):
    result = {}
    for index, (key, value) in enumerate(parts):
        block = {"block_id": key, "ordinal": index, "source_id": "source", "source_sha256": "f" * 64,
                 "locator": f"source/block[{index}]", "page": 1}
        if isinstance(value, list):
            block.update(kind="table", rows=value, text="\n".join("\t".join(row) for row in value))
        else:
            block.update(kind="paragraph", text=value)
        result[key] = block
    return result


def _by_basis(items, basis):
    return [item for item in items if item.metadata["basis"] == basis]


def test_enumerated_gate_groups_preserve_each_original_child_across_shared_skips():
    blocks = _blocks(("lead", "存在下列情形之一的，视为串通："),
                     ("one", "（1)投标文件由同一人员送达或者不同投标人联系"),
                     ("tail", "电话相同的；"), ("two", "（2)投标材料相互混装。"),
                     ("footer", "第 1 页"), ("header", "采购文件"),
                     ("three", "（3)报价呈规律性差异。"), ("stop", "1.2 详细评审"),
                     ("unrelated", "（4)另外一种办理事项。"),
                     ("inline", "有以下情况之一的，不予受理：①递交主体不同；②电子签名无效。"))
    skipped = {"footer", "header"}
    scope = {key: "evaluation_scoring" for key in blocks if key not in skipped}
    result = _by_basis(scan_high_risk_sources(blocks, scope, {}, {}, safe_skips=skipped), "enumerated_gate")
    assert [item.metadata["group_number"] for item in result] == ["（1)", "（2)", "（3)", "①", "②"]
    assert len({item.metadata["group"] for item in result}) == 2
    assert result[0].metadata["criterion"] == "投标文件由同一人员送达或者不同投标人联系电话相同的"
    assert result[0].item["source_block_ids"] == ["one", "tail"]
    for item in result:
        grounded, warnings = _ground_item(HighRiskChecklistItem.model_validate(item.item), blocks, scope)
        assert grounded["locations"] and not warnings
    without_proof = _by_basis(scan_high_risk_sources(blocks, scope, {}, {}), "enumerated_gate")
    assert "（3)" not in {item.metadata["group_number"] for item in without_proof}


def test_scoring_table_retains_precise_independent_rows_and_skips_category_totals():
    blocks = _blocks(("pricing", "投标报价得分＝（评标基准价／投标报价）×100"),
                    ("scores", [["序号", "评分项", "", "权重"], ["1", "价格", "", "10"],
                                ["2", "商务", "", "30"], ["", "评审内容", "权重", "评分准则"],
                                ["", "同类项目业绩", "15", "提供过去2年的合同关键页。每项得3分。"],
                                ["", "获奖荣誉", "15", "提供获奖\n证书。市级以上奖项每个得5分。"]]),
                    ("verified", "分页"),
                    ("follow", [["", "", "", "最多得15分。"],
                                ["", "诚信情况", "5", "一般行政处罚信息存在则不得分。"],
                                ["", "合计", "45", ""]]),
                    ("qual", [["序号", "评审项目", "评审标准"], ["1", "主体资格", "应提供营业执照。"]]))
    scope = {key: "evaluation_scoring" for key in blocks if key != "verified"}
    result = _by_basis(scan_high_risk_sources(blocks, scope, {}, {}, safe_skips={"verified"}), "scoring_row")
    assert [item.metadata["criterion_terms"][0] for item in result] == ["价格", "同类项目业绩", "获奖荣誉", "诚信情况"]
    assert "投标报价得分" in result[0].metadata["criterion_terms"]
    assert result[0].metadata["point_value"] == "权重10"
    assert result[0].item["source_block_ids"] == ["scores", "pricing"]
    assert result[2].metadata["row_anchor"] == {"block_id": "scores", "row": 5}
    assert [(span["block_id"], span["row"], span["column"]) for span in result[2].item["source_spans"]] == [
        ("scores", 5, 1), ("scores", 5, 2), ("scores", 5, 3), ("follow", 0, 3)
    ]
    assert result[2].item["source_spans"][2]["quote"] == "提供获奖\n证书。市级以上奖项每个得5分。"
    assert "市级以上" in result[2].metadata["criterion"] and "最多得15分" in result[2].metadata["criterion"]
    assert "一般行政处罚信息" in result[3].metadata["criterion"]


def test_hard_business_only_uses_frozen_selected_or_l3_cited_source():
    blocks = _blocks(("hidden", "签订合同后3天内需进场开展工作。"),
                     ("package", "本项目服务费采用包干制，应包括税费。"),
                     ("floor", "采购人认定投标报价明显低于其企业"),
                     ("floor-tail", "成本，且未提供说明或证明的，投标无效。"),
                     ("visible", "服务期：自合同签订之日起12个月。"),
                     ("outside", "合同履约服务期：每次延续12个月。"),
                     ("raw", "提交投标文件截止时间：6月20日12:00。迟交的投标文件不予受理。"),
                     ("heading", "4.1 投标文件的密封和标记"),
                     ("seal", "所有投标文件应密封，在封装处加盖本公司公章。"))
    scope = {key: "notice_or_bidder_info" for key in ("package", "floor", "floor-tail", "visible", "raw", "heading", "seal")}

    def actual_requirement(*keys):
        return ({"text": "\n".join(blocks[key]["text"] for key in keys)},
                {(key, None, None): [(0, len(blocks[key]["text"]))] for key in keys})

    index = {"R1": actual_requirement("hidden"), "R2": actual_requirement("package"),
             "R3": actual_requirement("floor", "floor-tail"), "R4": actual_requirement("visible"),
             "R5": actual_requirement("outside"), "R6": actual_requirement("seal")}
    landed = {index: [{"kind": "review_action"}] for index in index}
    landed["R4"].append({"kind": "project_question"})
    result = _by_basis(scan_high_risk_sources(blocks, scope, index, landed, hard_business_scope={*scope, "hidden"}), "hard_business")
    assert [item.item["source_block_ids"] for item in result] == [
        ["hidden"], ["package"], ["floor", "floor-tail"], ["seal"], ["raw"], ["raw"]
    ]
    assert "3天内需进场" in result[0].metadata["criterion"]
    assert "费用" in result[1].metadata["action"]
    assert "低于其企业成本" in result[2].metadata["criterion"]
    assert "封装处" in result[3].metadata["criterion"]
    assert [item.item["risk_type"] for item in result] == [
        "disqualification_gate", "quotation_or_price_cap", "quotation_or_price_cap", "signing_or_authorization",
        "disqualification_gate", "disqualification_gate",
    ]
@pytest.mark.parametrize(("rows", "deadline", "columns"), [
    ([["序号", "条款名称", "说明", "", "", ""],
      ["3", "完工期", "合同生效后", "17", "日历日内", "完成交工验收。"]],
     {"trigger": "合同生效后", "duration": "17日历日", "finish": "完成交工验收"}, [1, 2, 3, 4, 5]),
    ([["项目", "起算条件", "时长", "完成要求"],
      ["履约期限", "自接到开工通知书之日起", "12个工作日", "内完成全部施工并通过竣工验收。"]],
     {"trigger": "自接到开工通知书之日起", "duration": "12个工作日", "finish": "完成全部施工并通过竣工验收"}, [0, 1, 2, 3]),
    ([["工程工期", "自合同签署之日起，工期不得超过四十日历天，完成项目交付。"]],
     {"trigger": "自合同签署之日起", "duration": "四十日历天", "finish": "完成项目交付"}, [0, 1]),
])
def test_tender_business_completion_rows_keep_same_row_trigger_duration_and_finish(rows, deadline, columns):
    blocks = _blocks(("business", "二、商务条件"), ("timetable", rows))
    allowed = set(completion_business_tables(blocks, blocks, "采购项目需求"))
    result = scan_high_risk_sources(blocks, {}, {}, {}, completion_table_scope=allowed)
    completed, = result
    assert completed.metadata["completion_deadline"] == deadline
    assert [span["column"] for span in completed.item["source_spans"]] == columns
    assert {span["row"] for span in completed.item["source_spans"]} == {len(rows) - 1}
    assert completed.item["risk_type"] == "business_completion_deadline"
    grounded, warnings = _ground_item(_SourceChecklistItem.model_validate(completed.item), blocks, allowed,
                                     exact_selection=True)
    assert not warnings
    assert [location["quote"] for location in grounded["locations"]] == [span["quote"] for span in completed.item["source_spans"]]


@pytest.mark.parametrize("rows", [
    [["质保期", "自合同生效后12个月内完成验收。"]],
    [["工期", "合同解除后14日历日内办理交付。"]],
    [["工期", "14日历日内完成施工。"]],
    [["服务地址", "自合同签订之日起14日历日内完成施工。"]],
    [["项目", "说明", "数量", "备注"], ["工期", "自合同生效后", "17", "日历日内完工。"]],
    [["项目", "说明", "", "", ""], ["工期", "自合同生效后", "1", "7", "日历日内完工。"]],
    [["项目", "说明"], ["工期", "自合同生效后14日历日内办理开工许可证。"]],
    [["工期", "合同生效后17日历日内完工或20日历日内完成验收。"]],
    [["工期", "自开工或合同生效后17日历日内完工。"]],
    [["项目", "起算事件", "工期", "备选工期", "完成要求"],
     ["工期", "合同生效后", "17日历日", "20日历日", "内完工。"]],
])
def test_completion_row_rejects_wrong_role_trigger_quantity_and_endpoint(rows):
    blocks = _blocks(("timetable", rows))
    assert not scan_high_risk_sources(blocks, {}, {}, {}, completion_table_scope={"timetable"})


def test_business_heading_does_not_extend_to_technical_or_contract_sections_or_ocr_rows():
    row = [["完工期", "自合同生效后14个工作日内完成竣工验收。"]]
    blocks = _blocks(("unlabelled", row), ("opening", "I 商务需求"), ("business", row), ("ocr-grid", row),
                     ("technical-heading", "Ⅱ 技术要求"), ("technical", row), ("template-heading", "三、采购合同范本"),
                     ("template", row))
    blocks["ocr-grid"]["origin"] = "ocr"
    allowed = set(completion_business_tables(blocks, blocks, "采购项目需求"))
    assert allowed == {"business"}
    candidate, = scan_high_risk_sources(blocks, {}, {}, {}, completion_table_scope=allowed)
    assert candidate.metadata["row_anchor"] == {"block_id": "business", "row": 0}


def test_completion_does_not_suppress_a_separate_explicit_gate_in_the_same_row():
    details = "合同生效后17日历日内完成竣工验收；逾期递交响应文件的按无效响应处理。"
    blocks = _blocks(("time", [["工期", details]]))
    index = {"R": ({"text": details}, {("time", 0, 1): [(0, len(details))]})}
    findings = scan_high_risk_sources(blocks, {}, index, {"R": [{"kind": "review_action"}]},
                                      hard_business_scope={"time"}, completion_table_scope={"time"})
    assert [entry.item["risk_type"] for entry in findings] == ["business_completion_deadline", "disqualification_gate"]
    assert "无效响应" not in findings[0].metadata["criterion"]
    assert "无效响应" in findings[1].metadata["criterion"]


def test_long_scoring_rule_retains_zero_points_lookup_date_and_no_proof_action():
    notes = "平台供评审人员查看纳入本次评价范围的登记结果。" * 7
    blocks = _blocks(("scores", [["评分项", "分值", "评分标准"], ["登记记录", "4",
        "候选方存在禁止性登记记录的，本项不得分，没有登记记录的得满分。"
        "候选方无需提供证明材料，由工作人员查询。" + notes + "以评审当天的信息为准。"]]))
    score, = _by_basis(scan_high_risk_sources(blocks, {"scores": "evaluation_scoring"}, {}, {}), "scoring_row")
    for text in ("4分", "存在禁止性登记记录的，本项不得分", "得满分", "无需提供证明材料", "评审当天", "免交材料范围"):
        assert text in (score.metadata["criterion"] + score.metadata["action"])


def test_score_rule_preserves_each_complete_condition_when_it_fits_the_synopsis():
    first = "①依据原件逐项编制设备进场和巡检台账，保留每个站点的交接记录以及确认日期，承诺定期提交经双方核对的进度资料的得3分，否则不得分"
    second = "②承诺每日接受现场监督及缺陷复核，定期对操作人员开展培训与技能核验，并就所有未通过项目提交整改记录与风险处置单得3分，否则不得分"
    rule = first + "。\n" + second + "。"
    assert 125 < len(first + second) < 155
    blocks = _blocks(("scores", [["评分项", "分值", "评分标准"], ["服务措施", "6", rule]]))
    score, = _by_basis(scan_high_risk_sources(blocks, {"scores": "evaluation_scoring"}, {}, {}), "scoring_row")
    assert first in score.metadata["criterion"] and second in score.metadata["criterion"]
    assert score.metadata["criterion"].count("否则不得分") == 2
