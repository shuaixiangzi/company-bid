"""Offline Batch 7 coverage using synthetic tender and material sources."""

from io import BytesIO

from docx import Document
from docx.oxml import OxmlElement
from PIL import Image
import pytest

from company_bid.bidder_form_slots import bidder_form_slots, bidder_profile_form, form_replacements
from company_bid.commitment_planning import PENDING_LABEL, plan_commitment_tasks
from company_bid.material_matching import _performance_rank, _proof_request, material_candidate_report
from company_bid.models import DocumentStyle, PreparedBid, Section, TableSpec
from company_bid.planning import _bidder_profile_grid_fills, plan_bid
from company_bid.project_identity import derive_project_number
from company_bid.proposal_diagrams import section_diagram_specs, select_bid_diagrams
from company_bid.rendering import (_clean_body_pagination, _index_draft, _render_bid, _render_table,
                                  response_heading_style)
from company_bid.review_document import (_body_issue_ids, _empty_source_table_summary, _executive_business_groups,
                                        _executive_risk_groups, _independent_blockers, _render_blank_source_grid)
from company_bid.slots import structural_total_slots
from company_bid.source_format_rendering import filled_form_line, render_review_source_table
from test_batch2_depth_and_materials import inventory, proof_request
from test_batch3_polish import _package
from test_batch4_polish import _form, _form_lines, _organize, _plan
from test_batch5_parity import _document_package, _paragraph, _section, _table
from test_batch6_parity import _issue
from test_layered_review_document import visible
from test_planning import Context, add_unit, extract, fixture, no_call, requirement, response


def _table_spec(title, columns, rows, **options):
    return TableSpec.model_validate(_table("S", "T", title, columns, rows, **options)["table"])


def test_n3_always_adopts_unique_number_and_replaces_display_alias(tmp_path):
    manifest, parsed = fixture(tmp_path)
    original_id = manifest["project"]["project_id"]
    add_unit(parsed, "name", "采购项目名称：设备检验项目", origin="native")
    add_unit(parsed, "id", "询比编号：CASE-970", origin="native")
    forms = [_form(_form_lines(parsed, "quote", ["一、报价表", "项目编号：____", "报价：____"]))]
    extracted = extract(Context(), parsed, manifest, lambda payload: response(payload, formats=forms))
    planned = plan_bid(Context(), extracted, parsed, manifest, no_call,
                       {"organize_response": True, "native_response_formats": False, "map_table_fields": False})
    assert planned["project"]["project_id"] == original_id
    assert planned["project"]["name"] == "设备检验项目"
    number, = [item for item in planned["facts"] if item["label"] == "project_number"]
    assert number["fact_id"].startswith("F-TENDER-FORM-") and number["value"] == "CASE-970"
    fact, = [item for item in planned["facts"] if item["fact_id"].startswith("F-INPUT-") and item["label"] == "项目名称"]
    assert fact["value"] == planned["project"]["name"] and fact["source_refs"] == planned["project"]["source_refs"]
    rendered = visible(_render_bid(_package(planned)))
    assert rendered.count("项目编号：CASE-970") == 2
    assert "报价：____" in rendered


def test_number_from_native_labelled_row_and_conflict_is_explicit(tmp_path):
    manifest, parsed = fixture(tmp_path)
    row = add_unit(parsed, "id", "文件编号\tCASE-432", kind="table", rows=[["文件编号", "CASE-432"]], origin="native")
    facts, _ = derive_project_number(parsed, manifest, [], lambda quote: quote["block_id"])
    assert facts[0]["source_refs"] == [row["block_id"]]
    add_unit(parsed, "other", "招标编号：CASE-123", origin="native")
    facts, report = derive_project_number(parsed, manifest, [], lambda _: pytest.fail("ambiguous"), degrade=True)
    assert not facts and report["status"] == "source_conflict"


