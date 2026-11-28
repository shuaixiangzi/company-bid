"""Offline regressions for source-scoped bid assembly and editable Word output."""

from copy import deepcopy
from hashlib import sha256
from io import BytesIO

from docx import Document
from docx.oxml.ns import qn
from PIL import Image
import pytest

from company_bid.bidder_form_slots import bidder_form_slots, form_replacements
from company_bid.material_matching import _proof_request, material_candidate_report
from company_bid.models import Section, SectionPlan, WritingTask
from company_bid.planning import _material_match_report, plan_bid
from company_bid.project_identity import derive_tender_form_identity
from company_bid.proposal_diagrams import SITE_LAYOUT_NOTE, section_diagram_specs, select_bid_diagrams
from company_bid.rendering import _render_bid, _section_starts_page, render_package
from company_bid.response_organization import _consolidate_commitments
from company_bid.source_format_rendering import filled_form_line
from company_bid.writing_plan import _identity, structure_technical_scoring
from test_batch2_depth_and_materials import inventory, proof_request
from test_batch3_polish import _package
from test_batch4_polish import _form, _form_lines, _organize, _plan
from test_batch5_parity import _document_package, _paragraph, _section, _table
from test_l1_high_risk_rendering import _finding
from test_layered_review_document import visible
from test_planning import Context, add_unit, extract, fixture, no_call, response
from test_review_document import review_package


def test_readable_identity_prefers_project_zone_and_joins_adjacent_source(tmp_path):
    manifest, parsed = fixture(tmp_path)
    first = add_unit(parsed, "lead", "招 标 项 目 名 称：设备监控与", origin="mixed", role="announcement")
    continuation = {**first, "block_id": "B-tail", "locator": "paragraph:tail", "text": "线路检测（第二期）项目"}
    parsed["documents"][0]["units"][0]["blocks"].append(continuation)
    buyer = add_unit(parsed, "buyer", "本项目已批准实施，招标人为合成设施", origin="ocr")
    tail = {**buyer, "block_id": "B-owner", "locator": "paragraph:owner", "text": "运营中心，招标代理机构为其他单位。"}
    parsed["documents"][0]["units"][-1]["blocks"].append(tail)
    add_unit(parsed, "agent", "采 购 人\t招 标 代 理 机 构\t某代理", kind="table", origin="native",
             rows=[["采 购 人", "招 标 代 理 机 构", "某代理"]])
    add_unit(parsed, "unread", "采购人：未读主体", origin="ocr", status="needs_ocr")
    late = add_unit(parsed, "lot", "工程名称\t局部检修工程", kind="table", origin="native",
                   rows=[["工程名称", "局部检修工程"]])
    mapping = {"document_zones": [
        {"zone_role": "notice_or_bidder_info", "start_block_id": first["block_id"], "end_block_id": tail["block_id"]},
        {"zone_role": "technical_spec", "start_block_id": late["block_id"], "end_block_id": late["block_id"]},
    ]}
    facts, report = derive_tender_form_identity(parsed, manifest, lambda cite: cite["block_id"], mapping)
    assert {fact["label"]: (fact["value"], fact["source_refs"]) for fact in facts} == {
        "project_name": ("设备监控与线路检测（第二期）项目", ["B-lead", "B-tail"]),
        "purchaser_name": ("合成设施运营中心", ["B-buyer", "B-owner"]),
    }
    assert report["project_name"]["lower_priority_citations"][0]["block_id"] == "B-lot"
    assert all(item["status"] == "source_proven" for item in report.values())
    parsed["documents"][0]["sha256"] = "f" * 64
    with pytest.raises(ValueError, match="PROJECT_IDENTITY_SOURCE_CHANGED"):
        derive_tender_form_identity(parsed, manifest, lambda cite: cite["block_id"])


