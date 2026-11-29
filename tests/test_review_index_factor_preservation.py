"""Regression coverage for mixed evaluation sources and honest Word navigation."""

from hashlib import sha256
from pathlib import Path

import pytest
from docx import Document
from docx.oxml.ns import qn
from PIL import Image

from company_bid.models import file_sha256
from company_bid.rendering import _render_bid, _render_synthesized_review_indexes
from test_batch5_parity import _document_package, _paragraph, _section, _table
from test_planning import fixture


def _requirement(rid, text, category="technical", **overrides):
    return {"requirement_id": rid, "text": text, "category": category, "evaluation_category": category,
            "source_refs": ["tender"], **overrides}


def _index_rows(table):
    return {row.cells[1].text: row.cells[2:] for row in table.rows[1:]}


def _page_field(cell):
    return [field.strip() for field in cell._tc.xpath(".//w:instrText[contains(., 'PAGEREF')]/text()")]


def _package_without_matching_headings(tmp_path, requirements):
    section = _section("GENERAL", "其他章节", [_paragraph("保留待经办核对的原文。")])
    section["requirement_refs"] = [item["requirement_id"] for item in requirements]
    return _document_package(tmp_path, [section], requirements=requirements)


def test_mixed_tabular_and_independent_prose_keep_factors_and_all_duplicate_origins(tmp_path):
    package = _package_without_matching_headings(tmp_path, [
        _requirement("GRID", "序号\t评分因素\t分值\t评分标准\n1\t项目管理\n机构设置\t8\t按配置计分\n"
                             "（1）管理团队的证明应完整。\n2\t质量保障措施\t10\t按流程计分\n合计\t18\t\t"),
        _requirement("SUMMARY", "技术评审标准：见评标办法前附表。\n项目管理机构设置：详见评分标准。"),
        _requirement("EXTRA", "2.3.4 雨季施工控制：结合当地气候制定措施。"),
        _requirement("PRICING", "报价方式：采用固定总价。", response_mode="procedure"),
        _requirement("AWARD", "授标原则：按技术评审与商务评审综合确定。", response_mode="procedure"),
    ])
    tables = []
    bindings = _render_synthesized_review_indexes(Document(), package, [], tables)
    _, table, spec = tables[0]
    assert list(_index_rows(table)) == ["项目管理机构设置", "质量保障措施", "雨季施工控制"]
    assert spec.requirement_refs == ["GRID", "SUMMARY", "EXTRA"]
    assert bindings[spec.table_id] == [{"GRID", "SUMMARY"}, {"GRID"}, {"EXTRA"}]


def test_four_column_preliminary_grid_recovers_merged_and_headerless_continuation_rows(tmp_path):
    package = _package_without_matching_headings(tmp_path, [
        _requirement("GRID", "序号\t评审因素\t\t评审标准\n1\t形式评审标准\t投标人名称\t按原件填写\n"
                             "\t\t报价唯一\t只能提供一个有效报价\n2\t资格评审\t资质要求\t按原件提供资料",
                     "qualification", evaluation_category="preliminary"),
        _requirement("CONT", "\t\t技术标准和要求\t应满足原文所列要求", "qualification", evaluation_category="preliminary"),
        _requirement("PROCEDURE", "初步评审标准：见评标办法前附表。\n3.1.2 响应评审时，出现下列情况应否决投标：\n"
                                  "（1）与其他投标人串通投标。", "qualification", evaluation_category="preliminary"),
    ])
    table, = _render_bid(package).tables
    assert list(_index_rows(table)) == ["投标人名称", "报价唯一", "资质要求", "技术标准和要求"]


def test_one_character_ocr_tail_stays_with_its_factor(tmp_path):
    package = _package_without_matching_headings(tmp_path, [
        _requirement("GRID", "1\t现场试验\n记录编\n制\t应分阶段编制记录\n2\t设备配置\t8\t按原文核查"),
    ])
    table, = _render_bid(package).tables
    assert list(_index_rows(table)) == ["现场试验记录编制", "设备配置"]


