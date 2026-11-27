from copy import deepcopy

from docx import Document
import pytest

from company_bid.extraction import extract_requirements
from company_bid.models import DocumentPackage, DocumentStyle, TableSpec
from company_bid.planning import _guard_historical_table_fills, _table_header_rows, plan_bid
from company_bid.rendering import _render_bid, _render_table
from company_bid.review_document import _risk_summary, render_layered_review
from test_layered_review_document import visible
from test_planning import Context, add_unit, cite, extract, fixture, no_call, response
from test_prescribed_cover_rendering import package_data
from test_readable_source_degradation import auto_context
from test_review_document import review_package
from test_source_selected_citations import block, fixture as selected_fixture, live_candidate, selected
from test_table_context_mapping import historical_source


@pytest.mark.parametrize(("title", "rows", "project", "owner"), [
    ("近年完成的类似项目情况表",
     [["项目地点", "原件已给地点"], ["项目名称", ""], ["建设单位", ""], ["竣工日期", ""]],
     (1, 1), (2, 1)),
    ("正在施工和新承接的项目情况表",
     [["项目名称", ""], ["委托方", ""], ["合同价格（万元）", ""], ["开工日期", ""]],
     (0, 1), (1, 1)),
    ("主要人员简历表",
     [["姓名", ""], ["项目名称", ""], ["业主", ""], ["担任职务", ""]],
     (1, 1), (2, 1)),
    ("业绩一览表",
     [["序号", "项目名称", "甲方名称", "服务期限"], ["1", "", "", ""]],
     (1, 1), (1, 2)),
])
def test_history_guard_protects_record_identity_and_owner(title, rows, project, owner):
    caption, table, current, manifest = historical_source()
    manifest["company"] = {"name": "填报单位"}
    caption["text"] = title
    table.update(rows=rows, column_widths=[1] * len(rows[0]))
    company = {"fact_id": "BIDDER", "label": "投标人名称", "value": "填报单位", "source_refs": ["S"]}
    facts = {fact["fact_id"]: fact for fact in (current, company)}
    original = {project: current["fact_id"], owner: company["fact_id"]}
    kept, report = _guard_historical_table_fills(table, {"GRID": table}, original, facts, manifest, section_heading=caption)
    assert kept == {}
    assert report["scope"] == "historical_performance"
    assert {(item["row"], item["column"]) for item in report["blocked"]} == {project, owner}
    assert report["source_caption"]["block_id"] == caption["block_id"]
    assert original == {project: "CURRENT", owner: "BIDDER"}


@pytest.mark.parametrize(("rows", "merges", "count"), [
    ([["序号", "设备名称", "配置", ""], ["", "", "型号", "数量"], ["1", "压力计", "通用", "2"]],
     [{"row": 0, "column": 0, "row_span": 2}, {"row": 0, "column": 1, "row_span": 2},
      {"row": 0, "column": 2, "col_span": 2}], 2),
    ([["7.", "测温仪", "通用", "2"], ["8", "压力计", "通用", "3"]], [], 0),
    ([["项目名称", ""], ["投标人名称", ""], ["报价", ""]], [], 0),
    ([["测温仪", "持续记录作业现场温度。", "检查完毕"], ["压力计", "现场采集", "通过"]], [], 0),
])
def test_native_header_inference_emits_only_leading_labels(rows, merges, count):
    block = {"origin": "native", "rows": rows, "merges": merges, "header_rows": []}
    original = deepcopy(block)
    repeat = _table_header_rows(block, rows, merges, "设备配置表")
    doc = Document()
    table = TableSpec(table_id="TABLE", section_id="SEC", title="设备配置表",
                      columns=[f"C{i}" for i in range(len(rows[0]))], rows=[[{"text": text} for text in row] for row in rows],
                      source_refs=["T"], requirement_refs=["R"], header_from_columns=False, repeat_header_rows=repeat,
                      merges=merges)
    _render_table(doc, table, {}, DocumentStyle())
    assert [i for i, row in enumerate(doc.tables[0].rows) if row._tr.xpath("./w:trPr/w:tblHeader")] == list(range(count))
    assert block == original