@pytest.mark.parametrize("title", ["投标函", "身份证明", "授权委托书", "承诺函"])
def test_tender_slots_keep_lots_and_current_signing_actions_pending(title):
    text = "（招标人名称）：我方就(项目名称)（标段编号）办理，代理人姓名：____，签字：____。"
    slots = bidder_form_slots(text, prescribed=True, letter=title == "投标函",
                              identity_form=title == "身份证明", authorization=title == "授权委托书")
    filled = filled_form_line(text, form_replacements(text, slots, {
        "project_name": "合成设备检修项目", "purchaser_name": "合成运营中心", "bank_account": "SYNTHETIC",
    }))
    assert filled.startswith("合成运营中心：我方就合成设备检修项目【待补】")
    assert "代理人姓名：【待补】" in filled and "签字：____" in filled
    assert "SYNTHETIC" not in filled


def test_source_verified_ocr_identity_reaches_prescribed_letters_and_grids(tmp_path):
    manifest, parsed = fixture(tmp_path)
    add_unit(parsed, "name", "项 目 名 称：设备试验项目", origin="ocr")
    add_unit(parsed, "buyer", "采购人为合成设施运营中心。", origin="ocr")
    cover = _form_lines(parsed, "cover", ["（项目名称） 标段施工招标", "投 标 文 件",
                                      "投标人：____（盖单位章）", "日期：____"])
    letter = _form_lines(parsed, "letter", ["一、投标函", "（采购人名称）：关于（项目名称）办理如下。"])
    rows = [["采购人名称", "____"], ["项目名称", "____"], ["致（采购人名称）", "（项目名称）"]]
    letter.append(add_unit(parsed, "letter-grid", "\n".join("\t".join(row) for row in rows), kind="table", rows=rows))
    letters = [letter, *(_form_lines(parsed, f"form-{number}", [f"{number}、{title}", "（采购人名称）：关于（项目名称）办理如下。"])
                for number, title in (("二", "法定代表人身份证明"), ("三", "授权委托书"), ("四", "承诺函")))]
    extracted = extract(Context(), parsed, manifest, lambda payload: response(payload, formats=[
        _form(cover), *(_form(letter) for letter in letters)]))
    package = _package(plan_bid(Context(), extracted, parsed, manifest, no_call,
                                {"organize_response": True, "map_table_fields": False}))
    document = _render_bid(package)
    text = visible(document)
    assert "设备试验项目 【待补】 标段施工招标" in text
    assert text.count("合成设施运营中心：关于设备试验项目办理如下。") == 4
    table, = document.tables
    assert [table.cell(r, 1).text for r in range(3)] == ["合成设施运营中心", "设备试验项目", "设备试验项目"]
    assert table.cell(2, 0).text == "致合成设施运营中心"
    assert "【待补】：" not in text


def test_scoring_rows_deduplicate_across_sections_and_keep_every_requirement():
    text = "序号\t评审因素\t分值\n1\t组织机构\t5\n2\t施工方案\t10"
    single = "1\t质量保障措施\t5"
    inputs = [("A", "T", text), ("B", "T", text), ("C", "T", single), ("D", "T", single), ("E", "U", single)]
    blocks, units, details, sections, issues = {}, {}, {}, [], []
    root = SectionPlan(section_id=_identity("SEC-", "TECH"), title="施工组织设计", kind="technical",
                       requirement_refs=["FORMAT"]).model_dump()
    details["FORMAT"] = {"citations": [{"source_id": "T"}]}
    for rid, source, quote in inputs:
        unit_id, bid = f"page-{rid}", f"block-{rid}"
        citation = {"source_id": source, "block_id": bid, "locator": f"table:{rid}", "quote": quote,
                    "quote_sha256": sha256(quote.encode()).hexdigest()}
        blocks[bid] = {**citation, "unit_id": unit_id, "ordinal": 1, "text": quote}
        units[unit_id] = {"role": "tender", "coverage": {"status": "read"}}
        details[rid] = {"category": "technical", "response_mode": "writing", "text": quote, "citations": [citation]}
        task = WritingTask(unit_id=f"W-{rid}", title="技术部分评分标准", objective="落实评分项", must_cover=[quote],
                           requirement_refs=[rid], forbidden_fields=["不得虚构"], completion_criteria=["覆盖原文"],
                           operation="bounded_new_draft", no_reference_reason="无冻结参考")
        sections.append(SectionPlan(section_id=rid, title=task.title, kind="technical", requirement_refs=[rid],
                                    source_refs=[f"S-{rid}"], writing_tasks=[task]).model_dump())
        issues.append({"section_id": rid, "requirement_refs": [rid]})
    sections.insert(0, root)
    forms = [{"format_id": "TECH", "title": root["title"], "document_map_role": "self_drafted_technical",
              "citation": {"source_id": "T"}}]
    report = structure_technical_scoring(sections, details, blocks, units, {"T": {"sha256": "a" * 64},
                                        "U": {"sha256": "b" * 64}}, forms, issues)
    assert [s["section_id"] for s in sections] == [root["section_id"], "E"]
    assert [(task["title"], task["requirement_refs"]) for task in root["writing_tasks"]] == [
        ("组织机构", ["A", "B"]), ("施工方案", ["A", "B"]), ("质量保障措施", ["C", "D"]),
    ]
    assert root["source_refs"] == ["S-A", "S-B", "S-C", "S-D"]
    assert all(issue["section_id"] == root["section_id"] for issue in issues[:4])
    assert [cite["block_id"] for cite in report["score_rows"][0]["source_citations"]] == ["block-A", "block-B"]
    assert "\n".join(task["must_cover"][0] for task in root["writing_tasks"][:2]) == text
    assert sections[1]["writing_tasks"][0]["requirement_refs"] == ["E"]


