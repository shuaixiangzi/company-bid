"""Offline Batch 5 coverage through planning, provider accounting and editable Word."""

import json
from copy import deepcopy
from io import BytesIO

from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from PIL import Image, ImageChops
import pytest

from company_bid.material_matching import material_candidate_report
from company_bid.models import DocumentPackage, Section, file_sha256
from company_bid.planning import _mount_supplemental_certificates, plan_bid
from company_bid.project_identity import derive_tender_form_identity
from company_bid.proposal_diagrams import render_org_chart_png, render_schedule_gantt_png, render_site_layout_png
from company_bid.rendering import _render_bid, _section_starts_page
from company_bid.response_organization import _consolidate_commitments
from company_bid.writing_prompt import WRITING_COVERAGE_PROMPT
from test_batch2_depth_and_materials import inventory, proof_request
from test_batch3_polish import _package
from test_batch4_polish import _form, _form_lines, _organize, _plan
from test_planning import Context, add_unit, extract, fixture, no_call, response
from test_provider import response as provider_response, run_provider


def test_prescribed_cover_and_both_inline_identity_forms(tmp_path):
    manifest, parsed = fixture(tmp_path)
    add_unit(parsed, "project", "项目名称：设备维护工程 1.0.2.20260528-2.pdf", origin="native")
    add_unit(parsed, "buyer", "招标人：合成设施运营公司", origin="native")
    add_unit(parsed, "unread", "招标人：其他单位", origin="ocr")
    profile = {
        "法定代表人": "合成代表", "成立日期": "2001年1月2日", "注册资本": "人民币100万元",
        "统一社会信用代码": "TEST000001", "开户银行": "合成银行", "银行账号": "TEST-ACCOUNT",
        "委托代理人": "禁止填入甲", "报价": "禁止填入乙", "签字": "禁止填入丙", "日期": "禁止填入丁",
    }
    manifest["facts"].extend({"fact_id": f"F-B5-{i}", "label": label, "value": value, "source_refs": ["company"]}
                             for i, (label, value) in enumerate(profile.items()))
    cover = _form_lines(parsed, "C5", ["（项目名称） 标段施工招标", "投 标 文 件",
                                      "投标人：____（盖单位章）", "日期：____"])
    letter = _form_lines(parsed, "L5", ["一、投标函", "（招标人名称）：", "单位名称：____",
                                       "报价：____", "法定代表人签字：____", "日期：____"])
    identity = _form_lines(parsed, "I5", ["二、法定代表人身份证明", "单位名称：____", "注册地址：____",
            "成立日期：____", "注册资本：____", "统一社会信用代码：____", "开户银行：____", "银行账号：____",
            "本人（姓名）系____（投标人名称）的法定代表人。",
            "本单位登记资料如下： 成立日期为____，注册资本为____。"])
    power = _form_lines(parsed, "P5", ["三、授权委托书", "我____系____的法定代表人，现委托____（代理人姓名）办理事项。",
                                      "委托代理人：____", "受托人：____", "盖章：____"])
    history = _form_lines(parsed, "H5", ["四、历史业绩简历", "公司名称：____", "成立日期：____"])
    extracted = extract(Context(), parsed, manifest, lambda payload: response(payload, formats=[
        _form(cover), _form(letter), _form(identity), _form(power), _form(history)]))
    plan = plan_bid(Context(), extracted, parsed, manifest, no_call, {"organize_response": True})
    package = _package(plan)
    snapshot = package.model_dump()
    doc = _render_bid(package)
    paragraphs = {p.text: p for p in doc.paragraphs}
    first = next(p for p in doc.paragraphs if "标段施工招标" in p.text)
    assert first.text == "设备维护工程 【待补】 标段施工招标"
    assert first.alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert {run.font.size.pt for run in first.runs} == {16}
    assert any(run.underline for run in first.runs) and all(run.bold for run in first.runs)
    assert paragraphs["投 标 文 件"].runs[0].font.size.pt == 26
    bidder = next(p for p in doc.paragraphs if p.text.startswith("投标人：虚构测试公司"))
    assert any(run.underline and run.font.size.pt == 14 for run in bidder.runs)
    assert not doc.sections[0]._sectPr.xpath("./w:pgNumType")
    assert "合成设施运营公司：" in paragraphs
    assert "本人合成代表系虚构测试公司的法定代表人。" in paragraphs
    assert "本单位登记资料如下： 成立日期为2001年1月2日，注册资本为人民币100万元。" in paragraphs
    assert "我合成代表系虚构测试公司的法定代表人，现委托【待补】办理事项。" in paragraphs
    assert all(f"{label}：{value}" in paragraphs for label, value in profile.items()
               if label in {"成立日期", "注册资本", "统一社会信用代码", "开户银行", "银行账号"})
    assert all(f"{label}：【待补】" in paragraphs for label in
               ("报价", "法定代表人签字", "日期", "委托代理人", "受托人", "盖章"))
    assert not any("禁止填入" in p.text for p in doc.paragraphs)
    assert "公司名称：____" in paragraphs and "成立日期：____" in paragraphs
    assert package.model_dump() == snapshot


