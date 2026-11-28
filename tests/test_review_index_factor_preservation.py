"""Regression coverage for mixed evaluation sources and honest Word navigation."""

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