def test_prescribed_cover_uses_section_zero_and_leaves_short_notes_inline(tmp_path):
    manifest, parsed = fixture(tmp_path)
    heading = add_unit(parsed, "COVER", "封面", origin="native")
    cover = [add_unit(parsed, f"FORM{i}", text, origin="native") for i, text in enumerate(
        ("项目名称：____", "投标人：____", "法定代表人签字：____", "年 月 日"))]
    body = add_unit(parsed, "MAIN", "一、实施方案", origin="native")
    text = add_unit(parsed, "PLAN", "技术安排以上述招标要求为准。", origin="native")
    note = add_unit(parsed, "NOTE", "二、补充说明", origin="native")
    note_text = add_unit(parsed, "NOTE_TEXT", "现场安排以确认通知为准。", origin="native")

    def candidate(payload):
        return response(payload, formats=[
            {"title": title["text"], "level": 1, "citation": cite(title),
             "content_block_ids": [item["block_id"] for item in content]}
            for title, content in [(heading, cover), (body, [text]), (note, [note_text])]])

    prepared = plan_bid(Context(), extract(Context(), parsed, manifest, candidate), parsed, manifest, no_call, {})
    assert prepared["prescribed_cover_section_id"]
    data = package_data(prepared)
    data.pop("input_kind")
    data.pop("tables")
    for section in data["sections"]:
        if section["title"] == note["text"]:
            section["start_on_new_page"] = True
    bid = _render_bid(DocumentPackage.model_validate(data))
    cover_section, toc_section, body_section = bid.sections
    assert not cover_section._sectPr.xpath("./w:pgNumType")
    assert "PAGE" not in cover_section.footer._element.xml
    assert all("PAGE" in section.footer._element.xml for section in (toc_section, body_section))
    assert visible(bid).count("项目名称：____") == 1
    assert next(p for p in bid.paragraphs if p.text == heading["text"]).style.name == "Title"
    assert not next(p for p in bid.paragraphs if p.text == note["text"]).paragraph_format.page_break_before


def test_readable_orphans_use_original_outline_and_keep_discipline_in_review(tmp_path):
    manifest, parsed = selected_fixture(tmp_path)
    carrier = block(parsed, "R", "请逐项核对交付准备工作。")
    items = [
        block(parsed, "SEC", "一、现场服务安排"),
        block(parsed, "BODY", "此处核对服务地点及人员分工。"),
        block(parsed, "SUB", "附表一 评审索引表"),
        block(parsed, "SUB_BODY", "填报投标文件中的索引页码：____"),
        block(parsed, "DISCIPLINE", "投标纪律"),
        block(parsed, "RULE", "不得干预评标过程，否则否决投标。"),
    ]

    def candidate(ctx, task, unit, payload, validate):
        values = live_candidate(payload, selected(carrier))
        values["requirements"][0].update(category="procedure", response_mode="procedure")
        values["unresolved_block_ids"] = [item["block_id"] for item in items]
        return validate(values)

    ctx = auto_context()
    extracted = extract_requirements(ctx, parsed, manifest, candidate, {})
    ctx = auto_context()
    plan = plan_bid(ctx, extracted, parsed, manifest, None, {})
    sections = {section["title"]: section for section in plan["sections"]}
    assert sections[items[0]["text"]]["level"] == 1
    assert sections[items[2]["text"]]["level"] == 2
    review = next(section for section in plan["sections"] if any(
        item["text"] == items[-1]["text"] for item in section["fixed_content"]))
    assert review["document_role"] == "review" and review["source_refs"]
    assert "原文结构待核" not in "".join(sections)
    assert any(issue["title"] == "表格与格式核对" for issue in plan["issues"])
    assert any(items[-1]["text"] in row["quote"] for row in ctx.captures["n3-planning-report"]["format_review_findings"])
    data = package_data(plan)
    data.pop("input_kind")
    data.pop("tables")
    for section, original in zip(data["sections"], plan["sections"], strict=True):
        section.update(level=original["level"], document_role=original.get("document_role", "response"),
                       render_body=original["render_body"])
        for paragraph in section["blocks"]:
            if paragraph["kind"] == "paragraph":
                paragraph["requirement_refs"] = original["requirement_refs"]
    bid = _render_bid(DocumentPackage.model_validate(data))
    assert [(p.text, p.style.name) for p in bid.paragraphs if p.text in {items[0]["text"], items[2]["text"]}] == [
        (items[0]["text"], "Heading 1"), (items[2]["text"], "Heading 2")]
    assert "投标纪律" not in visible(bid) and items[-1]["text"] not in visible(bid)


