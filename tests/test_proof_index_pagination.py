import pytest
from docx.oxml.ns import qn

from company_bid.models import DocumentPackage
from company_bid.rendering import _render_bid
from test_batch5_parity import _paragraph, _section, _table
from test_review_proof_navigation import _audit_proof, _package, _proof


@pytest.mark.parametrize("tail", ["pending", "explicit_page", "source_form"])
def test_proof_indexes_flow_after_pending_items_and_respect_form_boundary(tmp_path, tail):
    requirement = {"requirement_id": "R", "category": "qualification", "evaluation_category": "preliminary",
                   "source_refs": ["tender"], "text": "序号\t评审项目\t评审标准\n"
                   "1\t业绩要求\t核对类似项目业绩。\n2\t财务要求\t提交审计报告。"}
    performance = _proof(tmp_path, "CONTRACT", "既有项目", library_category="performance_contract",
                         library_summary="页面/文件角色：合同封面兼首页")
    audit = _audit_proof(tmp_path, "AUDIT", "审计意见首页", "审计意见首页")
    baseline = _package(tmp_path, [performance, audit], requirements=[requirement]).model_dump()
    issue = {"issue_id": "M-001", "section_id": "TAIL", "requirement_refs": ["R"], "title": "需确认办理范围",
             "reason": "待确认", "action": "从原件确认办理范围。", "source_requirement": requirement["text"]}
    blocks = [{"kind": "issue", "issue_id": issue["issue_id"]}]
    if tail == "source_form":
        blocks[:0] = [_table("TAIL", "FORM", "确认表", ["项目", "结果"], [["确认范围", ""]], column_widths=[3, 5]),
                      _paragraph("响应人：　（盖单位章）", source_refs=["tender"])]
    final = _section("TAIL", "补充响应与待核事项", blocks)
    final["start_on_new_page"] = tail == "explicit_page"
    document = _render_bid(DocumentPackage.model_validate(
        baseline | {"sections": [*baseline["sections"], final], "issues": [issue]}))

    paragraphs = document.paragraphs
    heading = next(p for p in paragraphs if p.text == final["title"])
    pending = next(p for p in paragraphs if issue["issue_id"] in p.text)
    first, second = [p for p in paragraphs if p.text in {"业绩证明页索引", "财务审计证明页索引"}]
    assert pending._p.getnext() is first._p
    assert "从原件确认办理范围。" in pending.text and "待补清单同编号" in pending.text
    assert bool(first.paragraph_format.page_break_before) == (tail != "pending")
    assert second.paragraph_format.page_break_before is None
    for index in (first, second):
        assert index.paragraph_format.keep_with_next
        assert index._p.getnext().xpath("./w:pPr/w:keepNext")
        assert index._p.getnext().getnext().tag == qn("w:tbl")
    if tail == "pending":
        assert heading.paragraph_format.keep_with_next and heading._p.getnext() is pending._p
    if tail == "source_form":
        source_form = document.tables[1]
        assert source_form.cell(1, 0).text == "确认范围" and source_form.cell(1, 1).text == ""
        assert pending._p.getprevious().xpath("./w:r/w:t/text()") == ["响应人：　（盖单位章）"]
