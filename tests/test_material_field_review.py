import hashlib

from company_bid.material_field_review import FieldReviewError, facts, state_lines, validate

RUN = "a" * 32
N5 = "b" * 64
FIRST = "c" * 64
SECOND = "d" * 64
RECORD = {
    "校验范围": "仅本包原图",
    "来源": {"case": {
        "父run": RUN,
        "N5产物sha256": N5,
        "图片": [
            {"页": 1, "sha256": FIRST, "来源引用": ["S-1"], "原图": "page-1.png"},
            {"页": 2, "sha256": SECOND, "来源引用": ["S-2"], "原图": "page-2.png"},
        ]}},
    "已目视确认": [
        {"字段": "合同业务范围", "页": 1, "值": "合同双方约定管道阴保有效性检测"},
        {"字段": "合同签订日期", "页": 2, "值": "双方签订日期均为2024-05-14"},
        {"字段": "验收内容和结论", "页": 2, "值": "载明圆满完成项目验收"},
        {"字段": "出具单位及落款", "页": 2, "值": "有业主单位印章；落款日期为2025-11-20"},
        {"字段": "历史业绩人员", "页": 2, "值": "项目经理栏载王力志"},
    ],
    "分别办理": [
        {"状态": "已附待核", "事项": "核对验收参与人身份"},
        {"状态": "本冻结包未附", "事项": "包内未见实际发票"},
        {"状态": "本标需经办决定", "事项": "由本标确认拟派人"},
    ],
}


def test_valid_record_becomes_facts_tied_to_exact_images():
    review = validate(RECORD)
    result = facts(review, {FIRST, SECOND})
    assert result["year"] == 2024 and result["contract_date"] == "2024-05-14"
    assert result["scope"].startswith("合同双方约定")
    assert result["acceptance"]
    assert "内容" in result["acceptance_details"] and "结论" in result["acceptance_details"]
    assert "时间" not in result["acceptance_details"]
    assert "验收单位及人员" not in result["acceptance_details"]
    assert not result.get("acceptance_date")
    assert result["acceptance_date_value"] == "2025-11-20"
    assert result["historical_person"] == "王力志"
    assert len(result["field_review"]["states"]) == 3


def test_exact_image_set_is_required():
    review = validate(RECORD)
    assert facts(review, {FIRST}) == {}
    assert facts(review, {FIRST, SECOND, "e" * 64}) == {}


def test_a_receipt_with_fields_for_absent_images_is_rejected():
    other = {**RECORD, "来源": {"case": {"父run": RUN, "N5产物sha256": N5,
                                        "图片": [{"页": 2, "sha256": "f" * 64, "来源引用": ["S-2"],
                                                 "原图": "other.png"}]}}}
    try:
        validate(other)
    except FieldReviewError:
        pass
    else:
        raise AssertionError("fields for absent images were accepted")


def test_receipt_needs_scope_identity_and_unique_pages():
    for broken in (
        {**RECORD, "来源": {"case": {"图片": RECORD["来源"]["case"]["图片"]}}},
        {**RECORD, "已目视确认": [{"字段": "未知字段", "页": 1, "值": "x"}]},
        {**RECORD, "来源": {"case": {**RECORD["来源"]["case"],
                                     "图片": [{"页": 1, "sha256": "a" * 63, "来源引用": ["S-1"]}]}}},
    ):
        try:
            validate(broken)
        except FieldReviewError:
            pass
        else:
            raise AssertionError("invalid receipt accepted")


def test_state_lines_keep_three_operator_states():
    lines = state_lines(validate(RECORD))
    assert any("已附待核" in line for line in lines)
    assert any("本冻结包未附" in line for line in lines)
    assert any("本标需经办决定" in line for line in lines)
