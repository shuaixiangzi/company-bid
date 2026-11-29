from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pdfplumber
import pytest
from docx import Document
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

from company_bid.pdf_table_geometry import discover_pdf_tables
from company_bid.pdf_text_lines import pdf_page_text_lines
from company_bid.reading import _pdf_table
from company_bid.rendering import render_package
from company_bid.models import ParagraphBlock, Section
from company_bid.source_format_rendering import issuer_quotation_projection
from company_bid.storage import digest
from test_batch5_parity import _document_package, _paragraph, _section, _table
from test_planning import fixture
from test_prescribed_self_check import _grid, _scope
from test_reading import _docx_simple_field
from test_review_index_factor_preservation import _index_rows, _rendered_page_targets


PERIOD = "合同签订之日起至2028年12月31日。"
STANDARD = "《项目设备检查标准》和《项目交付标准》按设备类别择一执行。"
ISSUER_STANDARDS = "执行《项目设备检查标准》、《项目交付标准》。"
SAMPLE_NOTE = "备注：此表为示例。根据实际情况适当增减项目种类并进行报价。"
QUOTE_TITLE = "3 报价表"
SAMPLE_TITLE = "4 分项报价明细表"


def _term_ref(source, rid, text, category, start, end, broken=False):
    ref = {**source, "source_id": rid + "-source",
           "locator": f"pdf/page[1]/line[{start}]; basis=consecutive_blocks_lf_v1; chars[0:{len(text)}]; "
                      f"quote_sha256={'0' * 64 if broken else sha256(text.encode()).hexdigest()}; "
                      f"through=pdf/page[1]/line[{end}]; blocks=b-start,b-end"}
    requirement = {"requirement_id": rid, "text": text, "category": category, "response_mode": "procedure",
                   "source_refs": [ref["source_id"]]}
    return ref, requirement