def test_procedural_quote_routes_to_review_with_original_id_and_n2_unchanged(tmp_path):
    manifest, parsed = selected_fixture(tmp_path)
    rule = block(parsed, "RULE", "本次招标不接受联合体投标。")

    def candidate(ctx, task, unit, payload, validate):
        values = live_candidate(payload, selected(rule))
        values["requirements"][0].update(category="commercial", response_mode="fixed_text")
        return validate(values)

    extracted = extract_requirements(auto_context(), parsed, manifest, candidate, {})
    frozen = deepcopy(extracted)
    ctx = auto_context()
    plan = plan_bid(ctx, extracted, parsed, manifest, None, {})
    requirement, = plan["requirements"]
    section, = plan["sections"]
    action, = plan["review_actions"]
    assert section["document_role"] == "review"
    assert requirement["requirement_id"] == extracted["requirements"][0]["requirement_id"]
    assert requirement["text"] == rule["text"] == action["source_requirement"]
    assert requirement["source_refs"] == action["source_refs"]
    assert extracted == frozen


def test_layered_table_jobs_keep_all_number_to_coordinate_links(tmp_path):
    data = review_package(tmp_path).model_dump()
    issue = data["issues"][0]
    section = next(row for row in data["sections"] if row["section_id"] == issue["section_id"])
    table = next(block["table"] for block in section["blocks"] if block["kind"] == "table")
    data["issues"] = [issue]
    data["sections"] = [section]
    data["requirements"] = [item for item in data["requirements"] if item["requirement_id"] in section["requirement_refs"]]
    data["attachments"] = []
    data["review_actions"] = []
    table["title"] = "设备填报表"
    table["rows"] = []
    for number in range(1, 81):
        ident = f"M-{number:03}"
        if number > 1:
            data["issues"].append({**issue, "issue_id": ident, "title": f"表格第{number}行待填"})
        table["rows"].append([{"text": ""} for _ in table["columns"]])
        table["rows"][-1][-1]["issue_refs"] = [ident]
    package = DocumentPackage.model_validate(data)
    main, appendix, index = render_layered_review(package, _render_bid(package))
    items = [row for group in index["operator_summary"]["sections"] for row in group["items"] if row.get("slots")]
    assert len(items) == 1 and len(items[0]["display_ids"]) == 80
    assert "其余" not in visible(main) and visible(main).count("本表共 80 处待填") == 2
    assert "设备填报表" in visible(main) and "M-001～M-080" in visible(main)
    for row_number, row in enumerate(index["issues"], 1):
        assert row["issue_id"] == f"M-{row_number:03}"
        assert row["slots"][0]["row"] == row_number + int(table["header_from_columns"])
        assert row["slots"][0]["column"] == len(table["columns"])
        assert row["issue_id"] + "／" + row["appendix_id"] in visible(appendix)


def test_cross_role_risk_is_one_row_and_duplicate_quote_one_anchor(tmp_path):
    package = review_package(tmp_path)
    quote = "证件须符合下列条件，并以能够追溯的原件为准。" * 4 + "资格证接受CP2或CP3。须在30分钟内解密、10分钟内签名，否则否决投标。"
    finding = {"finding_id": "G-001", "risk_type": "qualification_requirement", "status": "critical_gap",
               "title": "资质核验", "quote": quote, "action": "核验证件档位。",
               "source_block_ids": ["T-PARA"], "locations": [
                   {"source_id": "T", "block_id": "T-PARA", "locator": "word/document.xml/body/paragraph[9]"}]}
    scoring = {**finding, "finding_id": "G-002", "risk_type": "scoring_criterion", "status": "weakly_covered",
               "action": "核对对应计分证明。", "structured_source": {"point_value": 5}}
    main, appendix, index = render_layered_review(package, _render_bid(package), high_risk_findings=[finding, scoring])
    risk = main.tables[0]
    assert len(risk.rows) == 2
    assert all(word in risk.cell(1, 0).text for word in ["G-001", "G-002", "资格", "评分"])
    assert all(word in risk.cell(1, 1).text for word in ["核验证件档位", "核对对应计分证明", "5分"])
    assert index["front_risk_groups"] == [["G-001", "G-002"]]
    assert visible(appendix).count(quote) == 1
    anchor = index["findings"][0]["source_quote_anchor"]
    assert anchor == index["findings"][1]["source_quote_anchor"]
    assert f"同上引文 [{anchor}]" in visible(appendix)


def test_risk_summary_retains_all_timed_and_alternative_predicates():
    quote = ("如有迟延，应依据采购文件规定及已经发出的澄清执行，并核对账号信息。" * 8 +
             "投标人不得超过30分钟完成解密，须在10分钟内签名，否则废标。"
             "可提供CP2或CP3证书，或者一级、二级同类证明。最高限价为180万元。")
    summary = _risk_summary({"quote": quote, "title": quote[:39]})
    assert all(word in summary for word in
               ("不得", "30分钟", "10分钟", "否则废标", "CP2", "CP3", "一级", "二级", "180万元"))
