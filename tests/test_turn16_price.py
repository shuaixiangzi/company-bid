from hashlib import sha256
from xml.sax.saxutils import escape
from zipfile import ZipFile

import pytest
from docx import Document
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

from company_bid.models import DocumentPackage
from company_bid.operator_summary import QuantitySourceError, project_business_actions, quantity_unit_conflicts
from company_bid.quotation_forms import issued_quotation_sheets, xlsx_column
from company_bid.rendering import RenderingError, render_package


def _workbook(path, sheets):
    with ZipFile(path, "w") as archive:
        references = ''.join(f'<sheet name="{escape(name)}" id="{index}" r:id="rId{index}"/>'
                             for index, (name, _, _) in enumerate(sheets, 1))
        archive.writestr("xl/workbook.xml", '<workbook xmlns:r="urn:relationships"><sheets>' + references + '</sheets></workbook>')
        relationships = ''.join(f'<Relationship Id="rId{index}" Type="test/worksheet" Target="worksheets/sheet{index}.xml"/>'
                                for index in range(1, len(sheets) + 1))
        archive.writestr("xl/_rels/workbook.xml.rels", f'<Relationships>{relationships}</Relationships>')
        for index, (_, rows, merges) in enumerate(sheets, 1):
            grid = []
            for number, row in enumerate(rows, 1):
                values = ''.join(f'<c r="{xlsx_column(column)}{number}" t="inlineStr"><is><t>{escape(value)}</t></is></c>'
                                 for column, value in enumerate(row) if value)
                grid.append(f'<row r="{number}">{values}</row>')
            merged = ''.join(f'<mergeCell ref="{item}"/>' for item in merges)
            archive.writestr(f"xl/worksheets/sheet{index}.xml", '<worksheet><sheetData>' + ''.join(grid) +
                             f'</sheetData><mergeCells>{merged}</mergeCells></worksheet>')