def _fixture_package(tmp_path, case="default", criterion=None, signing=None):
    path = tmp_path / "issuer-planned.pdf"
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    canvas = Canvas(str(path), pagesize=(677, 846))
    period = PERIOD if case != "qualified_period" else "以采购人另行通知为准，合同签订之日起至2028年12月31日。"
    period_heading = "2、服务期限："
    standard_heading = "3、执行标准："
    standards = ISSUER_STANDARDS if case != "ambiguous_standards" else STANDARD
    authority = "第一章 采购公告" if case != "not_announcement" else "第一章 合同协议书"
    lines = [authority, "划分两个标段。" if case == "lot" else "项目范围及要求",
             period_heading, period, standard_heading, standards, "4、递交说明："]
    if case == "trailing_condition":
        lines.insert(4, "上述期限仅适用于首批设备。")
    if case == "conflicting_term":
        lines.extend(["5、服务期限：", PERIOD.replace("12月31日", "11月30日"), "6、其他要求："])
    canvas.setFont("STSong-Light", 10)
    for n, line in enumerate(lines):
        canvas.drawString(74, 770 - n * 22, line)
    canvas.showPage()
    quote_rows = [("项目名称", ""), ("响应人名称", ""), ("报价", "不含税报价（元）：____"),
                  ("服务期限", ""), ("执行标准", ""), ("项目负责人", "")]
    if signing:
        if signing == "joint":
            quote_rows.append(("联合体成员名称", ""))
        canvas.setFont("STSong-Light", 10)
        canvas.drawString(74, 770, QUOTE_TITLE)
        edges = [70, 200, 620]
        ys = [733 - 36 * i for i in range(len(quote_rows) + 1)]
        for y in ys:
            canvas.line(edges[0], y, edges[-1], y)
        for x in edges:
            canvas.line(x, ys[-1], x, ys[0])
        for i, row in enumerate(quote_rows):
            for x, cell in zip(edges, row):
                canvas.drawString(x + 4, ys[i] - 15, cell)
        owner = "采购人：" if signing == "buyer" else "响应人："
        note = "（盖章）" if signing == "seal_only" else "（全称、盖章）"
        for i, (label, instruction) in enumerate(((owner, note), ("法定代表人：", "（签字）"), ("项目负责人：", "（签字）"))):
            canvas.drawString(74, ys[-1] - 28 - i * 24, label)
            canvas.drawString(235, ys[-1] - 28 - i * 24, instruction)
        canvas.drawString(74, ys[-1] - 100, "日期：   年   月   日")
        canvas.showPage()
    else:
        _grid(canvas, QUOTE_TITLE, quote_rows, [70, 200, 620])
    sample_rows = [("序号", "内容", "不含税报价（万元）"), ("1", "", ""), ("2", "", "")]
    note = SAMPLE_NOTE if case != "different_note" else "备注：此表为必填格式。须按给定清单报价。"
    _grid(canvas, SAMPLE_TITLE, sample_rows, [70, 130, 430, 620], note=note)
    if case in {"later_inline_amendment", "later_lot"}:
        canvas.setFont("STSong-Light", 10)
        canvas.drawString(74, 770, "关于服务要求变更的通知" if case == "later_inline_amendment" else "标段二：")
        canvas.drawString(74, 748, "按本通知的修订要求执行。")
        canvas.showPage()
    if criterion:
        evaluation = [("序号", "评审因素", "评审标准"), ("1", "服务期限", criterion)]
        _grid(canvas, "初步评审标准", evaluation, [70, 130, 255, 620])
    canvas.save()

    manifest, _ = fixture(tmp_path)
    for source in manifest["sources"]:
        workfile = tmp_path / Path(source["path"]).name
        workfile.write_bytes(source["title"].encode())
        source.update(path=workfile, sha256=sha256(workfile.read_bytes()).hexdigest())
    original = {"source_id": "ISSUER", "title": "采购原件", "kind": "tender", "path": path,
                "sha256": sha256(path.read_bytes()).hexdigest(), "locator": "original"}
    context = SimpleNamespace(source_id=original["source_id"], path=None)
    with pdfplumber.open(path) as pdf:
        quote, sample = [_pdf_table(context, page, discover_pdf_tables(page).tables[0],
                                    f"pdf/page[{number}]/table[0]") for number, page in enumerate(pdf.pages[1:3], 2)]
        if criterion:
            page = pdf.pages[-1]
            eval_grid = _pdf_table(context, page, discover_pdf_tables(page).tables[0], f"pdf/page[{len(pdf.pages)}]/table[0]")
        sign_lines = [(number, text) for number, text, *_ in pdf_page_text_lines(
            pdf.pages[1], [table.bbox for table in discover_pdf_tables(pdf.pages[1]).tables]) if number > 0] if signing else []
    signed_source = "".join("\n" + text for _, text in sign_lines)
    quote_text, quote_refs = _scope(original, quote, QUOTE_TITLE, suffix=signed_source)
    sample_text, sample_refs = _scope(original, sample, SAMPLE_TITLE)
    period_ref, period_req = _term_ref(original, "PERIOD", period_heading + "\n" + period, "commercial", 2, 3,
                                       broken=case == "bad_digest")
    start = lines.index(standard_heading)
    standard_ref, standard_req = _term_ref(original, "STANDARD", standard_heading + "\n" + standards,
                                           "technical", start, start + 1)
    sample_note_ref = {**original, "source_id": "NOTE", "locator": "pdf/page[3]/line[1]"}
    sources = [*manifest["sources"], original, *quote_refs, *sample_refs, period_ref, standard_ref, sample_note_ref]
    requirements = [{"requirement_id": "R", "text": quote_text, "category": "fixed_table", "mandatory": signing != "optional",
                     "response_mode": "table", "source_refs": [quote_refs[0]["source_id"]]},
                    period_req, standard_req]
    quote_cells = [[{"text": value} for value in row] for row in quote.rows]
    sample_cells = [[{"text": value} for value in row] for row in sample.rows]
    issues = []
    for cells, sid, row, column, rid, text in [
            (quote_cells, "QUOTE", 3, 1, "PERIOD", period_req["text"]),
            (quote_cells, "QUOTE", 4, 1, "STANDARD", standard_req["text"]),
            (quote_cells, "QUOTE", 5, 1, None, quote_text),
            (sample_cells, "SAMPLE", 1, 2, None, sample_text),
            (sample_cells, "SAMPLE", 2, 2, None, sample_text)]:
        issue_id = f"M-{len(issues) + 1:03d}"
        cells[row][column]["issue_refs"] = [issue_id]
        issues.append({"issue_id": issue_id, "section_id": sid, "requirement_refs": ["R"] + ([rid] if rid else []),
                       "title": "原表待填写", "reason": "该字段须由经办人确认本次拟承诺的内容。" if rid else "待经办确认。",
                       "action": "核对并填写。", "source_requirement": text})
    sections = [_section("QUOTE", QUOTE_TITLE, [_table("QUOTE", "Q", QUOTE_TITLE, ["C1", "C2"], quote_cells,
                  source_refs=[quote_refs[1]["source_id"]], header_from_columns=False, repeat_header_rows=0,
                  column_widths=quote.column_widths)]),
                _section("SAMPLE", SAMPLE_TITLE, [_table("SAMPLE", "S", SAMPLE_TITLE, ["C1", "C2", "C3"], sample_cells,
                    source_refs=[sample_refs[1]["source_id"]], header_from_columns=False, repeat_header_rows=1,
                    column_widths=sample.column_widths),
                    _paragraph(SAMPLE_NOTE, source_refs=[sample_note_ref["source_id"]])])]
    facts = []
    if signing:
        support = next(source for source in manifest["sources"] if source["source_id"] == "company")
        company_name = manifest["company"]["name"]
        quote_cells[1][1].update(text=company_name, fact_refs=["F-NAME"])
        facts.append({"fact_id": "F-NAME", "label": "公司名称", "value": company_name, "source_refs": [support["source_id"]]})
        if signing == "conflicting_facts":
            facts.append({"fact_id": "F-NAME2", "label": "公司名称", "value": "另一公司", "source_refs": [support["source_id"]]})
        for i, (line, text) in enumerate(sign_lines):
            ref = f"SIGN-{i}"
            if i == 0 and signing == "wrong_line":
                line += 1
            sources.append({**original, "source_id": ref,
                "locator": f"pdf/page[2]/line[{line}]; basis=native_block_text_v1; chars[0:{len(text)}]; "
                           f"quote_sha256={sha256(text.encode()).hexdigest()}"})
            sections[0]["blocks"].append(_paragraph(text, source_refs=[ref], requirement_refs=["R"]))
        for i in range(6, 9):
            issue_id = f"M-{i:03d}"
            issues.append({"issue_id": issue_id, "section_id": "QUOTE", "requirement_refs": ["R"],
                "title": "指定文字格式仍有待填写或签章字段", "reason": "原文格式已保留，空白、日期和签章状态待核。",
                "action": "须单独核对授权。" if signing == "independent_notice" and i == 7 else
                          "按原格式填写明确输入，核对签章适用范围后办理。", "source_requirement": quote_text})
            sections[0]["blocks"].append({"kind": "issue", "issue_id": issue_id, "requirement_refs": ["R"]})
    sections[0]["requirement_refs"].extend(["PERIOD", "STANDARD"])
    if criterion:
        _, eval_sources = _scope(original, eval_grid, "初步评审标准")
        eval_ref = eval_sources[1]
        sources.append(eval_ref)
        sections[0]["requirement_refs"].append("EVAL")
        requirements.append({"requirement_id": "EVAL", "category": "qualification", "response_mode": "procedure",
                             "evaluation_category": "preliminary", "source_refs": [eval_ref["source_id"]],
                             "text": "\n".join("\t".join(row) for row in eval_grid.rows)})
    if case == "conflicting_term":
        position = lines.index("5、服务期限：")
        alternative_ref, alternative_req = _term_ref(original, "OTHER", lines[position] + "\n" + lines[position + 1],
                                                       "commercial", position, position + 1)
        sections[0]["requirement_refs"].append("OTHER")
        sources.append(alternative_ref)
        requirements.append(alternative_req)
    return _document_package(tmp_path, sections, project={**manifest["project"], "source_refs": ["ISSUER"]},
                             synthetic=False, sources=sources, requirements=requirements, issues=issues, facts=facts)