def test_profile_fills_adjacent_merged_bank_and_legal_group():
    assert bidder_profile_form("（一）公司基本情况表")
    rows = [["开户银行", "", "___", "", "账号", "___", ""],
            ["法定代表人", "姓名", "", "", "成立日期", "", ""]]
    merges = [{"row": 0, "column": 0, "row_span": 1, "col_span": 2},
              {"row": 0, "column": 2, "row_span": 1, "col_span": 2}]
    values = {"bank_name": "合成金融机构", "bank_account": "CASE-ACCOUNT",
              "legal_representative": "合成人员", "established_date": "2000年1月2日"}
    sources = {"C": {"kind": "manual_input", "provenance": "manual_input"}}
    facts = [{"label": field, "fact_id": field, "value": value, "source_refs": ["C"]} for field, value in values.items()]
    assert _bidder_profile_grid_fills(rows, merges, {(0, 1), (0, 3)}, facts, values, sources) == {
        (0, 2): "bank_name", (0, 5): "bank_account", (1, 2): "legal_representative", (1, 5): "established_date"}


def test_identity_establishment_date_is_distinct_from_signature_date():
    text = "成立时间：　年　月　日"
    slots = bidder_form_slots(text, identity_form=True)
    value = filled_form_line(text, form_replacements(text, slots, {"established_date": "2000年1月2日"}))
    assert value == "成立时间：2000年1月2日"
    assert not bidder_form_slots("日期：　年　月　日", identity_form=True)


def test_specified_guarantee_form_adopts_only_explicit_identity(tmp_path):
    section = _section("S", "保证金电汇承诺函", [
        _paragraph("（采购人名称）：关于（项目名称）（采购编号）办理。", source_refs=["tender"]),
        _paragraph("担保人：____", source_refs=["tender"]), _paragraph("签章：____", source_refs=["tender"])])
    facts = [{"fact_id": f"ID-{i}", "label": key, "value": val, "source_refs": ["tender"]}
             for i, (key, val) in enumerate({"purchaser_name": "采购单位", "project_name": "模拟设施改造",
                                           "project_number": "PROC-42"}.items())]
    text = visible(_render_bid(_document_package(tmp_path, [section], facts=facts)))
    assert "采购单位：关于模拟设施改造PROC-42办理。" in text
    assert "担保人：____" in text and "签章：____" in text


def test_paste_label_without_source_geometry_does_not_invent_a_height():
    spec = _table_spec("身份证明", ["正面", "反面"], [["身份证复印件粘贴处", "复印件粘贴处"]])
    row = _render_table(Document(), spec, {}, DocumentStyle()).rows[1]
    assert row.height is None and row.height_rule is None


def test_empty_spacer_removed_before_break_and_section_end():
    doc = Document()
    doc.add_table(1, 1)
    doc.add_paragraph("  ")
    heading = doc.add_paragraph("下一章")
    heading.paragraph_format.page_break_before = True
    doc.add_table(1, 1)
    doc.add_paragraph()
    _clean_body_pagination(doc)
    assert [item.text for item in doc.paragraphs] == ["下一章"]
    assert heading.paragraph_format.page_break_before


def test_intertable_separator_bookmark_and_field_are_kept():
    doc = Document()
    doc.add_table(1, 1)
    doc.add_paragraph()
    doc.add_table(1, 1)
    bookmark = doc.add_paragraph()
    bookmark._p.append(OxmlElement("w:bookmarkStart"))
    doc.add_paragraph("标题").paragraph_format.page_break_before = True
    doc.add_table(1, 1)
    field = doc.add_paragraph()
    field.add_run()._r.append(OxmlElement("w:fldChar"))
    _clean_body_pagination(doc)
    assert len(doc.paragraphs) == 4


def test_short_pending_moves_with_following_forced_heading():
    doc = Document()
    pending = doc.add_paragraph("【待补 M-038】")
    heading = doc.add_paragraph("下一章")
    heading.paragraph_format.page_break_before = True
    _clean_body_pagination(doc)
    assert pending.paragraph_format.keep_with_next and pending.paragraph_format.page_break_before
    assert heading.paragraph_format.page_break_before is None


