import hashlib
import re
from copy import deepcopy

import pytest
from docx import Document
from docx.oxml.ns import qn
from PIL import Image

from company_bid.extraction import _id
from company_bid.models import DocumentPackage, DocumentStyle, PreparedBid, SectionPlan, TableSpec, WritingTask, file_sha256
from company_bid.planning import _table_header_rows, plan_bid
from company_bid.platform.engine import _automatic_config
from company_bid.provider import ChatConfig
from company_bid.rendering import _render_bid, _render_table
from company_bid.response_organization import organize_response
from company_bid.writing_plan import _clean_writing_title, structure_technical_scoring
from test_planning import Context, add_unit, cite, extract, fixture, no_call, requirement, response


def test_platform_writing_defaults_fit_direct_chat_contract():
    config = _automatic_config("deepseek", pause_before_writing=False, recordings={})
    provider = ChatConfig(**{key: value for key, value in config["provider"].items() if key != "mode"})
    assert (provider.max_output_tokens, provider.timeout_seconds, provider.max_attempts) == (16000, 180, 1)
    assert (config["structured_provider"]["max_output_tokens"], config["structured_provider"]["timeout_seconds"]) == (32000, 150)


def test_wrapped_pdf_score_rows_create_individual_tasks_without_losing_a_character():
    text = ("3）技术部分评分标准\n序\n号\t评审项目\t分值\n(分)\t评审标准\n"
            "1\t组织机构\t4\t核对分工及协调接口\n"
            "2\t施工方案\t10\t应包括工艺\n控制与关键记录\n"
            "3\t进度保障措施\t8\t列出里程碑\n"
            "4\t机械设备投入\t6\t核对调配计划\n"
            "序\n号\t评审项目\t分\n值\t评审标准\n"
            "5\t安全保障措施\t6\t核对危险源\n"
            "6\t质量保障\n措施\t6\t核对检验方法\n合计\t40")
    citation = {"source_id": "T", "block_id": "B", "locator": "native/table", "quote": text,
                "quote_sha256": hashlib.sha256(text.encode()).hexdigest()}
    details = {"R": {"text": text, "category": "technical", "response_mode": "writing", "citations": [citation]}}
    original = deepcopy(details)
    task = WritingTask(unit_id="W", title="评分响应", objective="落实评分要求", must_cover=[text],
                       requirement_refs=["R"], forbidden_fields=["公司事实须有来源"], completion_criteria=["覆盖原文"],
                       operation="bounded_new_draft", no_reference_reason="无冻结参考")
    section = SectionPlan(section_id="S", title="技术响应", kind="technical", requirement_refs=["R"],
                          writing_tasks=[task]).model_dump()
    blocks = {"B": {"source_id": "T", "block_id": "B", "unit_id": "PAGE", "locator": "native/table",
                    "text": text, "ordinal": 1}}
    result = structure_technical_scoring([section], details, blocks,
        {"PAGE": {"role": "tender", "coverage": {"status": "read"}}}, {"T": {"sha256": "a" * 64}}, [], [])
    tasks = SectionPlan.model_validate(section).writing_tasks
    assert [task.title for task in tasks] == ["组织机构", "施工方案", "进度保障措施", "机械设备投入", "安全保障措施", "质量保障措施"]
    assert "\n".join(task.must_cover[0] for task in tasks) == text
    assert tasks[-1].must_cover[0].endswith("合计\t40")
    assert len({task.unit_id for task in tasks}) == 6
    assert all(row["source_citations"] == [citation] for row in result["score_rows"])
    assert details == original


@pytest.mark.parametrize(("source", "expected"), [
    ("施工组织：" + "按要求完成工序与交接" * 10, "施工组织"),
    ("附表三：劳动力计划表\n1. 正文", "劳动力计划表"),
    ("进度安排\t责任人\t完成条件", "进度安排"),
    ("组织   计划\n逐项验收。", "组织 计划"),
    ("合计\t40", "技术响应"),
    ("这是一段未提供标题的连续说明" * 8, "技术响应"),
])
def test_writing_title_cleaner(source, expected):
    assert _clean_writing_title(source, "技术响应") == expected