def test_only_original_terms_fill_and_sample_keeps_all_tasks(tmp_path):
    package = _fixture_package(tmp_path)
    output = render_package(package, tmp_path / "output", review_document_mode="layered")
    doc = Document(output["bid_docx"]["path"])
    quote, sample = doc.tables
    assert quote.cell(3, 1).text == PERIOD and quote.cell(4, 1).text == ISSUER_STANDARDS
    assert quote.cell(2, 1).text == "不含税报价（元）：____" and "M-003" in quote.cell(5, 1).text
    assert sample.cell(1, 2).text == sample.cell(2, 2).text == ""
    assert any("M-004～M-005" in paragraph.text for paragraph in doc.paragraphs)
    index = output["review_document_index"]
    assert set(index["body_issue_ids"]) == {"M-003", "M-004", "M-005"}
    actions = [item for group in index["operator_summary"]["sections"] for item in group["items"]
               if item.get("title") == "填报并复核本次报价"]
    assert any("总价按原表填报不含税（元）" in step for action in actions for step in action["next_steps"])
    assert {(fill["field"], fill["requirement_id"], fill["table_source_ref"]) for fill in index["issuer_quotation_fills"]} == {
        ("service_period", "PERIOD", "pdf/page[2]/table[0]:whole"),
        ("standards", "STANDARD", "pdf/page[2]/table[0]:whole")}
    assert package.sections[0].blocks[0].table.rows[3][1].text == ""


