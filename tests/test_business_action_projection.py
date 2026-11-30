from hashlib import sha256

import pytest
from docx import Document

from company_bid.models import DocumentPackage
from company_bid.operator_summary import project_business_actions, project_business_issue_display
from company_bid.rendering import render_package


def _package(tmp_path, rows, *, proof_issue=None):
    source_file = tmp_path / "采购原件.txt"
    source_file.write_text("\n\n".join(row[0] for row in rows), encoding="utf-8")
    sources, requirements, sections, issues = [], [], [], []
    for index, (quote, options) in enumerate(rows, 1):
        source_id, requirement_id, section_id = f"S-{index}", f"R-{index}", f"SEC-{index}"
        locator = f"word/document.xml/body/block[{index}]"
        if options.get("binding", True):
            bound = options.get("bound_text", quote)
            locator += f"; quote_sha256={sha256(bound.encode()).hexdigest()}"
        sources.append(dict(source_id=source_id, title="采购原件", path=source_file, locator=locator,
                            kind=options.get("kind", "tender"), provenance="synthetic",
                            synthetic=True, sha256=sha256(source_file.read_bytes()).hexdigest()))
        requirements.append(dict(requirement_id=requirement_id, text=quote, source_refs=[source_id],
                                 category=options.get("category", "commercial"), mandatory=options.get("mandatory", True),
                                 response_mode=options.get("mode", "procedure")))
        blocks = [dict(kind="paragraph", text="本节供填写本次已确认内容。", requirement_refs=[requirement_id])]
        if proof_issue == index:
            issues.append(dict(issue_id="M-001", section_id=section_id, requirement_refs=[requirement_id],
                               title="所需证明附件未能唯一匹配", reason="未找到候选公司证明。",
                               action="补充或明确选择对应证明页。", source_requirement=quote))
            blocks.append(dict(kind="issue", issue_id="M-001", requirement_refs=[requirement_id]))
        sections.append(dict(section_id=section_id, title=options.get("title", "商务响应"), blocks=blocks,
                             requirement_refs=[requirement_id], document_role=options.get("role", "response")))
    return DocumentPackage.model_validate(dict(schema_version="1.0", title="商务办理测试", preparation_note="仅供测试",
        synthetic=True, project=dict(project_id="TEST", name="测试项目", source_refs=["S-1"]),
        company=dict(company_id="TEST", name="测试投标人", source_refs=["S-1"]),
        sources=sources, requirements=requirements, sections=sections, issues=issues))


@pytest.mark.parametrize("mode", ["layered", "task_list", "full_trace"])
def test_bid_created_files_and_quote_fields_survive_saved_checklist(tmp_path, mode):
    filing = ("投标人应按发布的报价清单格式填报，在投标截止前提交报价清单 Excel 版，"
              "并提供与电子表格相对应的软件版，同时上传作为投标文件附件（只缺 Excel 版附件视为未响应）。")
    prices = ("报价表中应填写含税单价、不含税合计及增值税税额。"
              "报价保留三位小数，另有规定时依规定。")
    package = _package(tmp_path, [(filing, {"mode": "attachment"}),
                                  (prices, {"mode": "table", "title": "3 报价表"})], proof_issue=1)
    original = package.model_dump()
    output = render_package(package, tmp_path / mode, review_document_mode=mode)
    assert package.model_dump() == original
    index = output["review_document_index"]
    filing_action, quote_action = index["business_actions"]
    assert filing_action["fields"] == ("报价清单（Excel 版）", "报价清单（对应的软件版）")
    assert filing_action["destinations"][0] == "投标文件附件"
    assert "只缺 Excel 版附件视为未响应" in filing_action["source_requirement"]
    assert quote_action["fields"] == ("含税单价", "不含税合计", "增值税税额", "报价保留三位小数")
    assert quote_action["destinations"] == ("3 报价表",)
    assert all(row["task_fields_present"] and row["source_requirement_present"] for row in index["business_action_word_rows"])
    assert index["business_issue_display_originals"]["M-001"]["action"] == "补充或明确选择对应证明页。"
    bid = Document(output["bid_docx"]["path"])
    assert any("M-001：投标递交文件待制作" in p.text for p in bid.paragraphs)
    assert not any("所需证明附件未能唯一匹配" in p.text for p in bid.paragraphs)
    checklist = Document(output["issues_docx"]["path"])
    table, = [t for t in checklist.tables if t._tbl.xpath("./w:tblPr/w:tblCaption[@w:val='business_actions_v1']")]
    assert "对应待办 M-001" in table.rows[1].cells[2].text
    assert table.rows[1]._tr.xpath("./w:trPr/w:cantSplit")
    if mode == "layered":
        headings = [p.text for p in checklist.paragraphs]
        assert headings.index("商务填报与递交事项") < headings.index("经办分工")