def test_native_tender_identity_refuses_ambiguous_values_and_reads_labelled_table(tmp_path):
    manifest, parsed = fixture(tmp_path)
    first = add_unit(parsed, "native", "采购人\t合成采购单位", kind="table", origin="native",
                     rows=[["采购人", "合成采购单位"]])
    add_unit(parsed, "project-a", "项目名称：设备检修工程", origin="native")
    add_unit(parsed, "project-b", "项目名称：设备安装工程", origin="native")
    facts, evidence = derive_tender_form_identity(parsed, manifest, lambda citation: citation["block_id"])
    assert [(f["label"], f["value"], f["source_refs"]) for f in facts] == [
        ("purchaser_name", "合成采购单位", [first["block_id"]])]
    assert evidence["project_name"]["status"] == "ambiguous"


def test_all_numbered_appendices_move_inside_technical_chapter():
    tech = _plan("tech", "五、施工组织设计", paragraphs=["施工组织编制要求。"])
    qualify = _plan("qual", "六、资格审查资料", paragraphs=["资格证明编制要求。"])
    appendix = _plan("plan", "附表五：施工总平面图", table_refs=["PLAN"])
    another = _plan("land", "附表六：临时用地表", table_refs=["LAND"], level=2)
    arranged, _, _ = _organize(tech, qualify, appendix, another)
    assert [(s["title"], s["level"]) for s in arranged[:4]] == [
        (tech[0]["title"], 1), (appendix[0]["title"], 2), (another[0]["title"], 2), (qualify[0]["title"], 1)]


def test_commitment_stubs_consolidate_by_source_page_and_keep_issues():
    chapter = _plan("head", "七、资格审查资料")[0]
    entries = [_plan(f"stub-{i}", f"自拟承诺待补（原件第12页，第{i}项）", level=2,
                     paragraphs=[f"资格原文{i}"], formatted=False) for i in range(1, 4)]
    neighbor = _plan("different", "自拟承诺待补（原件第13页，第1项）", level=2, formatted=False)
    details, blocks = {}, {}
    for i, (section, req, _) in enumerate(entries, 1):
        section["source_refs"] = [f"source-{i}"]
        section["fixed_content"][0]["source_refs"] = [f"source-{i}"]
        details[req["requirement_id"]] = {**req, "citations": [{"block_id": f"b-{i}"}]}
        blocks[f"b-{i}"] = {"source_id": "tender", "locator": f"pdf/page[12]/paragraph[{i}]"}
    details[neighbor[1]["requirement_id"]] = neighbor[1]
    issues = [{"issue_id": f"M-{i:03}", "section_id": item[0]["section_id"]} for i, item in enumerate(entries, 1)]
    arranged, moves = _consolidate_commitments([chapter, *(item[0] for item in entries), neighbor[0]],
                                              details, blocks, issues)
    assert [section["title"] for section in arranged] == [chapter["title"], "承诺函（自拟格式）", neighbor[0]["title"]]
    assert [item["text"] for item in arranged[1]["fixed_content"]] == [f"（{i}）资格原文{i}" for i in range(1, 4)]
    assert arranged[1]["source_refs"] == ["source-1", "source-2", "source-3"]
    assert {issue["section_id"] for issue in issues} == {arranged[1]["section_id"]}
    assert [issue["issue_id"] for issue in issues] == ["M-001", "M-002", "M-003"] and len(moves) == 2