def test_review_replay_compresses_empty_grid_but_preserves_header():
    doc = Document()
    rows = [["项目名称", "金额"], *[["", ""] for _ in range(8)]]
    spec = _table_spec("明细表", ["C1", "C2"], rows, header_from_columns=False)
    summary = _empty_source_table_summary(rows, spec.repeat_header_rows)
    _render_blank_source_grid(doc, spec, DocumentStyle(), summary)
    assert len(doc.tables[0].rows) == 2 and "8 行空填报格" in visible(doc)
    assert len(spec.rows) == 9
    rows[-1][0] = "有效数据"
    assert _empty_source_table_summary(rows, 1) is None


def test_source_quote_compresses_blank_rows_at_render_time():
    doc = Document()
    rows = [["项目名称", "金额"], *[["____", ""] for _ in range(7)]]
    fragment = {"rows": rows, "column_widths": [1, 1], "merges": [],
                "proof": {"grid_sha256": "1" * 64, "source_ref": "tender"}}
    render_review_source_table(doc, fragment, DocumentStyle())
    assert len(doc.tables[0].rows) == 2 and "7 行空填报格" in visible(doc)
    assert len(fragment["rows"]) == 8


def test_total_row_ignores_structural_empties_only():
    rows = [["项目", "单位", "数量", "综合单价", "最高限价", "合计金额"], ["合计", "", "", "", "", ""]]
    assert structural_total_slots(rows, 1) == {(1, 1), (1, 2), (1, 3), (1, 4)}


def test_repeating_header_keeps_first_compact_data_and_long_row_can_split():
    spec = _table_spec("核对表", ["项目", "响应"], [["第一项", "短记录"], ["第二项", "长说明" * 70]])
    table = _render_table(Document(), spec, {}, DocumentStyle())
    assert all(p.paragraph_format.keep_with_next for cell in table.rows[0].cells for p in cell.paragraphs)
    assert table.rows[1]._tr.xpath("./w:trPr/w:cantSplit")
    assert not table.rows[2]._tr.xpath("./w:trPr/w:cantSplit")


def _scored_package(tmp_path, sections):
    rows = [("R", "资质要求", "preliminary"), ("C", "财务要求", "commercial"), ("T", "质量保障措施", "technical")]
    for sid, requirement in (("FIN", "C"), ("QUALITY", "T")):
        next(section for section in sections if section["section_id"] == sid)["requirement_refs"] = [requirement]
    return _document_package(tmp_path, sections, requirements=[
        {"requirement_id": ref, "text": title, "category": "technical" if ref == "T" else "qualification",
         "evaluation_category": category, "response_mode": "fixed_text", "source_refs": ["tender"]}
        for ref, title, category in rows])


def test_synthesized_review_indexes_follow_toc_and_use_real_page_fields(tmp_path):
    package = _scored_package(tmp_path, [
        _section("PROOF", "企业基本情况表", [_paragraph("证照待核对。")]),
        _section("FIN", "财务状况证明材料", [_paragraph("原件核对。")]),
        _section("QUALITY", "质量保障措施", [_paragraph("拟按原文编制。", content_role="proposal")], 2)])
    doc = _render_bid(package)
    assert len(doc.tables) == 3
    for table in doc.tables:
        assert table.cell(0, 1).text == "评审因素/评分项"
        assert table.cell(1, 3)._tc.xpath(".//w:instrText[contains(., 'PAGEREF bid_sec_')]")
        assert "待" in table.cell(1, 2).text
    assert "无偏离" not in visible(doc) and "已满足" not in visible(doc)
    index = next(p for p in doc.paragraphs if p.text == "评审响应索引表")
    assert index.style.name == "Normal"
    children = list(doc.element.body)
    assert children.index(index._p) < children.index(next(p._p for p in doc.paragraphs if p.style.name == "Heading 1"))


def test_prescribed_review_index_suppresses_generated_tables(tmp_path):
    prescribed = _table("INDEX", "NATIVE", "初步评审应答表", ["评审因素", "对应页码"], [["资质要求", ""]])
    package = _scored_package(tmp_path, [
        _section("INDEX", "初步评审应答表", [prescribed]),
        _section("FIN", "财务状况证明材料", [_paragraph("核对财务原件。")]),
        _section("QUALITY", "质量保障措施", [_paragraph("拟按原文执行。")])])
    assert len(_render_bid(package).tables) == 1