def test_pending_unrelated_and_duplicate_targets_do_not_get_invented_page_refs(tmp_path):
    sections = [
        {**_section("STUB", "投标函", [_paragraph("【待补】")]), "requirement_refs": ["QUOTE"]},
        {**_section("BASIC", "企业基本情况表", [_paragraph("企业登记情况待经办核对。")]),
         "requirement_refs": ["CAPABILITY", "PERMIT"]},
        {**_section("SAFETY", "施工安全管理", [_paragraph("拟开展岗前生产安全检查。", content_role="proposal")]),
         "requirement_refs": ["PERMIT"]},
        {**_section("PARTIAL", "施工组织设计", [
            {"kind": "heading", "text": "雨季施工控制", "level": 2}, _paragraph("【待补】"),
            {"kind": "heading", "text": "现场记录", "level": 2}, _paragraph("拟复核所有现场检查记录。")]),
         "requirement_refs": ["RAIN"]},
        {**_section("SOUTH", "现场试验记录", [_paragraph("拟复核南区现场试验记录。")]),
         "requirement_refs": ["RAIN"]},
        {**_section("NORTH", "现场试验记录", [_paragraph("拟复核北区现场试验记录。")]),
         "requirement_refs": ["TEST"]},
    ]
    package = _document_package(tmp_path, sections, requirements=[
        _requirement("QUOTE", "投标报价", "commercial", evaluation_category="preliminary"),
        _requirement("CAPABILITY", "企业技术实力", "commercial"),
        _requirement("PERMIT", "安全生产许可证", "commercial"),
        _requirement("RAIN", "雨季施工控制"), _requirement("TEST", "现场试验记录"),
    ])
    doc = _render_bid(package)
    rows = {factor: cells for table in doc.tables for factor, cells in _index_rows(table).items()}
    for factor in ("投标报价", "企业技术实力", "安全生产许可证", "雨季施工控制"):
        status, page = rows[factor]
        assert not _page_field(page) and page.text == "待定位"
        assert "待核" in status.text and "已定位" not in status.text
    heading = next(p for p in doc.paragraphs if p.text.startswith("现场试验记录") and "北区" in p._p.getnext().text)
    bookmark, = heading._p.xpath("./w:bookmarkStart")
    assert _page_field(rows["现场试验记录"][1]) == [f"PAGEREF {bookmark.get(qn('w:name'))} \\h"]


def test_named_qualification_draft_only_names_mounted_matching_proof(tmp_path):
    manifest, _ = fixture(tmp_path)
    input_sources = []
    attachments = []
    for suffix, title, synthetic in [("LICENSE", "营业执照", False), ("CERT", "质量管理体系认证证书", False),
                                      ("PERMIT", "安全生产许可证", True)]:
        path = tmp_path / (suffix + ".png")
        Image.new("RGB", (120, 80), "seagreen").save(path)
        fact_source = {"source_id": f"S-{suffix}", "title": title, "kind": "company_material", "path": str(path),
                       "sha256": file_sha256(path), "locator": "合成测试来源", "synthetic": synthetic}
        input_sources.append(fact_source)
        attachments.append({"attachment_id": suffix, "section_id": "BASIC", "title": title, "path": str(path),
                            "sha256": fact_source["sha256"], "description": "合成原件图页",
                            "source_refs": [fact_source["source_id"]], "synthetic": synthetic, "requirement_refs": ["R"]})
    rows = [["安全生产许可证", "", ""], ["营业执照", "", ""], ["质量管理体系认证", "", "23"]]
    index = _table("INDEX", "NATIVE", "初步评审应答表", ["评审因素", "应答情况", "对应页码"], rows)
    package = _document_package(tmp_path, [_section("INDEX", "初步评审应答表", [index]),
        _section("BASIC", "投标人基本情况表", [{"kind": "attachment", "attachment_id": item["attachment_id"]}
                                           for item in attachments])],
        sources=[*manifest["sources"], *input_sources], attachments=attachments, synthetic=False)
    table, = _render_bid(package).tables
    assert "营业执照" not in table.cell(1, 1).text and "安全生产许可证扫描件" not in table.cell(1, 1).text
    assert table.cell(2, 1).text == "已附营业执照扫描件（待经办复核）"
    assert "质量管理体系认证证书" in table.cell(3, 1).text and "营业执照" not in table.cell(3, 1).text
    assert table.cell(3, 2).text == "23" and not _page_field(table.cell(3, 2))


def test_prescribed_signature_row_points_to_its_named_letter_even_with_other_signing_forms(tmp_path):
    index = _table("INDEX", "NATIVE", "初步评审应答表", ["评审因素", "应答情况", "对应页码"],
                   [["投标函签字盖章", "", ""]])
    package = _document_package(tmp_path, [
        _section("INDEX", "初步评审应答表", [index]),
        _section("LETTER", "投标函", [_paragraph("报价详见附件，投标人签字：____。")]),
        _section("AUTH", "授权委托书", [_paragraph("法定代表人签字：____，授权代理人：____。")]),
    ])
    doc = _render_bid(package)
    letter = next(p for p in doc.paragraphs if p.text == "投标函")
    bookmark, = letter._p.xpath("./w:bookmarkStart")
    table, = doc.tables
    assert _page_field(table.cell(1, 2)) == [f"PAGEREF {bookmark.get(qn('w:name'))} \\h"]
    assert table.cell(1, 1).text == "【待补】"


def _scoped_quote(source, sid, text, **overrides):
    return {**source, "source_id": sid, "locator": f"块; quote_sha256={sha256(text.encode()).hexdigest()}", **overrides}