def _package(plan):
    tables = {table["table_id"]: table for table in plan["tables"]}
    sections = []
    for section in plan["sections"]:
        refs = {"requirement_refs": section["requirement_refs"]}
        blocks = [{key: item[key] for key in ("kind", "text", "source_refs", "fact_refs")} |
                  {**refs, "content_role": "neutral"} if item["kind"] == "paragraph" else
                  {**refs, "kind": "table", "table": tables[item["table_ref"]]} for item in section["fixed_content"]]
        blocks.extend({**refs, "kind": "attachment", "attachment_id": aid} for aid in section["attachment_refs"])
        blocks.extend({"kind": "issue", "issue_id": issue["issue_id"], "requirement_refs": issue["requirement_refs"]}
                      for issue in plan["issues"] if issue["section_id"] == section["section_id"])
        sections.append({key: section[key] for key in ("section_id", "title", "requirement_refs", "document_role",
                        "render_body", "level", "start_on_new_page", "native_format")} | {"blocks": blocks})
    return DocumentPackage.model_validate({key: value for key, value in plan.items() if key not in
        {"tables", "sections", "input_kind"}} | {"title": "合成投标文件", "sections": sections})


def test_form_outline_routes_cover_proof_declaration_and_original_rules(tmp_path):
    manifest, parsed = fixture(tmp_path)
    license_image = tmp_path / "license.png"
    Image.new("RGB", (64, 96), "white").save(license_image)
    manifest["attachments"] = [{"attachment_id": "LICENSE", "title": "营业执照复印件", "section_id": "unassigned",
        "description": "合成证明", "path": str(license_image), "sha256": file_sha256(license_image),
        "source_refs": ["company"], "requirement_refs": ["unassigned"], "synthetic": True}]

    def line(identity, text):
        return add_unit(parsed, identity, text, origin="native")

    proof = line("PROOF", "投标人须提供营业执照复印件。")
    declaration = line("DECLARATION", "（1）单位负责人为同一人或存在控股管理关系的单位情况说明（格式自制）")
    rule = line("RULE", "信誉条件按招标文件规定核查，虚假资料将导致否决投标。")
    banner = line("BANNER", "第八章 投标文件格式")
    toc = line("TOC", "七、资格审查资料")
    cover = line("COVER", "（项目名称） 标段施工招标")
    cover_lines = [line(f"C{i}", text) for i, text in enumerate(("投标文件", "投标人：____", "法定代表人：____", "年 月 日"))]
    qualification = line("QUAL", "七、资格审查资料")
    qual_text = line("QBODY", "本节收录投标人基本情况及证明资料。")
    basic = line("BASIC", "（一）投标人基本情况表")
    basic_text = line("BBODY", "填写投标人名称：____")
    other = line("OTHER", "八、其他材料")
    other_text = line("OBODY", "本节收录招标文件要求的其他响应及附件。")
    forms = [(banner, [], 1), (toc, [], 1), (cover, cover_lines, 1), (qualification, [qual_text], 1),
             (basic, [basic_text], 2), (other, [other_text], 1)]

    def candidate(payload):
        return response(payload, [requirement(proof, category="qualification", mode="attachment", attachment_keywords=["营业执照"]),
            requirement(declaration, category="commercial", mode="fixed_text"),
            requirement(rule, category="qualification", mode="factual_response")],
            formats=[{"title": title["text"], "level": level, "citation": cite(title),
                      "content_block_ids": [item["block_id"] for item in body]} for title, body, level in forms])

    extracted = extract(Context(), parsed, manifest, candidate)
    frozen = deepcopy(extracted)
    ctx = Context()
    plan = plan_bid(ctx, extracted, parsed, manifest, no_call, {"organize_response": True})
    assert extracted == frozen
    PreparedBid.model_validate(plan)
    package = _package(plan)
    cover_section = next(s for s in package.sections if s.section_id == package.prescribed_cover_section_id)
    assert cover_section.title == cover["text"]
    formal = next(s for s in package.sections if s.title == basic["text"])
    attachment, = package.attachments
    assert attachment.section_id == formal.section_id
    assert set(attachment.requirement_refs) <= set(formal.requirement_refs)
    assert any(issue.section_id == formal.section_id and set(issue.requirement_refs) == set(attachment.requirement_refs)
               for issue in package.issues)
    assert len([s for s in package.sections if s.title == toc["text"] and s.document_role == "review"]) == 1
    assert next(s for s in package.sections if s.title == banner["text"]).document_role == "review"
    rule_ref = next(r.requirement_id for r in package.requirements if r.text == rule["text"])
    assert any(s.document_role == "review" and rule_ref in s.requirement_refs for s in package.sections)
    supplement = next(s for s in package.sections if s.title == "补充响应与待核事项")
    assert rule_ref in supplement.requirement_refs
    declaration_section = next(s for s in package.sections if s.title.endswith("控股管理关系情况说明"))
    assert declaration_section.level == 2
    assert package.sections[package.sections.index(declaration_section) - 1].title == other["text"]

    bid = _render_bid(package)
    assert not bid.sections[0]._sectPr.xpath("./w:pgNumType")
    assert [p.text for p in bid.paragraphs if p.style.name == "Title"] == [cover["text"]]
    assert sum(p.text == "投标文件" for p in bid.paragraphs) == 1
    assert [p.text for p in bid.paragraphs if p.style.name == "Heading 1"] == [qualification["text"], other["text"]]
    assert any(p.text == supplement.title and p.style.name == "Normal" for p in bid.paragraphs)
    assert rule["text"] not in [p.text for p in bid.paragraphs], [
        (s.title, s.document_role, b.text) for s in package.sections for b in s.blocks
        if b.kind == "paragraph" and rule["text"] in b.text]