def test_contract_placeholders_do_not_enter_toc_and_keep_markers(tmp_path):
    section = _section("S", "合同条款响应待核事项", [
        {"kind": "heading", "level": 2, "text": "维护及履约手续原文"},
        {"kind": "issue", "issue_id": "M-001"}])
    package = _document_package(tmp_path, [section], issues=[_issue("S")])
    doc = _render_bid(package)
    assert not any(p.style.name.startswith("Heading") for p in doc.paragraphs)
    assert _body_issue_ids(doc, package) == {"M-001"}
    assert response_heading_style("补充响应内容", 3, "技术方案") is None


def test_guarantee_template_branches_share_one_major_heading():
    choices = [_plan("a", "三、投标保证金（电子保函）", paragraphs=["保函原式"]),
               _plan("b", "三、投标保证金（银行电汇）", paragraphs=["电汇原式"])]
    sections, _, _ = _organize(*choices)
    assert sections[0]["title"] == "三、投标保证金（适用方式待经办确认）"
    assert [section["level"] for section in sections[:3]] == [1, 2, 2]


def test_qualification_sources_list_all_mounted_certificate_names():
    names = "营业执照", "设备安装资质证书", "安全生产许可证", "质量管理体系认证证书"
    draft = _index_draft(["资质要求"], "S", {"S": (names, False, True, True, True)})
    assert all(name in draft for name in names) and "待补" in draft


def _commitment_input(tmp_path, fixed=None):
    manifest, _ = fixture(tmp_path)
    facts = [{"fact_id": f"F-{i}", "label": label, "value": value, "source_refs": ["tender"]}
             for i, (label, value) in enumerate({"purchaser_name": "合成采购单位", "project_name": "设备检验项目",
                                               "project_number": "SYN-432"}.items())]
    return PreparedBid.model_validate({key: manifest[key] for key in ("project", "company", "sources")} | {
        "preparation_note": "离线快照", "facts": facts,
        "requirements": [{"requirement_id": "R", "text": "技术履约承诺函（自拟格式）", "category": "procedure",
                          "response_mode": "fixed_text", "source_refs": ["tender"]},
                         {"requirement_id": "WORK", "text": "完成现场检测后提交复核记录及验收资料。",
                          "category": "technical", "source_refs": ["tender"], "response_mode": "fixed_text"}],
        "sections": [{"section_id": "S", "title": "技术履约承诺函", "requirement_refs": ["R", "WORK"],
                      "source_refs": ["tender"], "fixed_content": fixed or [], "kind": "facts"}]})


def test_single_general_commitment_is_source_anchored_and_unsigned(tmp_path):
    draft = plan_commitment_tasks(_commitment_input(tmp_path), source_drafts=True)["S"]
    assert draft["paragraphs"][0] == PENDING_LABEL
    text = "\n".join(draft["paragraphs"])
    assert all(value in text for value in ("合成采购单位", "设备检验项目", "SYN-432", "现场检测", "年　　月　　日"))
    assert {"WORK"} == set(draft["requirement_refs"]) and "已签章" not in text


def test_prescribed_signable_commitment_is_never_overwritten(tmp_path):
    prepared = _commitment_input(tmp_path, [{"kind": "paragraph", "text": "我方承诺如下，特此承诺。",
                                            "source_refs": ["tender"]}])
    assert plan_commitment_tasks(prepared, source_drafts=True) == {}


def test_schedule_combination_headers_keep_phases_and_skip_meta_actions():
    section = Section.model_validate(_section("S", "进度保障措施", [
        {"kind": "heading", "level": 2, "text": "进度里程碑"},
        {"kind": "heading", "level": 2, "text": "实施关键节点"},
        _table("S", "T", "工作安排", ["阶段/里程碑"], [["计划报审"], ["现场巡检"], ["数据评价"], ["整改复核"], ["绘制施工图"]]),
        {"kind": "heading", "level": 2, "text": "资源投入"}]))
    spec, = section_diagram_specs(section)
    assert spec[0] == "schedule_gantt" and spec[-2] == ["现场巡检", "数据评价", "整改复核"]
    assert spec[-1]["_after_block"] == 2


