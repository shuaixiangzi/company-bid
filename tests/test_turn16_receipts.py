from copy import deepcopy

from docx import Document
import pytest

from company_bid.material_field_review import FieldReviewError, facts, validate
from company_bid.models import DocumentPackage
from company_bid.rendering import _render_bid
from company_bid.review_document import (append_performance_condition_summary, performance_condition_report,
                                         render_layered_review)
from company_bid.review_proof_navigation import mounted_proof_indexes
from test_performance_review_document import performance_package


RUN, N5 = "a" * 32, "b" * 64
IDENTITY = {"parent_run": RUN, "n5_sha256": N5}


def receipt_section(package, title):
    return {"父run": RUN, "N5产物sha256": N5, "材料组": title,
            "图片": [{"页": page.page_index, "sha256": page.sha256, "来源引用": page.source_refs}
                    for page in package.attachments if page.title == title]}


def reviewed_groups(package, *receipts):
    report = performance_condition_report(package, field_reviews=receipts, run_identity=IDENTITY)
    return {group["title"]: group for group in report["R-WEST"]["groups"]}


def test_review_fields_are_scoped_to_the_group_exact_image_and_page(tmp_path):
    package = performance_package(tmp_path)
    first = receipt_section(package, "旧项目甲")
    second = receipt_section(package, "旧项目乙")
    root_field = {"来源段": "合同", "字段": "合同业务范围", "页": 1, "值": "管道检测",
                  "图片sha256": first["图片"][0]["sha256"]}
    second["已目视确认"] = [{"字段": "历史业绩人员", "页": 1, "值": "通知书项目经理栏载王力志"}]
    second["分别办理"] = [{"状态": "已附待核", "事项": "核对通知书记载"}]
    receipt = {"来源": {"合同": first, "通知书": second}, "已目视确认": [root_field]}

    groups = reviewed_groups(package, receipt)
    assert groups["旧项目甲"]["facts"]["scope"] == "管道检测"
    assert groups["旧项目甲"]["field_review"]["fields"][0]["image_sha256"] == first["图片"][0]["sha256"]
    assert groups["旧项目甲"]["field_review"]["states"] == []
    assert groups["旧项目乙"]["review_status"] == "authenticated"
    assert groups["旧项目乙"]["facts"]["scope"] != "管道检测"
    assert groups["旧项目乙"]["facts"]["historical_person"] == "王力志"

    for unbound in ({key: value for key, value in root_field.items() if key not in {"来源段", "图片sha256"}},
                    {**root_field, "图片sha256": second["图片"][0]["sha256"]},
                    {**root_field, "页": 2}):
        with pytest.raises(FieldReviewError):
            validate({**receipt, "已目视确认": [unbound]})

    # Identical bytes associated with a different source reference cannot
    # authenticate the reference on the page that carries the reviewed image.
    data = package.model_dump()
    source = next(item for item in data["sources"] if item["source_id"] == first["图片"][0]["来源引用"][0])
    data["sources"].append({**source, "source_id": "S-OTHER-COPY"})
    other_ref = deepcopy(receipt)
    other_ref["来源"]["合同"]["图片"][0]["来源引用"] = ["S-OTHER-COPY"]
    group = reviewed_groups(DocumentPackage.model_validate(data), other_ref)["旧项目甲"]
    assert group["review_status"] == "receipt_page_order_mismatch"
    assert group["facts"]["scope"] != "管道检测"


def test_empty_scope_does_not_hide_a_valid_later_scope_or_receipt(tmp_path):
    package = performance_package(tmp_path)
    section = receipt_section(package, "旧项目甲")
    valid = {**section, "已目视确认": [{"字段": "合同签订日期", "页": 1, "值": "2024年5月14日"}]}
    report = reviewed_groups(package, {"来源": {"空段": section}}, {"来源": {"有效段": valid}})
    assert report["旧项目甲"]["facts"]["contract_date"] == "2024-05-14"
    same_receipt = reviewed_groups(package, {"来源": {"空段": section, "有效段": valid}})
    assert same_receipt["旧项目甲"] == report["旧项目甲"]