def _prescribed_index_package(tmp_path, alternative=None):
    manifest, _ = fixture(tmp_path)
    original = manifest["sources"][0]
    sources = [*manifest["sources"]]
    check_text = ("序号\t评审因素\t评审标准\n1\t报价要求\t按规定提交总价及分项价\n"
                  "2\t服务期限\t完全响应采购要求\n3\t响应文件签字盖章\t全部签署位置须签章\n"
                  "4\t响应文件内容\t真实完整或予以否决\n5\t人员要求\t附项目负责人实际证书及社保")
    sources.append(_scoped_quote(original, "REVIEW", check_text))
    requirements = [{**_requirement("R", check_text, "qualification", evaluation_category="preliminary"),
                     "source_refs": ["REVIEW"]}]
    sections = [
        _section("AUTH", "授权委托书", [_paragraph("授权代表依项目实际委托后签字、盖章。")]),
        _section("ORG", "项目管理机构设置", [_paragraph("按拟派人员和岗位职责设组织机构。", content_role="proposal")]),
        _section("TIME", "工程进度计划与控制措施", [_paragraph("安排进场并每日核对进度。", content_role="proposal")]),
    ]

    def add_form(sid, title, rows, *, other_source=False, generated=False):
        grid = "\n".join("\t".join(row) for row in rows)
        text = f"{title}\n{grid}"
        origin = {"path": Path(original["path"]).with_name("另一份采购原件.pdf")} if other_source else {}
        sources.extend((_scoped_quote(original, f"{sid}-FORM", text, **origin),
                        _scoped_quote(original, f"{sid}-GRID", grid, **origin)))
        requirements.append({"requirement_id": sid, "text": text, "category": "fixed_table",
                             "response_mode": "table", "source_refs": [f"{sid}-FORM"]})
        rendered = [[cell for cell in row] for row in rows]
        if generated:
            rendered[-1][-1] = "拟于签约后开展工作"
        table = _table(sid, f"TABLE-{sid}", title, [f"C{i}" for i, _ in enumerate(rows[0])], rendered,
                       header_from_columns=False, source_refs=[f"{sid}-GRID"], requirement_refs=[sid])
        sections.append({**_section(sid, title, [table]), "requirement_refs": [sid]})

    total = [["项目名称", ""], ["响应人名称", ""], ["总报价", ""], ["服务期限", ""]]
    add_form("TOTAL", "3 报价表", total, other_source=alternative == "different_source",
             generated=alternative == "changed_grid")
    add_form("DETAIL", "4 分项报价明细表", [["序号", "内容", "不含税报价（元）"], ["1", "", ""]])
    if alternative == "competing_totals":
        add_form("EXTRA", "5 响应报价汇总表", total)
    if alternative == "different_period":
        add_form("EXTRA", "5 投标报价汇总表", [["响应人名称", ""], ["服务期限", ""]])
    return _document_package(tmp_path, sections, sources=sources, requirements=requirements)


def _rendered_page_targets(doc, cell):
    labels = {element.get(qn("w:name")): "".join(element.getparent().xpath(".//w:t/text()"))
              for element in doc.element.xpath(".//w:bookmarkStart")}
    return [labels[instruction.split()[1]] for instruction in _page_field(cell)]


def test_review_index_binds_quote_and_period_to_prescribed_table_fields(tmp_path):
    doc = _render_bid(_prescribed_index_package(tmp_path))
    rows = _index_rows(doc.tables[0])
    assert _rendered_page_targets(doc, rows["报价要求"][1]) == ["总报价", "不含税报价（元）"]
    assert _rendered_page_targets(doc, rows["服务期限"][1]) == ["服务期限"]
    assert "原表服务期限栏待填写及复核" in rows["服务期限"][0].text
    assert doc.tables[1].cell(2, 1).text == doc.tables[1].cell(3, 1).text == ""
    for factor in ("响应文件签字盖章", "响应文件内容"):
        assert not _page_field(rows[factor][1]) and rows[factor][1].text == "全文核对"
    assert not _page_field(rows["人员要求"][1]) and "人员安排及证明待补" in rows["人员要求"][0].text


@pytest.mark.parametrize("alternative", ["different_source", "changed_grid", "competing_totals"])
def test_review_index_requires_unique_current_source_total_form(tmp_path, alternative):
    doc = _render_bid(_prescribed_index_package(tmp_path, alternative))
    rows = _index_rows(doc.tables[0])
    for factor in ("报价要求", "服务期限"):
        status, page = rows[factor]
        assert not _page_field(page) and page.text == "待定位"
        assert "待核" in status.text and "已定位" not in status.text


def test_review_index_keeps_ambiguous_period_unresolved_when_quotes_are_unique(tmp_path):
    doc = _render_bid(_prescribed_index_package(tmp_path, "different_period"))
    rows = _index_rows(doc.tables[0])
    assert _rendered_page_targets(doc, rows["报价要求"][1]) == ["总报价", "不含税报价（元）"]
    assert not _page_field(rows["服务期限"][1]) and rows["服务期限"][1].text == "待定位"