def test_schedule_uses_source_contract_anchor_and_end_date():
    section = Section.model_validate(_section("S", "进度计划", [
        _table("S", "T", "实施计划", ["实施阶段/节点"], [["进场准备"], ["试验测试"]])]))
    spec, = section_diagram_specs(section, schedule_sources=["服务期限自合同签订日起至2099年12月1日。"])
    assert spec[-1]["start_anchor"] == "T0（合同签订日）" and spec[-1]["deadline"] == "2099年12月1日"


def test_workflow_300dpi_is_placed_before_unrelated_heading(tmp_path):
    steps = ["设备踏勘", "现场检测", "资料复核", "整改验收"]
    tech = _section("S", "技术服务方案", [
        {"kind": "heading", "level": 2, "text": "技术实施"},
        _table("S", "T", "实施工序", ["实施步骤"], [[step] for step in steps], proposal_note="拟定工作流程"),
        {"kind": "heading", "level": 2, "text": "资源配置"}, _paragraph("明确现场接口。", content_role="proposal")])
    package = _document_package(tmp_path, [tech])
    doc = _render_bid(package)
    nodes = list(doc.element.body)
    drawing = next(node for node in nodes if node.xpath(".//w:drawing"))
    assert nodes.index(drawing) < nodes.index(next(p._p for p in doc.paragraphs if p.text == "资源配置"))
    part = next(part for part in doc.part.related_parts.values() if part.content_type == "image/png")
    assert Image.open(BytesIO(part.blob)).info["dpi"] == pytest.approx((300, 300), abs=.1)


def test_org_chart_syncs_all_three_roles_from_prose_and_table():
    section = Section.model_validate(_section("S", "项目管理机构", [
        _paragraph("项目经理部下设项目经理、技术负责人、质量负责人、资料管理。", content_role="proposal"),
        _table("S", "T", "职责表", ["责任岗位"], [["安全负责人"], ["设备物资管理"], ["检测执行组"], ["试运调试组"]])]))
    spec, = section_diagram_specs(section)
    assert spec[-2] == [["项目经理部", "项目经理"],
                        ["技术负责人", "质量负责人", "资料管理", "安全负责人", "设备物资管理"],
                        ["检测执行组", "试运调试组"]]


def test_site_layout_supports_all_seven_zones_and_suppresses_workflow(tmp_path):
    site = _section("SITE", "施工总平面布置图", [_paragraph(
        "施工场地设置材料堆放、加工检验、办公生活卫生区、出入口和场内道路、消防和应急通道以及临时水电接口。",
        source_refs=["tender"])])
    tech = _section("TECH", "技术方案", [_table("TECH", "W", "实施步骤", ["步骤"],
        [["施工准备"], ["安装"], ["调试"], ["验收"]], proposal_note="拟定")])
    package = _document_package(tmp_path, [tech, site])
    sources = {source.source_id: source for source in package.sources}
    spec, = section_diagram_specs(package.sections[1], sources)
    assert len(spec[-2]) == 7
    assert set(select_bid_diagrams(package.sections, sources)) == {"SITE"}


def test_supplemental_certificates_exclude_historical_and_personnel(tmp_path):
    scope = inventory(tmp_path, [
        ("quality", "qualification_certificate", "质量管理体系认证证书", "", ["证书"]),
        ("old", "qualification_certificate", "安全生产许可证", "历史参考", ["证书"])])
    requirements = [proof_request("ENTERPRISE", "企业基本情况可附企业资质补充证明。"),
                    proof_request("PERSON", "拟派安全总监须提供建安C类考核合格证。")]
    result = material_candidate_report(requirements, [], **scope)
    assert {item["group_id"] for item in result["assembly_candidates"]} == {"quality"}
    assert all(item["requirement_id"] == "ENTERPRISE" for item in result["assembly_candidates"])