def test_enterprise_materials_are_typed_and_compound_requirements_are_partial(tmp_path):
    scope = inventory(tmp_path, [
        ("license", "business_license", "营业执照", "", ["执照"]),
        ("trade", "qualification_certificate", "建筑机电设备安装专业承包壹级", "", ["资质"]),
        ("iso", "qualification_certificate", "ISO 45001", "", ["证书"]),
        ("contract", "performance_contract", "机电改造合同", "", ["合同首页", "交工验收单"]),
    ])
    requests = [
        proof_request("personal", "拟派安全总监（HSE负责人）应提供建安 C 类考核合格证。"),
        proof_request("profile", "投标人基本情况表应附营业执照副本、资质证书副本和安全生产许可证。"),
        proof_request("trade", "具有建筑机电设备安装专业承包贰级或以上资质，并具备有效安全生产许可证。"),
        proof_request("score", "商务部分评分标准\n1\t投标人资质：具有建筑机电设备安装专业承包资质\n"
                              "2\t投标人业绩：提供类似项目合同和交工验收报告\n"
                              "3\t项目负责人：须提供社会保险证明"),
        proof_request("systems", "企业应提供职业健康安全管理体系认证证书（ISO 45001）。"),
    ]
    report = material_candidate_report(requests, [], **scope)
    queries = {row["requirement_id"]: row for row in report["proof_queries"]}
    assert "occupational_health_safety_certificate" not in queries["personal"]["request"]["kinds"]
    assert not queries["personal"]["assemblable_group_ids"]
    assert set(queries["profile"]["assemblable_group_ids"]) == {"license", "trade"}
    assert queries["trade"]["assembly_selection"]["operator"] == "and"
    assert queries["trade"]["assembly_selection"]["selection_status"] == "partial"
    assert queries["trade"]["missing_required_kinds"] == ["safety_production_license"]
    assert queries["trade"]["assemblable_group_ids"] == ["trade"]
    assert set(queries["score"]["assemblable_group_ids"]) == {"contract", "trade"}
    trade = next(row for row in report["assembly_candidates"] if row["group_id"] == "trade" and row["requirement_id"] == "score")
    assert "社会保险" not in "".join(trade["basis"]["request_score_rows"])
    assert queries["systems"]["assemblable_group_ids"] == ["iso"]
    assert all(row["qualification_result"] == "not_determined" for row in
               [*queries.values(), *report["assembly_candidates"]])