def test_sparse_note_headings_do_not_force_a_page_break():
    small = Section(section_id="NOTE", title="办理说明", level=2, start_on_new_page=True, requirement_refs=["R"],
                    blocks=[{"kind": "paragraph", "text": "【待补】"},
                            {"kind": "paragraph", "text": "说明：核对原件并待经办补齐。"}])
    assert not _section_starts_page(small)
    substantial = small.model_copy(update={"blocks": [small.blocks[0].model_copy(update={
        "text": "进场后按作业许可逐项复核隔离条件。", "content_role": "proposal"})]})
    assert _section_starts_page(substantial)


def _section(sid, title, blocks, level=1):
    return {"section_id": sid, "title": title, "requirement_refs": ["R"], "level": level, "blocks": blocks}


def _paragraph(text, **kwargs):
    return {"kind": "paragraph", "text": text, **kwargs}


def _table(sid, tid, title, columns, rows, **kwargs):
    return {"kind": "table", "table": {"table_id": tid, "section_id": sid, "title": title, "columns": columns,
            "rows": [[{"text": text} if isinstance(text, str) else text for text in row] for row in rows],
            "requirement_refs": ["R"], "source_refs": ["tender"], **kwargs}}


def _document_package(tmp_path, sections, **kwargs):
    manifest, _ = fixture(tmp_path)
    return DocumentPackage.model_validate({key: manifest[key] for key in ("project", "company", "sources")} |
        {"synthetic": True, "title": "合成标书", "preparation_note": "批次测试", "sections": sections,
         "requirements": [{"requirement_id": "R", "text": "按招标原文编制。", "category": "procedure",
                           "response_mode": "fixed_text", "source_refs": ["tender"]}], **kwargs})


def test_adjacent_pdf_continuation_copies_real_header_only(tmp_path):
    table_options = {"header_from_columns": False, "column_widths": [20, 40, 30]}
    title = "设备清单"
    parent = _table("BOQ", "A", title, ["C1", "C2", "C3"], [("序号", "材料名称", "单位"), ("1", "阀门", "台")],
                    **table_options, source_refs=["P1"], repeat_header_rows=1)
    continuation = _table("BOQ", "B", title, ["C1", "C2", "C3"], [("2", "管件", "套")],
                          **table_options, source_refs=["P2"], repeat_header_rows=0)
    unrelated = deepcopy(continuation)
    unrelated["table"].update(table_id="C", source_refs=["P4"])
    manifest, _ = fixture(tmp_path)
    sources = [*manifest["sources"], *({**manifest["sources"][0], "source_id": f"P{page}",
               "locator": f"pdf/page[{page}]/table[1]"} for page in (1, 2, 4))]
    package = _document_package(tmp_path, [_section("BOQ", title, [parent, continuation, unrelated])], sources=sources)
    first, second, third = _render_bid(package).tables
    assert [c.text for c in second.rows[0].cells] == [c.text for c in first.rows[0].cells]
    assert second.rows[0]._tr.xpath("./w:trPr/w:tblHeader") and second.cell(1, 0).text == "2"
    assert len(third.rows) == 1 and not third.rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    assert len(package.sections[0].blocks[1].table.rows) == 1