def test_named_outputs_and_form_fields_can_be_projected_without_carrier_vocabulary(tmp_path):
    rows = [
        ("如采用标准接口，响应人须将接口说明与数据字典作为响应文件附件一并提交。", {"mode": "attachment"}),
        ("投标人须在商务承诺表中填写服务联系人和备用联系方式。", {"mode": "table"}),
        ("投标人须于开标前提交投标文件 PDF 版或 Word 版。", {"mode": "attachment"}),
        ("响应人须提交应答文件 PDF 版和营业执照扫描件。", {"mode": "attachment"}),
    ]
    actions = project_business_actions(_package(tmp_path, rows))
    assert [action.kind for action in actions] == ["submission_file", "form_field", "submission_file", "submission_file"]
    assert actions[0].fields == ("接口说明", "数据字典")
    assert actions[0].destinations == ("响应文件附件",)
    assert actions[0].source_requirement.startswith("如采用标准接口，")
    assert actions[1].destinations == ("商务承诺表",)
    assert actions[1].fields == ("服务联系人", "备用联系方式")
    assert actions[2].fields == ("投标文件（PDF 版）", "投标文件（Word 版）")
    assert "可选方式" in actions[2].instruction
    assert actions[3].fields == ("应答文件（PDF 版）",)
    assert "营业执照扫描件" in actions[3].source_requirement


def test_known_and_general_actions_survive_together_in_one_quoted_requirement(tmp_path):
    quote = ("投标人须将报价清单Excel版及接口说明作为投标文件附件提交。"
             "投标人须在报价表中填写增值税税额和服务联系人。"
             "投标人须在商务承诺表中填写备用联系方式。")
    actions = project_business_actions(_package(tmp_path, [(quote, {})]))
    assert [action.fields for action in actions] == [
        ("报价清单（Excel 版）",), ("接口说明",), ("增值税税额",), ("服务联系人",), ("备用联系方式",),
    ]
    assert actions[-1].destinations == ("商务承诺表",)


@pytest.mark.parametrize(("quote", "options"), [
    ("☐ 工程量清单限价。须提交报价清单 Excel 版。", {}),
    ("中标后投标人须提交报价文件 Excel 版，并在报价表填写增值税税额。", {}),
    ("甲方要求乙方提交报价文件 PDF 版。", {"title": "合同履约"}),
    ("投标人无需在报价表填写增值税税额。", {}),
    ("报价表中税额无需单列。", {}),
    ("响应人可提交报价文件 PDF 版。", {}),
    ("响应人须将技术服务清单作为投标文件附件提交。", {"mandatory": False}),
    ("投标人须提交报价文件 PDF 版。", {"binding": False}),
    ("投标人须提交报价文件 PDF 版。", {"bound_text": "仅测试不同的原文"}),
    ("投标人须在商务承诺表填写服务人员名单。", {"kind": "company_material"}),
    ("采购人将上传投标文件 PDF 版供查阅。", {}),
    ("投标人须将营业执照作为响应文件附件提交。", {}),
    ("投标人须将相关文件作为响应文件附件提交。", {}),
    ("招标人可提供报价清单 Excel 模板供下载。", {}),
])
def test_unsupported_or_nonoperative_source_does_not_become_a_bid_task(tmp_path, quote, options):
    package = _package(tmp_path, [(quote, options)])
    assert project_business_actions(package) == ()


def test_checked_and_unchecked_options_keep_distinct_scopes_and_issue_meaning(tmp_path):
    selected = "☑ 递交方式。投标人须上传响应文件 PDF 版。☐ 估价程序。还须上传报价清单 Excel 版。"
    mixed = "投标人须提交投标文件 PDF 版和营业执照扫描件。"
    package = _package(tmp_path, [(selected, {}), (mixed, {"mode": "attachment"})], proof_issue=2)
    actions = project_business_actions(package)
    assert [action.fields for action in actions] == [("响应文件（PDF 版）",), ("投标文件（PDF 版）",)]
    display, originals = project_business_issue_display(package, actions)
    assert display is package
    assert originals == {}