def test_legacy_positional_fields_cannot_follow_the_same_images_in_a_different_order(tmp_path):
    package = performance_package(tmp_path)
    valid = receipt_section(package, "旧项目甲")
    rearranged = deepcopy(valid)
    rearranged["图片"][0]["页"], rearranged["图片"][1]["页"] = 2, 1
    field = {"字段": "合同签订日期", "页": 1, "值": "2024-05-14"}
    source_aliased = {"来源": {"前置": valid, "原页序": valid}, "已目视确认": [field]}
    assert reviewed_groups(package, source_aliased)["旧项目甲"]["facts"]["contract_date"] == "2024-05-14"
    source_aliased["来源"]["前置"] = rearranged
    with pytest.raises(FieldReviewError):
        validate(source_aliased)
    source_aliased["已目视确认"] = [{**field, "来源段": "原页序"}]
    group = reviewed_groups(package, source_aliased)["旧项目甲"]
    assert group["facts"]["contract_date"] == "2024-05-14"
    assert group["field_review"]["fields"][0]["image_sha256"] == valid["图片"][0]["sha256"]


def test_acceptance_receipt_keeps_event_signing_and_issuer_dates_separate(tmp_path):
    package = performance_package(tmp_path)
    section = receipt_section(package, "旧项目甲")
    section["已目视确认"] = [
        {"字段": "参与验收的单位", "页": 2, "值": "采购部门"},
        {"字段": "验收签字人员", "页": 2, "值": "张甲、李乙"},
        {"字段": "验收的内容", "页": 2, "值": "检测服务"},
        {"字段": "验收的结论", "页": 2, "值": "合格"},
        {"字段": "验收的时间", "页": 2, "值": "2025-11-19"},
        {"字段": "验收文件签署日期", "页": 2, "值": "2025年11月20日"},
        {"字段": "出具单位及落款", "页": 2, "值": "单位印章，2025/12/01"},
    ]
    result = facts(validate({"来源": {"合同": section}}), {page["sha256"] for page in section["图片"]})
    assert result["acceptance_event_date"] == "2025-11-19"
    assert result["acceptance_date_value"] == "2025-11-20"
    assert result["acceptance_issuer_date"] == "2025-12-01"
    assert result["acceptance_details"] == ["验收单位及人员", "内容", "结论", "时间", "出具单位"]


def test_review_views_share_the_proof_role_and_filter_inapplicable_actions(tmp_path):
    data = performance_package(tmp_path).model_dump()
    source = next(item for item in data["sources"] if item["source_id"] == "S-A-WEST-1")
    source["library_summary"] = "页面/文件角色：合同正文首页及委托范围"
    package = DocumentPackage.model_validate(data)
    section = receipt_section(package, "旧项目甲")
    section["页面角色"] = [{"页": 1, "角色": "合同首页", "结论": "待核", "说明": "现附合同印刷第2/6页"},
                          {"页": 1, "角色": "范围页", "结论": "确认"}]
    section["已目视确认"] = [{"字段": "合同业务范围", "页": 1, "值": "管道检测"}]
    section["分别办理"] = [{"状态": "本冻结包未附", "事项": "包内未见实际发票或合同印刷第1页。若采用要求发票的凭证路径，补交发票。"},
                         {"状态": "本标需经办决定", "事项": "本次拟派经理由项目明确确认。"}]
    receipt = {"来源": {"合同": section}}
    report = performance_condition_report(package, field_reviews=[receipt], run_identity=IDENTITY)
    proof = next(page for page in package.attachments if page.attachment_id == "A-WEST-1")
    indexes = mounted_proof_indexes([(proof, None)], {item.source_id: item for item in package.sources},
                                    performance_report=report)
    assert indexes["performance_contract"][("bundle", "SHARED")][0].role == "合同范围页（印刷第2/6页；合同首页待核）"

    _, appendix, index = render_layered_review(package, _render_bid(package), material_field_review=[receipt],
                                               field_review_identity=IDENTITY)
    group = index["performance_review"]["groups"][0]
    assert group["pages"][0]["label"] == indexes["performance_contract"][("bundle", "SHARED")][0].role
    assert sum(p.text.startswith("原图复核") for p in appendix.paragraphs) == 1
    assert sum("包内未见合同印刷第1页" in p.text for p in appendix.paragraphs) == 1
    assert not any("发票" in action or "拟派经理" in action for action in group["review_actions"])

    checklist = Document()
    append_performance_condition_summary(checklist, {key: value for key, value in report.items()
                                                    if key in {"R-WEST", "R-EAST"}})
    assert checklist.tables[0].rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    assert sum(p.text.startswith("原图核验事项") for p in checklist.paragraphs) == 1
    assert sum("包内未见合同印刷第1页" in p.text for p in checklist.paragraphs) == 1
    assert not any("发票" in p.text or "拟派经理" in p.text for p in checklist.paragraphs)