def _package(tmp_path, *, subtotal="3=1+2", plan_location="pdf/page[1]/line[0]"):
    original = tmp_path / "采购原件.txt"
    original.write_text("Synthetic frozen source for the unit test", encoding="utf-8")
    plan = tmp_path / "实施方案.pdf"
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    pdf = Canvas(str(plan))
    pdf.setFont("STSong-Light", 11)
    pdf.drawString(30, 700, "1 警示带 m 200")
    pdf.showPage()
    pdf.save()
    workbook = tmp_path / "发行清单.xlsx"
    title_analysis = "表5-3综合单价分析表"
    title_bill = "表5-2 分部分项工程清单"
    title_total = "表5-1 工程费用汇总表"
    caption = "工程名称：示范工程"
    analysis_rows = [("序号", "项目名称", "单位", "工程量", "综合单价", "合价", "定额基价", "", ""),
                     ("", "", "", "", "", "", "人工费", "材料费", "机械费"),
                     ("",) * 9, ("",) * 9]
    analysis_extraction = [("工程名称\n序号", "：示范工程\n项目名称", *analysis_rows[0][2:]), *analysis_rows[1:]]
    bill_rows = [("项目编码", "项目名称", "计量单位", "工程量", "综合单价", "合价"),
                 ("安装", "", "", "", "", ""), ("001", "警示带敷设", "km", "200", "", ""),
                 ("001", "电缆敷设", "km", "0.25", "", ""), ("", "可计量措施", "", "", "", ""),
                 ("",) * 6, ("", "合计", "", "", "", "")]
    total_rows = [("序号", "项目内容", "金额：（元）", "备注"),
                  ("1", "建筑安装工程费", "", ""), ("1.1", "安全生产费", "", ""),
                  ("1.2", "建筑安装工程费（不含安全生产费）", "", "以此进行价格评分"),
                  ("2", "暂列金额", "20000", "不含增值税"), ("3", "合计（不含增值税）", "", subtotal)]
    _workbook(workbook, [
        (title_total, [(title_total,), (caption,), *total_rows], []),
        (title_bill, [(title_bill,), (caption,), *bill_rows], []),
        (title_analysis, [(title_analysis,), (caption,), *analysis_rows], ["A3:A4", "B3:B4", "G3:I3"]),
    ])

    def source(identifier, path, *, title="采购原件", locator="全文", kind="tender"):
        return dict(source_id=identifier, title=title, kind=kind, path=path, locator=locator,
                    sha256=sha256(path.read_bytes()).hexdigest())

    sources = [source("S-ORIGINAL", original), source("S-PLAN", plan, title="实施方案", locator=plan_location),
               source("S-WORKBOOK", workbook, title="发行工程量清单XLSX原件", kind="manual_input")]
    issues, requirements, sections = [], [], []
    for label, title, rows, markers, merges in (
        ("TOTAL", title_total, total_rows, {(3, 2)}, []),
        ("BILL", title_bill, bill_rows, {(1, 4), (2, 4), (3, 4), (4, 4), (5, 4), (6, 5)}, []),
        ("DETAIL", title_analysis, analysis_extraction, {(2, 2), (2, 4), (3, 1)},
         [dict(row=0, column=0, row_span=2), dict(row=0, column=1, row_span=2), dict(row=0, column=6, col_span=3)]),
    ):
        rid, sid, table_id = f"R-{label}", f"SEC-{label}", f"T-{label}"
        grid = "\n".join("\t".join(row) for row in rows)
        title_quote = title + "\n" + grid
        for key, text in ((f"S-{label}", grid), (f"S-{label}-REQ", title_quote)):
            sources.append(source(key, original, locator=f"word/document.xml/body/block[1]; quote_sha256={sha256(text.encode()).hexdigest()}"))
        cell_rows = [[dict(text=text) for text in row] for row in rows]
        issue_blocks = []
        for row, col in sorted(markers):
            issue_id = f"M-{len(issues) + 1:03}"
            cell_rows[row][col]["issue_refs"] = [issue_id]
            issues.append(dict(issue_id=issue_id, section_id=sid, title="原表字段", reason="待填", action="经办填写",
                               requirement_refs=[rid], source_requirement=title_quote))
            issue_blocks.append(dict(kind="issue", issue_id=issue_id, requirement_refs=[rid]))
        requirements.append(dict(requirement_id=rid, text=title_quote, category="fixed_table", mandatory=True,
                                 response_mode="table", source_refs=[f"S-{label}-REQ"]))
        table = dict(table_id=table_id, section_id=sid, title=title, rows=cell_rows, source_refs=[f"S-{label}"],
                     columns=[f"C{i + 1}" for i in range(len(rows[0]))], requirement_refs=[rid],
                     header_from_columns=False, repeat_header_rows=1, merges=merges)
        sections.append(dict(section_id=sid, title=title, requirement_refs=[rid],
                             blocks=[dict(kind="table", table=table, requirement_refs=[rid]), *issue_blocks]))
    for label, text in (
        ("SCORE", "注：以各投标人的不含税总价（不含安全生产费）进行价格计算。\t40"),
        ("SCOPE", "2.2.3本招标文件如发生工程量或有关说明等前后不一致的，以本章节工程量及招标澄清工程量为准。"),
        ("PLATFORM", "2.2.1\t响应人要求澄清采购文件的时间\t见电子采购平台\n2.2.3\t响应人确认收到采购文件补充文件\t见电子采购平台"),
    ):
        ref = f"S-{label}"
        sources.append(source(ref, original, locator=f"word/document.xml/body/block[2]; quote_sha256={sha256(text.encode()).hexdigest()}"))
        requirements.append(dict(requirement_id=f"R-{label}", text=text, category="commercial", mandatory=True,
                                 response_mode="procedure", source_refs=[ref]))
        sections.append(dict(section_id=f"SEC-{label}", title=f"采购条款 {label}", requirement_refs=[f"R-{label}"],
                             document_role="review", render_body=False, blocks=[]))

    return DocumentPackage.model_validate(dict(schema_version="1.0", title="商务报价测试", preparation_note="仅供测试",
        project=dict(project_id="TEST", name="示范工程施工总承包", source_refs=["S-ORIGINAL"]),
        company=dict(company_id="TEST", name="测试投标人", source_refs=["S-ORIGINAL"]),
        sources=sources, requirements=requirements, sections=sections, issues=issues))