def test_planning_caps_actual_performance_union_and_preserves_candidates(tmp_path):
    manifest, parsed = fixture(tmp_path)
    scope = inventory(tmp_path, [
        (f"group-{i}", "performance_contract", f"合成标的{i}设备检修合同", f"签订年份：{2017 + i}",
         ["合同首页", "竣工验收报告"] if i > 1 else ["合同首页"])
        for i in range(8)
    ])
    manifest["sources"].extend(scope["sources"])
    manifest["attachments"] = scope["attachments"]
    clauses = [proof_request("all", "提供类似项目业绩的合同。"),
               proof_request("recent", "提供2022年以来类似项目业绩的合同和验收报告。")]
    for i, name in enumerate(("保证金利息", "投标保证金", "人员简历")):
        noise = proof_request(f"noise-{i}", f"{name}：按原格式填写；参见类似项目业绩合同。")
        assert not _proof_request(noise).get("performance_compilation")
        clauses.append(noise)
    ctx = Context()
    report = _material_match_report(ctx, clauses, manifest, parsed)
    assert {row["group_id"] for row in report["assembly_candidates"]} == {f"group-{i}" for i in range(2, 8)}
    query = report["proof_queries"][0]
    assert set(query["performance_cap_excluded_group_ids"]) == {"group-0", "group-1"}
    assert len(query["candidate_group_ids"]) == 8
    assert len(report["checkpoint_units"]) == len(clauses)


def _issue(section_id, number=1, **updates):
    return {"issue_id": f"M-{number:03}", "section_id": section_id, "requirement_refs": ["R"],
            "title": "原件待补", "reason": "安全生产许可证尚待提供。", "action": "按原件核查。",
            "source_requirement": "按招标原文编制。", **updates}


def test_all_detail_index_fields_and_missing_preliminary_drafts(tmp_path):
    factors = [
        ("组织机构", "项目组织机构"), ("施工方案", "主要施工方案"), ("进度保障", "进度保障措施"),
        ("设备投入", "机械设备投入"), ("安全保障", "安全保障措施"), ("质量保障", "质量保障措施"),
    ]
    labels = ("评审因素", "评审标准", "对应页码")
    detail = _section("DETAIL", "详细评审索引表", [_table("DETAIL", "T-DETAIL", "详细评审索引表", list(labels),
                      [labels, *((name, "按采购文件评分。", "") for name, _ in factors)],
                      header_from_columns=False, repeat_header_rows=1)])
    labels = ("评审因素", "具体应答偏离情况", "对应页码")
    prelim = _section("PRE", "初步评审索引表", [_table("PRE", "T-PRE", "初步评审索引表", list(labels),
                      [labels, ("投标文件格式", "", ""), ("报价唯一", "", ""), ("资质要求", "", "")],
                      header_from_columns=False, repeat_header_rows=1)])
    tech = _section("TECH", "施工组织设计", [
        block for _, title in factors for block in ({"kind": "heading", "text": title, "level": 2},
        _paragraph("拟逐项实施并留存记录。", content_role="proposal"))])
    letter = _section("BID", "投标函及投标函附录", [_paragraph("原件表式。", source_refs=["tender"])])
    boq = _section("BOQ", "已标价工程量清单", [_paragraph("原件清单。", source_refs=["tender"])])
    qualifications = _section("QUAL", "资格审查资料", [_paragraph("原件表式。", source_refs=["tender"])])
    children = [
        _section("SLOTS", "投标函附录", [{"kind": "issue", "issue_id": "M-001"}], level=2),
        _section("PROOFS", "所需证照", [{"kind": "issue", "issue_id": "M-002"}], level=2),
    ]
    package = _document_package(tmp_path, [prelim, detail, tech, letter, children[0], boq, qualifications, children[1]],
                                issues=[_issue("SLOTS"), _issue("PROOFS", 2)])
    rendered = _render_bid(package)
    bookmarks = {p.text: p._p.xpath("./w:bookmarkStart")[0].get(qn("w:name"))
                 for p in rendered.paragraphs if p._p.xpath("./w:bookmarkStart")}
    preliminary, detailed = rendered.tables
    for i, (_, title) in enumerate(factors, 1):
        assert detailed.cell(i, 2)._tc.xpath(".//w:instrText")[0].text.strip() == f"PAGEREF {bookmarks[title]} \\h"
    assert bookmarks["已标价工程量清单"] in preliminary.cell(2, 2)._tc.xpath(".//w:instrText")[0].text
    assert "待补齐" in preliminary.cell(1, 1).text and "待补齐" in preliminary.cell(3, 1).text
    assert "无偏离" not in visible(rendered)