@pytest.mark.parametrize(("case", "expected"), [
    ("qualified_period", {"standards"}), ("ambiguous_standards", {"service_period"}),
    ("trailing_condition", {"standards"}), ("not_announcement", set()), ("lot", set()),
    ("bad_digest", {"standards"}), ("conflicting_term", {"standards"}), ("later_inline_amendment", set()),
    ("later_lot", set()),
])
def test_ambiguous_or_unproven_terms_keep_original_slots(tmp_path, case, expected):
    fills, _, _ = issuer_quotation_projection(_fixture_package(tmp_path, case))
    assert {fill["field"] for fill in fills.values()} == expected


def test_sample_note_must_be_printed_adjacent_to_grid(tmp_path):
    _, samples, _ = issuer_quotation_projection(_fixture_package(tmp_path, "different_note"))
    assert samples == {}


@pytest.mark.parametrize(("case", "criterion", "status"), [
    ("default", "服务期限完全响应采购文件要求", "已按采购原件填入报价表，见对应页"),
    ("bad_digest", "服务期限完全响应采购文件要求", "原表服务期限栏待填写及复核（详见待补清单）"),
    ("default", "服务期限完全响应采购文件要求，另须提交工期承诺书", "原表服务期限栏待经办复核（详见待补清单）"),
])
def test_period_index_reports_only_authenticated_prescribed_term(tmp_path, case, criterion, status):
    package = _fixture_package(tmp_path, case, criterion)
    output = render_package(package, tmp_path / "output", review_document_mode="layered")
    doc = Document(output["bid_docx"]["path"])
    response, page = _index_rows(doc.tables[0])["服务期限"]
    assert response.text == status
    assert _rendered_page_targets(doc, page) == ["服务期限"]