def test_issued_forms_and_conflicting_price_basis_survive_saved_documents(tmp_path):
    package = _package(tmp_path)
    original = package.model_dump()
    result = render_package(package, tmp_path / "word", review_document_mode="layered")
    assert package.model_dump() == original
    actions = {action["quotation_topic"]: action for action in result["review_document_index"]["business_actions"]}
    analysis = actions["analysis_form"]
    assert "表5-3 第5–6行" in analysis["destinations"][1]
    assert "与分部分项清单及计价软件汇总对账" in analysis["instruction"]
    difference = actions["scoring_base"]
    assert "第3项合计（不含增值税） − 第1.1项" in difference["fields"][0]
    assert "第1.2项建筑安装工程费" in difference["fields"][1]
    assert "暂列金额 20000 元" in difference["instruction"]
    assert "3=1+2" in difference["source_requirement"]
    quantity = actions["quantity_conflict"]
    assert any("表5-2 第5行 C5:D5" in item for item in quantity["destinations"])
    assert "清单 200 km／实施方案 200 m" in quantity["fields"][0]
    assert "工程量清单报价范围 2.2.3" in quantity["source_requirement"]
    assert "响应人须知 2.2.3" in quantity["source_requirement"]
    assert "S-SCOPE" in quantity["source_refs"] and "S-PLATFORM" in quantity["source_refs"]
    bid = Document(result["bid_docx"]["path"])
    assert any(paragraph.text == "工程名称：示范工程" for paragraph in bid.paragraphs)
    analysis_table = next(table for table in bid.tables if len(table.columns) == 9)
    assert [row.cells[0].text for row in analysis_table.rows] == ["序号", "序号", "", ""]
    assert all(row._tr.xpath("./w:trPr/w:tblHeader") for row in analysis_table.rows[:2])
    assert [analysis_table.rows[1].cells[i].text for i in range(6, 9)] == ["人工费", "材料费", "机械费"]
    editable = tmp_path / "edited.docx"
    analysis_table.cell(2, 4).text = "123.45"
    bid.save(editable)
    edited = next(table for table in Document(editable).tables if len(table.columns) == 9)
    assert edited.cell(2, 4).text == "123.45"
    bill = next(table for table in bid.tables if len(table.columns) == 6)
    assert [row.cells[0].text for row in bill.rows[2:4]] == ["001", "001"]
    assert all(not row.cells[4].text for row in (bill.rows[1], bill.rows[4], bill.rows[5]))
    assert all("△" in row.cells[4].text or "M-" in row.cells[4].text for row in bill.rows[2:4])
    index = result["review_document_index"]
    active = {item["issue_id"] for item in [*index["issues"], *index["appendix_issues"]]}
    assert active.isdisjoint({"M-002", "M-005", "M-006", "M-008", "M-009", "M-010"})
    assert {"M-001", "M-003", "M-004"}.issubset(active)
    appendix_text = "\n".join(paragraph.text for paragraph in Document(result["review_appendix_docx"]["path"]).paragraphs)
    assert all(action["action_id"] in appendix_text for action in actions.values())


@pytest.mark.parametrize(("variant", "reason"), [
    ("missing", "source_file_missing"), ("changed", "source_hash_mismatch"), ("absent_page", "source_page_missing"),
    ("changed_workbook", "source_hash_mismatch"),
])
def test_unverifiable_quantity_origin_leaves_explicit_pending_evidence(tmp_path, variant, reason):
    package = _package(tmp_path, plan_location="pdf/page[2]/line[0]" if variant == "absent_page" else "pdf/page[1]/line[0]")
    source_id = "S-WORKBOOK" if variant == "changed_workbook" else "S-PLAN"
    source = next(item for item in package.sources if item.source_id == source_id)
    if variant == "missing":
        source.path.unlink()
    elif variant in {"changed", "changed_workbook"}:
        source.path.write_bytes(b"different content from the frozen source")
    with pytest.raises(QuantitySourceError, match=reason) as caught:
        quantity_unit_conflicts(package)
    assert caught.value.audit.failures == ((source_id, reason),)
    pending = next(action for action in project_business_actions(package) if action.quotation_topic == "quantity_source")
    assert "待核" in pending.fields[0] and pending.source_refs == (source_id,)
    if variant != "absent_page":
        with pytest.raises(RenderingError, match=source_id):
            render_package(package, tmp_path / "must-not-publish", review_document_mode="layered")
        assert not (tmp_path / "must-not-publish").exists()


def test_other_formula_does_not_support_the_allowance_difference(tmp_path):
    package = _package(tmp_path, subtotal="3=1+4")
    assert len(issued_quotation_sheets(package)) == 3
    assert not any(action.quotation_topic == "scoring_base" for action in project_business_actions(package))