@pytest.mark.parametrize(("kind", "title"), [
    ("enterprise_qualification", "（一）投标人基本情况表"),
    ("iso_quality", "（一）投标人基本情况表"),
    ("quality_management_certificate", "（一）投标人基本情况表"),
    ("anti_corrosion_construction_qualification", "七、资格审查资料"),
    ("financial_audit_report", "（二）近年财务状况表"),
    ("performance_acceptance", "（三）近年完成的类似项目情况表"),
    ("bank_account_license", "三、投标保证金"),
    ("personnel_proof_package", "五、项目管理机构"),
])
def test_proof_category_routes_complete_pages_and_their_issue(kind, title):
    original_text = "投标人须附原件复印件。"
    required = {"requirement_id": "R", "text": original_text, "category": "qualification",
                "response_mode": "attachment", "source_refs": ["T"]}
    structural = {"requirement_id": "FORM-REF", "text": title, "category": "procedure",
                  "response_mode": "fixed_text", "source_refs": ["F"]}
    source = SectionPlan(section_id="SOURCE", title=original_text, kind="facts", requirement_refs=["R"],
        source_refs=["T"], attachment_refs=["A1", "A2"], fixed_content=[{"kind": "paragraph", "text": original_text,
            "source_refs": ["T"]}]).model_dump()
    destination = SectionPlan(section_id=_id("SEC-", "FORMAT"), title=title, kind="facts",
        requirement_refs=["FORM-REF"], source_refs=["F"], fixed_content=[{"kind": "paragraph", "text": "原式。",
            "source_refs": ["F"]}]).model_dump()
    sections = [destination, source]
    attachments = [{"attachment_id": aid, "section_id": "SOURCE", "bundle_id": "B", "requirement_refs": ["R"],
                    "source_refs": ["C"], "page_index": i, "page_count": 2} for i, aid in enumerate(("A1", "A2"), 1)]
    issue = {"issue_id": "M-001", "title": "核对有效期", "section_id": "SOURCE", "requirement_refs": ["R"],
             "reason": "核对原件条件", "action": "核对原件", "source_requirement": original_text, "severity": "warning"}
    requirements = [required, structural]
    report = organize_response(sections, requirements, {r["requirement_id"]: r for r in requirements},
        [{"format_id": "FORMAT", "title": title}], {}, [issue], attachments, {},
        {"proof_groups": [{"proof_kind": kind, "attachment_ids": ["A1", "A2"]}]})
    assert source["document_role"] == "review" and source["fixed_content"][0]["text"] == original_text
    assert destination["attachment_refs"] == ["A1", "A2"]
    assert all(item["section_id"] == issue["section_id"] == destination["section_id"] for item in attachments)
    assert destination["requirement_refs"] == ["FORM-REF", "R"]
    assert report["proof_relocations"][0]["requirement_refs"] == ["R"]