def test_audit_years_and_page_roles_are_used_in_word(tmp_path):
    scope = inventory(tmp_path, [
        ("new", "financial_audit", "2098年度审计报告", "", ["利润表", "审计意见签署页", "审计报告封面", "报表附注"]),
        ("old", "financial_audit", "2097年度审计报告", "", ["现金流量表", "资产负债表", "审计意见"])])
    manifest, _ = fixture(tmp_path)
    for item in scope["attachments"]:
        item.update(section_id="S", requirement_refs=["R"])
    blocks = [{"kind": "attachment", "attachment_id": item["attachment_id"]} for item in
              sorted(scope["attachments"], key=lambda item: item["title"])]
    doc = _render_bid(_document_package(tmp_path, [_section("S", "财务状况证明材料", blocks)],
        sources=[*manifest["sources"], *scope["sources"]], attachments=scope["attachments"], synthetic=False))
    captions = [p.text for p in doc.paragraphs]
    offsets = [next(i for i, text in enumerate(captions) if text.startswith(label)) for label in
               ("2098年度审计报告", "审计报告封面", "审计意见签署页", "利润表", "报表附注",
                "2097年度审计报告", "审计意见／正文", "资产负债表", "现金流量表")]
    assert offsets == sorted(offsets) and len(doc.inline_shapes) == 7


def test_nonperformance_text_is_filtered_and_acceptance_breaks_ties():
    for text in ["保证金利息按合同及历史项目业绩说明计算。", "拟派项目负责人简历表列历史项目业绩及合同。"]:
        assert not _proof_request(proof_request("R", text))["kinds"]
    candidate = {"proof_kind": "performance_contract", "title": "设备检验合同", "group_id": "A",
                 "read_text_basis": [], "source_bound": True, "bundle_complete": True}
    assert _performance_rank({**candidate, "secondary_kinds": ["performance_acceptance"], "group_id": "B"},
                             {"设备检"}) < _performance_rank(candidate, {"设备检"})


def test_derived_performance_summary_and_card_bind_same_candidate(tmp_path):
    scope = inventory(tmp_path, [("proof", "performance_contract", "既往设备测试合同", "", ["合同首页", "验收报告"])])
    manifest, _ = fixture(tmp_path)
    for source in scope["sources"]:
        source["provenance"] = "derived_from_bid"
    for item in scope["attachments"]:
        item.update(section_id="S", requirement_refs=["R"])
    summary = _table("S", "SUM", "类似业绩一览表", ["序号", "项目名称", "发包人", "合同金额", "附件索引"], [["", "", "", "", ""]])
    blocks = [summary, *({"kind": "attachment", "attachment_id": item["attachment_id"]} for item in scope["attachments"])]
    package = _document_package(tmp_path, [_section("S", "业绩材料", blocks)],
        sources=[*manifest["sources"], *scope["sources"]], attachments=scope["attachments"], synthetic=False)
    doc = _render_bid(package)
    listing, card = doc.tables
    assert listing.cell(1, 0).text == "1" and "原件待经办核对" in listing.cell(1, 1).text
    assert listing.cell(1, 3).text == "【待经办核对】" and "共 2 页" in listing.cell(1, 4).text
    assert card.cell(0, 1).text == listing.cell(1, 1).text
    assert card.cell(6, 1).text == listing.cell(1, 4).text and len(doc.inline_shapes) == 2


def test_performance_issue_range_remains_exact_in_body_trace(tmp_path):
    issues = [_issue("S", index, severity="warning", action="已附业绩候选，核查对应原件。") for index in range(1, 5)]
    blocks = [{"kind": "issue", "issue_id": issue["issue_id"]} for issue in issues]
    package = _document_package(tmp_path, [_section("S", "类似项目业绩材料", blocks)], issues=issues)
    doc = _render_bid(package)
    assert "M-001～M-004" in visible(doc) and _body_issue_ids(doc, package) == {issue["issue_id"] for issue in issues}