def test_preliminary_index_links_and_conservative_drafts(tmp_path):
    labels = ["投标人名称", "投标文件格式", "报价唯一", "投标报价", "工期", "质量标准", "技术标准和要求",
              "施工组织设计", "项目管理机构", "人员要求", "资质要求", "财务要求", "业绩要求",
              "投标函签字盖章", "投标保证金", "项目经理业绩"]
    header = ("评审因素", "具体应答偏离情况", "对应页码")
    issue = {"issue_id": "M-001", "section_id": "IDX", "requirement_refs": ["R"], "title": "原表所在页码待填写",
             "reason": "待填写", "action": "核对原件", "source_requirement": "按招标原文编制。"}
    rows = [header] + [(label, "", {"text": "", "issue_refs": ["M-001"]}) for label in labels]
    index = _section("IDX", "初步评审索引表", [_table("IDX", "T", "初步评审索引表", list(header), rows,
                                                        header_from_columns=False, repeat_header_rows=1)])
    manifest, _ = fixture(tmp_path)
    proofs = []
    sources = [{**source, "synthetic": False, "provenance": "original"} for source in manifest["sources"]]
    for sid, title in [("BASIC", "营业执照及资质证明"), ("AUDIT", "年度审计报告"), ("HISTORY", "类似工程合同及验收报告")]:
        path = tmp_path / (sid + ".png")
        Image.new("RGB", (120, 80), "steelblue").save(path)
        source = {"source_id": f"S-{sid}", "kind": "company_material", "provenance": "user_authorized_fact",
                  "path": str(path), "sha256": file_sha256(path), "title": title, "locator": "原件"}
        sources.append(source)
        proofs.append({"attachment_id": f"A-{sid}", "section_id": sid, "title": title, "sha256": source["sha256"],
                       "path": str(path), "source_refs": [source["source_id"]], "requirement_refs": ["R"],
                       "description": "原件图页"})
    def attachment(sid):
        return {"kind": "attachment", "attachment_id": f"A-{sid}"}

    sections = [index, _section("BID", "一、投标函及投标函附录", [_paragraph("投标原函。", source_refs=["tender"])]),
                _section("TECH", "五、施工组织设计", [_paragraph("拟按工序完成技术响应。", content_role="proposal")]),
                _section("PEOPLE", "六、项目管理机构", [_paragraph("组织安排。")]),
                _section("BASIC", "投标人基本情况表", [attachment("BASIC")]),
                _section("AUDIT", "近年财务状况表", [attachment("AUDIT")]),
                _section("HISTORY", "类似项目业绩表", [attachment("HISTORY")])]
    package = _document_package(tmp_path, sections, sources=sources, attachments=proofs, issues=[issue], synthetic=False)
    doc = _render_bid(package)
    table, = doc.tables
    bookmarks = {p.text: p._p.xpath("./w:bookmarkStart")[0].get(qn("w:name"))
                 for p in doc.paragraphs if p._p.xpath("./w:bookmarkStart")}
    target_titles = [sections[i]["title"] for i in (4, 1, 1, 1, 2, 2, 2, 2, 3, 3)]
    for row, destination in enumerate(target_titles, 1):
        cell = table.cell(row, 2)
        assert cell._tc.xpath(".//w:instrText")[0].text.strip() == f"PAGEREF {bookmarks[destination]} \\h"
        assert "待补" not in cell.text and not cell._tc.xpath(".//w:color[@w:val='A80000']")
    for label in ("投标文件格式", "工期", "质量标准", "技术标准和要求", "资质要求", "财务要求", "业绩要求"):
        assert table.cell(labels.index(label) + 1, 1).text.endswith("（待经办复核）")
    for label in ("报价唯一", "投标报价", "投标函签字盖章", "投标保证金", "人员要求", "项目经理业绩"):
        assert table.cell(labels.index(label) + 1, 1).text == "【待补】"
    assert "【待补" in table.cell(labels.index("项目经理业绩") + 1, 2).text