def test_review_index_word_fields_link_only_unambiguous_blank_rows(tmp_path):
    manifest, _ = fixture(tmp_path)
    requirement_data = {"requirement_id": "R", "text": "按表列出所附证明所在页。", "category": "procedure",
                        "response_mode": "fixed_text", "source_refs": ["tender"]}
    refs = {"requirement_refs": ["R"]}
    names = ["评审因素", "评审标准", "投标人应答", "所在页码"]
    values = [names, ["营业执照", "核对主体信息", "", ""], ["未知专用编码", "核对代码", "", ""],
              ["营业执照", "核对已有页码", "", "18"], ["工期", "按规定期限", "", ""]]
    index = {"section_id": "INDEX", "title": "初步评审索引表", **refs, "blocks": [{"kind": "table", **refs, "table": {
        "table_id": "T", "section_id": "INDEX", "title": "初步评审索引表", **refs, "columns": names,
        "source_refs": ["tender"], "header_from_columns": False, "repeat_header_rows": 1,
        "rows": [[{"text": text} for text in row] for row in values]}}]}
    destinations = [{"section_id": f"S{i}", "title": title, "level": 2, **refs,
                     "blocks": [{"kind": "paragraph", "text": "保留原件及相关响应。"}]}
                    for i, title in enumerate(("投标人基本情况表", "现场工期安排", "设备工期安排"))]
    package = DocumentPackage.model_validate({key: manifest[key] for key in ("project", "company", "sources")}
        | {"synthetic": True, "title": "合成标书", "preparation_note": "索引测试", "requirements": [requirement_data],
           "sections": [index, *destinations]})
    path = tmp_path / "index.docx"
    _render_bid(package).save(path)
    doc = Document(path)
    headings = [p for p in doc.paragraphs if p.style.name in {"Heading 1", "Heading 2"}]
    names = [p._p.xpath("./w:bookmarkStart")[0].get(qn("w:name")) for p in headings]
    assert len(set(names)) == len(headings) == 4
    assert all(re.fullmatch(r"bid_sec_\d+", name) for name in names)
    for heading in headings:
        start, = heading._p.xpath("./w:bookmarkStart")
        end, = heading._p.xpath("./w:bookmarkEnd")
        assert start.get(qn("w:id")) == end.get(qn("w:id"))
    table, = doc.tables
    field, = table.cell(1, 3)._tc.xpath(".//w:instrText")
    assert field.text.strip() == f"PAGEREF {names[1]} \\h"
    assert all(not table.cell(i, 3)._tc.xpath(".//w:instrText") for i in (0, 2, 3, 4))
    assert [table.cell(i, 3).text for i in (2, 3, 4)] == ["", "18", ""]


def test_horizontal_compound_header_repeats_both_rows_but_never_continuation():
    rows = [["工种", "按工程施工阶段投入劳动力情况", "", ""],
            ["", "阶段1", "阶段2", "阶段3"], ["安装工", "2", "4", "1"], ["电工", "1", "3", "2"]]
    merges = [{"row": 0, "column": 1, "col_span": 3}]
    title = "附表三：劳动力计划表"
    native = {"origin": "native"}
    repeat = _table_header_rows(native, rows, merges, title)
    assert repeat == 2
    assert _table_header_rows(native, rows[2:], [], title) == 0
    assert _table_header_rows(native, [["项目名称", ""], ["投标人", ""]], [], "基本情况表") == 0
    spec = TableSpec(table_id="T", section_id="S", title=title, columns=["C1", "C2", "C3", "C4"],
        rows=[[{"text": text} for text in row] for row in rows], merges=merges, source_refs=["SRC"],
        requirement_refs=["R"], header_from_columns=False, repeat_header_rows=repeat)
    table = _render_table(Document(), spec, {}, DocumentStyle())
    assert [bool(row._tr.xpath("./w:trPr/w:tblHeader")) for row in table.rows] == [True, True, False, False]