def test_table_pagination_widths_outline_and_diagnostics(tmp_path):
    widths = [48, 2, 50]
    remark = "按现场核查记录逐项办理。" * 16
    rows = [("序号", "备注", "单位"), ("1", "简短", "项"),
            ("2", remark, ""), ("3", "\n".join(["核对记录"] * 7), "")]
    table = _table("BOQ", "T-BOQ", "已标价工程量清单", ["C1", "C2", "C3"], rows,
                   header_from_columns=False, repeat_header_rows=1, column_widths=widths)
    blocks = [table, _paragraph("56", source_refs=["tender"]),
              *({"kind": "issue", "issue_id": f"M-{i:03}"} for i in range(1, 4))]
    plan = _document_package(tmp_path, [_section("BOQ", "已标价工程量清单", blocks)], issues=[
        _issue("BOQ", i, severity="warning", action="已附业绩候选，核查其原件。") for i in range(1, 4)])
    result = _render_bid(plan)
    editable, = result.tables
    assert [bool(row._tr.xpath("./w:trPr/w:cantSplit")) for row in editable.rows] == [True, True, False, False]
    assert all(p.paragraph_format.keep_with_next for cell in editable.rows[0].cells for p in cell.paragraphs)
    assert editable.columns[1].width.twips >= 1600
    assert sum(col.width.twips for col in editable.columns) == int(editable._tbl.tblPr.find(qn("w:tblW")).get(qn("w:w")))
    assert "56" not in [p.text for p in result.paragraphs]
    assert visible(result).count("本节业绩证明的适用条件待核对") == 1
    result.save(tmp_path / "pagination.docx")
    marker = Section(section_id="M", title="补填", level=2, start_on_new_page=True, requirement_refs=["R"],
                     blocks=[_paragraph("待补：" + "按格式核对" * 25)])
    assert not _section_starts_page(marker)


def test_outline_routes_source_echoes_boq_subtables_financial_and_appendices():
    letter = _plan("letter", "一、投标函", paragraphs=["（招标人名称）：我方已仔细研究了招标文件。"])
    echo = _plan("echo", "（招标人名称）：1．我方已仔细研究了招标文件。", formatted=False,
                 paragraphs=["（招标人名称）：1．我方已仔细研究了招标文件。"])
    boq = _plan("boq", "二、已标价工程量清单", table_refs=["BOQ"])
    subtables = [_plan(f"sub-{i}", title, table_refs=[f"T-{i}"]) for i, title in enumerate(("表一", "表二", "标段二报价表"))]
    tech = _plan("tech", "三、施工组织设计", paragraphs=["按原件实施。"])
    appendices = [_plan(f"appendix-{i}", f"附表{n}：附加计划", table_refs=[f"A-{i}"], level=3)
                  for i, n in enumerate("一二三四五六")]
    quals = _plan("qual", "四、资格审查资料", paragraphs=["原件依据。"])
    financial = _plan("fin", "4 财务要求：审计报告", table_refs=["AUDIT"], category="qualification")
    header = _plan("header", "评审因素", level=2, paragraphs=["招标原文说明"])
    arranged, _, report = _organize(letter, boq, *subtables, tech, *appendices, quals, financial, header, echo)
    levels = {s["section_id"]: s["level"] for s in arranged}
    assert all(levels[s[0]["section_id"]] == 2 for s in [*subtables, *appendices, financial])
    assert echo[0]["section_id"] in report["format_echo_section_ids"]
    assert not {header[0]["section_id"], echo[0]["section_id"]}.intersection(levels)