def test_three_300dpi_diagrams_are_editable_document_figures(tmp_path):
    roles = [["项目经理部"], ["技术负责人", "质量管理岗"], ["现场作业组"]]
    phases = ["施工准备与勘察", "现场安装调试", "竣工资料移交"]
    zones = ["主施工作业区", "设备材料堆放与检验区", "临时办公与交底区"]
    expected = [render_org_chart_png(roles), render_schedule_gantt_png(phases), render_site_layout_png(zones)]
    images = [Image.open(BytesIO(data)) for data in expected]
    for picture in images:
        assert picture.format == "PNG" and picture.size == (1800, 1050)
        assert picture.info["dpi"] == pytest.approx((300, 300), abs=.1)
        assert all(high > low for low, high in picture.getextrema())
    assert all(ImageChops.difference(a, b).getbbox() for a, b in zip(images, images[1:]))
    sections = []
    for sid, title, column, labels in (("ORG", "项目管理机构", "岗位", sum(roles, [])),
                                     ("GANTT", "施工进度计划", "阶段", phases),
                                     ("SITE", "附表五：施工总平面图", "功能区", zones)):
        blocks = [_table(sid, "T-" + sid, title, [column], [[label] for label in labels], proposal_note="按原文拟设")]
        sections.append(_section(sid, title, blocks, level=2))
    package = _document_package(tmp_path, [_section("TECH", "施工组织设计", [_paragraph("拟实施。")]), *sections])
    doc = _render_bid(package)
    pictures = [(i, paragraph) for i, paragraph in enumerate(doc.paragraphs) if paragraph._p.xpath(".//w:drawing")]
    assert len(pictures) == 3
    for (i, paragraph), data in zip(pictures, expected, strict=True):
        assert paragraph.paragraph_format.keep_with_next
        assert doc.paragraphs[i + 1].alignment == WD_ALIGN_PARAGRAPH.CENTER
        rel = paragraph._p.xpath(".//a:blip")[0].get(qn("r:embed"))
        assert doc.part.related_parts[rel].blob == data
    assert "3～5 个 subsections" in WRITING_COVERAGE_PROMPT and "验收判据" in WRITING_COVERAGE_PROMPT