def test_l1_counts_independent_requirements_and_actual_slots_separately(tmp_path):
    issues = [_issue("S", index) for index in range(1, 7)]
    rows = [[{"text": "", "issue_refs": [item["issue_id"]]}] for item in issues]
    table = _table("S", "T", "必填表", ["项目"], rows)
    package = _document_package(tmp_path, [_section("S", "原表", [table])], issues=issues)
    independent, slots, refs = _independent_blockers(package, [])
    assert (independent, slots) == (1, 6) and len(refs) == 6


def test_operator_grouping_keeps_every_m_g_d_identifier():
    items = [{"title": "待核", "contact": "材料经办人", "next_steps": ["核对原件。"], "display_ids": [ident]}
             for ident in ("M-001", "M-002", "D-003")]
    row, = _executive_business_groups(items)
    assert row["ids"] == ["M-001", "M-002", "D-003"]
    risks = [[{"display_id": ident, "status": "critical_gap", "risk_type": "quotation_or_price_cap",
               "action": "核对报价", "quote": "核对报价上限。"}]
             for ident in ("G-010", "G-011")]
    (_, _, group), = _executive_risk_groups(risks)
    assert [item["display_id"] for item in group] == ["G-010", "G-011"]


def test_automatic_n3_drafts_one_self_authored_letter_without_provider(tmp_path):
    manifest, parsed = fixture(tmp_path)
    add_unit(parsed, "name", "项目名称：设备技术检验", origin="native")
    add_unit(parsed, "number", "采购编号：CASE-600", origin="native")
    contract = add_unit(parsed, "scope", "开展现场检测，验收时提交检测记录及整改复核资料。", origin="native")
    letter = _form_lines(parsed, "commitment", ["技术履约承诺函", "请按招标文件技术要求编制，格式自拟。"])
    extracted = extract(Context(), parsed, manifest, lambda payload: response(
        payload, requirements=[requirement(contract, mode="fixed_text")], formats=[_form(letter)]))
    ctx = Context()
    ctx.execution_config = {"run_purpose": "default_automatic_chain"}
    prepared = plan_bid(ctx, extracted, parsed, manifest, no_call,
                        {"map_table_fields": False, "native_response_formats": False})
    doc = _render_bid(_package(prepared))
    assert PENDING_LABEL in visible(doc)
    assert "CASE-600" in visible(doc) and "整改复核资料" in visible(doc)


def test_one_frozen_scoring_grid_synthesizes_each_factor(tmp_path):
    sections = [_section("S", "进度保障措施", [_paragraph("拟按工序执行。")])]
    package = _document_package(tmp_path, sections, requirements=[{
        "requirement_id": "R", "text": "序号\t评分因素\t分值\n1\t进度保障措施\t8\n2\t质量保障措施\t10\n合计\t\t18",
        "evaluation_category": "technical", "category": "technical", "source_refs": ["tender"]}])
    table, = _render_bid(package).tables
    assert [row.cells[1].text for row in table.rows[1:]] == ["进度保障措施", "质量保障措施"]
    assert table.cell(1, 3)._tc.xpath(".//w:instrText[contains(., 'PAGEREF')]")
    # A technical factor with no measures section is pending authoring, not
    # “not located”: the bid has no such chapter yet and must not borrow a
    # company-certificate page to look answered.
    assert table.cell(2, 3).text == "待编"


def test_historical_project_form_does_not_copy_this_tender_number(tmp_path):
    section = _section("S", "近年类似项目业绩表", [
        _paragraph("项目编号：____", source_refs=["tender"]),
        _paragraph("项目名称：（项目名称）", source_refs=["tender"])])
    facts = [{"fact_id": "ID", "label": "project_number", "value": "NEW-999", "source_refs": ["tender"]},
             {"fact_id": "NAME", "label": "project_name", "value": "当前项目", "source_refs": ["tender"]}]
    text = visible(_render_bid(_document_package(tmp_path, [section], facts=facts)))
    assert "项目编号：____" in text and "项目名称：（项目名称）" in text