def test_two_long_commitment_stubs_retain_both_source_refs():
    chapter = _plan("chapter", "其他资料")[0]
    entries = [_plan(f"stub-{i}", f"（5）自拟承诺待补（原件第8页，第{i}项）", level=2, formatted=False,
                     paragraphs=["根据招标文件规定应经办核验真实性。" * 15]) for i in (1, 2)]
    details = {req["requirement_id"]: req for _, req, _ in entries}
    issues = [{"section_id": section["section_id"]} for section, _, _ in entries]
    sections, moves = _consolidate_commitments([chapter, *(item[0] for item in entries)], details, {}, issues)
    assert [section["title"] for section in sections] == ["其他资料", "承诺函（自拟格式）"]
    assert sections[1]["requirement_refs"] == list(details)
    assert issues[0]["section_id"] == issues[1]["section_id"] and len(moves) == 1


def test_diagrams_use_richest_labels_concrete_phases_and_grounded_site_fallback(tmp_path):
    def diagram(sid, title, column, labels):
        return _section(sid, title, [_table(sid, f"T-{sid}", title, [column], [(label,) for label in labels],
                       header_from_columns=True, proposal_note="拟用方法。")], level=2)

    sections = [
        diagram("ORG-1", "组织机构", "岗位", ["项目经理"]),
        diagram("ORG-2", "组织机构方案", "岗位", ["项目经理", "技术负责人", "质量管理岗", "施工班组"]),
        diagram("GANTT", "进度保障措施", "阶段", [
            "计划开、竣工日期", "施工进度网络图", "进场准备", "现场安装", "调试验收", "交付递交", "偏差与变更控制",
        ]),
        _section("SITE", "附表五：施工总平面图", [_paragraph(
            "请绘制施工场地、临时设施、道路、仓储及安全通道，标出临时水电。", source_refs=["tender"])], level=2),
    ]
    package = _document_package(tmp_path, sections)
    sources = {source.source_id: source for source in package.sources}
    selected = select_bid_diagrams(package.sections, sources)
    assert set(selected) == {"ORG-2", "GANTT", "SITE"}
    schedule, = section_diagram_specs(package.sections[2], sources)
    assert schedule[-2] == ["进场准备", "现场安装", "调试验收"]
    site, = section_diagram_specs(package.sections[3], sources)
    assert len(site[-2]) == 6 and "消防与应急通道" in site[-2]
    document = _render_bid(package)
    assert len(document.inline_shapes) == 3 and SITE_LAYOUT_NOTE in visible(document)
    assert document.inline_shapes[0]._inline.docPr.get("descr") == "拟设项目管理组织机构图"
    for media in document.part.related_parts.values():
        if media.content_type == "image/png":
            with Image.open(BytesIO(media.blob)) as png:
                assert png.size == (1800, 1050) and png.info["dpi"] == pytest.approx((300, 300), abs=.1)
    document.save(tmp_path / "diagrams.docx")


def test_verified_profile_values_flow_through_n3_and_word(tmp_path):
    manifest, parsed = fixture(tmp_path)
    labels_and_values = {
        "法定代表人": "合成代表", "成立日期": "2002年2月3日", "注册资本": "人民币123万元",
        "统一社会信用代码": "TEST-CREDIT-ONLY", "开户银行": "合成银行", "银行账号": "TEST-ACCOUNT-ONLY",
    }
    manifest["facts"].extend({"fact_id": f"F-{i}", "label": label, "value": value, "source_refs": ["company"]}
                             for i, (label, value) in enumerate(labels_and_values.items()))
    form = _form_lines(parsed, "basic", ["一、投标人基本情况表", "本公司成立时间为____。"])
    labels = ["法定代表人姓名", "成立时间", "注册资本", "统一社会信用代码", "开户银行", "账号", "注册地址",
              "拟派项目负责人", "本次报价", "签署日期"]
    rows = [[label, "____"] for label in labels]
    form.append(add_unit(parsed, "grid", "\n".join("\t".join(row) for row in rows), kind="table", rows=rows))
    extracted = extract(Context(), parsed, manifest, lambda payload: response(payload, formats=[_form(form)]))
    package = _package(plan_bid(Context(), extracted, parsed, manifest, no_call,
                                {"organize_response": True, "map_table_fields": False}))
    document = _render_bid(package)
    assert "本公司成立时间为2002年2月3日。" in visible(document)
    result = {row.cells[0].text: row.cells[1].text for row in document.tables[0].rows}
    assert [result[name] for name in labels[:6]] == list(labels_and_values.values())
    assert result["注册地址"] == manifest["facts"][0]["value"]
    assert all("【待补" in result[name] for name in labels[7:])