@pytest.mark.parametrize(("second", "enabled", "max_calls", "finish", "expected_calls", "status"), [
    ("valid", 1, 2, "stop", 2, "succeeded"),
    ("broken", 1, 2, "stop", 2, "failed"),
    ("valid", 0, 2, "stop", 1, "failed"),
    ("valid", 1, 1, "stop", 1, "failed"),
    ("valid", 1, 2, "length", 1, "failed"),
    ("valid", 1, 2, "schema", 1, "failed"),
    ("valid", 1, 2, "envelope", 1, "failed"),
])
def test_json_syntax_retry_is_bounded_and_budgeted(tmp_path, monkeypatch, second, enabled, max_calls,
                                                  finish, expected_calls, status):
    calls = []

    def transport(*args):
        calls.append(args[1])
        if len(calls) == 1 and finish == "envelope":
            return b'{"choices":'
        output = provider_response()
        if len(calls) == 1 or second == "broken":
            output["choices"][0]["finish_reason"] = "stop" if finish == "schema" else finish
            output["choices"][0]["message"]["content"] = '{"paragraphs":' if finish != "schema" else "[]"
        return output

    _, run_id, state = run_provider(tmp_path, monkeypatch, transport, max_attempts=1,
                                    max_json_syntax_retries=enabled, max_run_calls=max_calls)
    assert len(calls) == expected_calls and state["status"] == status
    ledger = state["call_budget"]["reservations"]
    assert [item["call_attempt"] for item in ledger] == list(range(1, expected_calls + 1))
    if finish != "envelope":
        assert all(entry["settlement_status"] == "known_usage_cost_estimate" for entry in ledger)
    assert len({entry["call_id"] for entry in ledger}) == 1
    run = tmp_path / "runs" / run_id
    events = [json.loads(line) for line in (run / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert sum(event["event"] == "call.started" for event in events) == len(calls)
    if expected_calls == 2:
        assert sum(event["event"] == "call.retry_scheduled" for event in events) == 1
        assert sum(event["event"] in {"call.failed", "call.completed"} for event in events) == 2


def test_top_six_and_registered_certificate_routing(tmp_path):
    entries = [
        ("iso-q", "qualification_certificate", "质量管理体系认证证书", "证书名称：ISO 9001", ["证书"]),
        ("iso-e", "qualification_certificate", "ISO 14001", "证书名称：环境管理体系认证证书", ["证书"]),
        ("iso-s", "qualification_certificate", "ISO 45001", "证书名称：职业健康安全管理体系认证证书", ["证书"]),
        ("safe", "qualification_certificate", "腐蚀控制安全证书", "专业资质", ["证书"]),
        *((f"pack-{i}", "performance_contract", title, f"签订年份：{2018 + i}", ["合同首页", "签署页"])
          for i, title in reversed(list(enumerate(["设备检修合同"] * 7 + ["泵站机电检修合同"])))),
    ]
    scope = inventory(tmp_path, entries)
    history = proof_request("R-HISTORY", "提供泵站机电检修类似项目业绩的合同。")
    technical = {"requirement_id": "R-SYSTEMS", "category": "technical", "response_mode": "writing",
                 "text": "质量管理体系（ISO 9001）、环境管理体系（ISO 14001）、职业健康安全（ISO 45001）和腐蚀控制安全证书。"}
    manifest = material_candidate_report([history, technical], [], **scope)
    query, certificates = manifest["proof_queries"]
    assert query["assemblable_group_ids"] == ["pack-7", "pack-0", "pack-1", "pack-2", "pack-3", "pack-4"]
    assert set(certificates["assemblable_group_ids"]) == {"iso-q", "iso-e", "iso-s", "safe"}
    assert all(row["qualification_result"] == "not_determined" for row in manifest["assembly_candidates"])
    technical["source_refs"] = ["tender"]
    chapter, req, _ = _plan("quals", "七、资格审查资料")
    owners, markers = [], []
    out = _mount_supplemental_certificates([chapter], [req, technical], scope["attachments"], manifest, owners,
                                         lambda *args: markers.append(args))
    assert len(out) == 4 and len(markers) == 1
    assert {item["section_id"] for item in owners} == {chapter["section_id"]}
    assert chapter["requirement_refs"] == [req["requirement_id"], "R-SYSTEMS"]


def test_organize_response_isolates_exclude_commercial_quotation_summary_group():
    from company_bid.response_organization import organize_response

    req_tech = {
        "requirement_id": "R-TECH-NOQ", "category": "technical", "response_mode": "fixed_text",
        "text": "技术偏离表（技术部分不得含商务报价）", "source_refs": ["SRC-1"],
        "source_contexts": [{"operator": "exclude_commercial_quotation", "context_id": "CTX-1"}],
    }
    req_quote = {
        "requirement_id": "R-QUOTE", "category": "commercial", "response_mode": "table",
        "text": "报价一览表", "source_refs": ["SRC-2"],
        "source_contexts": [],
    }
    sec_tech = {
        "section_id": "SEC-TECH-NOQ", "title": "技术偏离表", "kind": "facts", "level": 1,
        "document_role": "review", "render_body": True,
        "requirement_refs": ["R-TECH-NOQ"], "nonwriting_requirement_refs": ["R-TECH-NOQ"],
        "source_refs": ["SRC-1"], "fact_refs": [], "table_refs": [], "attachment_refs": [],
        "writing_tasks": [], "fixed_content": [{"kind": "paragraph", "text": "技术偏离表", "source_refs": ["SRC-1"]}],
    }
    sec_quote = {
        "section_id": "SEC-QUOTE", "title": "报价一览表", "kind": "facts", "level": 1,
        "document_role": "review", "render_body": True,
        "requirement_refs": ["R-QUOTE"], "nonwriting_requirement_refs": ["R-QUOTE"],
        "source_refs": ["SRC-2"], "fact_refs": [], "table_refs": [], "attachment_refs": [],
        "writing_tasks": [], "fixed_content": [{"kind": "paragraph", "text": "报价一览表", "source_refs": ["SRC-2"]}],
    }
    sections = [sec_tech, sec_quote]
    requirements = [req_tech, req_quote]
    details = {r["requirement_id"]: r for r in requirements}
    issues = []
    organize_response(sections, requirements, details, [], {}, issues, [], {"attachments": []}, {})
    by_title = {s["title"]: s for s in sections if s.get("document_role") == "response"}
    assert "技术补充响应与待核事项" in by_title
    assert "补充响应与待核事项" in by_title
    assert "R-TECH-NOQ" in by_title["技术补充响应与待核事项"]["requirement_refs"]
    assert "R-QUOTE" not in by_title["技术补充响应与待核事项"]["requirement_refs"]
    assert "R-QUOTE" in by_title["补充响应与待核事项"]["requirement_refs"]
    assert "R-TECH-NOQ" not in by_title["补充响应与待核事项"]["requirement_refs"]

