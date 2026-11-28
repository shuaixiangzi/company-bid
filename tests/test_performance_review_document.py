from docx import Document
from PIL import Image
import pytest

from company_bid.models import DocumentPackage, file_sha256
from company_bid.rendering import _render_bid, render_package
from company_bid.review_document import render_layered_review
from test_review_document import review_package


def performance_package(tmp_path):
    data = review_package(tmp_path).model_dump(mode="json")
    data["synthetic"] = False
    main = {"section_id": "S-PROOFS", "title": "工程合同附件", "requirement_refs": [], "blocks": []}
    review = {"section_id": "S-PROOFS-REVIEW", "title": "公司资料参考", "requirement_refs": ["R-004"],
              "document_role": "review", "blocks": []}
    data["sections"].extend([main, review])
    tender = next(source for source in data["sources"] if source["source_id"] == "S-TENDER")
    statements = (
        ("R-WEST", "qualification", "qualification", "pdf/page[7]/line[2]",
         "西标段资格要求：近三年至少2项类似工程业绩。须提交合同首页、服务范围页和签署页，"
         "或成交通知书。日期以合同签订日期或成交通知书出具日期为准。不接受验收证明。"),
        ("R-EAST", "commercial", "commercial", "pdf/page[36]/line[1]; through=pdf/page[37]/line[0]",
         "东标段企业业绩：每项类似工程业绩加3分，须提供竣工验收文件，包含参与验收\t3\n\t\t的单位及人员、"
         "验收的内容、结论。以验收文件签署日期为准。"),
        ("R-ARCHIVE", "qualification", "qualification", "pdf/page[41]/line[0]",
         "企业业绩资料汇总表，可附订单及用户评价材料。"),
        ("R-PERSON", "technical", "technical", "pdf/page[42]/line[0]",
         "项目负责人业绩：须提供项目合同，每项得1分。"),
    )
    for requirement_id, category, evaluation, locator, text in statements:
        source_ref = f"S-{requirement_id}"
        data["sources"].append({**tender, "source_id": source_ref, "locator": locator})
        data["requirements"].append({"requirement_id": requirement_id, "text": text, "category": category,
                                     "response_mode": "attachment", "source_refs": [source_ref],
                                     "evaluation_category": evaluation if evaluation != "qualification" else None})
        main["requirement_refs"].append(requirement_id)
        main["blocks"].append({"kind": "paragraph", "text": text, "content_role": "neutral",
                               "requirement_refs": [requirement_id], "source_refs": [source_ref]})

    evidence = (
        (main, "A-WEST-1", "SHARED", "旧项目甲", 1, 2, "合同标的及金额页", "R-WEST", True),
        (main, "A-WEST-2", "SHARED", "旧项目甲", 2, 2, "用户证明（函中提到验收报告）", "R-WEST", True),
        (main, "SHARED", None, "旧项目乙", 1, 1, "成交通知书", "R-WEST", True),
        (main, "A-EAST", None, "旧项目丙", 1, 1, "竣工验收文件", "R-EAST", False),
        (review, "A-REVIEW-ONLY", None, "附录专用项目", 1, 1, "合同签署页", "R-004", True),
    )
    for offset, (section, attachment_id, bundle_id, title, index, total, label, requirement_id, direct) in enumerate(evidence):
        path = tmp_path / f"proof-{offset}.png"
        Image.new("RGB", (64, 64), (offset * 15, 0, 0)).save(path)
        original = path if direct else tmp_path / "original-not-image.txt"
        if not direct:
            original.write_text("合成异源测试", encoding="utf-8")
        source_ref = f"S-{attachment_id}"
        source = {"source_id": source_ref, "kind": "company_material", "provenance": "derived_from_bid",
                  "title": f"{title}－{label}", "path": str(original), "sha256": file_sha256(original), "locator": "原件",
                  "library_category": "performance_contract",
                  "library_summary": f"页面/文件角色：{label} | 含验收报告：是"}
        data["sources"].append(source)
        data["attachments"].append({"attachment_id": attachment_id, "section_id": section["section_id"],
                                    "title": title, "path": str(path), "sha256": file_sha256(path), "bundle_id": bundle_id,
                                    "page_index": index, "page_count": total, "source_refs": [source_ref],
                                    "requirement_refs": [requirement_id], "description": f"合成页 {offset} 含验收报告：是"})
        section["blocks"].append({"kind": "attachment", "attachment_id": attachment_id,
                                  "requirement_refs": [requirement_id], "source_refs": [source_ref]})
    return DocumentPackage.model_validate(data)