def test_single_project_cards_follow_verified_packs_without_cross_filling(tmp_path):
    scope = inventory(tmp_path, [
        (f"pack-{i}", "performance_contract", f"维护合同候选{i}", "", ["合同首页", "验收报告"]) for i in (1, 2)
    ])
    manifest, _ = fixture(tmp_path)
    for attachment in scope["attachments"]:
        attachment.update(section_id="HIST", requirement_refs=["R"])
    rows = [(label, "") for label in ("项目名称", "发包人名称", "合同价格", "开工日期", "竣工日期")]
    template = _table("HIST", "CARD", "近年完成的类似项目情况表", ["C1", "C2"], rows, header_from_columns=False)
    blocks = [template, *({"kind": "attachment", "attachment_id": item["attachment_id"]} for item in scope["attachments"])]
    facts = [{"fact_id": "F-HISTORY", "label": "合同价格", "value": "123万元", "source_refs": ["source-pack-1-1"]},
             {"fact_id": "F-CURRENT", "label": "开工日期", "value": "2060年1月2日", "source_refs": ["company"]}]
    package = _document_package(tmp_path, [_section("HIST", "近年完成的类似项目情况表", blocks)],
                                attachments=scope["attachments"], sources=[*manifest["sources"], *scope["sources"]],
                                facts=facts, synthetic=False)
    before = deepcopy(package.model_dump())
    result = _render_bid(package)
    assert len(result.tables) == 2 and len(result.inline_shapes) == 4
    assert [table.cell(0, 1).text for table in result.tables] == [
        "维护合同候选1 【待经办核对】", "维护合同候选2 【待经办核对】",
    ]
    assert result.tables[0].cell(2, 1).text == "123万元"
    assert result.tables[1].cell(2, 1).text == "【待经办核对】"
    assert "2060年1月2日" not in visible(result)
    body = result._element.body
    positions = [i for i, node in enumerate(body) if node.tag == qn("w:tbl")]
    pictures = [i for i, node in enumerate(body) if node.xpath(".//w:drawing")]
    assert positions[0] < pictures[0] < pictures[1] < positions[1] < pictures[2] < pictures[3]
    assert package.model_dump() == before


def test_published_checklist_leads_with_dashboard_and_keeps_m_d_g_trace(tmp_path):
    package = review_package(tmp_path)
    package = package.model_copy(update={"project": package.project.model_copy(update={
        "name": "合成巡检项目1.0.2.20990101.pdf"})})
    risk = _finding(1, "投标文件提交前核对指定签章", "word/document.xml/body/paragraph[9]")
    duplicate = _finding(2, "投标文件提交前核对指定签章", "word/document.xml/body/paragraph[22]")
    output = render_package(package, tmp_path / "published", review_document_mode="layered",
                            high_risk_findings=[risk, duplicate], audit_scope_status="selected_scope_audited")
    issues = Document(output["issues_docx"]["path"])
    appendix = Document(output["review_appendix_docx"]["path"])
    assert [row.cells[0].text for row in issues.tables[0].rows] == [
        "优先级", "L1 阻断项", "L2 经办待填项", "L3 复核提示",
    ]
    assert issues.tables[1].cell(0, 0).text == "责任人"
    assert "合成巡检项目" in visible(issues) and "合成巡检项目" in visible(appendix)
    assert "20990101" not in visible(issues) + visible(appendix)
    index = output["review_document_index"]
    assert index["front_risk_groups"] == [["G-001", "G-002"]]
    assert {row["display_id"] for row in index["findings"]} == {"G-001", "G-002"}
    assert all(row["display_id"] in visible(issues) and row["appendix_id"] in visible(appendix) for row in index["issues"])