@pytest.mark.parametrize("amended", [False, True])
def test_platform_copy_requires_same_separate_original_and_heading(tmp_path, amended):
    package = _fixture_package(tmp_path)
    path = tmp_path / "issuer-form.docx"
    document = Document()
    document.add_paragraph("开标一览表")
    signing = document.add_paragraph("投标人：")
    _docx_simple_field(signing, "AUTOTEXT input5", "input5")
    signing.add_run("（电子签章）")
    if amended:
        document.add_paragraph("服务期限调整为2031年8月30日。")
    document.save(path)
    original = next(source for source in package.sources if source.source_id == "ISSUER")
    form = original.model_copy(update={"source_id": "FORM", "path": path, "title": path.name,
                                       "sha256": sha256(path.read_bytes()).hexdigest()})
    section = Section(section_id="OPENING", title="开标一览表", requirement_refs=["R"], blocks=[
        ParagraphBlock(text="投标人：（电子签章）", source_refs=["FORM"])])
    with_copy = package.model_copy(update={"sources": [*package.sources, form], "sections": [*package.sections, section]})
    fields = [{"locator": "word/document.xml/body/block[1]/field[0]", "label_locator": "word/document.xml/body/block[1]",
               "label": "投标人", "seal_wording": "电子签章"}]
    payload = {"schema_version": "platform-form-handoff-v1", "status": "pending_platform_input", "forms": [
        {"source_id": "FORM", "source_sha256": form.sha256, "title": "开标一览表",
         "heading_locator": "word/document.xml/body/block[0]", "fields": fields}]}
    report = {**payload, "report_sha256": digest(payload)}
    result = render_package(with_copy, tmp_path / "copy", review_document_mode="layered", platform_form_handoff=report)
    bid = Document(result["bid_docx"]["path"])
    assert any(paragraph.text == "开标一览表（展示副本）" for paragraph in bid.paragraphs)
    assert result["review_document_index"]["platform_form_display_copies"] == [
        {"section_id": "OPENING", "source_id": "FORM", "source_sha256": form.sha256}]
    review = result["review_document_index"]["platform_form_handoff"]["forms"][0]
    assert "PDF 内嵌附件" in review["action"] and "上传位置" in review["action"]
    assert bool(result["review_document_index"].get("issuer_quotation_fills")) != amended
    source_changed = section.model_copy(update={"blocks": [
        section.blocks[0].model_copy(update={"source_refs": ["ISSUER"]})]})
    unbound = with_copy.model_copy(update={"sections": [*package.sections, source_changed]})
    result = render_package(unbound, tmp_path / "unbound", review_document_mode="layered", platform_form_handoff=report)
    assert "platform_form_display_copies" not in result["review_document_index"]
    assert all("展示副本" not in paragraph.text for paragraph in Document(result["bid_docx"]["path"]).paragraphs)


def test_unknown_addendum_retains_both_business_issues(tmp_path):
    package = _fixture_package(tmp_path)
    addendum_path = tmp_path / "additional-notice.docx"
    doc = Document()
    doc.add_paragraph("补遗公告")
    doc.add_paragraph("执行标准有变，详见附表。")
    doc.save(addendum_path)
    original = next(source for source in package.sources if source.source_id == "ISSUER")
    addendum = original.model_copy(update={"source_id": "ADDENDUM", "path": addendum_path,
                                           "sha256": sha256(addendum_path.read_bytes()).hexdigest()})
    assert issuer_quotation_projection(package.model_copy(update={"sources": [*package.sources, addendum]})) == ({}, {}, {})


def test_issuer_quote_seal_prints_company_preserves_gap_and_keeps_issues(tmp_path):
    package = _fixture_package(tmp_path, signing="verified")
    observation = render_package(package, tmp_path / "seals", review_document_mode="layered")
    doc = Document(observation["bid_docx"]["path"])
    proofs = observation["review_document_index"]["issuer_quotation_seals"]
    proof, = proofs
    assert proof["company_name"] == package.company.name and proof["reserve_pt"] >= 40
    assert proof["grouped_issue_ids"] == ["M-006", "M-007", "M-008"]
    paragraphs = {paragraph.text: paragraph for paragraph in doc.paragraphs}
    printed = paragraphs[f"响应人：{package.company.name}\t（全称、盖章）"]
    assert printed.paragraph_format.tab_stops
    assert "法定代表人： （签字）" in paragraphs and "项目负责人： （签字）" in paragraphs
    assert "日期： 年 月 日" in paragraphs
    assert len([line for line in paragraphs if "原表签署及用印" in line and "M-006～M-008" in line]) == 1
    assert all(f"M-{i:03d}" in observation["review_document_index"]["body_issue_ids"] for i in range(6, 9))


@pytest.mark.parametrize("signing", ["buyer", "seal_only", "joint", "optional", "conflicting_facts", "wrong_line"])
def test_issuer_quote_seal_refuses_unproved_name_slot(tmp_path, signing):
    _, _, seals = issuer_quotation_projection(_fixture_package(tmp_path, signing=signing))
    assert seals == {}


def test_nonidentical_signing_notices_are_still_individually_pending(tmp_path):
    _, _, seals = issuer_quotation_projection(_fixture_package(tmp_path, signing="independent_notice"))
    assert seals["QUOTE"]["grouped_issue_ids"] == []