def test_performance_review_separates_proof_routes_and_reports_only_embedded_project_pages(tmp_path):
    package = performance_package(tmp_path)
    result = render_package(package, tmp_path / "result", review_document_mode="layered", material_review_report={
        "proof_groups": [{"group_id": "UNATTACHED", "title": "目录远端项目包", "registered_category": "performance_contract"}],
    })
    review = result["review_document_index"]["performance_review"]
    qualification, scoring = review["rules"]
    assert qualification["requirement_id"] == "R-WEST" and qualification["paths"] == ["contract", "notice"]
    assert qualification["path_relation"] == "alternative"
    assert scoring["requirement_id"] == "R-EAST" and scoring["paths"] == ["acceptance"]
    assert scoring["acceptance_checks"] == ["验收单位及人员", "内容"]
    assert scoring["locations"][0].endswith("第36至37页，原文行2")
    assert review["qualification_result"] == "not_determined"
    first, notice, unidentified = review["groups"]
    assert {group["title"] for group in review["groups"]} == {"旧项目甲", "旧项目乙", "旧项目丙"}
    assert (first["group_kind"], first["group_id"]) == ("bundle", "SHARED")
    assert (notice["group_kind"], notice["group_id"]) == ("single", "SHARED")
    assert first["pages"][0]["label"] == "合同标的及金额页"
    assert first["pages"][0]["roles"] == ["contract"]
    assert first["pages"][1]["roles"] == ["user"]
    assert first["checks"][0]["associated"] and not first["checks"][1]["associated"]
    assert "首页、范围页、签署页未单列" in first["checks"][0]["instruction"]
    assert "用户证明另列" in first["checks"][1]["instruction"] and "验收材料第2页" not in first["checks"][1]["instruction"]
    assert "通知书第1页，核通知书出具日" in notice["checks"][0]["instruction"]
    assert unidentified["pages"][0]["label"] == "页别待核" and not unidentified["pages"][0]["roles"]
    main = Document(result["issues_docx"]["path"])
    appendix = Document(result["review_appendix_docx"]["path"])
    assert any("《办理与诊断附录》开头“业绩逐包核验”" in paragraph.text for paragraph in main.paragraphs)
    assert all("旧项目甲" not in paragraph.text for paragraph in main.paragraphs)
    titles = [paragraph.text for paragraph in appendix.paragraphs if paragraph.style.name == "Heading 1"]
    assert titles[0] == "业绩逐包核验"
    matrix = appendix.tables[0]
    assert matrix.cell(0, 0).text == "项目／证明组"
    assert "工程合同附件" in matrix.cell(1, 0).text
    assert "2/2　用户证明" in matrix.cell(1, 1).text
    assert qualification["display_id"] in matrix.cell(1, 2).text and scoring["display_id"] in matrix.cell(1, 2).text


def test_an_attachment_without_a_matching_word_image_is_excluded_from_matrix(tmp_path):
    package = performance_package(tmp_path)
    bid = _render_bid(package)
    absent = next(shape for shape in bid.inline_shapes if shape._inline.docPr.get("descr") == "合成页 1 含验收报告：是")
    absent._inline.getparent().remove(absent._inline)
    _, _, index = render_layered_review(package, bid)
    first = index["performance_review"]["groups"][0]
    assert [page["page_index"] for page in first["pages"]] == [1]
    assert first["page_count"] == 2
    assert "用户证明另列" not in first["checks"][1]["instruction"]


@pytest.mark.parametrize(("proof_text", "expected", "pending"), [
    ("须同时提交合同、竣工验收报告及发票。", "joint", "本条要求并交，翻图核实并补件"),
    ("须提交合同、竣工验收报告或发票，组合条件见投标人须知。", "unresolved", "回原文核联用或择一及补件范围"),
])
def test_combined_and_unresolved_routes_cannot_be_treated_as_optional(tmp_path, proof_text, expected, pending):
    package = performance_package(tmp_path)
    data = package.model_dump(mode="json")
    west = next(item for item in data["requirements"] if item["requirement_id"] == "R-WEST")
    west["text"] = "西标段资格要求：近三年至少2项类似工程业绩。" + proof_text
    package = DocumentPackage.model_validate(data)
    _, _, index = render_layered_review(package, _render_bid(package))
    review = index["performance_review"]
    rule = review["rules"][0]
    assert rule["path_relation"] == expected
    check = review["groups"][0]["checks"][0]["instruction"]
    assert rule["paths"] == ["contract", "acceptance", "invoice"]
    assert f"未定位验收材料页，{pending}" in check
    assert f"未定位发票页，{pending}" in check
    assert "如走此路径" not in check
